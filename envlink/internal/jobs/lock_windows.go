package jobs

import (
	"errors"
	"os"

	"golang.org/x/sys/windows"
)

// jobLock is meta/jobs/<rid>.lock opened with no sharing at all. Windows byte-range locks
// belong to the process that took them and do not travel with an inherited handle, but sharing
// is checked per open file: while any process (the shim, through its inherited handle) keeps
// this open, every other open fails, and the last close by a dying shim frees it.
type jobLock struct {
	path string
	f    *os.File
}

func openJobLock(path string) (*jobLock, error) { return &jobLock{path: path}, nil }

// try takes the lock without blocking; false means a shim holds it.
func (l *jobLock) try() (bool, error) {
	p16, err := windows.UTF16PtrFromString(l.path)
	if err != nil {
		return false, err
	}
	h, err := windows.CreateFile(p16, windows.GENERIC_READ|windows.GENERIC_WRITE, 0, nil,
		windows.OPEN_ALWAYS, windows.FILE_ATTRIBUTE_NORMAL, 0)
	if errors.Is(err, windows.ERROR_SHARING_VIOLATION) {
		return false, nil
	}
	if err != nil {
		return false, &os.PathError{Op: "open", Path: l.path, Err: err}
	}
	l.f = os.NewFile(uintptr(h), l.path)
	return true, nil
}

func (l *jobLock) close() error {
	if l.f == nil {
		return nil
	}
	f := l.f
	l.f = nil
	return f.Close()
}

// detach drops the agent's handle after the shim inherited it; the shim's copy keeps the
// file open, so the lock stays held.
func (l *jobLock) detach() error { return l.close() }
