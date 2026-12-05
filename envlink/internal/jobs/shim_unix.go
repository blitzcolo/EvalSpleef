//go:build !windows

package jobs

import (
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/user"
	"strconv"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

// keepInheritedPrivate marks the inherited lock and status descriptors close-on-exec and
// returns the status pipe.
func keepInheritedPrivate(o ShimOptions) (*os.File, error) {
	unix.CloseOnExec(int(o.LockHandle))
	if o.StatusHandle == 0 {
		return nil, nil
	}
	unix.CloseOnExec(int(o.StatusHandle))
	return os.NewFile(o.StatusHandle, "status"), nil
}

// Command returns the argv to execute: the request's argv, or a shell running its script.
func (r *Record) Command() ([]string, error) {
	if len(r.Argv) > 0 {
		return r.Argv, nil
	}
	if r.Shell != "" {
		return []string{"/bin/sh", "-c", r.Shell}, nil
	}
	return nil, errors.New("jobs: exec needs argv or shell")
}

type unixProcess struct{ cmd *exec.Cmd }

// startCommand starts the command in a new session (its own process group) as the run-as
// account, with stdout and stderr on the shim's pipes.
func startCommand(rec *Record, o ShimOptions, stdout, stderr *os.File) (jobProcess, error) {
	argv, err := rec.Command()
	if err != nil {
		return nil, err
	}
	account, err := RunAccount(o.RunAs)
	if err != nil {
		return nil, fmt.Errorf("run-as account %q: %w", o.RunAs, err)
	}
	childEnv := ChildEnv(rec.Env, account)
	cmd := exec.Command(LookPathIn(argv[0], childEnv), argv[1:]...)
	cmd.Args[0] = argv[0]
	if rec.Cwd != "" {
		cmd.Dir = rec.Cwd
	} else {
		cmd.Dir = "/"
	}
	cmd.Env = childEnv
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if account != nil {
		// The command runs as the run-as account, never as env-agent's own (privileged)
		// account; a carrier that cannot switch users makes the start fail, not run as root.
		if cmd.SysProcAttr.Credential, err = credentialFor(account); err != nil {
			return nil, err
		}
	}
	cmd.Stdout, cmd.Stderr = stdout, stderr
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	return unixProcess{cmd: cmd}, nil
}

func (p unixProcess) wait() int { return exitCode(p.cmd.Wait()) }

func (p unixProcess) kill() { _ = syscall.Kill(-p.cmd.Process.Pid, syscall.SIGKILL) }

func (p unixProcess) release() {}

func exitCode(waitErr error) int {
	if waitErr == nil {
		return 0
	}
	var ee *exec.ExitError
	if errors.As(waitErr, &ee) {
		if ws, ok := ee.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			return 128 + int(ws.Signal())
		}
		return ee.ExitCode()
	}
	return 127
}

// credentialFor switches a command to account. Nothing changes when env-agent already runs as
// that uid: setgroups would need CAP_SETGID, which an unprivileged env-agent does not have.
func credentialFor(account *user.User) (*syscall.Credential, error) {
	uid, err := strconv.ParseUint(account.Uid, 10, 32)
	if err != nil {
		return nil, fmt.Errorf("run-as uid %q: %w", account.Uid, err)
	}
	gid, err := strconv.ParseUint(account.Gid, 10, 32)
	if err != nil {
		return nil, fmt.Errorf("run-as gid %q: %w", account.Gid, err)
	}
	if uint32(uid) == uint32(os.Getuid()) {
		return nil, nil
	}
	return &syscall.Credential{Uid: uint32(uid), Gid: uint32(gid), Groups: []uint32{}}, nil
}

// unixPipe reads a pipe in non-blocking mode. A blocking read would never see EAGAIN while a
// background writer holds the pipe, and the end record would wait for it.
type unixPipe struct {
	f  *os.File
	fd int
}

func newOutPipe() (outPipe, *os.File, error) {
	r, w, err := os.Pipe()
	if err != nil {
		return nil, nil, err
	}
	// Each call to File.Fd puts the descriptor back into blocking mode, so the raw descriptor
	// is taken once, before it is made non-blocking.
	p := &unixPipe{f: r, fd: int(r.Fd())}
	if err := unix.SetNonblock(p.fd, true); err != nil {
		r.Close()
		w.Close()
		return nil, nil, err
	}
	return p, w, nil
}

func (p *unixPipe) read(buf []byte) (int, error) {
	for {
		n, err := unix.Read(p.fd, buf)
		switch {
		case n > 0:
			return n, nil
		case err == nil:
			return 0, io.EOF // every writer has closed the pipe
		case errors.Is(err, unix.EINTR):
			continue
		case errors.Is(err, unix.EAGAIN):
			return 0, errPipeEmpty
		default:
			return 0, err
		}
	}
}

func (p *unixPipe) wait(d time.Duration) {
	pfd := []unix.PollFd{{Fd: int32(p.fd), Events: unix.POLLIN}}
	_, _ = unix.Poll(pfd, int(d.Milliseconds()))
}

func (p *unixPipe) close() error { return p.f.Close() }
