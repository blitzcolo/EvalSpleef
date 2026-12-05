package sysclock

import (
	"testing"
	"time"
)

func TestDetector(t *testing.T) {
	var d Detector
	wall := time.Unix(1000, 0)
	boot := 100 * time.Second
	if d.Check(wall, boot) {
		t.Fatal("the first call only primes")
	}
	wall, boot = wall.Add(time.Second), boot+time.Second
	if d.Check(wall, boot) {
		t.Fatal("normal progress is not a jump")
	}
	// The machine was suspended for an hour: the wall clock moved, the boot clock did not.
	if !d.Check(wall.Add(time.Hour), boot+time.Second) {
		t.Fatal("a suspend must be detected")
	}
	// The wall clock was set ten years ahead.
	if !d.Check(wall.Add(10*365*24*time.Hour), boot+2*time.Second) {
		t.Fatal("a wall-clock jump must be detected")
	}
}

func TestLowerBoundOnlyRises(t *testing.T) {
	now := 100 * time.Second
	clock := func() time.Duration { return now }
	iat := int64(1700000000)
	lb := NewLowerBound(iat, clock)
	if got := lb.Now().Unix(); got != iat {
		t.Fatalf("bound %d", got)
	}
	now += time.Hour
	if got := lb.Now().Unix(); got != iat+3600 {
		t.Fatalf("bound must advance with the boot clock: %d", got)
	}
	lb.Observe(iat - 1000) // an older token never lowers the bound
	if got := lb.Now().Unix(); got != iat+3600 {
		t.Fatalf("bound went backwards: %d", got)
	}
	lb.Observe(iat + 100000)
	if got := lb.Now().Unix(); got < iat+100000 {
		t.Fatalf("a newer token raises the bound: %d", got)
	}
}
