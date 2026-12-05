package jobs

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"golang.org/x/sys/windows"

	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/state"
)

// Platform pieces of the shared manager tests.
const (
	nl           = "\r\n"
	scriptTrue   = "exit /b 0"
	attachScript = "echo first& ping -n 6 127.0.0.1 >nul"
)

var envArgv = []string{"cmd.exe", "/d", "/c", "set"}

// testRunAs is read before any test runs: TestScrubOwnEnv removes every ENVLINK_* variable from
// the test process, this one included.
var testRunAs = os.Getenv("ENVLINK_TEST_RUN_AS")

func falseProgram(t *testing.T) string {
	sys, err := windows.GetSystemDirectory()
	if err != nil {
		t.Fatal(err)
	}
	return filepath.Join(sys, "whoami.exe") // rejects the shim's arguments and exits 1
}

func counterScript(dir string) (string, string) {
	counter := filepath.Join(dir, "counter")
	return counter, fmt.Sprintf(`echo run>>"%s"& echo hello& 1>&2 echo oops`, counter)
}

func init() {
	testHelpers["sleep"] = func(args []string) int {
		n, _ := strconv.Atoi(args[0])
		time.Sleep(time.Duration(n) * time.Second) // a stand-in for a long-running program
		return 0
	}
	// spawn tree|detach PIDFILE: start "helper sleep 300" and record "<own pid> <child pid>".
	// tree keeps the child attached and stays alive; detach gives the child no output pipe and
	// exits at once, like a daemon left behind by the command.
	testHelpers["spawn"] = func(args []string) int {
		child := exec.Command(os.Args[0], "helper", "sleep", "300")
		if err := child.Start(); err != nil {
			fmt.Println(err)
			return 1
		}
		pids := fmt.Sprintf("%d %d", os.Getpid(), child.Process.Pid)
		if err := os.WriteFile(args[1], []byte(pids), 0o600); err != nil {
			return 1
		}
		fmt.Println("ready")
		if args[0] == "detach" {
			return 0
		}
		_ = child.Wait()
		return 0
	}
	// count COUNTER READY SECONDS: append a run, publish the own pid, then live SECONDS.
	testHelpers["count"] = func(args []string) int {
		f, err := os.OpenFile(args[0], os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
		if err != nil {
			return 1
		}
		_, _ = f.WriteString("run\n")
		f.Close()
		_ = os.WriteFile(args[1], []byte(strconv.Itoa(os.Getpid())), 0o600)
		n, _ := strconv.Atoi(args[2])
		time.Sleep(time.Duration(n) * time.Second)
		return 0
	}
	testHelpers["args"] = func(args []string) int {
		b, _ := json.Marshal(args)
		fmt.Println(string(b))
		return 0
	}
	// handles lists every handle the process holds that is not one of its standard handles:
	// "disk <path>" for files and "pipe <value>" for pipes.
	testHelpers["handles"] = func([]string) int {
		std := map[windows.Handle]bool{}
		for _, which := range []uint32{windows.STD_INPUT_HANDLE, windows.STD_OUTPUT_HANDLE, windows.STD_ERROR_HANDLE} {
			if h, err := windows.GetStdHandle(which); err == nil {
				std[h] = true
			}
		}
		for v := 4; v < 1<<16; v += 4 {
			h := windows.Handle(v)
			if std[h] {
				continue
			}
			kind, err := windows.GetFileType(h)
			if err != nil {
				continue
			}
			switch kind {
			case windows.FILE_TYPE_DISK:
				buf := make([]uint16, 1024)
				n, err := windows.GetFinalPathNameByHandle(h, &buf[0], uint32(len(buf)), 0)
				if err == nil {
					fmt.Println("disk", windows.UTF16ToString(buf[:n]))
				}
			case windows.FILE_TYPE_PIPE:
				fmt.Println("pipe", v)
			}
		}
		return 0
	}
}

// shimWatch records each launched shim so a test can kill it or wait for it to be gone.
type shimWatch struct {
	mu     sync.Mutex
	pids   map[string]int
	exited map[string]<-chan struct{}
}

func watchShims(t *testing.T) *shimWatch {
	w := &shimWatch{pids: map[string]int{}, exited: map[string]<-chan struct{}{}}
	shimStarted = func(rid string, pid int, exited <-chan struct{}) {
		w.mu.Lock()
		defer w.mu.Unlock()
		w.pids[rid], w.exited[rid] = pid, exited
	}
	t.Cleanup(func() { shimStarted = nil })
	return w
}

func (w *shimWatch) kill(t *testing.T, rid string) {
	t.Helper()
	w.mu.Lock()
	pid := w.pids[rid]
	w.mu.Unlock()
	if pid == 0 {
		t.Fatalf("no shim launched for %s", rid)
	}
	killPID(pid)
	w.waitGone(t, rid)
}

func (w *shimWatch) waitGone(t *testing.T, rid string) {
	t.Helper()
	w.mu.Lock()
	exited := w.exited[rid]
	w.mu.Unlock()
	select {
	case <-exited:
	case <-time.After(30 * time.Second):
		t.Fatalf("the shim of %s never exited", rid)
	}
}

func killPID(pid int) {
	h, err := windows.OpenProcess(windows.PROCESS_TERMINATE, false, uint32(pid))
	if err != nil {
		return
	}
	defer windows.CloseHandle(h)
	_ = windows.TerminateProcess(h, 1)
}

func readPIDs(t *testing.T, path string) []int {
	t.Helper()
	b, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var pids []int
	for _, f := range strings.Fields(string(b)) {
		pid, err := strconv.Atoi(f)
		if err != nil {
			t.Fatal(err)
		}
		pids = append(pids, pid)
	}
	return pids
}

// alive reports whether pid still runs, waiting up to wait for it to end.
func alive(pid int, wait time.Duration) bool {
	h, err := windows.OpenProcess(windows.SYNCHRONIZE, false, uint32(pid))
	if err != nil {
		return false // no such process any more
	}
	defer windows.CloseHandle(h)
	ev, _ := windows.WaitForSingleObject(h, uint32(wait.Milliseconds()))
	return ev == uint32(windows.WAIT_TIMEOUT)
}

func output(t *testing.T, m *Manager, c *capture, rid, stream string) string {
	t.Helper()
	return string(outputUntil(t, m, c, rid, stream, ""))
}

func helperArgv(args ...string) []string { return append([]string{os.Args[0], "helper"}, args...) }

func TestWindowsOutputIsReadableFromAnOffset(t *testing.T) {
	m, cap := testManager(t)
	if err := m.Exec(context.Background(), ExecRequest{Rid: "w-off", Shell: "echo 0123456789& 1>&2 echo e"}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "w-off", "exited")
	if err := m.ReadWindow(context.Background(), "w-off", "out", 4, 1<<20); err != nil {
		t.Fatal(err)
	}
	f := cap.waitData(t, func(f frame.Frame) bool { return f.H.Str("rid") == "w-off" && f.H.Str("ch") == "out" })
	if off, _ := f.H.Int("off"); off != 4 || string(f.Payload) != "456789\r\n" || !f.H.Bool("eof") {
		t.Fatalf("read at 4: off %v payload %q eof %v", f.H["off"], f.Payload, f.H["eof"])
	}
	if got := logText(t, m, "w-off", "err"); got != "e\r\n" {
		t.Fatalf("stderr %q", got)
	}
}

// TestWindowsTimeoutKillsTheWholeTree: the timeout terminates the Job Object, so a grandchild
// the command started dies with it, not only the main process.
func TestWindowsTimeoutKillsTheWholeTree(t *testing.T) {
	m, cap := testManager(t)
	pidFile := filepath.Join(t.TempDir(), "pids")
	t.Cleanup(func() {
		if b, err := os.ReadFile(pidFile); err == nil {
			for _, f := range strings.Fields(string(b)) {
				pid, _ := strconv.Atoi(f)
				killPID(pid)
			}
		}
	})
	if err := m.Exec(context.Background(), ExecRequest{Rid: "w-timeout", Argv: helperArgv("spawn", "tree", pidFile), TimeoutS: 2}); err != nil {
		t.Fatal(err)
	}
	done := cap.waitJob(t, "w-timeout", "exited")
	if code, _ := done.Int("exit_code"); code != 124 || !done.Bool("timed_out") {
		t.Fatalf("timeout job: %v", done)
	}
	pids := readPIDs(t, pidFile)
	if alive(pids[1], 10*time.Second) {
		t.Fatalf("grandchild %d survived the timeout", pids[1])
	}
}

// TestWindowsBackgroundOutlivesMainAndShim: the job has no kill-on-close limit, so a process the
// command leaves behind keeps running after the main process and the shim are gone.
func TestWindowsBackgroundOutlivesMainAndShim(t *testing.T) {
	m, cap := testManager(t)
	shims := watchShims(t)
	pidFile := filepath.Join(t.TempDir(), "pids")
	if err := m.Exec(context.Background(), ExecRequest{Rid: "w-bg", Argv: helperArgv("spawn", "detach", pidFile)}); err != nil {
		t.Fatal(err)
	}
	if code, _ := cap.waitJob(t, "w-bg", "exited").Int("exit_code"); code != 0 {
		t.Fatalf("exit %d", code)
	}
	shims.waitGone(t, "w-bg")
	pids := readPIDs(t, pidFile)
	t.Cleanup(func() { killPID(pids[1]) })
	if !alive(pids[1], 0) {
		t.Fatalf("background process %d died with the shim", pids[1])
	}
}

// TestWindowsCommandInheritsNoLockOrStatusHandle: the command sees its standard handles only;
// holding the job lock or the status pipe would make a dead shim look alive.
func TestWindowsCommandInheritsNoLockOrStatusHandle(t *testing.T) {
	m, cap := testManager(t)
	if err := m.Exec(context.Background(), ExecRequest{Rid: "w-handles", Argv: helperArgv("handles")}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "w-handles", "exited")
	out := logText(t, m, "w-handles", "out")
	for _, line := range strings.Split(strings.TrimSpace(out), "\n") {
		if strings.HasPrefix(line, "pipe ") || strings.Contains(line, ".lock") || strings.Contains(line, `\meta\`) {
			t.Fatalf("the command inherited a handle of the shim: %q\nall:\n%s", line, out)
		}
	}
}

func TestWindowsCommandEnvironmentIsTheAccountsOwn(t *testing.T) {
	t.Setenv("ENVLINK_TOKEN", "secret-token")
	m, cap := testManager(t)
	if err := m.Exec(context.Background(), ExecRequest{Rid: "w-env", Argv: envArgv, Env: map[string]string{"windir": "override", "CUSTOM_MARKER": "yes"}}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "w-env", "exited")
	vars := map[string][]string{}
	for _, line := range strings.Split(logText(t, m, "w-env", "out"), "\r\n") {
		if k, v, ok := strings.Cut(line, "="); ok {
			vars[strings.ToUpper(k)] = append(vars[strings.ToUpper(k)], v)
		}
	}
	for k := range vars {
		if strings.HasPrefix(k, "ENVLINK_") {
			t.Fatalf("the command sees %s", k)
		}
	}
	profile, err := windows.GetCurrentProcessToken().GetUserProfileDirectory()
	if err != nil {
		t.Fatal(err)
	}
	if got := vars["USERPROFILE"]; len(got) != 1 || !strings.EqualFold(got[0], profile) {
		t.Fatalf("USERPROFILE %v, want the account's profile %s", got, profile)
	}
	if got := vars["WINDIR"]; len(got) != 1 || got[0] != "override" {
		t.Fatalf("the request's windir must replace the base's, case-insensitively: %v", got)
	}
	if got := vars["CUSTOM_MARKER"]; len(got) != 1 || got[0] != "yes" {
		t.Fatalf("CUSTOM_MARKER %v", got)
	}
}

func TestWindowsChildEnvDropsAgentVariables(t *testing.T) {
	env := childEnv([]string{"ENVLINK_TOKEN=x", "envlink_relays=y", "Path=C:\\a", "=C:=C:\\", "TEMP=C:\\t"}, map[string]string{"PATH": "C:\\b"})
	want := []string{"PATH=C:\\b", "TEMP=C:\\t"}
	if strings.Join(env, "|") != strings.Join(want, "|") {
		t.Fatalf("child env %q, want %q", env, want)
	}
}

func TestWindowsArgvRoundTrips(t *testing.T) {
	args := []string{`a b`, `"quoted"`, `back\slash\`, `trail\\`, `mid\"q`, ``, `percent %PATH%`, `caret ^&|<>`}
	m, cap := testManager(t)
	if err := m.Exec(context.Background(), ExecRequest{Rid: "w-argv", Argv: helperArgv(append([]string{"args"}, args...)...)}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "w-argv", "exited")
	var got []string
	if err := json.Unmarshal([]byte(logText(t, m, "w-argv", "out")), &got); err != nil {
		t.Fatal(err)
	}
	if strings.Join(got, "\x00") != strings.Join(args, "\x00") {
		t.Fatalf("argv %q, want %q", got, args)
	}
}

func TestWindowsShellRunsCmd(t *testing.T) {
	m, cap := testManager(t)
	if err := m.Exec(context.Background(), ExecRequest{Rid: "w-shell", Shell: `echo %MARK% "a b"& exit /b 3`, Env: map[string]string{"MARK": "m-1"}}); err != nil {
		t.Fatal(err)
	}
	done := cap.waitJob(t, "w-shell", "exited")
	if code, _ := done.Int("exit_code"); code != 3 {
		t.Fatalf("exit %d", code)
	}
	if got := logText(t, m, "w-shell", "out"); got != "m-1 \"a b\"\r\n" {
		t.Fatalf("shell output %q", got)
	}
}

// TestWindowsBareCommandUsesTheChildPath: the shim itself has no PATH; a bare name with no
// extension resolves through the command's PATH and PATHEXT.
func TestWindowsBareCommandUsesTheChildPath(t *testing.T) {
	m, cap := testManager(t)
	if err := m.Exec(context.Background(), ExecRequest{Rid: "w-path", Argv: []string{"whoami"}}); err != nil {
		t.Fatal(err)
	}
	done := cap.waitJob(t, "w-path", "exited")
	if code, _ := done.Int("exit_code"); code != 0 || !strings.Contains(logText(t, m, "w-path", "out"), `\`) {
		t.Fatalf("whoami: exit %d, out %q, err %q", code, logText(t, m, "w-path", "out"), logText(t, m, "w-path", "err"))
	}
}

// TestWindowsExactlyOnceWhenShimKilledAfterStart stops the shim right after the command exists:
// the start marker is durable, so the repeat reports unknown and never runs it again.
func TestWindowsExactlyOnceWhenShimKilledAfterStart(t *testing.T) {
	m, cap := testManager(t)
	shims := watchShims(t)
	if err := os.WriteFile(filepath.Join(m.st.Meta, "test-pause-after-start"), []byte("1"), 0o600); err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	counter, ready := filepath.Join(dir, "counter"), filepath.Join(dir, "ready")
	req := ExecRequest{Rid: "w-once", Argv: helperArgv("count", counter, ready, "300")}
	t.Cleanup(func() {
		if b, err := os.ReadFile(ready); err == nil {
			pid, _ := strconv.Atoi(string(b))
			killPID(pid)
		}
	})
	if err := m.Exec(context.Background(), req); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "w-once", "running")
	waitFile(t, filepath.Join(m.st.Meta, "test-paused"))
	waitFile(t, ready)
	shims.kill(t, "w-once")
	cap.waitJob(t, "w-once", "unknown")
	if err := m.Exec(context.Background(), req); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "w-once", "unknown")
	if n := counterRuns(t, counter); n != 1 {
		t.Fatalf("command ran %d times after a shim crash, want exactly once", n)
	}
}

// TestWindowsShimDeathDetectedWithTheTreeAlive kills the shim while the command and its child
// live. Neither holds the lock, so the agent sees the shim's death and reports unknown.
func TestWindowsShimDeathDetectedWithTheTreeAlive(t *testing.T) {
	m, cap := testManager(t)
	shims := watchShims(t)
	pidFile := filepath.Join(t.TempDir(), "pids")
	t.Cleanup(func() {
		if b, err := os.ReadFile(pidFile); err == nil {
			for _, f := range strings.Fields(string(b)) {
				pid, _ := strconv.Atoi(f)
				killPID(pid)
			}
		}
	})
	if err := m.Exec(context.Background(), ExecRequest{Rid: "w-died", Argv: helperArgv("spawn", "tree", pidFile)}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "w-died", "running")
	outputUntil(t, m, cap, "w-died", "out", "ready")
	shims.kill(t, "w-died")
	cap.waitJob(t, "w-died", "unknown")
	for _, pid := range readPIDs(t, pidFile) {
		if !alive(pid, 0) {
			t.Fatalf("process %d of the job died with the shim", pid)
		}
	}
}

// TestWindowsRestartedAgentAdoptsARunningJob: a new agent process over the same state directory
// attaches to the live shim, reports its exit and keeps the rid idempotent.
func TestWindowsRestartedAgentAdoptsARunningJob(t *testing.T) {
	m, cap := testManager(t)
	dir := t.TempDir()
	counter, ready := filepath.Join(dir, "counter"), filepath.Join(dir, "ready")
	req := ExecRequest{Rid: "w-adopt", Argv: helperArgv("count", counter, ready, "3")}
	if err := m.Exec(context.Background(), req); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "w-adopt", "running")
	waitFile(t, ready)

	st2, err := state.Open(state.Options{Dir: m.st.Dir, NoReserve: true})
	if err != nil {
		t.Fatal(err)
	}
	cap2 := newCapture()
	m2 := NewManager(st2, cap2)
	m2.ShimPath, m2.PollEvery, m2.Logf = os.Args[0], 20*time.Millisecond, t.Logf
	if err := m2.Reconcile(); err != nil {
		t.Fatal(err)
	}
	cap2.waitJob(t, "w-adopt", "running")
	if code, _ := cap2.waitJob(t, "w-adopt", "exited").Int("exit_code"); code != 0 {
		t.Fatalf("adopted job exit %d", code)
	}
	if err := m2.Exec(context.Background(), req); err != nil {
		t.Fatal(err)
	}
	cap2.waitJob(t, "w-adopt", "exited")
	if n := counterRuns(t, counter); n != 1 {
		t.Fatalf("command ran %d times across an agent restart", n)
	}
}

// TestWindowsRunAsRefusedWhenTheSwitchFails: a run-as account that cannot be logged on (unknown,
// wrong password, no password file) fails the start with 127 and a message; the command never
// runs as the agent's own account.
func TestWindowsRunAsRefusedWhenTheSwitchFails(t *testing.T) {
	wrong := filepath.Join(t.TempDir(), "wrong-password")
	if err := os.WriteFile(wrong, []byte("not-the-password\r\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	cases := map[string][2]string{
		"unknown account": {"envlink-no-such-user", wrong},
		"no password":     {"envlink-no-such-user", ""},
	}
	if testRunAs != "" {
		cases["wrong password"] = [2]string{testRunAs, wrong}
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			m, cap := testManager(t)
			m.RunAs, m.RunAsPasswordFile = c[0], c[1]
			counter, script := counterScript(t.TempDir())
			if err := m.Exec(context.Background(), ExecRequest{Rid: "w-runas", Shell: script}); err != nil {
				t.Fatal(err)
			}
			done := cap.waitJob(t, "w-runas", "exited")
			if code, _ := done.Int("exit_code"); code != 127 {
				t.Fatalf("exit %d, want 127", code)
			}
			if msg := logText(t, m, "w-runas", "err"); !strings.Contains(msg, "run-as account") {
				t.Fatalf("stderr %q does not explain the refusal", msg)
			}
			if n := counterRuns(t, counter); n != 0 {
				t.Fatalf("the command ran %d times without the run-as account", n)
			}
		})
	}
}
