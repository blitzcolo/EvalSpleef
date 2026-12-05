package e2e_test

import (
	"bytes"
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/svc"
	"golang.org/x/sys/windows/svc/mgr"

	"evalspleef/envlink/internal/client"
	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/relay"
	"evalspleef/envlink/internal/relaytest"
	"evalspleef/envlink/internal/winacl"
)

const testServiceName = "envlink-agent-test"

const waitIOCompletion = 0xC0 // WAIT_IO_COMPLETION: SleepEx returned because an APC ran

var serviceNotified = windows.NewCallback(func(uintptr) uintptr { return 0 })

// awaitService blocks until the SCM notifies a status in mask that done accepts, through
// NotifyServiceStatusChange (an APC delivered to this locked thread while it sleeps alertably).
func awaitService(t *testing.T, s *mgr.Service, mask uint32, done func(windows.SERVICE_STATUS_PROCESS) bool) windows.SERVICE_STATUS_PROCESS {
	t.Helper()
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	deadline := time.Now().Add(90 * time.Second)
	for {
		n := &windows.SERVICE_NOTIFY{Version: windows.SERVICE_NOTIFY_STATUS_CHANGE, NotifyCallback: serviceNotified}
		if err := windows.NotifyServiceStatusChange(s.Handle, mask, n); err != nil {
			t.Fatalf("NotifyServiceStatusChange: %v", err)
		}
		left := time.Until(deadline)
		if left <= 0 || windows.SleepEx(uint32(left.Milliseconds()), true) != waitIOCompletion {
			t.Fatalf("service status mask %#x never notified", mask)
		}
		if n.NotificationStatus != 0 {
			t.Fatalf("notification status %d", n.NotificationStatus)
		}
		if done(n.ServiceStatus) {
			return n.ServiceStatus
		}
	}
}

func daclGrantees(t *testing.T, path string) []string {
	t.Helper()
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	dacl, _, err := sd.DACL()
	if err != nil {
		t.Fatal(err)
	}
	var sids []string
	for i := uint32(0); i < uint32(dacl.AceCount); i++ {
		var ace *windows.ACCESS_ALLOWED_ACE
		if err := windows.GetAce(dacl, i, &ace); err != nil {
			t.Fatal(err)
		}
		sids = append(sids, (*windows.SID)(unsafe.Pointer(&ace.SidStart)).String())
	}
	slices.Sort(sids)
	return sids
}

func execOut(t *testing.T, ctx context.Context, c *client.Client, req frame.Header) (client.JobEvent, string, string) {
	t.Helper()
	ev, err := c.Exec(ctx, req)
	if err != nil || ev.State != "exited" {
		t.Fatalf("exec %v: %v %v", req, ev, err)
	}
	rid := req.Str("rid")
	out, err := c.ReadOutput(ctx, rid, "out", ev.EndOff["out"])
	if err != nil {
		t.Fatal(err)
	}
	errOut, err := c.ReadOutput(ctx, rid, "err", ev.EndOff["err"])
	if err != nil {
		t.Fatal(err)
	}
	return ev, string(out.Data), string(errOut.Data)
}

// TestWindowsServiceRunsJobsAsTheRunAsAccount installs the real env-agent as a LocalSystem
// service against a relay on loopback: commands run as the run-as account with its profile,
// uploads are handed to that account, the agent's secrets stay out of its reach, and an agent
// killed by force is restarted by the SCM with every result kept exactly once.
func TestWindowsServiceRunsJobsAsTheRunAsAccount(t *testing.T) {
	exe := os.Getenv("ENVLINK_TEST_AGENT_EXE")
	account := os.Getenv("ENVLINK_TEST_RUN_AS")
	password := os.Getenv("ENVLINK_TEST_RUN_AS_PASSWORD_FILE")
	if os.Getenv("ENVLINK_TEST_SERVICE") != "1" || exe == "" || account == "" || password == "" {
		t.Skip("set ENVLINK_TEST_SERVICE=1, ENVLINK_TEST_AGENT_EXE, ENVLINK_TEST_RUN_AS and ENVLINK_TEST_RUN_AS_PASSWORD_FILE")
	}
	// The test runs the account's whole life the way a carrier does: ensure, service, jobs,
	// uninstall, remove.
	if out, err := exec.Command(exe, "account", "ensure", "--name", account, "--password-file", password).CombinedOutput(); err != nil {
		t.Fatalf("account ensure: %v\n%s", err, out)
	}
	f := relaytest.Start(t, relay.Config{})
	base, err := os.MkdirTemp(filepath.Dir(exe), "svc-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(base) })
	// Only SYSTEM and Administrators reach base: the run-as account can use what is inside only
	// through the entries the agent grants it.
	if err := winacl.Protect(base); err != nil {
		t.Fatal(err)
	}
	tokenFile, caFile := filepath.Join(base, "env.token"), filepath.Join(base, "ca.pem")
	if err := os.WriteFile(tokenFile, []byte(f.EnvToken("env-w")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(caFile, f.CA.CertPEM, 0o600); err != nil {
		t.Fatal(err)
	}
	// The log lies outside base, where it would inherit entries for Users: only the agent's own
	// protection keeps the run-as account out of it.
	logFile := base + ".log"
	t.Cleanup(func() { _ = os.Remove(logFile) })
	uninstall := func() ([]byte, error) {
		return exec.Command(exe, "service", "uninstall", "-name", testServiceName).CombinedOutput()
	}
	t.Cleanup(func() {
		out, err := uninstall()
		t.Logf("cleanup uninstall: %s %v", out, err)
		if t.Failed() {
			if log, err := os.ReadFile(logFile); err == nil {
				t.Logf("agent log:\n%s", log)
			}
		}
	})
	out, err := exec.Command(exe, "service", "install", "-name", testServiceName,
		"-relays", f.Addr, "-ca", caFile, "-env-id", "env-w", "-state", filepath.Join(base, "state"),
		"-token-file", tokenFile, "-run-as", account, "-run-as-password-file", password, "-log-file", logFile).CombinedOutput()
	if err != nil {
		log, _ := os.ReadFile(logFile)
		t.Fatalf("service install: %v\n%s\nlog:\n%s", err, out, log)
	}
	t.Logf("install: %s", out)
	for _, private := range []string{tokenFile, logFile} {
		if got := daclGrantees(t, private); !slices.Equal(got, []string{"S-1-5-18", "S-1-5-32-544"}) {
			t.Fatalf("%s grants %v, want SYSTEM and Administrators only", private, got)
		}
	}

	c, err := client.New(client.Options{EnvID: "env-w", SessionID: "s-w", Token: f.ClientToken("env-w"), Roots: f.Pool, Logf: t.Logf})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(c.Close)
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Minute)
	defer cancel()
	if err := c.Connect(ctx, f.Addr); err != nil {
		t.Fatal(err)
	}

	ev, who, _ := execOut(t, ctx, c, frame.Header{"rid": "who-1", "argv": []any{"whoami"}})
	if !strings.HasSuffix(strings.TrimSpace(strings.ToLower(who)), `\`+strings.ToLower(account)) {
		t.Fatalf("whoami says %q, want the run-as account %s", who, account)
	}
	_, env, _ := execOut(t, ctx, c, frame.Header{"rid": "env-1", "argv": []any{"cmd.exe", "/d", "/c", "set"}})
	vars := map[string]string{}
	for _, line := range strings.Split(env, "\r\n") {
		if k, v, ok := strings.Cut(line, "="); ok {
			vars[strings.ToUpper(k)] = v
			if strings.HasPrefix(strings.ToUpper(k), "ENVLINK_") {
				t.Fatalf("the command sees %s", k)
			}
		}
	}
	if !strings.EqualFold(vars["USERNAME"], account) || !strings.Contains(strings.ToLower(vars["USERPROFILE"]), strings.ToLower(account)) {
		t.Fatalf("USERNAME %q USERPROFILE %q, want the run-as account's profile", vars["USERNAME"], vars["USERPROFILE"])
	}

	target := filepath.Join(base, "upload", "sub", "note.txt")
	data := []byte("uploaded for the run-as account")
	if err := c.WriteFile(ctx, "w-1", target, data); err != nil {
		t.Fatal(err)
	}
	_, typed, typeErr := execOut(t, ctx, c, frame.Header{"rid": "rw-1", "shell": `type "` + target + `"& echo appended>>"` + target + `"`})
	if typed != string(data) || typeErr != "" {
		t.Fatalf("the run-as account read %q (stderr %q), want the upload", typed, typeErr)
	}
	if got, _ := os.ReadFile(target); !bytes.HasSuffix(got, []byte("appended\r\n")) {
		t.Fatalf("the run-as account could not write its upload: %q", got)
	}
	secretEv, secret, _ := execOut(t, ctx, c, frame.Header{"rid": "secret-1", "shell": `type "` + tokenFile + `"`})
	if secretEv.ExitCode == 0 || strings.Contains(secret, ".") {
		t.Fatalf("the run-as account read the agent's token file: exit %d, %q", secretEv.ExitCode, secret)
	}
	logEv, logOut, _ := execOut(t, ctx, c, frame.Header{"rid": "log-1", "shell": `type "` + logFile + `"`})
	if logEv.ExitCode == 0 || strings.Contains(logOut, "env-agent") {
		t.Fatalf("the run-as account read the agent's log: exit %d, %q", logEv.ExitCode, logOut)
	}

	m, err := mgr.Connect()
	if err != nil {
		t.Fatal(err)
	}
	defer m.Disconnect()
	s, err := m.OpenService(testServiceName)
	if err != nil {
		t.Fatal(err)
	}
	before, err := s.Query()
	if err != nil || before.State != svc.Running || before.ProcessId == 0 {
		t.Fatalf("service before the crash: %+v %v", before, err)
	}
	proc, err := windows.OpenProcess(windows.PROCESS_TERMINATE, false, before.ProcessId)
	if err != nil {
		t.Fatal(err)
	}
	err = windows.TerminateProcess(proc, 1)
	windows.CloseHandle(proc)
	if err != nil {
		t.Fatal(err)
	}
	awaitService(t, s, windows.SERVICE_NOTIFY_STOPPED, func(windows.SERVICE_STATUS_PROCESS) bool { return true })
	after := awaitService(t, s, windows.SERVICE_NOTIFY_RUNNING, func(st windows.SERVICE_STATUS_PROCESS) bool {
		return st.ProcessId != 0 && st.ProcessId != before.ProcessId
	})
	t.Logf("SCM restarted the agent: pid %d -> %d", before.ProcessId, after.ProcessId)
	// The Go test client resumes only when its own relay connection drops, so the relay drops
	// every connection, as in TestReconnectResumesWithoutReset; the client then resumes with the
	// new agent instance.
	f.Relay.CloseAll()
	f.Restart()

	again, err := c.Exec(ctx, frame.Header{"rid": "who-1", "argv": []any{"whoami"}})
	if err != nil || again.State != "exited" || again.ExitCode != ev.ExitCode {
		t.Fatalf("repeat after the restart: %v %v", again, err)
	}
	_, who2, _ := execOut(t, ctx, c, frame.Header{"rid": "who-2", "argv": []any{"whoami"}})
	if who2 != who {
		t.Fatalf("after the restart whoami says %q, before %q", who2, who)
	}

	// The SCM deletes a service once the last handle to it closes, ours included.
	s.Close()
	out, err = uninstall()
	if err != nil {
		t.Fatalf("uninstall: %v %s", err, out)
	}
	if _, err := m.OpenService(testServiceName); !errors.Is(err, windows.ERROR_SERVICE_DOES_NOT_EXIST) {
		t.Fatalf("service still registered after uninstall: %v", err)
	}
	assertAccountRemoveDeletesProfile(t, exe, account)
}
