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
	"sync"
	"syscall"
	"testing"
	"time"

	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/state"
)

type capture struct {
	mu    sync.Mutex
	ctls  []frame.Header
	datas []frame.Frame
	ch    chan frame.Header
	data  chan frame.Frame
}

func newCapture() *capture {
	return &capture{ch: make(chan frame.Header, 256), data: make(chan frame.Frame, 4096)}
}

func (c *capture) SendCtl(h frame.Header) {
	c.mu.Lock()
	c.ctls = append(c.ctls, h)
	c.mu.Unlock()
	c.ch <- h
}

func (c *capture) SendData(_ context.Context, h frame.Header, payload []byte, _ hop.Prio) error {
	f := frame.Frame{H: h, Payload: append([]byte(nil), payload...)}
	c.mu.Lock()
	c.datas = append(c.datas, f)
	c.mu.Unlock()
	c.data <- f
	return nil
}

func (c *capture) waitJob(t *testing.T, rid, state string) frame.Header {
	t.Helper()
	deadline := time.After(8 * time.Second)
	for {
		select {
		case h := <-c.ch:
			if h.Str("k") == "job" && h.Str("rid") == rid && h.Str("state") == state {
				return h
			}
		case <-deadline:
			c.mu.Lock()
			n := len(c.ctls)
			tail := c.ctls[max(0, n-5):]
			t.Fatalf("no job %s %s event; %d frames, last %v", rid, state, n, tail)
		}
	}
}

func (c *capture) snapshotData() []frame.Frame {
	c.mu.Lock()
	defer c.mu.Unlock()
	return append([]frame.Frame(nil), c.datas...)
}

func (c *capture) waitData(t *testing.T, pred func(frame.Frame) bool) frame.Frame {
	t.Helper()
	deadline := time.After(8 * time.Second)
	for {
		select {
		case f := <-c.data:
			if pred(f) {
				return f
			}
		case <-deadline:
			t.Fatal("no matching data frame")
		}
	}
}

func testStore(t *testing.T) *state.Store {
	t.Helper()
	st, err := state.Open(state.Options{Dir: t.TempDir(), NoReserve: true})
	if err != nil {
		t.Fatal(err)
	}
	return st
}

// outputUntil re-requests the stream from offset 0 until it contains want, which is how a
// client polls a running job: reads are answered with whatever exists at that moment.
func outputUntil(t *testing.T, m *Manager, c *capture, rid, stream, want string) []byte {
	t.Helper()
	deadline := time.Now().Add(20 * time.Second)
	for {
		if err := m.ReadWindow(context.Background(), rid, stream, 0, 1<<20); err != nil {
			t.Fatal(err)
		}
		var buf []byte
		for _, f := range c.snapshotData() {
			if f.H.Str("rid") != rid || f.H.Str("ch") != stream {
				continue
			}
			off, _ := f.H.Int("off")
			if off == int64(len(buf)) {
				buf = append(buf, f.Payload...)
			}
		}
		if strings.Contains(string(buf), want) {
			return buf
		}
		if time.Now().After(deadline) {
			t.Fatalf("%s/%s never contained %q; got %q", rid, stream, want, buf)
		}
		time.Sleep(20 * time.Millisecond)
	}
}

func testManager(t *testing.T) (*Manager, *capture) {
	t.Helper()
	st := testStore(t)
	cap := newCapture()
	m := NewManager(st, cap)
	m.ShimPath = os.Args[0]
	m.PollEvery = 20 * time.Millisecond
	m.Logf = t.Logf
	return m, cap
}

func counterScript(dir string) (string, string) {
	counter := filepath.Join(dir, "counter")
	return counter, fmt.Sprintf("echo run >> %s; echo hello; echo oops >&2", counter)
}

func counterRuns(t *testing.T, path string) int {
	t.Helper()
	b, err := os.ReadFile(path)
	if os.IsNotExist(err) {
		return 0
	}
	if err != nil {
		t.Fatal(err)
	}
	return len(strings.Fields(string(b)))
}

func TestExecRunsAndRepeatsIdempotently(t *testing.T) {
	m, cap := testManager(t)
	counter, script := counterScript(t.TempDir())
	ctx := context.Background()
	req := ExecRequest{Rid: "r-1", Shell: script}
	if err := m.Exec(ctx, req); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "r-1", "accepted")
	cap.waitJob(t, "r-1", "running")
	done := cap.waitJob(t, "r-1", "exited")
	if code, _ := done.Int("exit_code"); code != 0 {
		t.Fatalf("exit code %d", code)
	}
	endOff := done.Obj("end_off")
	outEnd, _ := endOff.Int("out")
	if outEnd != int64(len("hello\n")) {
		t.Fatalf("end_off.out %d", outOffOr(t, done))
	}
	if err := m.ReadWindow(ctx, "r-1", "out", 0, 1<<20); err != nil {
		t.Fatal(err)
	}
	f := cap.waitData(t, func(f frame.Frame) bool { return f.H.Str("ch") == "out" && f.H.Bool("eof") })
	if string(f.Payload) != "hello\n" {
		t.Fatalf("output %q", f.Payload)
	}
	if err := m.ReadWindow(ctx, "r-1", "err", 0, 1<<20); err != nil {
		t.Fatal(err)
	}
	f = cap.waitData(t, func(f frame.Frame) bool { return f.H.Str("ch") == "err" && f.H.Bool("eof") })
	if string(f.Payload) != "oops\n" {
		t.Fatalf("stderr %q", f.Payload)
	}

	// A repeated rid returns the stored result and never runs the command again.
	if err := m.Exec(ctx, req); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "r-1", "exited")
	if n := counterRuns(t, counter); n != 1 {
		t.Fatalf("command ran %d times, want exactly once", n)
	}
	rec, err := Load(m.st, "r-1")
	if err != nil || rec == nil || !rec.Finished {
		t.Fatalf("record %v %v", rec, err)
	}
}

func outOffOr(t *testing.T, h frame.Header) int64 {
	t.Helper()
	n, _ := h.Obj("end_off").Int("out")
	return n
}

// TestExecStartsWhenNoStartMarker simulates the agent dying between the shim launch and the
// start marker: an intent record and a lock, but no marker and no live shim.
func TestExecStartsWhenNoStartMarker(t *testing.T) {
	m, cap := testManager(t)
	counter, script := counterScript(t.TempDir())
	lk, err := openJobLock(lockPath(m.st, "r-2"))
	if err != nil {
		t.Fatal(err)
	}
	if held, err := lk.try(); err != nil || !held {
		t.Fatalf("the simulated dead agent's lock must be free: %v %v", held, err)
	}
	lk.close() // the agent died; the lock is released
	rec := &Record{Rid: "r-2", Shell: script, Cap: 1 << 20, WrittenAt: time.Now().UnixNano()}
	if err := Save(m.st, rec); err != nil {
		t.Fatal(err)
	}
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-2", Shell: script}); err != nil {
		t.Fatal(err)
	}
	done := cap.waitJob(t, "r-2", "exited")
	if code, _ := done.Int("exit_code"); code != 0 {
		t.Fatalf("exit code %d", code)
	}
	if n := counterRuns(t, counter); n != 1 {
		t.Fatalf("command ran %d times, want exactly once", n)
	}
}

// TestShimThatCannotStartIsReportedUnknown: a shim that exits before its start marker while
// the agent is alive failed by itself; it is reported unknown instead of being restarted forever.
func TestShimThatCannotStartIsReportedUnknown(t *testing.T) {
	m, cap := testManager(t)
	m.ShimPath = "/usr/bin/false"
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-nostart", Shell: "true"}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "r-nostart", "unknown")
}

// TestExecUnknownWhenShimDied covers a start marker with no end record and a free lock.
func TestExecUnknownWhenShimDied(t *testing.T) {
	m, cap := testManager(t)
	counter, script := counterScript(t.TempDir())
	rec := &Record{Rid: "r-3", Shell: script, Cap: 1 << 20, Started: true, WrittenAt: time.Now().UnixNano()}
	if err := Save(m.st, rec); err != nil {
		t.Fatal(err)
	}
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-3", Shell: script}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "r-3", "unknown")
	if n := counterRuns(t, counter); n != 0 {
		t.Fatalf("a job whose shim died must not be re-run; it ran %d times", n)
	}
	// A later repeat keeps returning unknown rather than restarting it.
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-3", Shell: script}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "r-3", "unknown")
}

// TestReconcileFindsDeadShimOnStart checks the agent pushes unknown without a repeated rid.
func TestReconcileFindsDeadShimOnStart(t *testing.T) {
	m, cap := testManager(t)
	rec := &Record{Rid: "r-4", Shell: "true", Cap: 1 << 20, Started: true, WrittenAt: time.Now().UnixNano()}
	if err := Save(m.st, rec); err != nil {
		t.Fatal(err)
	}
	if err := m.Reconcile(); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "r-4", "unknown")
}

func TestExecAttachesToRunningShim(t *testing.T) {
	m, cap := testManager(t)
	script := "echo first; exec sleep 5"
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-5", Shell: script}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "r-5", "running")
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-5", Shell: script}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "r-5", "running") // an attach, not a second run
	done := cap.waitJob(t, "r-5", "exited")
	if code, _ := done.Int("exit_code"); code != 0 {
		t.Fatalf("exit %d", code)
	}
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

func logText(t *testing.T, m *Manager, rid, stream string) string {
	t.Helper()
	r, err := OpenReader(m.st.LogDir(rid), stream)
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	total, err := r.Total()
	if err != nil {
		t.Fatal(err)
	}
	ch, err := r.Read(0, total+1)
	if err != nil {
		t.Fatal(err)
	}
	return string(ch.Data)
}

func TestReclaimKeepsNewestAndFreesLogs(t *testing.T) {
	m, cap := testManager(t)
	ctx := context.Background()
	for _, rid := range []string{"g-1", "g-2"} {
		if err := m.Exec(ctx, ExecRequest{Rid: rid, Shell: "echo out-" + rid}); err != nil {
			t.Fatal(err)
		}
		cap.waitJob(t, rid, "exited")
	}
	if err := m.Exec(ctx, ExecRequest{Rid: "g-3", Shell: "true", GC: []string{"g-1", "g-2"}}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "g-3", "exited")
	rec, err := Load(m.st, "g-1")
	if err != nil || !rec.Reclaimed {
		t.Fatalf("g-1 not reclaimed: %+v", rec)
	}
	if _, err := os.Stat(m.st.LogDir("g-1")); !os.IsNotExist(err) {
		t.Fatal("g-1 logs still on disk")
	}
	newest, err := Load(m.st, "g-2")
	if err != nil || newest.Reclaimed {
		t.Fatal("the most recent finished job's log must be kept")
	}
	if err := m.ReadWindow(ctx, "g-1", "out", 0, 1<<20); err != nil {
		t.Fatal(err)
	}
	cap.waitData(t, func(f frame.Frame) bool { return f.H.Str("rid") == "g-1" && f.H.Bool("reclaimed") })
	if err := m.ReadWindow(ctx, "g-2", "out", 0, 1<<20); err != nil {
		t.Fatal(err)
	}
	cap.waitData(t, func(f frame.Frame) bool {
		return f.H.Str("rid") == "g-2" && strings.Contains(string(f.Payload), "out-g-2")
	})
	// A repeat of a reclaimed rid reports reclaimed rather than re-running it.
	if err := m.Exec(ctx, ExecRequest{Rid: "g-1", Shell: "echo out-g-1"}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "g-1", "reclaimed")
}

func TestChildEnvHasNoAgentSecrets(t *testing.T) {
	t.Setenv("ENVLINK_TOKEN", "secret-token")
	t.Setenv("ENVLINK_RELAYS", "wss://relay.internal")
	t.Setenv("ENVLINK_CA_FILE", "/secret/ca.pem")
	t.Setenv("ENVLINK_STATE_DIR", "/secret/state")
	t.Setenv("ENVLINK_ENV_ID", "env-secret")
	m, cap := testManager(t)
	if err := m.Exec(context.Background(), ExecRequest{Rid: "env-1", Argv: []string{"/usr/bin/env"}, Env: map[string]string{"CUSTOM_MARKER": "yes"}}); err != nil {
		t.Fatal(err)
	}
	cap.waitJob(t, "env-1", "exited")
	if err := m.ReadWindow(context.Background(), "env-1", "out", 0, 1<<20); err != nil {
		t.Fatal(err)
	}
	var buf []byte
	for _, f := range cap.snapshotData() {
		if f.H.Str("rid") != "env-1" || f.H.Str("ch") != "out" {
			continue
		}
		off, _ := f.H.Int("off")
		if off == int64(len(buf)) {
			buf = append(buf, f.Payload...)
		}
	}
	out := string(buf)
	for _, leaked := range []string{"ENVLINK_TOKEN", "ENVLINK_RELAYS", "ENVLINK_CA_FILE", "ENVLINK_STATE_DIR", "ENVLINK_ENV_ID", "ENVLINK_"} {
		if strings.Contains(out, leaked) {
			t.Fatalf("user command's environment contains %s:\n%s", leaked, out)
		}
	}
	if !strings.Contains(out, "CUSTOM_MARKER=yes") || !strings.Contains(out, "PATH=") {
		t.Fatalf("the requested env or the minimal base is missing:\n%s", out)
	}
}

func TestScrubOwnEnv(t *testing.T) {
	t.Setenv("ENVLINK_TOKEN", "x")
	t.Setenv("OTHER", "kept")
	ScrubOwnEnv()
	if _, ok := os.LookupEnv("ENVLINK_TOKEN"); ok {
		t.Fatal("ENVLINK_TOKEN still in the agent's environment")
	}
	if os.Getenv("OTHER") != "kept" {
		t.Fatal("unrelated variables must survive")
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

func waitFile(t *testing.T, path string) {
	t.Helper()
	deadline := time.Now().Add(30 * time.Second)
	for {
		if _, err := os.Stat(path); err == nil {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("%s never appeared", path)
		}
		time.Sleep(10 * time.Millisecond)
	}
}
