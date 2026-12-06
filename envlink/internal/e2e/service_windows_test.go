package e2e_test

import (
	"bytes"
	"context"
	"os"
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
// service against a relay on loopback: commands run as the run-as account with its profile and
// HKCU, uploads are handed to that account, the agent's secrets stay out of its reach, a shim
// killed mid-job and an agent killed by force leave no profile load behind, and the SCM restarts
// the agent with every result kept exactly once.
func TestWindowsServiceRunsJobsAsTheRunAsAccount(t *testing.T) {
	ts := installTestService(t, "env-w")
	for _, private := range []string{ts.tokenFile, ts.logFile} {
		if got := daclGrantees(t, private); !slices.Equal(got, []string{"S-1-5-18", "S-1-5-32-544"}) {
			t.Fatalf("%s grants %v, want SYSTEM and Administrators only", private, got)
		}
	}
	running := make(chan string, 8)
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Minute)
	defer cancel()
	c := ts.connect(t, ctx, func(h frame.Header) {
		if h.Str("state") == "running" {
			running <- h.Str("rid")
		}
	})

	ev, who, _ := execOut(t, ctx, c, frame.Header{"rid": "who-1", "argv": []any{"whoami"}})
	if !strings.HasSuffix(strings.TrimSpace(strings.ToLower(who)), `\`+strings.ToLower(ts.account)) {
		t.Fatalf("whoami says %q, want the run-as account %s", who, ts.account)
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
	if !strings.EqualFold(vars["USERNAME"], ts.account) || !strings.Contains(strings.ToLower(vars["USERPROFILE"]), strings.ToLower(ts.account)) {
		t.Fatalf("USERNAME %q USERPROFILE %q, want the run-as account's profile", vars["USERNAME"], vars["USERPROFILE"])
	}
	assertHKCUIsTheAccounts(t, ctx, c, ts.account)

	target := filepath.Join(ts.base, "upload", "sub", "note.txt")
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
	secretEv, secret, _ := execOut(t, ctx, c, frame.Header{"rid": "secret-1", "shell": `type "` + ts.tokenFile + `"`})
	if secretEv.ExitCode == 0 || strings.Contains(secret, ".") {
		t.Fatalf("the run-as account read the agent's token file: exit %d, %q", secretEv.ExitCode, secret)
	}
	logEv, logOut, _ := execOut(t, ctx, c, frame.Header{"rid": "log-1", "shell": `type "` + ts.logFile + `"`})
	if logEv.ExitCode == 0 || strings.Contains(logOut, "env-agent") {
		t.Fatalf("the run-as account read the agent's log: exit %d, %q", logEv.ExitCode, logOut)
	}

	m, s := openTestService(t)
	defer m.Disconnect()
	before, err := s.Query()
	if err != nil || before.State != svc.Running || before.ProcessId == 0 {
		t.Fatalf("service before the crash: %+v %v", before, err)
	}
	killShimMidJob(t, ctx, c, running, before.ProcessId)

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
	// The client's own relay connection stays up: it learns of the new agent through presence
	// and resumes with it.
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
	ts.removeAll(t)
}
