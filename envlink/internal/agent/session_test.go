package agent

import (
	"context"
	"errors"
	"path/filepath"
	"sync"
	"testing"

	"github.com/coder/websocket"

	"evalspleef/envlink/internal/ctlflow"
	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/jobs"
	"evalspleef/envlink/internal/state"
)

type fakeConn struct {
	mu     sync.Mutex
	inner  []frame.Header
	hops   []frame.Header
	closed bool
}

func (f *fakeConn) Read(context.Context) (frame.Frame, error) {
	return frame.Frame{}, errors.New("fake conn has no reads")
}

func (f *fakeConn) Send(_ hop.Prio, b []byte) error {
	outer, err := frame.Decode(b)
	if err != nil {
		return err
	}
	inner, err := frame.Decode(outer.Payload)
	if err != nil {
		return err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.inner = append(f.inner, inner.H)
	return nil
}

func (f *fakeConn) SendWait(_ context.Context, p hop.Prio, b []byte, _ func()) error {
	return f.Send(p, b)
}

func (f *fakeConn) SendFrame(_ hop.Prio, h frame.Header, _ []byte) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.hops = append(f.hops, h)
	return nil
}

func (f *fakeConn) Close(websocket.StatusCode, string) {
	f.mu.Lock()
	f.closed = true
	f.mu.Unlock()
}

func (f *fakeConn) lastInner() frame.Header {
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.inner) == 0 {
		return nil
	}
	return f.inner[len(f.inner)-1]
}

func (f *fakeConn) activations() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	var out []string
	for _, h := range f.hops {
		if h.T() == "activate" {
			out = append(out, h.Str("sub_id"))
		}
	}
	return out
}

func testAgent(t *testing.T) *Agent {
	t.Helper()
	st, err := state.Open(state.Options{
		Dir: t.TempDir(), NoReserve: true,
		BootID:  func() (string, error) { return "boot-1", nil },
		VMGenID: func() string { return "" },
	})
	if err != nil {
		t.Fatal(err)
	}
	a := &Agent{st: st, instance: "inst-1", snd: ctlflow.NewSender(0), logf: t.Logf}
	a.jobs = jobs.NewManager(st, a)
	a.files = newFiles(st, a, nil)
	return a
}

func newPath() (*path, *fakeConn) {
	fc := &fakeConn{}
	return &path{c: fc}, fc
}

func resumeFrame(sessionID, mode string, epoch int64, seen frame.Header) frame.Header {
	if seen == nil {
		seen = frame.Header{}
	}
	return frame.Header{"t": "resume", "session_id": sessionID, "mode": mode, "epoch": epoch, "client_instance": "cli-1", "seen": seen}
}

func TestHandshakeAttachCreatesSession(t *testing.T) {
	a := testAgent(t)
	p, fc := newPath()
	a.handleResume(context.Background(), p, "u1", "cli-1", resumeFrame("s-1", "attach", 0, nil))
	h := fc.lastInner()
	if h.T() != "resumed" || !h.Bool("reset") {
		t.Fatalf("first attach: %v", h)
	}
	if epoch, _ := h.Int("epoch"); epoch != 1 {
		t.Fatalf("epoch %d, want 1", epoch)
	}
	if h.Str("agent_instance") != "inst-1" || h.Str("incarnation") != a.st.Snapshot().Incarnation {
		t.Fatalf("identity fields: %v", h)
	}
	if got := fc.activations(); len(got) != 1 || got[0] != "u1" {
		t.Fatalf("activate %v", got)
	}
	if a.st.Snapshot().SessionID != "s-1" {
		t.Fatal("session not persisted")
	}
}

func TestHandshakeSecondAttachBumpsEpochAndResets(t *testing.T) {
	a := testAgent(t)
	p, fc := newPath()
	a.handleResume(context.Background(), p, "u1", "cli-1", resumeFrame("s-1", "attach", 0, nil))
	a.handleResume(context.Background(), p, "u2", "cli-2", resumeFrame("s-1", "attach", 1, nil))
	h := fc.lastInner()
	if epoch, _ := h.Int("epoch"); epoch != 2 || !h.Bool("reset") {
		t.Fatalf("second attach: %v", h)
	}
	if got := fc.activations(); len(got) != 2 || got[1] != "u2" {
		t.Fatalf("activate %v", got)
	}
}

func TestAttachRemovesThePreviousSessionsTemporaryFiles(t *testing.T) {
	a := testAgent(t)
	p, fc := newPath()
	ctx := context.Background()
	a.handleResume(ctx, p, "u1", "cli-1", resumeFrame("s-1", "attach", 0, nil))
	dir := t.TempDir()
	data := []byte("a partial upload of the lost session")
	for _, rid := range []string{"w-open", "w-reg"} {
		a.files.handle(ctx, beginFrame(rid, filepath.Join(dir, rid+".bin"), data))
		a.files.data(frame.Header{"ch": "fput", "rid": rid, "off": 0}, data[:9])
	}
	// w-reg is known only from its registry, as after an agent restart.
	a.files.mu.Lock()
	_ = a.files.ups["w-reg"].f.Close()
	delete(a.files.ups, "w-reg")
	a.files.mu.Unlock()
	left := func() []string {
		tmp, _ := filepath.Glob(filepath.Join(dir, ".tmp.*"))
		reg, _ := filepath.Glob(filepath.Join(a.st.UploadsDir(), "*.json"))
		return append(tmp, reg...)
	}

	// A resume of the same session (a new agent instance) keeps its writes resumable.
	a.handleResume(ctx, p, "u2", "cli-1", resumeFrame("s-1", "resume", 1, frame.Header{"agent_instance": "inst-0"}))
	if got := left(); len(got) != 4 {
		t.Fatalf("a resume must keep both writes, left %v", got)
	}

	// A new attach fences the old client: none of its writes can resume.
	a.handleResume(ctx, p, "u3", "cli-2", resumeFrame("s-1", "attach", 0, nil))
	if got := left(); len(got) != 0 {
		t.Fatalf("temporary files of the superseded session left: %v", got)
	}
	// The new client's write with a reused rid starts from nothing.
	a.files.handle(ctx, beginFrame("w-open", filepath.Join(dir, "w-open.bin"), data))
	if h := fc.lastInner(); h.Str("k") != "fput.r" || h.Str("rid") != "w-open" {
		t.Fatalf("begin after attach: %v", h)
	} else if have, _ := h.Int("have"); have != 0 {
		t.Fatalf("begin after attach found %d stale bytes", have)
	}
}

func TestHandshakeRejections(t *testing.T) {
	for _, tc := range []struct {
		name    string
		prepare func(*Agent)
		frame   frame.Header
		code    string
	}{
		{"resume without a session", nil, resumeFrame("s-1", "resume", 1, nil), "unknown_session"},
		{"attach on a busy other session", func(a *Agent) {
			a.st.Update(func(s *state.Session) { s.SessionID = "s-1"; s.Epoch = 1 })
		}, resumeFrame("s-2", "attach", 0, nil), "session_busy"},
		{"resume an unknown other session", func(a *Agent) {
			a.st.Update(func(s *state.Session) { s.SessionID = "s-1"; s.Epoch = 1 })
		}, resumeFrame("s-2", "resume", 1, nil), "unknown_session"},
		{"older epoch is fenced", func(a *Agent) {
			a.st.Update(func(s *state.Session) { s.SessionID = "s-1"; s.Epoch = 4 })
		}, resumeFrame("s-1", "resume", 3, nil), "fenced"},
		{"newer epoch is a causality violation", func(a *Agent) {
			a.st.Update(func(s *state.Session) { s.SessionID = "s-1"; s.Epoch = 4 })
		}, resumeFrame("s-1", "resume", 5, nil), "causality"},
		{"bad mode", func(a *Agent) {
			a.st.Update(func(s *state.Session) { s.SessionID = "s-1"; s.Epoch = 1 })
		}, resumeFrame("s-1", "steal", 1, nil), "bad_request"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			a := testAgent(t)
			if tc.prepare != nil {
				tc.prepare(a)
			}
			p, fc := newPath()
			a.handleResume(context.Background(), p, "u1", "cli-1", tc.frame)
			h := fc.lastInner()
			if h.T() != "rejected" || h.Str("code") != tc.code {
				t.Fatalf("got %v, want rejected %s", h, tc.code)
			}
			if len(fc.activations()) != 0 {
				t.Fatal("a rejected handshake must not activate a subscription")
			}
			if a.active != nil {
				t.Fatal("a rejected handshake must not activate a path")
			}
		})
	}
}

func TestHandshakeResumeSameInstanceReplays(t *testing.T) {
	a := testAgent(t)
	a.st.Update(func(s *state.Session) { s.SessionID = "s-1"; s.Epoch = 4 })
	a.SendCtl(frame.Header{"k": "fstat.r", "rid": "r1", "exists": true})
	a.SendCtl(frame.Header{"k": "fstat.r", "rid": "r2", "exists": true})
	if a.snd.Sent() != 2 {
		t.Fatal("two frames retained")
	}
	p, fc := newPath()
	a.handleResume(context.Background(), p, "u9", "cli-1", resumeFrame("s-1", "resume", 4, frame.Header{
		"agent_instance": "inst-1", "ctl_recv": 1, "ctl_sent": 0,
	}))
	h := fc.lastInner()
	if h.Bool("reset") {
		t.Fatalf("same agent_instance must not reset: %v", h)
	}
	var replayed []string
	for _, in := range fc.inner {
		if in.Str("k") == "fstat.r" {
			replayed = append(replayed, in.Str("rid"))
		}
	}
	if len(replayed) != 1 || replayed[0] != "r2" {
		t.Fatalf("replayed %v, want only the unacked r2", replayed)
	}
	if n, _ := h.Int("ctl_recv"); n != 0 {
		t.Fatalf("ctl_recv %d", n)
	}
}

func TestHandshakeCausalityOnImpossibleRecv(t *testing.T) {
	a := testAgent(t)
	a.st.Update(func(s *state.Session) { s.SessionID = "s-1"; s.Epoch = 4 })
	a.SendCtl(frame.Header{"k": "fstat.r", "rid": "r1"})
	p, fc := newPath()
	a.handleResume(context.Background(), p, "u1", "cli-1", resumeFrame("s-1", "resume", 4, frame.Header{
		"agent_instance": "inst-1", "ctl_recv": 7, // C claims E received 7 of E's own 1 sent frames
	}))
	if h := fc.lastInner(); h.T() != "rejected" || h.Str("code") != "causality" {
		t.Fatalf("got %v", h)
	}
}

func TestHandshakeResetResendsUnackedFinals(t *testing.T) {
	a := testAgent(t)
	a.st.Update(func(s *state.Session) { s.SessionID = "s-1"; s.Epoch = 4 })
	rec := &jobs.Record{Rid: "r-done", Started: true, Finished: true, ExitCode: 3, EndOff: map[string]int64{"out": 5, "err": 0}}
	if err := jobs.Save(a.st, rec); err != nil {
		t.Fatal(err)
	}
	acked := &jobs.Record{Rid: "r-acked", Started: true, Finished: true, EventAcked: true}
	if err := jobs.Save(a.st, acked); err != nil {
		t.Fatal(err)
	}
	p, fc := newPath()
	a.handleResume(context.Background(), p, "u1", "cli-1", resumeFrame("s-1", "resume", 4, frame.Header{
		"agent_instance": "another-instance", // the agent restarted: control flows reset
	}))
	if h := fc.lastInner(); h.Str("k") != "job" {
		t.Fatalf("last frame %v", h)
	}
	var rids []string
	for _, in := range fc.inner {
		if in.Str("k") == "job" {
			rids = append(rids, in.Str("rid"))
			if in.Str("state") != "exited" {
				t.Fatalf("state %v", in)
			}
			if seq, _ := in.Int("seq"); seq != 1 {
				t.Fatalf("after a reset seq restarts at 1, got %d", seq)
			}
		}
	}
	if len(rids) != 1 || rids[0] != "r-done" {
		t.Fatalf("re-sent %v, want only the unacknowledged r-done", rids)
	}
	if h := fc.inner[0]; h.T() != "resumed" || !h.Bool("reset") {
		t.Fatalf("resumed first: %v", h)
	}
}

func TestControlFramesFromInactivePathAreDropped(t *testing.T) {
	a := testAgent(t)
	live, _ := newPath()
	a.active = live
	other, fc := newPath()
	inner := frame.MustEncode(frame.Header{"t": "ctl", "seq": 1, "k": "fstat", "rid": "r1", "path": "/x"}, nil)
	outer := frame.MustEncode(frame.Header{"t": "fwd", "sub_id": "u-old"}, inner)
	f, err := frame.Decode(outer)
	if err != nil {
		t.Fatal(err)
	}
	a.onFwd(context.Background(), other, f)
	if a.rcv.Ack() != 0 {
		t.Fatal("a stale path delivered a control frame")
	}
	if len(fc.inner) != 0 {
		t.Fatal("a stale path got an answer")
	}
}
