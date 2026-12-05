// Package hop is one endpoint-to-relay WebSocket link: frame I/O, ping/pong liveness
// (protocol.md section 4.5) and a prioritised user-space write queue with back-pressure.
package hop

import (
	"context"
	"errors"
	"fmt"
	"io"
	"sync"
	"sync/atomic"
	"time"

	"github.com/coder/websocket"

	"evalspleef/envlink/internal/frame"
)

// Prio orders queued frames; lower values are written first.
type Prio int

const (
	PrioHop    Prio = iota // ping, pong, hop control
	PrioCtl                // end-to-end control frames
	PrioOutput             // job output
	PrioFile               // file data
	numPrio
)

// Clock reads a monotonic clock that keeps counting across suspension.
type Clock func() time.Duration

// ErrClosed is returned once the connection is closed.
var ErrClosed = errors.New("hop: closed")

// Options configures a Conn.
type Options struct {
	Liveness   Liveness
	Clock      Clock
	TickEvery  time.Duration // how often liveness is evaluated
	WriteLimit int           // queued bytes above which SendWait blocks
}

func (o *Options) fill() {
	if o.Liveness == (Liveness{}) {
		o.Liveness = DefaultLiveness
	}
	if o.Clock == nil {
		start := time.Now()
		o.Clock = func() time.Duration { return time.Since(start) }
	}
	if o.TickEvery == 0 {
		o.TickEvery = time.Second
	}
	if o.WriteLimit == 0 {
		o.WriteLimit = 1 << 20
	}
}

// Conn wraps one WebSocket. Exactly one goroutine calls Read.
type Conn struct {
	ws   *websocket.Conn
	opts Options

	mu       sync.Mutex
	cond     *sync.Cond
	queues   [numPrio][][]byte
	queued   int
	closed   bool
	closeErr error
	recvCh   chan struct{} // closed and replaced on every received message

	done     chan struct{}
	tr       *tracker
	trMu     sync.Mutex
	received atomic.Int64
}

// New starts the writer and liveness goroutines for ws.
func New(ws *websocket.Conn, opts Options) *Conn {
	opts.fill()
	ws.SetReadLimit(frame.MaxFrame)
	c := &Conn{ws: ws, opts: opts, done: make(chan struct{}), recvCh: make(chan struct{})}
	c.cond = sync.NewCond(&c.mu)
	c.tr = newTracker(opts.Liveness, opts.Clock())
	go c.writeLoop()
	go c.liveLoop()
	return c
}

// SetLiveness replaces the liveness parameters, for a relay that learns who the peer is from
// its hello.
func (c *Conn) SetLiveness(l Liveness) {
	c.trMu.Lock()
	c.tr.cfg = l
	c.trMu.Unlock()
}

// Done is closed when the connection ends.
func (c *Conn) Done() <-chan struct{} { return c.done }

// Err returns why the connection ended.
func (c *Conn) Err() error {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.closeErr
}

// Queued returns the bytes waiting in the write queue.
func (c *Conn) Queued() int {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.queued
}

// Send queues b without waiting for space. Used for hop and control frames.
func (c *Conn) Send(p Prio, b []byte) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed {
		return ErrClosed
	}
	c.queues[p] = append(c.queues[p], b)
	c.queued += len(b)
	c.cond.Broadcast()
	return nil
}

// SendWait queues b once the queue is below the write limit, blocking until then. onBlock,
// when non-nil, is called once if the call has to wait.
func (c *Conn) SendWait(ctx context.Context, p Prio, b []byte, onBlock func()) error {
	stop := context.AfterFunc(ctx, func() {
		c.mu.Lock()
		c.cond.Broadcast()
		c.mu.Unlock()
	})
	defer stop()
	c.mu.Lock()
	defer c.mu.Unlock()
	for !c.closed && c.queued >= c.opts.WriteLimit && ctx.Err() == nil {
		if onBlock != nil {
			onBlock()
			onBlock = nil
		}
		c.cond.Wait()
	}
	if c.closed {
		return ErrClosed
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	c.queues[p] = append(c.queues[p], b)
	c.queued += len(b)
	c.cond.Broadcast()
	return nil
}

// SendFrame encodes and queues a frame without waiting.
func (c *Conn) SendFrame(p Prio, h frame.Header, payload []byte) error {
	b, err := frame.Encode(h, payload)
	if err != nil {
		return err
	}
	return c.Send(p, b)
}

func (c *Conn) next() ([]byte, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for {
		if c.closed {
			return nil, false
		}
		for p := range c.queues {
			if q := c.queues[p]; len(q) > 0 {
				b := q[0]
				q[0] = nil
				c.queues[p] = q[1:]
				return b, true
			}
		}
		c.cond.Wait()
	}
}

func (c *Conn) dequeued(n int) {
	c.mu.Lock()
	c.queued -= n
	c.cond.Broadcast()
	c.mu.Unlock()
}

func (c *Conn) writeLoop() {
	for {
		b, ok := c.next()
		if !ok {
			return
		}
		// No deadline: on a slow path one frame can take longer than any fixed bound to write.
		// A dead peer is found by liveness, whose close unblocks this write.
		err := c.ws.Write(context.Background(), websocket.MessageBinary, b)
		c.dequeued(len(b))
		if err != nil {
			c.fail(fmt.Errorf("hop: write: %w", err), websocket.StatusGoingAway, "write failed")
			return
		}
	}
}

func (c *Conn) liveLoop() {
	t := time.NewTicker(c.opts.TickEvery)
	defer t.Stop()
	for {
		select {
		case <-c.done:
			return
		case <-t.C:
			c.trMu.Lock()
			r := c.tr.tick(c.opts.Clock())
			c.trMu.Unlock()
			if r.dead {
				c.fail(ErrDead, websocket.StatusGoingAway, "dead")
				return
			}
			if r.ping {
				_ = c.SendFrame(PrioHop, frame.Header{"t": "ping", "n": r.n}, nil)
			}
		}
	}
}

// readMessage is websocket.Conn.Read with liveness fed per chunk: on a slow path a 32 KB frame
// takes longer to arrive than the pong window, and every byte of it is a sign of life (spec 4.5).
func (c *Conn) readMessage(ctx context.Context) (websocket.MessageType, []byte, error) {
	typ, r, err := c.ws.Reader(ctx)
	if err != nil {
		return 0, nil, err
	}
	var b []byte
	chunk := make([]byte, 4096)
	for {
		n, err := r.Read(chunk)
		if n > 0 {
			b = append(b, chunk[:n]...)
			c.trMu.Lock()
			c.tr.received(c.opts.Clock())
			c.trMu.Unlock()
		}
		if errors.Is(err, io.EOF) {
			return typ, b, nil
		}
		if err != nil {
			return 0, nil, err
		}
	}
}

func (c *Conn) noteReceived() {
	c.received.Add(1)
	c.trMu.Lock()
	c.tr.received(c.opts.Clock())
	c.trMu.Unlock()
	c.mu.Lock()
	close(c.recvCh)
	c.recvCh = make(chan struct{})
	c.mu.Unlock()
}

// Probe sends a ping and reports whether any message arrives within timeout.
func (c *Conn) Probe(timeout time.Duration) bool {
	c.mu.Lock()
	ch := c.recvCh
	c.mu.Unlock()
	if err := c.SendFrame(PrioHop, frame.Header{"t": "ping", "n": 0}, nil); err != nil {
		return false
	}
	t := time.NewTimer(timeout)
	defer t.Stop()
	select {
	case <-ch:
		return true
	case <-c.done:
		return false
	case <-t.C:
		return false
	}
}

// ReadError carries the close code a read failure maps to.
type ReadError struct {
	Code   string // hop error code to report, empty when the socket is just gone
	Status websocket.StatusCode
	Err    error
}

func (e *ReadError) Error() string { return fmt.Sprintf("hop: read: %s: %v", e.Code, e.Err) }
func (e *ReadError) Unwrap() error { return e.Err }

// Read returns the next frame that is not a ping or pong. Pings are answered here.
func (c *Conn) Read(ctx context.Context) (frame.Frame, error) {
	for {
		typ, b, err := c.readMessage(ctx)
		if err != nil {
			code := ""
			if errors.Is(err, websocket.ErrMessageTooBig) {
				code = "frame_too_large"
			}
			c.fail(err, websocket.StatusGoingAway, "read failed")
			status := websocket.StatusGoingAway
			if code == "frame_too_large" {
				status = websocket.StatusMessageTooBig
			}
			return frame.Frame{}, &ReadError{Code: code, Status: status, Err: err}
		}
		c.noteReceived()
		if typ != websocket.MessageBinary {
			c.fail(errors.New("hop: text message"), websocket.StatusUnsupportedData, "text message")
			return frame.Frame{}, &ReadError{Code: "bad_frame", Status: websocket.StatusUnsupportedData, Err: errors.New("text message")}
		}
		f, err := frame.Decode(b)
		if err != nil {
			code := "bad_frame"
			if errors.Is(err, frame.ErrTooLarge) {
				code = "frame_too_large"
			}
			return frame.Frame{}, &ReadError{Code: code, Status: websocket.StatusProtocolError, Err: err}
		}
		switch f.H.T() {
		case "ping":
			n, _ := f.H.Int("n")
			_ = c.SendFrame(PrioHop, frame.Header{"t": "pong", "n": n}, nil)
		case "pong":
		default:
			return f, nil
		}
	}
}

// Received returns how many messages were read; tests use it to observe progress.
func (c *Conn) Received() int64 { return c.received.Load() }

// CloseAfterFlush sends the queued frames, then closes with status and reason.
func (c *Conn) CloseAfterFlush(status websocket.StatusCode, reason string, wait time.Duration) {
	deadline := time.NewTimer(wait)
	defer deadline.Stop()
	flushed := make(chan struct{})
	go func() {
		c.mu.Lock()
		for c.queued > 0 && !c.closed {
			c.cond.Wait()
		}
		c.mu.Unlock()
		close(flushed)
	}()
	select {
	case <-flushed:
	case <-deadline.C:
	}
	c.fail(errors.New("hop: closed locally"), status, reason)
}

// Close ends the connection with status and reason.
func (c *Conn) Close(status websocket.StatusCode, reason string) {
	c.fail(errors.New("hop: closed locally"), status, reason)
}

func (c *Conn) fail(err error, status websocket.StatusCode, reason string) {
	c.mu.Lock()
	if c.closed {
		c.mu.Unlock()
		return
	}
	c.closed = true
	c.closeErr = err
	c.cond.Broadcast()
	c.mu.Unlock()
	close(c.done)
	go func() {
		_ = c.ws.Close(status, reason)
		_ = c.ws.CloseNow()
	}()
}
