//go:build windows

package jobs

import (
	"errors"
	"os"

	"golang.org/x/sys/windows"
)

const shellPath = "cmd.exe"

type jobLock struct {
	f  *os.File
	ol windows.Overlapped
}

func openJobLock(path string) (*jobLock, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, err
	}
	return &jobLock{f: f}, nil
}

func (l *jobLock) try() (bool, error) {
	err := windows.LockFileEx(windows.Handle(l.f.Fd()), windows.LOCKFILE_EXCLUSIVE_LOCK|windows.LOCKFILE_FAIL_IMMEDIATELY, 0, 1, 0, &l.ol)
	if err == nil {
		return true, nil
	}
	if errors.Is(err, windows.ERROR_LOCK_VIOLATION) {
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
	_ = windows.UnlockFileEx(windows.Handle(f.Fd()), 0, 1, 0, &l.ol)
	return f.Close()
}

func (l *jobLock) detach() error {
	if l.f == nil {
		return nil
	}
	f := l.f
	l.f = nil
	return f.Close()
}

// setLockCloexec cannot be used on Windows: the shim does not run there in version 1.
func setLockCloexec(fd uintptr) error {
	return errors.New("jobs: inherited lock handles are not implemented on windows")
}
