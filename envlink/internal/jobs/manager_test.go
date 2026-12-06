package jobs

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"sync"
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
	if outEnd != int64(len("hello"+nl)) {
		t.Fatalf("end_off.out %d", outOffOr(t, done))
	}
	if err := m.ReadWindow(ctx, "r-1", "out", 0, 1<<20); err != nil {
		t.Fatal(err)
	}
	f := cap.waitData(t, func(f frame.Frame) bool { return f.H.Str("ch") == "out" && f.H.Bool("eof") })
	if string(f.Payload) != "hello"+nl {
		t.Fatalf("output %q", f.Payload)
	}
	if err := m.ReadWindow(ctx, "r-1", "err", 0, 1<<20); err != nil {
		t.Fatal(err)
	}
	f = cap.waitData(t, func(f frame.Frame) bool { return f.H.Str("ch") == "err" && f.H.Bool("eof") })
	if string(f.Payload) != "oops"+nl {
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
	m.ShimPath = falseProgram(t)
	if err := m.Exec(context.Background(), ExecRequest{Rid: "r-nostart", Shell: scriptTrue}); err != nil {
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
	script := attachScript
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
	if err := m.Exec(ctx, ExecRequest{Rid: "g-3", Shell: scriptTrue, GC: []string{"g-1", "g-2"}}); err != nil {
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
	if err := m.Exec(context.Background(), ExecRequest{Rid: "env-1", Argv: envArgv, Env: map[string]string{"CUSTOM_MARKER": "yes"}}); err != nil {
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
	if !strings.Contains(out, "CUSTOM_MARKER=yes") || !strings.Contains(strings.ToUpper(out), "PATH=") {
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

// TestNewJobCapsStayWithinTheLogBudget: jobs whose shims live (four background services) may
// each fill their whole cap, so the caps they get together stay within the log budget; finished
// jobs whose shims are gone count with the bytes they hold, not their caps.
func TestNewJobCapsStayWithinTheLogBudget(t *testing.T) {
	m, _ := testManager(t)
	for _, rid := range []string{"done-0", "done-1", "done-2"} {
		if err := Save(m.st, &Record{Rid: rid, Cap: state.JobCap, Started: true, Finished: true}); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(m.st.LogDir(rid), 0o700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(m.st.LogDir(rid), "out.head"), make([]byte, 1024), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	var live int64
	for _, rid := range []string{"svc-0", "svc-1", "svc-2", "svc-3"} {
		c := m.capForNewJob()
		if c < state.MinJobCap || c > state.JobCap {
			t.Fatalf("%s cap %d outside [%d, %d]", rid, c, state.MinJobCap, state.JobCap)
		}
		if err := Save(m.st, &Record{Rid: rid, Cap: c, Started: true}); err != nil {
			t.Fatal(err)
		}
		// The test holds the job lock as the service's shim would.
		lk, err := openJobLock(lockPath(m.st, rid))
		if err != nil {
			t.Fatal(err)
		}
		if held, err := lk.try(); err != nil || !held {
			t.Fatalf("lock %s: %v %v", rid, held, err)
		}
		t.Cleanup(func() { lk.close() })
		live += c
	}
	if live > state.LogsBudget {
		t.Fatalf("four live jobs hold caps of %d bytes, above the %d log budget", live, state.LogsBudget)
	}
	if first := m.capForNewJob(); live+first > state.LogsBudget {
		t.Fatalf("a fifth job's cap %d takes the live caps (%d) past the budget", first, live)
	}
	// The first service saw only the finished jobs' few bytes, so it got the whole default cap.
	if rec, err := Load(m.st, "svc-0"); err != nil || rec.Cap != state.JobCap {
		t.Fatalf("svc-0 cap %v (%v), want %d: finished jobs count with their bytes", rec, err, state.JobCap)
	}
}

// TestShimDeathSeenWhileItsLockLingers: the status pipe of a dead shim can reach EOF before its
// lock is released. The agent must keep watching and report unknown once the lock is free.
func TestShimDeathSeenWhileItsLockLingers(t *testing.T) {
	m, cap := testManager(t)
	rec := &Record{Rid: "linger", Cap: state.MinJobCap, Started: true}
	if err := Save(m.st, rec); err != nil {
		t.Fatal(err)
	}
	lk, err := openJobLock(lockPath(m.st, rec.Rid))
	if err != nil {
		t.Fatal(err)
	}
	if held, err := lk.try(); err != nil || !held {
		t.Fatalf("lock: %v %v", held, err)
	}
	statusR, statusW, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	statusW.Close()
	m.mu.Lock()
	m.watching[rec.Rid] = true // as launched by this agent
	m.mu.Unlock()
	m.watchLaunched(rec.Rid, statusR)
	cap.waitJob(t, rec.Rid, "running")
	lk.close()
	cap.waitJob(t, rec.Rid, "unknown")
}
