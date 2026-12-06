package agent

import (
	"context"
	"errors"
	"fmt"

	"github.com/coder/websocket"

	"evalspleef/envlink/internal/ctlflow"
	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/jobs"
	"evalspleef/envlink/internal/state"
)

// path is one env-to-relay connection and, once the handshake succeeds, the subscription the
// client attached on. Only the active path carries end-to-end traffic.
type path struct {
	c        pathConn
	sub      string
	client   string
	relayURL string
}

// pathConn is the hop connection a path uses; tests substitute a fake to drive the handshake
// and control rules without a network.
type pathConn interface {
	Read(ctx context.Context) (frame.Frame, error)
	Send(p hop.Prio, b []byte) error
	SendWait(ctx context.Context, p hop.Prio, b []byte, onBlock func()) error
	SendFrame(p hop.Prio, h frame.Header, payload []byte) error
	Close(code websocket.StatusCode, reason string)
}

// SendCtl implements jobs.Sender. Every E-to-C control frame carries seq, ack and state_rev.
// Frames are retained in the replay buffer even with no live path.
func (a *Agent) SendCtl(h frame.Header) {
	h["t"] = "ctl"
	if _, ok := h["state_rev"]; !ok {
		h["state_rev"] = a.st.Snapshot().StateRev
	}
	a.mu.Lock()
	err := a.snd.Send(func(seq int64) []byte {
		h["seq"] = seq
		h["ack"] = a.rcv.Ack()
		return frame.MustEncode(h, nil)
	})
	p := a.active
	a.mu.Unlock()
	if err != nil {
		a.logf("send ctl: %v", err)
		return
	}
	if p != nil {
		a.sendInner(p, hop.PrioCtl, frame.MustEncode(h, nil))
	}
}

// SendData implements jobs.Sender. Data frames are not sequenced and not replayed: with no
// live path they are dropped and the client re-requests from the offset it holds.
func (a *Agent) SendData(ctx context.Context, h frame.Header, payload []byte, prio hop.Prio) error {
	h["t"] = "data"
	b, err := frame.Encode(h, payload)
	if err != nil {
		return err
	}
	a.mu.Lock()
	p := a.active
	a.mu.Unlock()
	if p == nil {
		return nil
	}
	out, err := frame.Encode(frame.Header{"t": "fwd", "sub_id": p.sub}, b)
	if err != nil {
		return err
	}
	return p.c.SendWait(ctx, prio, out, nil)
}

func (a *Agent) sendInner(p *path, prio hop.Prio, inner []byte) {
	out, err := frame.Encode(frame.Header{"t": "fwd", "sub_id": p.sub}, inner)
	if err != nil {
		a.logf("encode fwd: %v", err)
		return
	}
	_ = p.c.Send(prio, out)
}

func (a *Agent) servePath(ctx context.Context, p *path) error {
	a.mu.Lock()
	a.live = p
	a.mu.Unlock()
	for {
		f, err := p.c.Read(ctx)
		if err != nil {
			return err
		}
		switch f.H.T() {
		case "kick":
			return fmt.Errorf("kicked: %s", f.H.Str("reason"))
		case "peer":
			a.logf("peer sub=%s online=%v", f.H.Str("sub_id"), f.H.Bool("online"))
		case "error":
			a.logf("relay error %s: %s", f.H.Str("code"), f.H.Str("msg"))
		case "fwd":
			a.onFwd(ctx, p, f)
		default:
			a.logf("unexpected hop frame %q", f.H.T())
		}
	}
}

func (a *Agent) onFwd(ctx context.Context, p *path, f frame.Frame) {
	inner, err := frame.Decode(f.Payload)
	if err != nil {
		a.logf("bad inner frame: %v", err)
		return
	}
	a.mu.Lock()
	active := a.active == p
	a.mu.Unlock()
	if inner.H.T() == "resume" {
		a.handleResume(ctx, p, f.H.Str("sub_id"), f.H.Str("client_instance"), inner.H)
		return
	}
	if !active {
		// Section 5.8: after a handshake completes on a new path, the old path's frames are
		// dropped so nothing stale crosses into the new flow.
		return
	}
	switch inner.H.T() {
	case "ctl", "ack":
		a.onControl(ctx, p, inner.H)
	case "data":
		a.onData(ctx, inner.H, inner.Payload)
	default:
		a.SendCtl(errorHeader("", "unknown_kind", "unknown end-to-end frame type "+inner.H.T()))
	}
}

func errorHeader(rid, code, msg string) frame.Header {
	h := frame.Header{"k": "error", "code": code, "msg": msg}
	if rid != "" {
		h["rid"] = rid
	}
	return h
}

func (a *Agent) onControl(ctx context.Context, p *path, h frame.Header) {
	if ack, ok := h.Int("ack"); ok {
		a.applyAck(ack)
	}
	if h.T() == "ack" {
		return
	}
	seq, ok := h.Int("seq")
	if !ok {
		a.SendCtl(errorHeader(h.Str("rid"), "bad_request", "ctl without seq"))
		return
	}
	a.mu.Lock()
	delivery := a.rcv.Offer(seq)
	a.mu.Unlock()
	if delivery != ctlflow.Deliver {
		return
	}
	a.handleKind(ctx, h)
	// A standalone ack acknowledges cumulatively and at once, so the sender's replay buffer
	// drains without waiting for the next outbound control frame.
	ack := frame.MustEncode(frame.Header{"t": "ack", "ack": a.rcv.Ack()}, nil)
	a.sendInner(p, hop.PrioCtl, ack)
}

func (a *Agent) applyAck(ack int64) {
	a.mu.Lock()
	released, err := a.snd.Ack(ack)
	a.mu.Unlock()
	if err != nil {
		// An ack moving backwards voids the session; dropping the path forces a fresh
		// handshake in which the causality rules run again.
		a.logf("ack causality violation: %v", err)
		a.mu.Lock()
		p := a.live
		a.mu.Unlock()
		if p != nil {
			p.c.Close(1002, "ack backwards")
		}
		return
	}
	for _, b := range released {
		f, err := frame.Decode(b)
		if err != nil {
			continue
		}
		if f.H.Str("k") == "job" && isFinalState(f.H.Str("state")) {
			if err := a.jobs.MarkAcked(f.H.Str("rid")); err != nil {
				a.logf("mark acked: %v", err)
			}
		}
	}
}

func isFinalState(s string) bool {
	switch s {
	case "exited", "unknown", "reclaimed":
		return true
	}
	return false
}

func (a *Agent) handleKind(ctx context.Context, h frame.Header) {
	rid := h.Str("rid")
	switch k := h.Str("k"); k {
	case "exec":
		req, err := parseExec(h)
		if err == nil {
			err = a.jobs.Exec(ctx, req)
		}
		if err != nil {
			a.SendCtl(errorHeader(rid, codeFor(err), err.Error()))
		}
	case "read":
		off, _ := h.Int("off")
		window, _ := h.Int("max")
		if err := a.jobs.ReadWindow(ctx, rid, h.Str("stream"), off, window); err != nil {
			a.SendCtl(errorHeader(rid, codeFor(err), err.Error()))
		}
	case "fstat", "fput.begin", "fput.commit", "fput.abort", "fget":
		a.files.handle(ctx, h)
	case "update":
		a.update(h)
	default:
		code := "unknown_kind" // pty.* is reserved and also lands here
		a.SendCtl(errorHeader(rid, code, "unknown kind "+k))
	}
}

func codeFor(err error) string {
	switch {
	case jobs.IsUnknownRid(err):
		return "unknown_rid"
	case errors.Is(err, errNotFound):
		return "not_found"
	case errors.Is(err, errPathDenied):
		return "path_denied"
	case errors.Is(err, errTargetBusy):
		return "target_busy"
	default:
		return "bad_request"
	}
}

func parseExec(h frame.Header) (jobs.ExecRequest, error) {
	req := jobs.ExecRequest{
		Rid:        h.Str("rid"),
		Shell:      h.Str("shell"),
		Cwd:        h.Str("cwd"),
		Background: h.Bool("background"),
	}
	if timeout, ok := h["timeout_s"]; ok {
		switch v := timeout.(type) {
		case float64:
			req.TimeoutS = v
		default:
			if n, err := numberFloat(v); err == nil {
				req.TimeoutS = n
			} else {
				return req, errors.New("bad timeout_s")
			}
		}
	}
	for _, a := range argvList(h) {
		s, ok := a.(string)
		if !ok {
			return req, errors.New("argv must be strings")
		}
		req.Argv = append(req.Argv, s)
	}
	if env := h.Obj("env"); env != nil {
		req.Env = map[string]string{}
		for k, v := range env {
			s, ok := v.(string)
			if !ok {
				return req, errors.New("env values must be strings")
			}
			req.Env[k] = s
		}
	}
	if gc, ok := h["gc"].([]any); ok {
		for _, g := range gc {
			if s, ok := g.(string); ok {
				req.GC = append(req.GC, s)
			}
		}
	}
	return req, nil
}

func argvList(h frame.Header) []any {
	l, _ := h["argv"].([]any)
	return l
}

func numberFloat(v any) (float64, error) {
	switch n := v.(type) {
	case int64:
		return float64(n), nil
	case float64:
		return n, nil
	case interface{ Float64() (float64, error) }:
		return n.Float64()
	}
	return 0, errors.New("not a number")
}

// handleResume applies the section 5.2 rules and, on success, activates the subscription.
func (a *Agent) handleResume(ctx context.Context, p *path, sub, client string, h frame.Header) {
	sid := h.Str("session_id")
	mode := h.Str("mode")
	epoch, _ := h.Int("epoch")
	seen := h.Obj("seen")
	if seen == nil {
		seen = frame.Header{}
	}
	if sid == "" || !state.RidRe.MatchString(sid) {
		a.sendInner(p, hop.PrioCtl, frame.MustEncode(frame.Header{"t": "rejected", "code": "bad_request", "msg": "bad session_id"}, nil))
		return
	}
	p.sub, p.client = sub, client

	a.mu.Lock()
	sess := a.st.Snapshot()
	code := ""
	reset := false
	switch {
	case sess.SessionID == "" && mode == "attach":
		a.st.Update(func(s *state.Session) { s.SessionID = sid; s.Epoch = 1; s.StateRev++ })
		reset = true
	case sess.SessionID == "":
		code = "unknown_session"
	case sess.SessionID != sid:
		if mode == "attach" {
			code = "session_busy"
		} else {
			code = "unknown_session"
		}
	case mode == "attach":
		a.st.Update(func(s *state.Session) { s.Epoch++; s.StateRev++ })
		reset = true
	case mode == "resume":
		switch {
		case epoch < sess.Epoch:
			code = "fenced"
		case epoch > sess.Epoch:
			code = "causality"
		default:
			reset = seen.Str("agent_instance") != a.instance
			if !reset {
				seenRecv, _ := seen.Int("ctl_recv")
				if seenRecv > a.snd.Sent() {
					code = "causality" // E claims nothing; C claims E got frames C never sent
				}
			}
		}
	default:
		code = "bad_request"
	}
	if code != "" {
		a.mu.Unlock()
		a.logf("resume rejected: %s (session %s mode %s epoch %d)", code, sid, mode, epoch)
		a.sendInner(p, hop.PrioCtl, frame.MustEncode(frame.Header{"t": "rejected", "code": code, "msg": code + " for session " + sid}, nil))
		return
	}
	if reset {
		a.snd.Reset()
		a.rcv.Reset()
	} else if seenRecv, ok := seen.Int("ctl_recv"); ok {
		if _, err := a.snd.Ack(seenRecv); err != nil {
			a.mu.Unlock()
			a.sendInner(p, hop.PrioCtl, frame.MustEncode(frame.Header{"t": "rejected", "code": "causality", "msg": err.Error()}, nil))
			return
		}
	}
	sess = a.st.Snapshot()
	old := a.active
	a.active = p
	replay := a.snd.Replay()
	recv := a.rcv.Ack()
	a.mu.Unlock()

	if mode == "attach" {
		// Outside a.mu (files sends while holding its own lock) and before the answer, so the
		// new client's first fput.begin finds no stale write.
		if err := a.files.endSession(); err != nil {
			a.logf("attach: removing the previous session's temporary files: %v", err)
		}
	}

	a.sendInner(p, hop.PrioCtl, frame.MustEncode(frame.Header{
		"t": "resumed", "session_id": sess.SessionID, "epoch": sess.Epoch,
		"agent_instance": a.instance, "incarnation": sess.Incarnation,
		"state_rev": sess.StateRev, "ctl_recv": recv, "reset": reset,
	}, nil))
	// Section 5.2 rule 5: the relay fences every other subscription of this env.
	_ = p.c.SendFrame(hop.PrioHop, frame.Header{"t": "activate", "sub_id": sub}, nil)
	if old != nil && old != p {
		old.c.Close(1000, "path replaced")
	}
	if reset {
		recs, err := a.jobs.UnackedFinals()
		if err != nil {
			a.logf("unacked finals: %v", err)
		}
		for _, rec := range recs {
			a.SendCtl(jobs.EventHeader(rec, rec.State(), sess.StateRev))
		}
	} else {
		for _, b := range replay {
			a.sendInner(p, hop.PrioCtl, b)
		}
	}
	a.logf("session %s epoch %d reset=%v on %s", sess.SessionID, sess.Epoch, reset, p.relayURL)
}
