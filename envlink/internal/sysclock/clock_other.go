//go:build !linux && !windows

package sysclock

import "time"

var start = time.Now()

// BootTime falls back to the process monotonic clock on platforms without a suspension-aware
// clock binding; wall-clock jump detection in Detector still catches sleep and clock changes.
func BootTime() time.Duration { return time.Since(start) }
