// Package ctlflow implements the sequenced control plane of protocol.md section 5.3: an
// in-memory replay buffer per direction, cumulative acknowledgements and strict in-order
// delivery with duplicates and past-a-gap frames dropped.
package ctlflow

import (
	"errors"
	"sync"
)

// ReplayLimit is the in-memory replay buffer size per direction (8 MiB).
const ReplayLimit = 8 << 20

// ErrBackwards is a peer claiming more than was sent, or an ack moving backwards; both void
// the session (sections 5.2, 5.3).
var ErrBackwards = errors.New("ctlflow: peer ack moved backwards")

// Sender keeps unacknowledged control frames in order. A full buffer blocks Send.
type Sender struct {
	mu     sync.Mutex
	cond   *sync.Cond
	limit  int
	seq    int64 // highest seq assigned
	acked  int64 // highest seq the peer acknowledged
	frames [][]byte
	bytes  int
	closed bool
}

// NewSender starts a flow at seq 1 with the given replay buffer limit.
func NewSender(limit int) *Sender {
	if limit <= 0 {
		limit = ReplayLimit
	}
	s := &Sender{limit: limit}
	s.cond = sync.NewCond(&s.mu)
	return s
}

// Send assigns the next seq, encodes with build and retains the frame until acked. It
// blocks while the replay buffer holds more than the limit, which is the control plane's
// back-pressure (section 5.1).
func (s *Sender) Send(build func(seq int64) []byte) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	for !s.closed && s.bytes >= s.limit {
		s.cond.Wait()
	}
	if s.closed {
		return errors.New("ctlflow: sender closed")
	}
	s.seq++
	b := build(s.seq)
	s.frames = append(s.frames, b)
	s.bytes += len(b)
	return nil
}

// Ack processes a cumulative ack and returns the frames it released, in order.
func (s *Sender) Ack(ack int64) ([][]byte, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if ack > s.seq || ack < s.acked {
		return nil, ErrBackwards
	}
	var released [][]byte
	for len(s.frames) > 0 && s.acked < ack {
		released = append(released, s.frames[0])
		s.bytes -= len(s.frames[0])
		s.frames = s.frames[1:]
		s.acked++
	}
	s.cond.Broadcast()
	return released, nil
}

// Replay returns the unacknowledged frames in order and whether there were any.
func (s *Sender) Replay() [][]byte {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([][]byte(nil), s.frames...)
}

// Sent returns the highest seq assigned.
func (s *Sender) Sent() int64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.seq
}

// Reset restarts the flow at seq 1 and drops every retained frame (control-flow reset).
func (s *Sender) Reset() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.seq, s.acked, s.bytes = 0, 0, 0
	s.frames = nil
	s.cond.Broadcast()
}

// Close unblocks Send permanently.
func (s *Sender) Close() {
	s.mu.Lock()
	s.closed = true
	s.cond.Broadcast()
	s.mu.Unlock()
}

// Delivery says what the receiver did with a frame.
type Delivery int

const (
	// Deliver means the frame must be handed to the application, in order.
	Deliver Delivery = iota
	// DropDuplicate is a frame at or below the cumulative ack.
	DropDuplicate
	// DropAhead is a frame beyond a gap; the sender replays it after a handshake.
	DropAhead
)

// Receiver delivers strictly in seq order.
type Receiver struct {
	recv int64
}

// Offer classifies seq; when it returns Deliver, recv becomes seq.
func (r *Receiver) Offer(seq int64) Delivery {
	if seq <= r.recv {
		return DropDuplicate
	}
	if seq != r.recv+1 {
		return DropAhead
	}
	r.recv = seq
	return Deliver
}

// Ack returns the cumulative ack to advertise.
func (r *Receiver) Ack() int64 { return r.recv }

// Reset restarts delivery at seq 1.
func (r *Receiver) Reset() { r.recv = 0 }
