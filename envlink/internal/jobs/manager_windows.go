package jobs

import (
	"fmt"
	"os"
	"os/exec"
	"syscall"
	"unsafe"

	"golang.org/x/sys/windows"
)

// launch starts the shim with the job lock and a status pipe passed as AdditionalInheritedHandles
// and named by --lock-handle and --status-handle. Go hands a child only the standard handles and
// that list, so no other process the agent starts receives them. The parent drops its own lock
// handle; the shim's inherited one keeps the lock until the shim is gone.
func (m *Manager) launch(rec *Record, lk *jobLock) (*os.File, error) {
	statusR, statusW, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	lockH, statusH := windows.Handle(lk.f.Fd()), windows.Handle(statusW.Fd())
	for _, h := range []windows.Handle{lockH, statusH} {
		if err := windows.SetHandleInformation(h, windows.HANDLE_FLAG_INHERIT, windows.HANDLE_FLAG_INHERIT); err != nil {
			statusR.Close()
			statusW.Close()
			return nil, fmt.Errorf("inheritable handle: %w", err)
		}
	}
	args := append(m.shimArgs(rec), "--lock-handle", handleArg(uintptr(lockH)), "--status-handle", handleArg(uintptr(statusH)))
	cmd := exec.Command(m.ShimPath, args...)
	// The shim gets an empty environment (Go adds SYSTEMROOT): no ENVLINK_* value travels.
	cmd.Env = []string{}
	cmd.SysProcAttr = &syscall.SysProcAttr{
		AdditionalInheritedHandles: []syscall.Handle{syscall.Handle(lockH), syscall.Handle(statusH)},
		CreationFlags:              shimCreationFlags(),
	}
	// Shim diagnostics go to the agent's stderr; the job's own output stays in its logs.
	cmd.Stdout = os.Stderr
	cmd.Stderr = os.Stderr
	err = cmd.Start()
	statusW.Close()
	lk.detach()
	if err != nil {
		statusR.Close()
		return nil, err
	}
	reap(rec.Rid, cmd)
	return statusR, nil
}

// shimCreationFlags lets the shim leave the agent's own job when that job allows it. An agent
// started from an OpenSSH session sits in the session's kill-on-close job, which would take
// every shim and job with it when the session ends; production runs env-agent as a service,
// which is in no job. A job that forbids breakaway keeps the shim inside.
func shimCreationFlags() uint32 {
	flags := uint32(windows.CREATE_NO_WINDOW)
	var info windows.JOBOBJECT_EXTENDED_LIMIT_INFORMATION
	err := windows.QueryInformationJobObject(0, windows.JobObjectExtendedLimitInformation,
		uintptr(unsafe.Pointer(&info)), uint32(unsafe.Sizeof(info)), nil)
	if err == nil && info.BasicLimitInformation.LimitFlags&windows.JOB_OBJECT_LIMIT_BREAKAWAY_OK != 0 {
		flags |= windows.CREATE_BREAKAWAY_FROM_JOB
	}
	return flags
}
