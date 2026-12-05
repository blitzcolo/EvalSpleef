package jobs

import (
	"time"

	"evalspleef/envlink/internal/state"
)

// ShimOptions locate the job the shim must run. The lock and status descriptors are
// inherited from env-agent; on Unix they are fd 3 and fd 4.
type ShimOptions struct {
	Store    *state.Store
	Rid      string
	LockFD   uintptr
	StatusFD uintptr
	// RunAs is the account user commands run as (a name or a uid); empty means the shim's own.
	RunAs string
	// Logf receives shim diagnostics; it never carries the job's own output.
	Logf func(format string, args ...any)
}

// RunShim executes one job (protocol.md section 6.3): mark the lock close-on-exec, write the
// start marker before starting the command, log output into head+ring, drain on main exit,
// fsync, write the end record, notify the agent, then keep draining until every writer has
// closed its pipe so background processes survive.
func RunShim(o ShimOptions) int {
	if o.Logf == nil {
		o.Logf = func(string, ...any) {}
	}
	return runShim(o)
}

// shimAfterStart is a test-only hook that runs after the command exists and before output
// is drained. Crash-injection tests stop the shim there.
var shimAfterStart func()

func shimDuration(start time.Time) float64 { return time.Since(start).Seconds() }
