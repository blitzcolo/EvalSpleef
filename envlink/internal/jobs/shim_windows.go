package jobs

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"unicode/utf16"
	"unsafe"

	"golang.org/x/sys/windows"
)

// keepInheritedPrivate clears the inherit flag of the lock and status handles. The command is
// created with an explicit handle list anyway; this keeps them out of anything else as well.
func keepInheritedPrivate(o ShimOptions) (*os.File, error) {
	if err := windows.SetHandleInformation(windows.Handle(o.LockHandle), windows.HANDLE_FLAG_INHERIT, 0); err != nil {
		return nil, fmt.Errorf("lock handle %d: %w", o.LockHandle, err)
	}
	if o.StatusHandle == 0 {
		return nil, nil
	}
	if err := windows.SetHandleInformation(windows.Handle(o.StatusHandle), windows.HANDLE_FLAG_INHERIT, 0); err != nil {
		return nil, fmt.Errorf("status handle %d: %w", o.StatusHandle, err)
	}
	return os.NewFile(o.StatusHandle, "status"), nil
}

// winProcess is a running command in its own Job Object. The job has no kill-on-close limit:
// like setsid on Linux, background processes outlive the main process and the shim, and only
// a timeout terminates the job.
type winProcess struct {
	process windows.Handle
	job     windows.Handle
	token   windows.Token // the run-as logon; 0 when the command runs as the shim's account
	profile windows.Handle
}

func startCommand(rec *Record, o ShimOptions, stdout, stderr *os.File) (jobProcess, error) {
	p := &winProcess{}
	started := false
	defer func() {
		if !started {
			p.release()
		}
	}()
	envToken := p.token
	if o.RunAs != "" {
		// The command runs as the run-as account or not at all: a failed switch is an error,
		// never a fallback to the shim's own (privileged) account.
		if err := p.logon(o.RunAs, o.RunAsPasswordFile); err != nil {
			return nil, fmt.Errorf("run-as account %q: %w", o.RunAs, err)
		}
		envToken = p.token
	} else {
		if err := windows.OpenProcessToken(windows.CurrentProcess(), windows.TOKEN_QUERY|windows.TOKEN_DUPLICATE|windows.TOKEN_IMPERSONATE, &envToken); err != nil {
			return nil, fmt.Errorf("own token: %w", err)
		}
		defer envToken.Close()
	}
	base, err := envToken.Environ(false)
	if err != nil {
		return nil, fmt.Errorf("environment block: %w", err)
	}
	env := childEnv(base, rec.Env)
	app, cmdline, err := commandLine(rec, env)
	if err != nil {
		return nil, err
	}
	dir := rec.Cwd
	if dir == "" {
		sys, err := windows.GetSystemDirectory()
		if err != nil {
			return nil, err
		}
		dir = filepath.VolumeName(sys) + `\`
	}
	if p.job, err = windows.CreateJobObject(nil, nil); err != nil {
		return nil, fmt.Errorf("job object: %w", err)
	}
	pi, err := createSuspended(p.token, app, cmdline, env, dir, stdout, stderr)
	if err != nil {
		return nil, err
	}
	p.process = pi.Process
	defer windows.CloseHandle(pi.Thread)
	// Suspended until it is in the job, so not even its first child can escape the job.
	if err := windows.AssignProcessToJobObject(p.job, pi.Process); err != nil {
		_ = windows.TerminateProcess(pi.Process, 127)
		return nil, fmt.Errorf("assign to job object: %w", err)
	}
	if _, err := windows.ResumeThread(pi.Thread); err != nil {
		_ = windows.TerminateJobObject(p.job, 127)
		return nil, fmt.Errorf("resume: %w", err)
	}
	started = true
	return p, nil
}

// commandLine returns the program and the command line: argv quoted the way Windows programs
// parse it, or the shell script handed verbatim to cmd.exe (/s strips the outer quotes only).
func commandLine(rec *Record, env []string) (string, string, error) {
	if len(rec.Argv) > 0 {
		return LookPathIn(rec.Argv[0], env), windows.ComposeCommandLine(rec.Argv), nil
	}
	if rec.Shell == "" {
		return "", "", errors.New("jobs: exec needs argv or shell")
	}
	sys, err := windows.GetSystemDirectory()
	if err != nil {
		return "", "", err
	}
	return filepath.Join(sys, "cmd.exe"), `cmd.exe /d /s /c "` + rec.Shell + `"`, nil
}

// createSuspended creates the command suspended. Only the three standard handles are
// inherited (PROC_THREAD_ATTRIBUTE_HANDLE_LIST): never the job lock, the status pipe or any
// other handle the shim holds.
func createSuspended(token windows.Token, app, cmdline string, env []string, dir string, stdout, stderr *os.File) (*windows.ProcessInformation, error) {
	nul, err := os.Open(os.DevNull)
	if err != nil {
		return nil, err
	}
	defer nul.Close()
	self := windows.CurrentProcess()
	handles := make([]windows.Handle, 0, 3)
	defer func() {
		for _, h := range handles {
			_ = windows.CloseHandle(h)
		}
	}()
	for _, f := range []*os.File{nul, stdout, stderr} {
		var h windows.Handle
		if err := windows.DuplicateHandle(self, windows.Handle(f.Fd()), self, &h, 0, true, windows.DUPLICATE_SAME_ACCESS); err != nil {
			return nil, fmt.Errorf("inheritable std handle: %w", err)
		}
		handles = append(handles, h)
	}
	attrs, err := windows.NewProcThreadAttributeList(1)
	if err != nil {
		return nil, err
	}
	defer attrs.Delete()
	if err := attrs.Update(windows.PROC_THREAD_ATTRIBUTE_HANDLE_LIST, unsafe.Pointer(&handles[0]), uintptr(len(handles))*unsafe.Sizeof(handles[0])); err != nil {
		return nil, err
	}
	si := &windows.StartupInfoEx{ProcThreadAttributeList: attrs.List()}
	si.Cb = uint32(unsafe.Sizeof(*si))
	si.Flags = windows.STARTF_USESTDHANDLES
	si.StdInput, si.StdOutput, si.StdErr = handles[0], handles[1], handles[2]
	if token != 0 {
		// An empty desktop name connects the process to the window station of its own logon
		// session; the service's desktop denies the other account and DLL initialisation fails.
		si.Desktop = windows.StringToUTF16Ptr("")
	}
	app16, err := windows.UTF16PtrFromString(app)
	if err != nil {
		return nil, err
	}
	cmd16, err := windows.UTF16PtrFromString(cmdline)
	if err != nil {
		return nil, err
	}
	dir16, err := windows.UTF16PtrFromString(dir)
	if err != nil {
		return nil, err
	}
	block := envBlock(env)
	flags := uint32(windows.CREATE_SUSPENDED | windows.CREATE_UNICODE_ENVIRONMENT | windows.EXTENDED_STARTUPINFO_PRESENT | windows.CREATE_NO_WINDOW)
	pi := new(windows.ProcessInformation)
	if token != 0 {
		err = windows.CreateProcessAsUser(token, app16, cmd16, nil, nil, true, flags, &block[0], dir16, &si.StartupInfo, pi)
	} else {
		err = windows.CreateProcess(app16, cmd16, nil, nil, true, flags, &block[0], dir16, &si.StartupInfo, pi)
	}
	if err != nil {
		return nil, fmt.Errorf("create process %s: %w", app, err)
	}
	return pi, nil
}

// envBlock encodes env as a CREATE_UNICODE_ENVIRONMENT block: NUL-separated, NUL-terminated.
func envBlock(env []string) []uint16 {
	var b []uint16
	for _, kv := range env {
		b = append(b, utf16.Encode([]rune(kv))...)
		b = append(b, 0)
	}
	if len(b) == 0 {
		b = append(b, 0)
	}
	return append(b, 0)
}

func (p *winProcess) wait() int {
	if _, err := windows.WaitForSingleObject(p.process, windows.INFINITE); err != nil {
		return 127
	}
	var code uint32
	if err := windows.GetExitCodeProcess(p.process, &code); err != nil {
		return 127
	}
	return int(code)
}

func (p *winProcess) kill() { _ = windows.TerminateJobObject(p.job, 1) }

// release closes the shim's handles. Closing the job does not stop its processes, because the
// job has no kill-on-close limit.
func (p *winProcess) release() {
	if p.process != 0 {
		_ = windows.CloseHandle(p.process)
	}
	if p.job != 0 {
		_ = windows.CloseHandle(p.job)
	}
	if p.profile != 0 {
		_, _, _ = procUnloadUserProfile.Call(uintptr(p.token), uintptr(p.profile))
	}
	if p.token != 0 {
		_ = p.token.Close()
	}
}
