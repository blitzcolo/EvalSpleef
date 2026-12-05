//go:build !windows

package jobs

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

// Platform pieces of the shared manager tests.
const (
	nl           = "\n"
	scriptTrue   = "true"
	attachScript = "echo first; exec sleep 5"
)

var envArgv = []string{"/usr/bin/env"}

func falseProgram(*testing.T) string { return "/usr/bin/false" }

func counterScript(dir string) (string, string) {
	counter := filepath.Join(dir, "counter")
	return counter, fmt.Sprintf("echo run >> %s; echo hello; echo oops >&2", counter)
}

func TestTimeoutKillsProcessGroup(t *testing.T) {
	m, cap := testManager(t)
	dir := t.TempDir()
	pidFile := filepath.Join(dir, "pid")
	script := fmt.Sprintf("echo $$ > %s; sleep 60", pidFile)
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-6", Shell: script, TimeoutS: 0.5}); err != nil {
		t.Fatal(err)
	}
	done := cap.waitJob(t, "r-6", "exited")
	if code, _ := done.Int("exit_code"); code != 124 || !done.Bool("timed_out") {
		t.Fatalf("timeout job: %v", done)
	}
}

// TestShimDiedDetectedWithBackgroundAlive kills the shim while the user command and a
// background child live. The lock must die with the shim; if the user command inherited the
// lock fd, no unknown event would ever appear.
func TestShimDiedDetectedWithBackgroundAlive(t *testing.T) {
	m, cap := testManager(t)
	dir := t.TempDir()
	pidFile := filepath.Join(dir, "pid")
	script := fmt.Sprintf("sleep 300 & echo ready; echo $$ > %s; exec sleep 300", pidFile)
	t.Cleanup(func() { killGroup(t, pidFile); killShimQuiet(m.st.Dir, "r-7") })
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-7", Shell: script}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "r-7", "running")
	outputUntil(t, m, cap, "r-7", "out", "ready")
	killShim(t, m.st.Dir, "r-7")
	cap.waitJob(t, "r-7", "unknown")
	killGroup(t, pidFile)
}

// TestExactlyOnceWhenShimKilledAfterStart stops the shim right after the command exists. The
// start marker is already durable, so the repeat must report unknown, never a second run.
func TestExactlyOnceWhenShimKilledAfterStart(t *testing.T) {
	m, cap := testManager(t)
	if err := os.WriteFile(filepath.Join(m.st.Meta, "test-pause-after-start"), []byte("1"), 0o600); err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	counter := filepath.Join(dir, "counter")
	pidFile := filepath.Join(dir, "pid")
	script := fmt.Sprintf("echo run >> %s; echo $$ > %s; touch %s; exec sleep 300", counter, pidFile, filepath.Join(dir, "command-ready"))
	t.Cleanup(func() { killGroup(t, pidFile); killShimQuiet(m.st.Dir, "r-8") })
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-8", Shell: script}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "r-8", "running")
	waitFile(t, filepath.Join(m.st.Meta, "test-paused"))
	waitFile(t, filepath.Join(dir, "command-ready"))
	killShim(t, m.st.Dir, "r-8")
	cap.waitJob(t, "r-8", "unknown")
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-8", Shell: script}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "r-8", "unknown")
	if n := counterRuns(t, counter); n != 1 {
		t.Fatalf("command ran %d times after a shim crash, want exactly once", n)
	}
	killGroup(t, pidFile)
}

func TestBackgroundOutputDrainsAfterMainExit(t *testing.T) {
	m, cap := testManager(t)
	dir := t.TempDir()
	pidFile := filepath.Join(dir, "pid")
	marker := filepath.Join(dir, "bg-done")
	script := fmt.Sprintf("(sleep 1; echo bg-out; echo background-finished > %s) & echo $$ > %s; echo main-done", marker, pidFile)
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-9", Shell: script}); err != nil {
		t.Fatal(err)
	}
	done := cap.waitJob(t, "r-9", "exited")
	if code, _ := done.Int("exit_code"); code != 0 {
		t.Fatalf("exit %d", code)
	}
	// exec completed while the background writer was still alive.
	if _, err := os.Stat(marker); err == nil {
		t.Fatal("the exited event waited for the background writer")
	}
	end, _ := done.Obj("end_off").Int("out")
	if end != int64(len("main-done\n")) {
		t.Fatalf("end_off.out %d covers more than the main process wrote", end)
	}
	defer killGroup(t, pidFile)
	// The background writer is not killed by a closed pipe: its output still lands in the log.
	shimExited(t, m, "r-9")
	if !strings.Contains(logText(t, m, "r-9", "out"), "bg-out") {
		t.Fatal("the background writer's output never reached the log")
	}
	// A read of the exited job stops at its end offset; the client voids a session that is
	// sent output beyond the end the job reported.
	if err := m.ReadWindow(context.Background(), "r-9", "out", 0, 1<<20); err != nil {
		t.Fatal(err)
	}
	for _, f := range cap.snapshotData() {
		if off, _ := f.H.Int("off"); f.H.Str("rid") == "r-9" && off+int64(len(f.Payload)) > end {
			t.Fatalf("read served %q at %d, past end_off %d", f.Payload, off, end)
		}
	}
}

// shimExited blocks until the shim of rid releases its job lock. The shim holds it until every
// writer has closed its pipes and the drained bytes are in the log, so this waits for exactly that.
func shimExited(t *testing.T, m *Manager, rid string) {
	t.Helper()
	f, err := os.OpenFile(lockPath(m.st, rid), os.O_RDWR, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	locked := make(chan error, 1)
	go func() { locked <- syscall.Flock(int(f.Fd()), syscall.LOCK_EX) }()
	select {
	case err := <-locked:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(20 * time.Second):
		t.Fatal("the shim never exited")
	}
}

// killShimQuiet is cleanup: a test that failed before killing its shim must not leak it.
func killShimQuiet(stateDir, rid string) {
	out, err := exec.Command("pgrep", "-f", "shim --state "+stateDir+" --rid "+rid).Output()
	if err != nil {
		return
	}
	for _, line := range strings.Split(strings.TrimSpace(string(out)), "\n") {
		if pid, err := strconv.Atoi(line); err == nil {
			_ = syscall.Kill(pid, syscall.SIGKILL)
		}
	}
}

func killShim(t *testing.T, stateDir, rid string) {
	t.Helper()
	out, err := exec.Command("pgrep", "-f", "shim --state "+stateDir+" --rid "+rid).Output()
	if err != nil {
		t.Fatalf("shim not found: %v %s", err, out)
	}
	pid, err := strconv.Atoi(strings.TrimSpace(strings.Split(string(out), "\n")[0]))
	if err != nil {
		t.Fatal(err)
	}
	if err := syscall.Kill(pid, syscall.SIGKILL); err != nil {
		t.Fatal(err)
	}
}

func killGroup(t *testing.T, pidFile string) {
	b, err := os.ReadFile(pidFile)
	if err != nil {
		return
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(b)))
	if err != nil {
		return
	}
	_ = syscall.Kill(-pid, syscall.SIGKILL)
}
