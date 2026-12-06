// Package client is a Go test client for the envlink end-to-end session. It implements the C
// side of protocol.md section 5: attach/resume, seq/ack with replay, idempotent re-sends after
// a reset, offset-based output reads and resumable file transfers. The Python SDK is the
// production C implementation; this one exists to exercise the Go relay and env-agent.
package client

import (
	"context"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"errors"
	"fmt"
	"net/http"
	"sync"
	"time"

	"github.com/coder/websocket"

	"evalspleef/envlink/internal/ctlflow"
	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/jobs"
	"evalspleef/envlink/internal/state"
)

// JobEvent is a terminal or transitional job control frame.
type JobEvent struct {
	Rid       string
	State     string
	ExitCode  int64
	Truncated bool
	TimedOut  bool
	EndOff    map[string]int64
	Header    frame.Header
}

// ErrUnknownJob maps to the SDK's SessionLost for a job whose shim died.
var ErrUnknownJob = errors.New("envlink: session lost: job state unknown")

// Stream collects one output or download stream by virtual offset.
type Stream struct {
	Data      []byte
	Off       int64
	EOF       bool
	Reclaimed bool
	SHA256    string
	Size      int64
	Gaps      [][2]int64
	Dropped   int64
	Hole      bool // a frame arrived past the offset held: re-request from Off
}

// Options configure a Client.
type Options struct {
	EnvID     string
	SessionID string
	Token     string
	Instance  string
	Roots     *x509.CertPool
	Logf      func(string, ...any)
	// OnData runs after every accepted data frame, so tests can kill the relay at a real
	// transfer point instead of after a sleep.
	OnData func(h frame.Header, n int)
	// OnCtl runs on every delivered control frame; tests use it to trigger failures at a
	// protocol point such as a job entering running. It must not block.
	OnCtl func(h frame.Header)
}

// Client is one SDK-process equivalent.
type Client struct {
	opts     Options
	instance string

	mu         sync.Mutex
	cond       *sync.Cond
	snd        *ctlflow.Sender
	rcv        ctlflow.Receiver
	conn       *hop.Conn
	generation int64
	connSeq    int64
	epoch      int64
	seen       frame.Header
	pending    map[string]frame.Header
	waiters    map[string]chan frame.Header
	streams    map[string]*Stream
	online     bool
	closed     bool
	connecting bool
	resuming   bool // a resume went out on the live connection and awaits its answer
	lost       chan struct{}
	lostErr    error
	runCtx     context.Context
}

// New creates a client.
func New(opts Options) (*Client, error) {
	if opts.Instance == "" {
		inst, err := state.RandomInstance()
		if err != nil {
			return nil, err
		}
		opts.Instance = inst
	}
	if opts.Logf == nil {
		opts.Logf = func(string, ...any) {}
	}
	c := &Client{
		opts: opts, instance: opts.Instance, snd: ctlflow.NewSender(ctlflow.ReplayLimit),
		pending: map[string]frame.Header{}, waiters: map[string]chan frame.Header{},
		streams: map[string]*Stream{}, seen: frame.Header{}, lost: make(chan struct{}),
	}
	c.cond = sync.NewCond(&c.mu)
	return c, nil
}

// Connect dials, subscribes and handshakes, retrying until ctx ends. Later reconnects resume
// with the same epoch; calls block instead of failing while disconnected.
func (c *Client) Connect(ctx context.Context, relay string) error {
	c.mu.Lock()
	if c.runCtx == nil {
		c.runCtx = ctx
	}
	c.mu.Unlock()
	for {
		err := c.connectOnce(ctx, relay)
		if err == nil {
			return nil
		}
		c.opts.Logf("connect attempt: %v", err)
		select {
		case <-ctx.Done():
			return fmt.Errorf("envlink: session lost: %w", errors.Join(ctx.Err(), err))
		case <-time.After(100 * time.Millisecond):
		}
	}
}

func (c *Client) connectOnce(ctx context.Context, relay string) error {
	c.mu.Lock()
	if c.closed || c.connecting {
		c.mu.Unlock()
		return errors.New("client closed or already connecting")
	}
	c.connecting = true
	c.connSeq++
	seq := c.connSeq
	c.mu.Unlock()
	defer func() {
		c.mu.Lock()
		c.connecting = false
		c.mu.Unlock()
	}()
	tr := &http.Transport{TLSClientConfig: &tls.Config{RootCAs: c.opts.Roots}}
	// Each connect attempt (TCP+TLS+hello+subscribe+resume) has its own budget, so an
	// offline env does not consume the whole session context in one blocking read.
	actx, cancel := context.WithTimeout(ctx, 6*time.Second)
	defer cancel()
	ws, _, err := websocket.Dial(actx, "wss://"+relay+"/v1/client", &websocket.DialOptions{HTTPClient: &http.Client{Transport: tr}})
	if err != nil {
		return err
	}
	hc := hop.New(ws, hop.Options{WriteLimit: 1 << 20})
	defer func() {
		if err != nil {
			hc.Close(websocket.StatusGoingAway, "")
		}
	}()
	if err = hc.SendFrame(hop.PrioHop, frame.Header{
		"t": "hello", "v": 1, "role": "client", "token": c.opts.Token, "client_instance": c.instance, "conn_seq": seq,
	}, nil); err != nil {
		return err
	}
	f, err := hc.Read(actx)
	if err != nil {
		return err
	}
	if f.H.T() != "welcome" {
		return fmt.Errorf("expected welcome, got %v", f.H)
	}
	c.mu.Lock()
	c.conn = hc
	c.mu.Unlock()
	if err = hc.SendFrame(hop.PrioHop, frame.Header{
		"t": "sub", "env_id": c.opts.EnvID, "session_id": c.opts.SessionID, "epoch": c.epochValue(),
	}, nil); err != nil {
		return err
	}
	for {
		f, err = hc.Read(actx)
		if err != nil {
			return err
		}
		if f.H.T() == "peer" {
			c.mu.Lock()
			c.online = f.H.Bool("online")
			c.mu.Unlock()
			continue
		}
		break
	}
	if f.H.T() != "subbed" {
		return fmt.Errorf("expected subbed, got %v", f.H)
	}
	c.mu.Lock()
	c.online = f.H.Bool("env_online")
	c.mu.Unlock()
	if err = c.handshake(actx, hc); err != nil {
		return err
	}
	go c.readLoop(hc, relay)
	return nil
}

func (c *Client) epochValue() int64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.epoch
}

func (c *Client) resumeRequest() []byte {
	mode := "resume"
	if c.epochValue() == 0 {
		mode = "attach"
	}
	return frame.MustEncode(frame.Header{
		"t": "resume", "session_id": c.opts.SessionID, "mode": mode, "epoch": c.epochValue(),
		"client_instance": c.instance, "seen": c.seenCopy(),
	}, nil)
}

func (c *Client) handshake(ctx context.Context, hc *hop.Conn) error {
	if err := c.sendInner(hc, c.resumeRequest()); err != nil {
		return err
	}
	for {
		f, err := hc.Read(ctx)
		if err != nil {
			return err
		}
		if f.H.T() != "fwd" {
			continue
		}
		inner, err := frame.Decode(f.Payload)
		if err != nil {
			return err
		}
		switch inner.H.T() {
		case "rejected":
			return fmt.Errorf("session lost: %s %s", inner.H.Str("code"), inner.H.Str("msg"))
		case "resumed":
			return c.onResumed(hc, inner.H)
		}
	}
}

// onResumed applies the section 5.2 causality checks; any failure voids the session.
func (c *Client) onResumed(hc *hop.Conn, h frame.Header) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if inc := h.Str("incarnation"); c.seen.Str("incarnation") != "" && inc != c.seen.Str("incarnation") {
		return errors.New("session lost: incarnation changed")
	}
	rev, _ := h.Int("state_rev")
	epoch, _ := h.Int("epoch")
	if rev < int64Or(c.seen["state_rev"]) || epoch < int64Or(c.seen["epoch"]) {
		return errors.New("session lost: state_rev or epoch moved backwards")
	}
	reset := h.Bool("reset")
	peerRecv, _ := h.Int("ctl_recv")
	if !reset && peerRecv > c.snd.Sent() {
		return errors.New("session lost: env claims frames this client never sent")
	}
	c.epoch = epoch
	c.seen = frame.Header{
		"agent_instance": h.Str("agent_instance"), "incarnation": h.Str("incarnation"),
		"state_rev": rev, "epoch": epoch,
	}
	if reset {
		c.snd.Reset()
		c.rcv.Reset()
	} else if _, err := c.snd.Ack(peerRecv); err != nil {
		return fmt.Errorf("session lost: %w", err)
	}
	c.generation++
	c.online = true
	c.cond.Broadcast()
	if reset {
		// Every request without an answer is re-sent; they are idempotent by rid.
		for _, req := range c.pending {
			if err := c.sendCtlLocked(hc, req); err != nil {
				return err
			}
		}
		return nil
	}
	for _, b := range c.snd.Replay() {
		if err := c.sendInner(hc, b); err != nil {
			return err
		}
	}
	return nil
}

func int64Or(v any) int64 {
	n, _ := frame.AsInt(v)
	return n
}

func (c *Client) seenCopy() frame.Header {
	c.mu.Lock()
	defer c.mu.Unlock()
	seen := frame.Header{}
	for k, v := range c.seen {
		seen[k] = v
	}
	seen["ctl_sent"] = c.snd.Sent()
	seen["ctl_recv"] = c.rcv.Ack()
	return seen
}

func (c *Client) readLoop(hc *hop.Conn, relay string) {
	for {
		f, err := hc.Read(context.Background())
		if err != nil {
			c.mu.Lock()
			dead := c.conn == hc && !c.closed
			if c.conn == hc {
				c.conn = nil
				c.online = false
				c.cond.Broadcast()
			}
			ctx := c.runCtx
			c.mu.Unlock()
			if dead && ctx != nil {
				_ = c.Connect(ctx, relay)
			}
			return
		}
		switch f.H.T() {
		case "fwd":
			inner, err := frame.Decode(f.Payload)
			if err != nil {
				continue
			}
			c.onInner(hc, inner)
		case "peer":
			online := f.H.Bool("online")
			c.mu.Lock()
			c.online = online
			c.cond.Broadcast()
			resume := online && !c.resuming
			c.resuming = c.resuming || resume
			c.mu.Unlock()
			// A newly registered env connection is a new path for the env side: possibly a
			// restarted agent that knows nothing of this client, so the client resumes on its own
			// connection (spec 5.2) instead of waiting for that connection to drop.
			if resume {
				_ = c.sendInner(hc, c.resumeRequest())
			}
		case "kick":
			return
		case "error":
			c.opts.Logf("relay error: %v", f.H)
		}
	}
}

func (c *Client) onInner(hc *hop.Conn, inner frame.Frame) {
	h := inner.H
	switch h.T() {
	case "ack", "ctl":
		if ack, ok := h.Int("ack"); ok {
			c.mu.Lock()
			_, err := c.snd.Ack(ack)
			c.mu.Unlock()
			if err != nil {
				c.opts.Logf("ack violation: %v", err)
				return
			}
		}
		if h.T() == "ack" {
			return
		}
		seq, _ := h.Int("seq")
		c.mu.Lock()
		delivery := c.rcv.Offer(seq)
		c.mu.Unlock()
		if delivery != ctlflow.Deliver {
			return
		}
		c.dispatch(h)
		_ = c.sendInner(hc, frame.MustEncode(frame.Header{"t": "ack", "ack": c.rcvAck()}, nil))
	case "data":
		c.onData(inner)
	case "resumed", "rejected":
		c.mu.Lock()
		c.resuming = false
		c.mu.Unlock()
		if h.T() == "rejected" {
			c.fail(fmt.Errorf("session lost: %s %s", h.Str("code"), h.Str("msg")))
		} else if err := c.onResumed(hc, h); err != nil {
			c.fail(err)
		}
	}
}

// fail voids the session (SessionLost in the SDK): every waiting call returns err.
func (c *Client) fail(err error) {
	c.opts.Logf("%v", err)
	c.mu.Lock()
	if c.lostErr == nil {
		c.lostErr = err
		close(c.lost)
	}
	c.mu.Unlock()
	c.Close()
}

// Lost returns why the session was voided, or nil.
func (c *Client) Lost() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.lostErr
}

// AgentInstance returns the agent_instance of the last successful handshake.
func (c *Client) AgentInstance() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.seen.Str("agent_instance")
}

func (c *Client) rcvAck() int64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.rcv.Ack()
}

func (c *Client) dispatch(h frame.Header) {
	rid := h.Str("rid")
	c.mu.Lock()
	c.seen["state_rev"] = int64Or(h["state_rev"])
	if isFinal(h.Str("state")) || h.Str("k") != "job" {
		delete(c.pending, rid)
	}
	w := c.waiters[rid]
	c.mu.Unlock()
	if w != nil {
		w <- h
	}
	if c.opts.OnCtl != nil {
		c.opts.OnCtl(h)
	}
}

func isFinal(s string) bool { return s == "exited" || s == "unknown" || s == "reclaimed" }

func (c *Client) onData(f frame.Frame) {
	h := f.H
	key := h.Str("rid") + "/" + h.Str("ch")
	off, _ := h.Int("off")
	c.mu.Lock()
	st := c.streams[key]
	if st == nil {
		st = &Stream{}
		c.streams[key] = st
	}
	accepted := off == st.Off && !h.Bool("reclaimed")
	if accepted {
		// Offsets must be contiguous and never move backwards.
		st.Data = append(st.Data, f.Payload...)
		st.Off += int64(len(f.Payload))
	} else if !h.Bool("reclaimed") {
		st.Dropped++
		if off > st.Off {
			st.Hole = true
		}
	}
	if g, ok := h["gap"].([]any); ok && len(g) == 2 && accepted {
		to := int64Or(g[1])
		st.Gaps = append(st.Gaps, [2]int64{int64Or(g[0]), to})
		if to > st.Off {
			st.Off = to
		}
	}
	if h.Bool("reclaimed") {
		st.Reclaimed = true
	}
	if h.Bool("eof") && accepted {
		// An eof for bytes never delivered is not an eof: the stream has a hole and the
		// client re-requests from the offset it actually holds.
		st.EOF = true
		st.SHA256 = h.Str("sha256")
		st.Size, _ = h.Int("size")
	}
	c.cond.Broadcast()
	c.mu.Unlock()
	if c.opts.OnData != nil {
		c.opts.OnData(h, len(f.Payload))
	}
}

func (c *Client) sendInner(hc *hop.Conn, inner []byte) error {
	err := hc.Send(hop.PrioCtl, frame.MustEncode(frame.Header{"t": "fwd", "env_id": c.opts.EnvID}, inner))
	if errors.Is(err, hop.ErrClosed) {
		// The path is gone: sequenced frames stay in the replay buffer and data frames are
		// re-requested by offset, so a closed socket is not an error for the caller.
		return nil
	}
	return err
}

func (c *Client) sendCtlLocked(hc *hop.Conn, h frame.Header) error {
	var encoded []byte
	err := c.snd.Send(func(seq int64) []byte {
		h["t"] = "ctl"
		h["seq"] = seq
		h["ack"] = c.rcv.Ack()
		encoded = frame.MustEncode(h, nil)
		return encoded
	})
	if err != nil || hc == nil {
		return err
	}
	return c.sendInner(hc, encoded)
}

// request tracks a control request until its answer so a reset can re-send it.
func (c *Client) request(h frame.Header) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.pending[h.Str("rid")] = h
	return c.sendCtlLocked(c.conn, h)
}

// sendCtl sends an untracked control frame (read and fget windows, re-issued by their loops).
func (c *Client) sendCtl(h frame.Header) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.sendCtlLocked(c.conn, h)
}

func (c *Client) waiter(rid string) chan frame.Header {
	c.mu.Lock()
	defer c.mu.Unlock()
	w := c.waiters[rid]
	if w == nil {
		w = make(chan frame.Header, 128)
		c.waiters[rid] = w
	}
	return w
}

// Exec runs a command and waits for its terminal job event, across reconnects.
func (c *Client) Exec(ctx context.Context, req frame.Header) (JobEvent, error) {
	rid := req.Str("rid")
	w := c.waiter(rid)
	req["k"] = "exec"
	if err := c.request(req); err != nil {
		return JobEvent{}, err
	}
	for {
		select {
		case h := <-w:
			ev := JobEvent{Rid: rid, State: h.Str("state"), Header: h}
			ev.ExitCode, _ = h.Int("exit_code")
			ev.Truncated = h.Bool("truncated")
			ev.TimedOut = h.Bool("timed_out")
			if end := h.Obj("end_off"); end != nil {
				ev.EndOff = map[string]int64{}
				for k, v := range end {
					ev.EndOff[k] = int64Or(v)
				}
			}
			switch {
			case ev.State == "unknown":
				return ev, ErrUnknownJob
			case isFinal(ev.State):
				return ev, nil
			}
		case <-c.lost:
			return JobEvent{}, c.Lost()
		case <-ctx.Done():
			return JobEvent{}, ctx.Err()
		}
	}
}

// Stream returns the stream state for rid/stream, creating it if needed.
func (c *Client) Stream(rid, stream string) *Stream {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.streamLocked(rid + "/" + stream)
}

func (c *Client) streamLocked(key string) *Stream {
	st := c.streams[key]
	if st == nil {
		st = &Stream{}
		c.streams[key] = st
	}
	return st
}

// waitFor waits on the client's condition with ctx, without spawning a goroutine per call.
func (c *Client) waitFor(ctx context.Context, pred func() bool) bool {
	stop := context.AfterFunc(ctx, func() {
		c.mu.Lock()
		c.cond.Broadcast()
		c.mu.Unlock()
	})
	defer stop()
	c.mu.Lock()
	defer c.mu.Unlock()
	for !pred() && ctx.Err() == nil {
		c.cond.Wait()
	}
	return pred()
}

// waitKind waits for the next control answer of the given kind for a rid.
func (c *Client) waitKind(ctx context.Context, w chan frame.Header, kind string) (frame.Header, error) {
	for {
		select {
		case h := <-w:
			if h.Str("k") == kind {
				return h, nil
			}
			if h.Str("k") == "error" {
				return nil, fmt.Errorf("%s: %s", h.Str("code"), h.Str("msg"))
			}
		case <-c.lost:
			return nil, c.Lost()
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
}

// Update asks the agent to replace its binary with the file staged at path (written before with
// WriteFile) and returns the update.r answer, which comes from the agent running that binary.
func (c *Client) Update(ctx context.Context, rid, path string, data []byte) (frame.Header, error) {
	sum := sha256.Sum256(data)
	w := c.waiter(rid)
	if err := c.request(frame.Header{"k": "update", "rid": rid, "path": path, "size": len(data), "sha256": hex.EncodeToString(sum[:])}); err != nil {
		return nil, err
	}
	return c.waitKind(ctx, w, "update.r")
}

// ReadOutput reads a job stream up to endOff, re-requesting by offset after every reconnect.
func (c *Client) ReadOutput(ctx context.Context, rid, stream string, endOff int64) (*Stream, error) {
	st := c.Stream(rid, stream)
	sentOff, sentGen := int64(-1), int64(-1)
	for {
		c.mu.Lock()
		off, eof, reclaimed := st.Off, st.EOF, st.Reclaimed
		gen := c.generation
		c.mu.Unlock()
		if reclaimed {
			return st, fmt.Errorf("output reclaimed for %s", rid)
		}
		if eof || (endOff >= 0 && off >= endOff) {
			return st, nil
		}
		if off != sentOff || gen != sentGen || st.Hole {
			_ = c.sendCtl(frame.Header{"k": "read", "rid": rid, "stream": stream, "off": off, "max": 4 << 20})
			sentOff, sentGen = off, gen
			c.mu.Lock()
			st.Hole = false
			c.mu.Unlock()
		}
		c.waitFor(ctx, func() bool {
			return st.Off > off || st.EOF || st.Reclaimed || st.Hole || c.generation != gen
		})
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
	}
}

// WriteFile writes data to path: begin, contiguous chunks from have, commit. After a
// reconnect it begins again with the same rid and continues from the returned have.
func (c *Client) WriteFile(ctx context.Context, rid, path string, data []byte) error {
	sum := sha256.Sum256(data)
	w := c.waiter(rid)
	for {
		begin := frame.Header{"k": "fput.begin", "rid": rid, "path": path, "size": len(data), "sha256": hex.EncodeToString(sum[:]), "mode": "0644"}
		if err := c.request(begin); err != nil {
			return err
		}
		h, err := c.waitKind(ctx, w, "fput.r")
		if err != nil {
			return err
		}
		have, _ := h.Int("have")
		if have > int64(len(data)) {
			return errors.New("env reports more bytes than the file holds")
		}
		want := sha256.Sum256(data[:have])
		if h.Str("prefix_sha256") != hex.EncodeToString(want[:]) {
			_ = c.request(frame.Header{"k": "fput.abort", "rid": rid})
			return fmt.Errorf("prefix hash mismatch at %d bytes; aborted, retry with a new rid", have)
		}
		c.mu.Lock()
		hc := c.conn
		gen := c.generation
		c.mu.Unlock()
		for off := have; off < int64(len(data)); {
			n := min(int64(jobs.DataPayload), int64(len(data))-off)
			chunk := frame.MustEncode(frame.Header{"t": "data", "ch": "fput", "rid": rid, "off": off}, data[off:off+n])
			if hc == nil {
				break
			}
			if err := c.sendInner(hc, chunk); err != nil {
				break
			}
			off += n
		}
		c.mu.Lock()
		samePath := c.conn == hc && c.generation == gen && hc != nil
		c.mu.Unlock()
		if !samePath {
			continue // the path changed mid-upload: begin again and continue from have
		}
		if err := c.request(frame.Header{"k": "fput.commit", "rid": rid}); err != nil {
			return err
		}
		done, err := c.waitKind(ctx, w, "fput.done")
		if err != nil {
			return err
		}
		if done.Bool("ok") {
			return nil
		}
		return fmt.Errorf("fput.done: %s %s", done.Str("code"), done.Str("msg"))
	}
}

// ReadFile downloads a file by windows and verifies the whole-file hash before returning.
func (c *Client) ReadFile(ctx context.Context, rid, path string) ([]byte, error) {
	st := c.Stream(rid, "fget")
	const window = 4 << 20
	sentOff, sentGen := int64(-1), int64(-1)
	for {
		c.mu.Lock()
		off, eof, sum, hole := st.Off, st.EOF, st.SHA256, st.Hole
		gen := c.generation
		c.mu.Unlock()
		if eof {
			got := sha256.Sum256(st.Data)
			if sum != "" && hex.EncodeToString(got[:]) != sum {
				c.mu.Lock()
				n, size, off, dropped := len(st.Data), st.Size, st.Off, st.Dropped
				c.mu.Unlock()
				return nil, fmt.Errorf("file hash mismatch: held %d bytes, off %d, file size %d, dropped frames %d", n, off, size, dropped)
			}
			return st.Data, nil
		}
		if off != sentOff || gen != sentGen || hole {
			_ = c.sendCtl(frame.Header{"k": "fget", "rid": rid, "path": path, "off": off, "max": window})
			sentOff, sentGen = off, gen
			c.mu.Lock()
			st.Hole = false
			c.mu.Unlock()
		}
		// One window per request: no new request while the window is filling.
		c.waitFor(ctx, func() bool {
			return st.Off >= off+window || st.EOF || st.Hole || c.generation != gen
		})
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
	}
}

// Online reports whether the env is reachable on the current path.
func (c *Client) Online() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.online
}

// Close stops the client and its reconnects.
func (c *Client) Close() {
	c.mu.Lock()
	c.closed = true
	hc := c.conn
	c.conn = nil
	c.cond.Broadcast()
	c.mu.Unlock()
	if hc != nil {
		hc.Close(websocket.StatusNormalClosure, "done")
	}
}
