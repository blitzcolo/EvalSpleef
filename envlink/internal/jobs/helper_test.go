//go:build !windows

package jobs

import (
	"flag"
	"os"
	"path/filepath"
	"testing"

	"evalspleef/envlink/internal/state"
)

// TestMain lets the test binary act as the shim: Manager.launch runs "<binary> shim --state
// ... --rid ..." with the job lock on fd 3 and the status pipe on fd 4, exactly as the real
// env-agent does.
func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == "shim" {
		os.Exit(shimHelper(os.Args[2:]))
	}
	os.Exit(m.Run())
}

func shimHelper(args []string) int {
	fs := flag.NewFlagSet("shim", flag.ExitOnError)
	dir := fs.String("state", "", "state directory")
	rid := fs.String("rid", "", "request id")
	runAs := fs.String("run-as", "", "account user commands run as")
	_ = fs.Parse(args)
	st, err := state.OpenExisting(*dir)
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
	return RunShim(ShimOptions{Store: st, Rid: *rid, RunAs: *runAs, LockFD: 3, StatusFD: 4, Logf: func(format string, args ...any) {
		_, _ = os.Stderr.WriteString("shim: " + format + "\n")
		_ = args
	}})
}
