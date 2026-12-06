// Command env-agent runs inside the environment and dials out to the relays.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"strings"
	"syscall"

	"evalspleef/envlink/internal/agent"
	"evalspleef/envlink/internal/jobs"
	"evalspleef/envlink/internal/state"
)

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	log.SetPrefix("env-agent ")
	if len(os.Args) > 1 {
		switch os.Args[1] {
		case "shim":
			os.Exit(shimMain(os.Args[2:]))
		case "service":
			os.Exit(serviceMain(os.Args[2:]))
		case "account":
			os.Exit(accountMain(os.Args[2:]))
		}
	}
	fs := flag.NewFlagSet("env-agent", flag.ExitOnError)
	rf := addRunFlags(fs)
	_ = fs.Parse(os.Args[1:])
	if err := rf.openLog(); err != nil {
		log.Fatal(err)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := runAgent(ctx, rf.config()); err != nil {
		log.Fatal(err)
	}
}

// runFlags are the agent's configuration flags, shared by the plain run and the Windows
// service, which stores them as its arguments.
type runFlags struct {
	relays, ca, backupCA, envID, stateDir, tokenFile, runAs, runAsPassword, logFile *string
}

func addRunFlags(fs *flag.FlagSet) *runFlags {
	return &runFlags{
		relays:        fs.String("relays", "", "comma-separated relay list (wss://host:port or host:port); env ENVLINK_RELAYS"),
		ca:            fs.String("ca", "", "pinned relay root CA PEM; env ENVLINK_CA_FILE"),
		backupCA:      fs.String("backup-ca", "", "optional offline backup root CA PEM; env ENVLINK_BACKUP_CA_FILE"),
		envID:         fs.String("env-id", "", "environment id; env ENVLINK_ENV_ID"),
		stateDir:      fs.String("state", "", "state directory; env ENVLINK_STATE_DIR"),
		tokenFile:     fs.String("token-file", "", "file holding the env token; env ENVLINK_TOKEN_FILE"),
		runAs:         fs.String("run-as", "", "account user commands run as (name or uid); env ENVLINK_RUN_AS"),
		runAsPassword: fs.String("run-as-password-file", "", "file holding the run-as account's password (Windows); env ENVLINK_RUN_AS_PASSWORD_FILE"),
		logFile:       fs.String("log-file", "", "append diagnostics to this file instead of stderr"),
	}
}

// config overlays the flags on the ENVLINK_* environment.
func (f *runFlags) config() agent.Config {
	cfg := agent.ConfigFromEnv()
	if *f.relays != "" {
		cfg.Relays = splitList(*f.relays)
	}
	setString(&cfg.CAFile, *f.ca)
	setString(&cfg.BackupCAFile, *f.backupCA)
	setString(&cfg.EnvID, *f.envID)
	setString(&cfg.StateDir, *f.stateDir)
	setString(&cfg.TokenFile, *f.tokenFile)
	setString(&cfg.RunAs, *f.runAs)
	setString(&cfg.RunAsPasswordFile, *f.runAsPassword)
	return cfg
}

// openLog sends diagnostics, and the shims' stderr with them, to the log file when one is set.
// The file is private to env-agent: the run-as account must not read the agent's diagnostics.
func (f *runFlags) openLog() error {
	if *f.logFile == "" {
		return nil
	}
	if err := protectLog(*f.logFile); err != nil {
		return err
	}
	lf, err := os.OpenFile(*f.logFile, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return err
	}
	log.SetOutput(lf)
	os.Stderr = lf
	return nil
}

func runAgent(ctx context.Context, cfg agent.Config) error {
	// The token is read once here; nothing ENVLINK_* stays in this process's environment,
	// so neither the shim nor any user command can read it back.
	if _, err := cfg.ReadToken(); err != nil {
		return err
	}
	jobs.ScrubOwnEnv()
	if cfg.StateDir == "" {
		return errors.New("state directory required (--state or ENVLINK_STATE_DIR)")
	}
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	cfg.Executable = exe
	reapInherited()
	a, err := agent.New(cfg)
	if err != nil {
		return err
	}
	err = a.Run(ctx)
	if cerr := a.Close(); cerr != nil {
		log.Printf("release: %v", cerr)
	}
	if errors.Is(err, agent.ErrUpdated) {
		return restart(cfg)
	}
	if err != nil && ctx.Err() == nil {
		return err
	}
	return nil
}

func shimMain(args []string) int {
	o, stateDir, err := jobs.ParseShimArgs(args)
	if err != nil {
		fmt.Fprintln(os.Stderr, "shim:", err)
		return 64
	}
	st, err := state.OpenExisting(stateDir)
	if err != nil {
		fmt.Fprintln(os.Stderr, "shim:", err)
		return 70
	}
	o.Store = st
	o.Logf = log.Printf
	return jobs.RunShim(o)
}

func setString(dst *string, v string) {
	if v != "" {
		*dst = v
	}
}

func splitList(s string) []string {
	out := []string{}
	for _, part := range strings.Split(s, ",") {
		if p := strings.TrimSpace(part); p != "" {
			out = append(out, p)
		}
	}
	return out
}
