//go:build !windows

package jobs

import (
	"os"
	"os/exec"
	"syscall"
)

// heldProfile is empty on Unix: a user's environment comes from its passwd entry, with no
// profile to load.
type heldProfile struct{}

// HoldProfile has nothing to load on Unix.
func (m *Manager) HoldProfile() error { return nil }

// ReleaseProfile has nothing to release on Unix.
func (m *Manager) ReleaseProfile(bool) error { return nil }

// launch starts the shim with the job lock and a status pipe inherited as fd 3 and fd 4. The
// parent drops its own lock copy, so the lock's lifetime is exactly the shim's.
func (m *Manager) launch(rec *Record, lk *jobLock) (*os.File, error) {
	statusR, statusW, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	cmd := exec.Command(m.ShimPath, m.shimArgs(rec)...)
	cmd.ExtraFiles = []*os.File{lk.f, statusW}
	// The shim gets an empty environment: no ENVLINK_* value can travel through it.
	cmd.Env = []string{}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	// Shim diagnostics go to the agent's stderr; the job's own output stays in its logs.
	cmd.Stdout = os.Stderr
	cmd.Stderr = os.Stderr
	err = cmd.Start()
	statusW.Close()
	// Closing the parent's descriptor releases nothing while the shim holds the same open
	// file description; an explicit LOCK_UN here would drop the shim's lock.
	lk.detach()
	if err != nil {
		statusR.Close()
		return nil, err
	}
	reap(rec.Rid, cmd)
	return statusR, nil
}
