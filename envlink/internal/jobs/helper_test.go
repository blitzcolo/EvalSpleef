package jobs

import (
	"fmt"
	"os"
	"path/filepath"
	"testing"

	"evalspleef/envlink/internal/state"
)

// testHelpers are commands a job can run as "<test binary> helper <name> args...": small,
// controllable stand-ins for user programs (Windows tests register theirs).
var testHelpers = map[string]func(args []string) int{}

// TestMain lets the test binary act as the shim: Manager.launch runs "<binary> shim --state
// ... --rid ..." with the job lock and the status pipe inherited, exactly as the real
// env-agent does.
func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == "shim" {
		os.Exit(shimHelper(os.Args[2:]))
	}
	if len(os.Args) > 2 && os.Args[1] == "helper" {
		os.Exit(testHelpers[os.Args[2]](os.Args[3:]))
	}
	os.Exit(m.Run())
}

func shimHelper(args []string) int {
	o, dir, err := ParseShimArgs(args)
	if err != nil {
		return 64
	}
	st, err := state.OpenExisting(dir)
	if err != nil {
		return 70
	}
	if _, err := os.Stat(filepath.Join(st.Meta, "test-pause-after-start")); err == nil {
		shimAfterStart = func() {
			_ = os.WriteFile(filepath.Join(st.Meta, "test-paused"), []byte("1"), 0o600)
			// Block on a pipe nobody writes: the runtime would flag a bare select{} as a
			// deadlock, and the test kills the shim here anyway.
			r, _, _ := os.Pipe()
			_, _ = r.Read(make([]byte, 1))
		}
	}
	o.Store = st
	o.Logf = func(format string, args ...any) {
		_, _ = fmt.Fprintf(os.Stderr, "shim: "+format+"\n", args...)
	}
	return RunShim(o)
}
