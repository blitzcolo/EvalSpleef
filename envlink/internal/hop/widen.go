package hop

import (
	"errors"
	"sync"
	"time"
)

// ErrDead ends a hop whose peer stayed silent through every pong window.
var ErrDead = errors.New("hop: peer silent, declared dead")

// MaxPongTimeout caps how far Widen stretches the pong window.
const MaxPongTimeout = 40 * time.Second

// Widen remembers, per peer, how long the next hop waits for a pong. On a lossy path TCP
// retransmission backoff keeps a live peer silent far longer than the default window, so a
// hop declared dead by liveness makes the next hop to the same peer wait four times longer, up
// to MaxPongTimeout. A hop that ends any other way returns the peer to the base window.
type Widen struct {
	mu     sync.Mutex
	factor map[string]time.Duration
}

// For returns base (DefaultLiveness when zero) with the pong window widened for peer.
func (w *Widen) For(peer string, base Liveness) Liveness {
	if base == (Liveness{}) {
		base = DefaultLiveness
	}
	w.mu.Lock()
	f, ok := w.factor[peer]
	w.mu.Unlock()
	if ok {
		base.PongTimeout = max(base.PongTimeout, min(f*base.PongTimeout, MaxPongTimeout))
	}
	return base
}

// Ended records how the hop to peer ended.
func (w *Widen) Ended(peer string, err error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if !errors.Is(err, ErrDead) {
		delete(w.factor, peer)
		return
	}
	if w.factor == nil {
		w.factor = map[string]time.Duration{}
	}
	f, ok := w.factor[peer]
	if !ok {
		f = 1
	}
	w.factor[peer] = min(4*f, 64)
}
