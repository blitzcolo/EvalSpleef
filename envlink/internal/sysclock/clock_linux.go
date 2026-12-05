//go:build linux

// Package sysclock provides clocks that count suspension and the trusted lower bound of
// wall-clock time (protocol.md sections 3.3 and 4.5).
package sysclock

import (
	"time"

	"golang.org/x/sys/unix"
)

// BootTime reads CLOCK_BOOTTIME, which keeps counting while the machine is suspended.
func BootTime() time.Duration {
	var ts unix.Timespec
	if err := unix.ClockGettime(unix.CLOCK_BOOTTIME, &ts); err != nil {
		return time.Duration(0)
	}
	return time.Duration(ts.Sec)*time.Second + time.Duration(ts.Nsec)
}
