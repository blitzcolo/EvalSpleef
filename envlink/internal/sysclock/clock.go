package sysclock

import "time"

// Detector notices wall-clock jumps and resume from sleep by comparing the wall clock with a
// suspension-aware clock. The endpoint reconnects at once when one fires (section 4.5).
type Detector struct {
	wall      time.Time
	boot      time.Duration
	Threshold time.Duration
	primed    bool
}

// Check returns true on the first call after a jump. On the first call it only primes.
func (d *Detector) Check(wall time.Time, boot time.Duration) bool {
	if d.Threshold == 0 {
		d.Threshold = 2 * time.Second
	}
	if !d.primed {
		d.primed = true
		d.wall, d.boot = wall, boot
		return false
	}
	dWall := wall.Sub(d.wall)
	dBoot := boot - d.boot
	d.wall, d.boot = wall, boot
	drift := dWall - dBoot
	if drift < 0 {
		drift = -drift
	}
	return drift > d.Threshold
}

// LowerBound is the trusted lower bound of wall-clock time of section 3.3: the endpoint
// token's iat plus the elapsed boot-time clock since the token was read. It only rises.
type LowerBound struct {
	clock  func() time.Duration
	iat    int64
	readAt time.Duration
}

// NewLowerBound anchors the bound at a token's iat read now.
func NewLowerBound(iat int64, clock func() time.Duration) *LowerBound {
	if clock == nil {
		clock = BootTime
	}
	return &LowerBound{clock: clock, iat: iat, readAt: clock()}
}

// Observe raises the bound to a newer token's iat; an older token changes nothing.
func (b *LowerBound) Observe(iat int64) {
	now := b.clock()
	candidate := time.Unix(iat, 0)
	if candidate.After(b.Now()) {
		b.iat, b.readAt = iat, now
	}
}

// Now returns the current lower bound.
func (b *LowerBound) Now() time.Time {
	return time.Unix(b.iat, 0).Add(b.clock() - b.readAt)
}
