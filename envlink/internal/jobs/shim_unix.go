//go:build !windows

package jobs

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/user"
	"strconv"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

type pipeEvent struct {
	stream    string
	quiescent bool
}

func runShim(o ShimOptions) int {
	// The lock must not leak into the user command: a background child holding it would
	// make a dead shim look alive (design invariant 1).
	if err := setLockCloexec(o.LockFD); err != nil {
		o.Logf("cloexec lock: %v", err)
		return 70
	}
	if o.StatusFD != 0 {
		_ = setLockCloexec(o.StatusFD)
	}
	status := os.NewFile(o.StatusFD, "status")
	notify := func() {
		if status != nil {
			_, _ = status.Write([]byte("E"))
			_ = status.Close()
		}
	}
	rec, err := Load(o.Store, o.Rid)
	if err != nil || rec == nil {
		o.Logf("load intent: %v", err)
		return 70
	}
	sizes := CapSizes(rec.Cap)
	out, err := OpenWriter(o.Store.LogDir(rec.Rid), "out", sizes)
	if err != nil {
		o.Logf("open out log: %v", err)
		return 70
	}
	errLog, err := OpenWriter(o.Store.LogDir(rec.Rid), "err", sizes)
	if err != nil {
		o.Logf("open err log: %v", err)
		return 70
	}
	finish := func(code int, started time.Time, timedOut bool) {
		_ = out.Sync()
		_ = errLog.Sync()
		fresh, lerr := Load(o.Store, o.Rid)
		if lerr == nil && fresh != nil {
			rec = fresh
		}
		outTotal, _ := out.Total()
		errTotal, _ := errLog.Total()
		rec.Finished = true
		rec.ExitCode = code
		rec.TimedOut = timedOut
		rec.DurationS = shimDuration(started)
		rec.EndOff = map[string]int64{"out": outTotal, "err": errTotal}
		rec.Truncated = outTotal > sizes.Head+sizes.Ring || errTotal > sizes.Head+sizes.Ring
		if err := Save(o.Store, rec); err != nil {
			o.Logf("write end record: %v", err)
		}
		notify()
	}

	// The start marker is on disk before the command exists; otherwise a crash between the
	// two would let a repeated rid run the command a second time (invariant 2).
	started := time.Now()
	rec.Started = true
	rec.StartedAt = started.Unix()
	if err := Save(o.Store, rec); err != nil {
		o.Logf("write start marker: %v", err)
		return 70
	}

	argv, err := rec.Command()
	if err != nil {
		o.Logf("command: %v", err)
		return 70
	}
	account, startErr := RunAccount(o.RunAs)
	if startErr != nil {
		startErr = fmt.Errorf("run-as account %q: %w", o.RunAs, startErr)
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
	if startErr == nil && account != nil {
		// The command runs as the run-as account, never as env-agent's own (privileged)
		// account; a carrier that cannot switch users makes the start fail, not run as root.
		cmd.SysProcAttr.Credential, startErr = credentialFor(account)
	}
	outR, outW, err := os.Pipe()
	if err != nil {
		return 70
	}
	errR, errW, err := os.Pipe()
	if err != nil {
		return 70
	}
	cmd.Stdout, cmd.Stderr = outW, errW
	if startErr == nil {
		startErr = cmd.Start()
	}
	if startErr != nil {
		_ = errLog.Write([]byte(fmt.Sprintf("env-agent: cannot start command: %v\n", startErr)))
		outW.Close()
		errW.Close()
		outR.Close()
		errR.Close()
		finish(127, started, false)
		return 0
	}
	outW.Close()
	errW.Close()
	if shimAfterStart != nil {
		shimAfterStart()
	}
	// Each call to File.Fd puts the descriptor back into blocking mode, so the raw descriptors
	// are taken once, before they are made non-blocking. A blocking read would never see EAGAIN
	// while a background writer holds the pipe, and the end record would wait for it.
	pipeFDs := map[*os.File]int{outR: int(outR.Fd()), errR: int(errR.Fd())}
	for _, fd := range pipeFDs {
		if err := unix.SetNonblock(fd, true); err != nil {
			o.Logf("nonblock: %v", err)
			return 70
		}
	}

	var timedOut atomic.Bool
	var timeout *time.Timer
	if rec.TimeoutS > 0 {
		timeout = time.AfterFunc(time.Duration(rec.TimeoutS*float64(time.Second)), func() {
			timedOut.Store(true)
			_ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)
		})
	}

	var mainDone atomic.Bool
	events := make(chan pipeEvent, 16)
	reclaim := reclaimPath(o.Store, rec.Rid)
	var wg sync.WaitGroup
	for stream, f := range map[string]*os.File{"out": outR, "err": errR} {
		lg := out
		if stream == "err" {
			lg = errLog
		}
		wg.Add(1)
		go func(stream string, f *os.File, lg *Stream) {
			defer wg.Done()
			defer f.Close()
			fd := pipeFDs[f]
			buf := make([]byte, 32<<10)
			reported, reclaimed := false, false
			for {
				n, rerr := unix.Read(fd, buf)
				if n > 0 {
					if !reclaimed {
						if werr := lg.Write(buf[:n]); werr != nil {
							o.Logf("log write: %v", werr)
						}
					}
					continue
				}
				if rerr == nil { // EOF: every writer has closed the pipe
					events <- pipeEvent{stream: stream}
					return
				}
				if errors.Is(rerr, unix.EINTR) {
					continue
				}
				if errors.Is(rerr, unix.EAGAIN) {
					if mainDone.Load() && !reported {
						reported = true
						events <- pipeEvent{stream: stream, quiescent: true}
					}
					if !reclaimed {
						if _, serr := os.Stat(reclaim); serr == nil {
							// Reclaim closes the handles; later output is discarded.
							reclaimed = true
							lg.Discard()
						}
					}
					pfd := []unix.PollFd{{Fd: int32(fd), Events: unix.POLLIN}}
					_, _ = unix.Poll(pfd, 100)
					continue
				}
				events <- pipeEvent{stream: stream}
				return
			}
		}(stream, f, lg)
	}

	waitErr := cmd.Wait()
	if timeout != nil {
		timeout.Stop()
	}
	mainDone.Store(true)

	settled := map[string]bool{}
	closed := map[string]bool{}
	for !(settled["out"] && settled["err"]) {
		ev := <-events
		if ev.quiescent {
			settled[ev.stream] = true
		} else {
			settled[ev.stream] = true
			closed[ev.stream] = true
		}
	}
	code := exitCode(waitErr)
	if timedOut.Load() {
		code = 124
	}
	finish(code, started, timedOut.Load())

	// Background writers keep their pipe; drain until they close so they are not killed by
	// a closed read end (section 6.3 step 5).
	for !(closed["out"] && closed["err"]) {
		ev := <-events
		if !ev.quiescent {
			closed[ev.stream] = true
		}
	}
	wg.Wait()
	_ = out.Close()
	_ = errLog.Close()
	return 0
}

// shimAfterStart is a test-only hook that runs after the command exists and before output
// is drained. Crash-injection tests stop the shim there.
var shimAfterStart func()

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
