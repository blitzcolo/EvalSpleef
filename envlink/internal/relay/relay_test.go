package relay_test

import (
	"bytes"
	"context"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/coder/websocket"

	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/relay"
	"evalspleef/envlink/internal/relaytest"
)

const wait = 10 * time.Second

type peer struct {
	t      *testing.T
	c      *hop.Conn
	frames chan frame.Frame
}

func connect(t *testing.T, f *relaytest.Fixture, path string, hello frame.Header) *peer {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), wait)
	defer cancel()
	ws, err := f.Dial(ctx, path)
	if err != nil {
		t.Fatal(err)
	}
	p := &peer{t: t, c: hop.New(ws, hop.Options{WriteLimit: 4 << 20}), frames: make(chan frame.Frame, 4096)}
	t.Cleanup(func() { p.c.Close(websocket.StatusNormalClosure, "") })
	if err := p.c.SendFrame(hop.PrioHop, hello, nil); err != nil {
		t.Fatal(err)
	}
	go func() {
		defer close(p.frames)
		for {
			fr, err := p.c.Read(context.Background())
			if err != nil {
				return
			}
			p.frames <- fr
		}
	}()
	return p
}

func (p *peer) next() frame.Frame {
	p.t.Helper()
	select {
	case f, ok := <-p.frames:
		if !ok {
			p.t.Fatal("connection closed while a frame was expected")
		}
		return f
	case <-time.After(wait):
		p.t.Fatal("timed out waiting for a frame")
	}
	return frame.Frame{}
}

func (p *peer) expect(typ string) frame.Frame {
	p.t.Helper()
	f := p.next()
	if f.H.T() != typ {
		p.t.Fatalf("got %v, want t=%s", f.H, typ)
	}
	return f
}

func (p *peer) expectError(code string) {
	p.t.Helper()
	f := p.expect("error")
	if f.H.Str("code") != code {
		p.t.Fatalf("error code %q, want %q (%v)", f.H.Str("code"), code, f.H)
	}
}

func (p *peer) expectClosed() {
	p.t.Helper()
	for {
		select {
		case _, ok := <-p.frames:
			if !ok {
				return
			}
		case <-time.After(wait):
			p.t.Fatal("connection still open")
		}
	}
}

func envHello(f *relaytest.Fixture, envID, inst string, seq int) frame.Header {
	return frame.Header{"t": "hello", "v": 1, "role": "env", "token": f.EnvToken(envID), "env_id": envID, "agent_instance": inst, "conn_seq": seq}
}

func clientHello(f *relaytest.Fixture, inst string, seq int) frame.Header {
	return frame.Header{"t": "hello", "v": 1, "role": "client", "token": f.ClientToken("env-7"), "client_instance": inst, "conn_seq": seq}
}

func inner(s string) []byte {
	return frame.MustEncode(frame.Header{"t": "ack", "ack": 1, "marker": s}, nil)
}

func TestEnvSupersedeAndStale(t *testing.T) {
	f := relaytest.Start(t, relay.Config{})
	a := connect(t, f, "/v1/env", envHello(f, "env-7", "inst-a", 1))
	a.expect("welcome")
	b := connect(t, f, "/v1/env", envHello(f, "env-7", "inst-a", 2))
	b.expect("welcome")
	if k := a.expect("kick"); k.H.Str("reason") != "superseded" {
		t.Fatalf("kick reason %v", k.H)
	}
	a.expectClosed()

	stale := connect(t, f, "/v1/env", envHello(f, "env-7", "inst-a", 2))
	stale.expectError("stale_conn")
	stale.expectClosed()
	older := connect(t, f, "/v1/env", envHello(f, "env-7", "inst-a", 1))
	older.expectError("stale_conn")
}

func TestCloneProbeAnswered(t *testing.T) {
	f := relaytest.Start(t, relay.Config{CloneProbe: 2 * time.Second})
	live := connect(t, f, "/v1/env", envHello(f, "env-7", "inst-a", 1))
	live.expect("welcome")
	clone := connect(t, f, "/v1/env", envHello(f, "env-7", "inst-b", 1))
	clone.expectError("clone_suspected")
	clone.expectClosed()

	c := connect(t, f, "/v1/client", clientHello(f, "cli-1", 1))
	c.expect("welcome")
	_ = c.c.SendFrame(hop.PrioHop, frame.Header{"t": "sub", "env_id": "env-7"}, nil)
	c.expect("subbed")
	_ = c.c.SendFrame(hop.PrioCtl, frame.Header{"t": "fwd", "env_id": "env-7"}, inner("still-a"))
	got := live.expect("fwd")
	if !bytes.Equal(got.Payload, inner("still-a")) {
		t.Fatal("the live instance must keep the env after a clone was rejected")
	}
}

func TestCloneProbeSilentOldIsReplaced(t *testing.T) {
	f := relaytest.Start(t, relay.Config{CloneProbe: 300 * time.Millisecond})
	ctx, cancel := context.WithTimeout(context.Background(), wait)
	defer cancel()
	ws, err := f.Dial(ctx, "/v1/env")
	if err != nil {
		t.Fatal(err)
	}
	defer ws.CloseNow()
	if err := ws.Write(ctx, websocket.MessageBinary, frame.MustEncode(envHello(f, "env-7", "inst-a", 1), nil)); err != nil {
		t.Fatal(err)
	}
	_, b, err := ws.Read(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if w, _ := frame.Decode(b); w.H.T() != "welcome" {
		t.Fatalf("got %v", w.H)
	}
	// The old connection now reads nothing, so it cannot answer the probe.
	repl := connect(t, f, "/v1/env", envHello(f, "env-7", "inst-b", 1))
	repl.expect("welcome")
	for {
		_, b, err := ws.Read(ctx)
		if err != nil {
			break
		}
		if fr, _ := frame.Decode(b); fr.H.T() == "kick" {
			continue
		}
	}
}

func TestSubscriptionFencing(t *testing.T) {
	f := relaytest.Start(t, relay.Config{})
	e := connect(t, f, "/v1/env", envHello(f, "env-7", "inst-a", 1))
	e.expect("welcome")
	c1 := connect(t, f, "/v1/client", clientHello(f, "cli-1", 1))
	c1.expect("welcome")
	c2 := connect(t, f, "/v1/client", clientHello(f, "cli-2", 1))
	c2.expect("welcome")
	_ = c1.c.SendFrame(hop.PrioHop, frame.Header{"t": "sub", "env_id": "env-7", "session_id": "s-1", "epoch": 1}, nil)
	s1 := c1.expect("subbed").H.Str("sub_id")
	_ = c2.c.SendFrame(hop.PrioHop, frame.Header{"t": "sub", "env_id": "env-7", "session_id": "s-1", "epoch": 1}, nil)
	s2 := c2.expect("subbed").H.Str("sub_id")
	if s1 == s2 {
		t.Fatal("subscriptions share an id")
	}

	_ = c1.c.SendFrame(hop.PrioCtl, frame.Header{"t": "fwd", "env_id": "env-7"}, inner("from-1"))
	g := e.expect("fwd")
	if g.H.Str("sub_id") != s1 || g.H.Str("client_instance") != "cli-1" || !bytes.Equal(g.Payload, inner("from-1")) {
		t.Fatalf("C->E envelope %v", g.H)
	}
	_ = c2.c.SendFrame(hop.PrioCtl, frame.Header{"t": "fwd", "env_id": "env-7"}, inner("from-2"))
	if g := e.expect("fwd"); g.H.Str("sub_id") != s2 || g.H.Str("client_instance") != "cli-2" {
		t.Fatalf("C->E envelope %v", g.H)
	}

	// E->C goes only to the named subscription. The env connection is read in order, so if
	// c2 saw anything of s1's traffic it would arrive before its own marker.
	for i := range 5 {
		_ = e.c.SendFrame(hop.PrioCtl, frame.Header{"t": "fwd", "sub_id": s1}, inner(fmt.Sprint("to-1-", i)))
	}
	_ = e.c.SendFrame(hop.PrioCtl, frame.Header{"t": "fwd", "sub_id": s2}, inner("to-2"))
	for i := range 5 {
		g := c1.expect("fwd")
		if g.H.Str("env_id") != "env-7" || !bytes.Equal(g.Payload, inner(fmt.Sprint("to-1-", i))) {
			t.Fatalf("c1 got %v %q", g.H, g.Payload)
		}
	}
	if g := c2.expect("fwd"); !bytes.Equal(g.Payload, inner("to-2")) {
		t.Fatalf("frame crossed subscriptions: c2 got %q before its own frame", g.Payload)
	}

	_ = e.c.SendFrame(hop.PrioHop, frame.Header{"t": "activate", "sub_id": s1}, nil)
	u := c2.expect("unsub")
	if u.H.Str("reason") != "fenced" || u.H.Str("env_id") != "env-7" {
		t.Fatalf("fence %v", u.H)
	}
	_ = c2.c.SendFrame(hop.PrioCtl, frame.Header{"t": "fwd", "env_id": "env-7"}, inner("late"))
	c2.expectError("forbidden")
	_ = c1.c.SendFrame(hop.PrioCtl, frame.Header{"t": "fwd", "env_id": "env-7"}, inner("after"))
	if g := e.expect("fwd"); !bytes.Equal(g.Payload, inner("after")) {
		t.Fatalf("active subscription lost after fencing: %q", g.Payload)
	}
}

func TestPresenceAndClientSupersede(t *testing.T) {
	f := relaytest.Start(t, relay.Config{})
	c := connect(t, f, "/v1/client", clientHello(f, "cli-1", 1))
	c.expect("welcome")
	_ = c.c.SendFrame(hop.PrioHop, frame.Header{"t": "sub", "env_id": "env-7"}, nil)
	if s := c.expect("subbed"); s.H.Bool("env_online") {
		t.Fatal("env reported online before it registered")
	}
	_ = c.c.SendFrame(hop.PrioCtl, frame.Header{"t": "fwd", "env_id": "env-7"}, inner("x"))
	c.expectError("env_offline")

	e := connect(t, f, "/v1/env", envHello(f, "env-7", "inst-a", 1))
	e.expect("welcome")
	if p := c.expect("peer"); !p.H.Bool("online") {
		t.Fatalf("peer %v", p.H)
	}

	c2 := connect(t, f, "/v1/client", clientHello(f, "cli-1", 2))
	c2.expect("welcome")
	c.expect("kick")
	if p := e.expect("peer"); p.H.Bool("online") {
		t.Fatalf("env must learn the superseded subscription is gone: %v", p.H)
	}
	stale := connect(t, f, "/v1/client", clientHello(f, "cli-1", 2))
	stale.expectError("stale_conn")

	_ = c2.c.SendFrame(hop.PrioHop, frame.Header{"t": "sub", "env_id": "env-7"}, nil)
	c2.expect("subbed")
	e.c.Close(websocket.StatusNormalClosure, "")
	if p := c2.expect("peer"); p.H.Bool("online") {
		t.Fatalf("peer %v", p.H)
	}
}

func TestHopErrors(t *testing.T) {
	f := relaytest.Start(t, relay.Config{})
	wrong := connect(t, f, "/v1/env", frame.Header{"t": "hello", "v": 1, "role": "env", "token": f.EnvToken("env-8"), "env_id": "env-7", "agent_instance": "a", "conn_seq": 1})
	wrong.expectError("forbidden")
	v2 := connect(t, f, "/v1/env", frame.Header{"t": "hello", "v": 2, "role": "env"})
	v2.expectError("version")
	bad := connect(t, f, "/v1/env", frame.Header{"t": "hello", "v": 1, "role": "env", "token": "x.y", "env_id": "env-7", "agent_instance": "a", "conn_seq": 1})
	bad.expectError("auth")
	c := connect(t, f, "/v1/client", frame.Header{"t": "hello", "v": 1, "role": "client", "token": f.ClientToken("env-9"), "client_instance": "c", "conn_seq": 1})
	c.expect("welcome")
	_ = c.c.SendFrame(hop.PrioHop, frame.Header{"t": "sub", "env_id": "env-7"}, nil)
	c.expectError("forbidden")
	_ = c.c.SendFrame(hop.PrioHop, frame.Header{"t": "bogus"}, nil)
	c.expectError("unknown_type")
	c.expectClosed()

	ctx, cancel := context.WithTimeout(context.Background(), wait)
	defer cancel()
	ws, err := f.Dial(ctx, "/v1/client")
	if err != nil {
		t.Fatal(err)
	}
	_ = ws.Write(ctx, websocket.MessageText, []byte("hello"))
	_, _, err = ws.Read(ctx)
	if websocket.CloseStatus(err) != websocket.StatusUnsupportedData {
		t.Fatalf("text message must close with 1003, got %v", err)
	}
}

func TestBackPressureStopsSource(t *testing.T) {
	blocked := make(chan struct{}, 1)
	const limit = 64 << 10
	f := relaytest.Start(t, relay.Config{
		Hop: hop.Options{WriteLimit: limit},
		OnBlocked: func() {
			select {
			case blocked <- struct{}{}:
			default:
			}
		},
	})
	e := connect(t, f, "/v1/env", envHello(f, "env-7", "inst-a", 1))
	e.expect("welcome")

	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	ws, err := f.Dial(ctx, "/v1/client")
	if err != nil {
		t.Fatal(err)
	}
	defer ws.CloseNow()
	ws.SetReadLimit(frame.MaxFrame)
	readFrame := func() frame.Frame {
		_, b, err := ws.Read(ctx)
		if err != nil {
			t.Fatal(err)
		}
		fr, err := frame.Decode(b)
		if err != nil {
			t.Fatal(err)
		}
		return fr
	}
	_ = ws.Write(ctx, websocket.MessageBinary, frame.MustEncode(clientHello(f, "cli-1", 1), nil))
	readFrame()
	_ = ws.Write(ctx, websocket.MessageBinary, frame.MustEncode(frame.Header{"t": "sub", "env_id": "env-7"}, nil))
	subID := readFrame().H.Str("sub_id")

	// The client stops reading. The env pushes far more than the relay buffer plus the
	// kernel socket buffers can hold.
	const n = 1500
	pad := []byte(strings.Repeat("p", 30000))
	go func() {
		for i := range n {
			payload := frame.MustEncode(frame.Header{"t": "data", "i": i}, pad)
			if err := e.c.SendWait(ctx, hop.PrioCtl, frame.MustEncode(frame.Header{"t": "fwd", "sub_id": subID}, payload), nil); err != nil {
				return
			}
		}
	}()
	select {
	case <-blocked:
	case <-time.After(30 * time.Second):
		t.Fatal("relay never paused its reader for a slow destination")
	}
	for i := range n {
		fr := readFrame()
		in, err := frame.Decode(fr.Payload)
		if err != nil {
			t.Fatal(err)
		}
		if got, _ := in.H.Int("i"); got != int64(i) {
			t.Fatalf("frame %d arrived as %d: back-pressure must not drop or reorder", i, got)
		}
	}
}
