package state

import (
	"errors"
	"io"
	"os"
	"time"

	"golang.org/x/sys/windows"

	"evalspleef/envlink/internal/winacl"
)

// protectDir gives the state directory a protected DACL: SYSTEM, Administrators and the
// account env-agent runs as, nothing inherited from the parent.
func protectDir(dir string) error {
	self, err := winacl.CurrentUser()
	if err != nil {
		return err
	}
	return winacl.Protect(dir, self)
}

// shareRetry bounds how long a write or read waits for the other side: the shim and the agent
// read each other's records, and a replace cannot land while a reader has the old file open.
const shareRetry = 2 * time.Second

func diskFull(err error) bool {
	return errors.Is(err, windows.ERROR_DISK_FULL) || errors.Is(err, windows.ERROR_HANDLE_DISK_FULL)
}

func transient(err error) bool {
	return errors.Is(err, windows.ERROR_SHARING_VIOLATION) || errors.Is(err, windows.ERROR_ACCESS_DENIED) ||
		errors.Is(err, windows.ERROR_LOCK_VIOLATION)
}

func retryShared(op func() error) error {
	deadline := time.Now().Add(shareRetry)
	for {
		err := op()
		if err == nil || !transient(err) || time.Now().After(deadline) {
			return err
		}
		time.Sleep(5 * time.Millisecond)
	}
}

// replaceFile renames tmp onto path, written through to disk; NTFS journals the rename, and a
// directory handle cannot be flushed the way a Unix directory is fsynced.
func replaceFile(tmp, path string) error {
	return retryShared(func() error { return winacl.Replace(tmp, path) })
}

// readFile opens with FILE_SHARE_DELETE so a reader never blocks the writer's replace.
func readFile(path string) ([]byte, error) {
	p16, err := windows.UTF16PtrFromString(path)
	if err != nil {
		return nil, err
	}
	var h windows.Handle
	err = retryShared(func() error {
		var oerr error
		h, oerr = windows.CreateFile(p16, windows.GENERIC_READ,
			windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE, nil,
			windows.OPEN_EXISTING, windows.FILE_ATTRIBUTE_NORMAL, 0)
		return oerr
	})
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: path, Err: err}
	}
	f := os.NewFile(uintptr(h), path)
	defer f.Close()
	return io.ReadAll(f)
}
