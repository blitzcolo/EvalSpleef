package relay

import (
	"sync"
	"time"
)

// errLimiter is a token bucket for error frames sent to one connection, so a misbehaving
// peer cannot turn the relay into an error amplifier.
type errLimiter struct {
	mu     sync.Mutex
	tokens float64
	last   time.Time
	denied bool
}

const (
	errBurst = 10
	errRate  = 2.0 // per second
)

func newErrLimiter() *errLimiter { return &errLimiter{tokens: errBurst} }

func (l *errLimiter) allow(now time.Time) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	if !l.last.IsZero() {
		l.tokens = min(errBurst, l.tokens+now.Sub(l.last).Seconds()*errRate)
	}
	l.last = now
	if l.tokens >= 1 {
		l.tokens--
		l.denied = false
		return true
	}
	return false
}

// firstDenied reports true once per run of denials, so the peer learns once that errors
// are being suppressed.
func (l *errLimiter) firstDenied() bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.denied {
		return false
	}
	l.denied = true
	return true
}
