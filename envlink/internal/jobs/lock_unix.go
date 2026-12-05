//go:build !windows

package jobs

import (
	"errors"
	"os"

	"golang.org/x/sys/unix"
)

const shellPath = "/bin/sh"

// jobLock is an exclusive flock on meta/jobs/<rid>.lock. The lock belongs to the shim; the
// agent only ever probes it, and the shim marks it close-on-exec so no user process keeps it.
type jobLock struct {
	f *os.File
}

func openJobLock(path string) (*jobLock, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, err
	}
	return &jobLock{f: f}, nil
}

// try takes the lock without blocking; false means a shim holds it.
func (l *jobLock) try() (bool, error) {
	err := unix.Flock(int(l.f.Fd()), unix.LOCK_EX|unix.LOCK_NB)
	if err == nil {
		return true, nil
	}
	if errors.Is(err, unix.EWOULDBLOCK) {
		return false, nil
	}
	return false, err
}

func (l *jobLock) close() error {
	if l.f == nil {
		return nil
	}
	f := l.f
	l.f = nil
	_ = unix.Flock(int(f.Fd()), unix.LOCK_UN)
	return f.Close()
}

// detach closes the descriptor without unlocking: the shim now owns the lock.
func (l *jobLock) detach() error {
	if l.f == nil {
		return nil
	}
	f := l.f
	l.f = nil
	return f.Close()
}

// setLockCloexec keeps the inherited job lock out of the user command's descriptor table.
func setLockCloexec(fd uintptr) error {
	unix.CloseOnExec(int(fd))
	return nil
}
