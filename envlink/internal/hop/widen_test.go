package hop

import (
	"errors"
	"testing"
	"time"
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
