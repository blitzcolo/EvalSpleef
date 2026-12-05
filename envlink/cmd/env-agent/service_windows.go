package main

import (
	"errors"
	"flag"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/svc"
	"golang.org/x/sys/windows/svc/mgr"

	"evalspleef/envlink/internal/winacl"
)

const defaultServiceName = "envlink-agent"

// serviceStateTimeout bounds how long install and uninstall wait for the service to reach
// running or stopped.
const serviceStateTimeout = 60 * time.Second

func serviceMain(args []string) int {
	if len(args) == 0 {
		fmt.Fprintln(os.Stderr, "usage: env-agent service install|uninstall|run [flags]")
		return 64
	}
	var err error
	switch args[0] {
	case "install":
		err = serviceInstall(args[1:])
	case "uninstall":
		err = serviceUninstall(args[1:])
	case "run":
		err = serviceRun(args[1:])
	default:
		err = fmt.Errorf("unknown service command %q", args[0])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "env-agent service:", err)
		log.Print(err)
		return 1
	}
	return 0
}

// serviceInstall registers env-agent as an auto-start LocalSystem service whose arguments are
// the run flags (the token file is referenced, never embedded), protects the files it names,
// restarts it on failure, starts it and returns once it reports running.
func serviceInstall(args []string) error {
	fs := flag.NewFlagSet("service install", flag.ContinueOnError)
	name := fs.String("name", defaultServiceName, "service name")
	rf := addRunFlags(fs)
	if err := fs.Parse(args); err != nil {
		return err
	}
	if *rf.relays == "" || *rf.ca == "" || *rf.envID == "" || *rf.stateDir == "" || *rf.tokenFile == "" {
		return errors.New("-relays, -ca, -env-id, -state and -token-file are required")
	}
	if (*rf.runAs == "") != (*rf.runAsPassword == "") {
		return errors.New("-run-as and -run-as-password-file go together")
	}
	// The service starts in System32; every path it is given must be absolute.
	for _, p := range []*string{rf.ca, rf.backupCA, rf.stateDir, rf.tokenFile, rf.runAsPassword, rf.logFile} {
		if *p == "" {
			continue
		}
		abs, err := filepath.Abs(*p)
		if err != nil {
			return err
		}
		*p = abs
	}
	if *rf.logFile == "" {
		*rf.logFile = filepath.Join(filepath.Dir(*rf.stateDir), *name+".log")
	}
	if err := winacl.ProtectFile(*rf.logFile); err != nil {
		return err
	}
	if err := os.MkdirAll(*rf.stateDir, 0o700); err != nil {
		return err
	}
	for _, p := range []string{*rf.tokenFile, *rf.runAsPassword, *rf.ca, *rf.backupCA, *rf.stateDir} {
		if p == "" {
			continue
		}
		if err := winacl.Protect(p); err != nil {
			return err
		}
	}
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	svcArgs := append([]string{"service", "run", "-name", *name}, rf.args()...)
	m, err := mgr.Connect()
	if err != nil {
		return err
	}
	defer m.Disconnect()
	cfg := mgr.Config{
		DisplayName:  "envlink env-agent (" + *name + ")",
		Description:  "Dials out to the envlink relays and runs evaluation commands in this environment.",
		StartType:    mgr.StartAutomatic,
		ErrorControl: mgr.ErrorNormal,
	}
	s, err := m.OpenService(*name)
	if err == nil {
		// Reinstalling replaces the configuration of the existing service.
		if err := stopService(s); err != nil {
			s.Close()
			return err
		}
		cfg.BinaryPathName = commandLine(append([]string{exe}, svcArgs...))
		cfg.ServiceType = windows.SERVICE_WIN32_OWN_PROCESS
		cfg.ServiceStartName = "LocalSystem"
		if err := s.UpdateConfig(cfg); err != nil {
			s.Close()
			return err
		}
	} else {
		s, err = m.CreateService(*name, exe, cfg, svcArgs...)
		if err != nil {
			return err
		}
	}
	defer s.Close()
	restart := mgr.RecoveryAction{Type: mgr.ServiceRestart, Delay: 5 * time.Second}
	if err := s.SetRecoveryActions([]mgr.RecoveryAction{restart, restart, restart}, uint32((24 * time.Hour).Seconds())); err != nil {
		return err
	}
	// An agent that stops with an error (not only one that crashes) is restarted as well.
	if err := s.SetRecoveryActionsOnNonCrashFailures(true); err != nil {
		return err
	}
	if err := s.Start(); err != nil {
		return err
	}
	if err := awaitState(s, svc.Running); err != nil {
		return fmt.Errorf("service %s did not reach running (see %s): %w", *name, *rf.logFile, err)
	}
	fmt.Printf("service %s running\n", *name)
	return nil
}

// args turns the set run flags back into arguments for the service command line.
func (f *runFlags) args() []string {
	var out []string
	for _, kv := range []struct {
		flag  string
		value string
	}{
		{"-relays", *f.relays}, {"-ca", *f.ca}, {"-backup-ca", *f.backupCA}, {"-env-id", *f.envID},
		{"-state", *f.stateDir}, {"-token-file", *f.tokenFile}, {"-run-as", *f.runAs},
		{"-run-as-password-file", *f.runAsPassword}, {"-log-file", *f.logFile},
	} {
		if kv.value != "" {
			out = append(out, kv.flag, kv.value)
		}
	}
	return out
}

func commandLine(args []string) string {
	quoted := make([]string, len(args))
	for i, a := range args {
		quoted[i] = syscall.EscapeArg(a)
	}
	return strings.Join(quoted, " ")
}

func serviceUninstall(args []string) error {
	fs := flag.NewFlagSet("service uninstall", flag.ContinueOnError)
	name := fs.String("name", defaultServiceName, "service name")
	if err := fs.Parse(args); err != nil {
		return err
	}
	m, err := mgr.Connect()
	if err != nil {
		return err
	}
	defer m.Disconnect()
	s, err := m.OpenService(*name)
	if errors.Is(err, windows.ERROR_SERVICE_DOES_NOT_EXIST) {
		fmt.Printf("service %s not installed\n", *name)
		return nil
	}
	if err != nil {
		return err
	}
	defer s.Close()
	if err := stopService(s); err != nil {
		return err
	}
	// A service already marked for deletion goes away once the last handle to it closes.
	if err := s.Delete(); err != nil && !errors.Is(err, windows.ERROR_SERVICE_MARKED_FOR_DELETE) {
		return err
	}
	fmt.Printf("service %s removed\n", *name)
	return nil
}

func stopService(s *mgr.Service) error {
	st, err := s.Query()
	if err != nil {
		return err
	}
	if st.State == svc.Stopped {
		return nil
	}
	if _, err := s.Control(svc.Stop); err != nil && !errors.Is(err, windows.ERROR_SERVICE_NOT_ACTIVE) &&
		!errors.Is(err, windows.ERROR_SERVICE_MARKED_FOR_DELETE) {
		return err
	}
	return awaitState(s, svc.Stopped)
}

// awaitState waits for the SCM to report want. A service that stops while starting fails
// at once instead of waiting out the timeout.
func awaitState(s *mgr.Service, want svc.State) error {
	deadline := time.Now().Add(serviceStateTimeout)
	for {
		st, err := s.Query()
		if err != nil {
			return err
		}
		if st.State == want {
			return nil
		}
		if want == svc.Running && st.State == svc.Stopped {
			return fmt.Errorf("service stopped (exit code %d, service code %d)", st.Win32ExitCode, st.ServiceSpecificExitCode)
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("still in state %d after %s", st.State, serviceStateTimeout)
		}
		time.Sleep(200 * time.Millisecond)
	}
}
