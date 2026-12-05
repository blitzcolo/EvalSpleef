package hop

import (
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/coder/websocket"
)

func TestWidenStretchesThePongWindowAfterALivenessDeath(t *testing.T) {
	var w Widen
	base := DefaultLiveness
	if got := w.For("env/a", base).PongTimeout; got != 5*time.Second {
		t.Fatalf("fresh peer: %s", got)
	}
	w.Ended("env/a", ErrDead)
	if got := w.For("env/a", base).PongTimeout; got != 20*time.Second {
		t.Fatalf("after one death: %s", got)
	}
	if got := w.For("env/b", base).PongTimeout; got != 5*time.Second {
		t.Fatalf("another peer was widened: %s", got)
	}
	w.Ended("env/a", ErrDead)
	w.Ended("env/a", ErrDead)
	if got := w.For("env/a", base).PongTimeout; got != MaxPongTimeout {
		t.Fatalf("capped window: %s", got)
	}
	w.Ended("env/a", errors.New("hop: closed locally"))
	if got := w.For("env/a", base).PongTimeout; got != 5*time.Second {
		t.Fatalf("a hop that ended otherwise keeps the widened window: %s", got)
	}
}

func TestWidenCountsThePeersLivenessVerdict(t *testing.T) {
	var w Widen
	peerClose := fmt.Errorf("failed to get reader: %w", websocket.CloseError{Code: websocket.StatusGoingAway, Reason: "dead"})
	w.Ended("relay", peerClose)
	if got := w.For("relay", DefaultLiveness).PongTimeout; got != 20*time.Second {
		t.Fatalf("a hop the peer declared dead did not widen: %s", got)
	}
	w.Ended("relay", fmt.Errorf("x: %w", websocket.CloseError{Code: websocket.StatusGoingAway, Reason: "reconnect"}))
	if got := w.For("relay", DefaultLiveness).PongTimeout; got != 5*time.Second {
		t.Fatalf("an ordinary peer close kept the widened window: %s", got)
	}
}
