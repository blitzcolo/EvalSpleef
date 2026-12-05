package hop

import (
	"testing"
	"time"
)

func TestLivenessTracker(t *testing.T) {
	cfg := Liveness{Idle: 10 * time.Second, PongTimeout: 5 * time.Second, Failures: 3}
	tr := newTracker(cfg, 0)
	if r := tr.tick(5 * time.Second); r.ping || r.dead {
		t.Fatal("no ping before the idle interval")
	}
	r := tr.tick(10 * time.Second)
	if !r.ping || r.n != 1 {
		t.Fatal("idle for 10 s must ping")
	}
	// A byte arrives; the failure count resets and the next ping is 10 s later.
	tr.received(12 * time.Second)
	if r := tr.tick(20 * time.Second); r.ping || r.dead {
		t.Fatal("received bytes count as life")
	}
	r = tr.tick(22 * time.Second)
	if !r.ping || r.n != 2 {
		t.Fatal("idle again after 10 s")
	}
	if r := tr.tick(23 * time.Second); r.ping || r.dead {
		t.Fatal("no new ping before the pong timeout")
	}
	r = tr.tick(27 * time.Second)
	if !r.ping || r.dead {
		t.Fatal("one failure is not death")
	}
	tr.tick(32 * time.Second) // second failure, third ping
	r = tr.tick(37 * time.Second)
	if !r.dead {
		t.Fatal("three consecutive failures must declare the hop dead")
	}
}
