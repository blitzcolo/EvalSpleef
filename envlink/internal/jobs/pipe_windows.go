package jobs

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"

	"evalspleef/envlink/internal/winacl"
)

var procPeekNamedPipe = windows.NewLazySystemDLL("kernel32.dll").NewProc("PeekNamedPipe")

// winPipe is the read end of a named pipe opened for overlapped I/O; the command writes into
// a plain synchronous client handle. Anonymous pipes cannot be waited on, while an overlapped
// zero-byte read completes when data arrives or the last writer closes, so wait never spins.
type winPipe struct {
	h  windows.Handle
	ev windows.Handle
}

func newOutPipe() (outPipe, *os.File, error) {
	suffix := make([]byte, 8)
	if _, err := rand.Read(suffix); err != nil {
		return nil, nil, err
	}
	name := fmt.Sprintf(`\\.\pipe\envlink-shim-%d-%s`, os.Getpid(), hex.EncodeToString(suffix))
	name16, err := windows.UTF16PtrFromString(name)
	if err != nil {
		return nil, nil, err
	}
	self, err := winacl.CurrentUser()
	if err != nil {
		return nil, nil, err
	}
	// Only SYSTEM and the shim's own account may open the pipe; it has one instance, which the
	// shim connects to at once.
	sd, err := windows.SecurityDescriptorFromString("D:P(A;;GA;;;SY)(A;;GA;;;" + self.String() + ")")
	if err != nil {
		return nil, nil, err
	}
	sa := &windows.SecurityAttributes{Length: uint32(unsafe.Sizeof(windows.SecurityAttributes{})), SecurityDescriptor: sd}
	srv, err := windows.CreateNamedPipe(name16,
		windows.PIPE_ACCESS_INBOUND|windows.FILE_FLAG_OVERLAPPED|windows.FILE_FLAG_FIRST_PIPE_INSTANCE,
		windows.PIPE_TYPE_BYTE|windows.PIPE_READMODE_BYTE|windows.PIPE_WAIT|windows.PIPE_REJECT_REMOTE_CLIENTS,
		1, 0, 64<<10, 0, sa)
	if err != nil {
		return nil, nil, fmt.Errorf("create pipe: %w", err)
	}
	cli, err := windows.CreateFile(name16, windows.GENERIC_WRITE, 0, nil, windows.OPEN_EXISTING, 0, 0)
	if err != nil {
		windows.CloseHandle(srv)
		return nil, nil, fmt.Errorf("open pipe: %w", err)
	}
	ev, err := windows.CreateEvent(nil, 1, 0, nil)
	if err != nil {
		windows.CloseHandle(srv)
		windows.CloseHandle(cli)
		return nil, nil, err
	}
	return &winPipe{h: srv, ev: ev}, os.NewFile(uintptr(cli), name), nil
}

func (p *winPipe) read(buf []byte) (int, error) {
	var avail uint32
	r, _, callErr := procPeekNamedPipe.Call(uintptr(p.h), 0, 0, 0, uintptr(unsafe.Pointer(&avail)), 0)
	if r == 0 {
		if errors.Is(callErr, windows.ERROR_BROKEN_PIPE) {
			return 0, io.EOF
		}
		return 0, callErr
	}
	if avail == 0 {
		return 0, errPipeEmpty
	}
	n := min(int(avail), len(buf))
	ol := windows.Overlapped{HEvent: p.ev}
	var done uint32
	err := windows.ReadFile(p.h, buf[:n], &done, &ol)
	if errors.Is(err, windows.ERROR_IO_PENDING) {
		err = windows.GetOverlappedResult(p.h, &ol, &done, true)
	}
	if errors.Is(err, windows.ERROR_BROKEN_PIPE) {
		return 0, io.EOF
	}
	return int(done), err
}

func (p *winPipe) wait(d time.Duration) {
	ol := windows.Overlapped{HEvent: p.ev}
	err := windows.ReadFile(p.h, nil, nil, &ol)
	if !errors.Is(err, windows.ERROR_IO_PENDING) {
		return // data or a broken pipe is already there
	}
	if ev, _ := windows.WaitForSingleObject(p.ev, uint32(d.Milliseconds())); ev == uint32(windows.WAIT_TIMEOUT) {
		_ = windows.CancelIoEx(p.h, &ol)
	}
	var done uint32
	_ = windows.GetOverlappedResult(p.h, &ol, &done, true)
}

func (p *winPipe) close() error {
	windows.CloseHandle(p.ev)
	return windows.CloseHandle(p.h)
}
