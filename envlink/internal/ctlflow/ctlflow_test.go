package ctlflow

import (
	"errors"
	"testing"
	"time"

	"evalspleef/envlink/internal/frame"
)

func build(k string) func(int64) []byte {
	return func(seq int64) []byte {
		return frame.MustEncode(frame.Header{"t": "ctl", "seq": seq, "k": k}, nil)
	}
}

func TestReceiverInOrder(t *testing.T) {
	var r Receiver
	if r.Offer(1) != Deliver {
		t.Fatal("first frame must be delivered")
	}
	if r.Offer(1) != DropDuplicate {
		t.Fatal("duplicate must be dropped")
	}
	if r.Offer(3) != DropAhead {
		t.Fatal("a frame past the gap must not be delivered")
	}
	if r.Ack() != 1 {
		t.Fatal("ack must not move past a gap")
	}
	if r.Offer(2) != Deliver || r.Offer(3) != Deliver {
		t.Fatal("after the gap is filled, delivery continues")
	}
	r.Reset()
	if r.Offer(1) != Deliver {
		t.Fatal("reset restarts at seq 1")
	}
}

func TestSenderReplayAndBackwardsAck(t *testing.T) {
	s := NewSender(0)
	for _, k := range []string{"a", "b", "c"} {
		if err := s.Send(build(k)); err != nil {
			t.Fatal(err)
		}
	}
	if len(s.Replay()) != 3 || s.Sent() != 3 {
		t.Fatal("all frames retained")
	}
	released, err := s.Ack(2)
	if err != nil || len(released) != 2 {
		t.Fatalf("ack 2: %v %d", err, len(released))
	}
	if _, err := s.Ack(1); !errors.Is(err, ErrBackwards) {
		t.Fatal("a backwards ack must void the session")
	}
	if _, err := s.Ack(4); !errors.Is(err, ErrBackwards) {
		t.Fatal("an ack beyond what was sent must void the session")
	}
	if len(s.Replay()) != 1 {
		t.Fatal("only the unacked frame remains")
	}
	s.Reset()
	if len(s.Replay()) != 0 || s.Sent() != 0 {
		t.Fatal("reset drops the replay buffer")
	}
}

func TestSenderFullBufferBlocksAndWakesOnAck(t *testing.T) {
	s := NewSender(10)
	if err := s.Send(build("a")); err != nil {
		t.Fatal(err)
	}
	done := make(chan int64, 1)
	go func() {
		err := s.Send(build("b"))
		if err != nil {
			t.Error(err)
		}
		done <- s.Sent()
	}()
	// Negative observation window: a non-blocking Send would complete immediately.
	select {
	case <-done:
		t.Fatal("a second send completed while the replay buffer was full")
	case <-time.After(50 * time.Millisecond):
	}
	if _, err := s.Ack(1); err != nil {
		t.Fatal(err)
	}
	select {
	case seq := <-done:
		if seq != 2 {
			t.Fatalf("seq %d after ack, want 2", seq)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("an ack did not unblock the sender")
	}
}
