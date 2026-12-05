package hop

import "time"

// Liveness holds the parameters of protocol.md section 4.5.
type Liveness struct {
	Idle        time.Duration // silence before a ping
	PongTimeout time.Duration // no byte within this after a ping is one failure
	Failures    int           // consecutive failures that declare the hop dead
}

// DefaultLiveness is the section 8 value set.
var DefaultLiveness = Liveness{Idle: 10 * time.Second, PongTimeout: 5 * time.Second, Failures: 3}

// tracker is the liveness state machine, driven by an injected suspend-aware clock reading.
type tracker struct {
	cfg        Liveness
	lastRecv   time.Duration
	pingSentAt time.Duration
	pinging    bool
	fails      int
	n          int64
}

type tickResult struct {
	ping bool
	n    int64
	dead bool
}

func newTracker(cfg Liveness, now time.Duration) *tracker {
	return &tracker{cfg: cfg, lastRecv: now}
}

func (t *tracker) received(now time.Duration) {
	t.lastRecv = now
	t.pinging = false
	t.fails = 0
}

func (t *tracker) tick(now time.Duration) tickResult {
	if t.pinging {
		if now-t.pingSentAt < t.cfg.PongTimeout {
			return tickResult{}
		}
		t.fails++
		if t.fails >= t.cfg.Failures {
			return tickResult{dead: true}
		}
	} else if now-t.lastRecv < t.cfg.Idle {
		return tickResult{}
	}
	t.pinging = true
	t.pingSentAt = now
	t.n++
	return tickResult{ping: true, n: t.n}
}
