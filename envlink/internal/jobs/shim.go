package jobs

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"evalspleef/envlink/internal/state"
)

// ShimOptions locate the job the shim must run. The lock and the status pipe are inherited
// from env-agent: fd 3 and fd 4 on Unix, handle values named by flags on Windows.
type ShimOptions struct {
	Store        *state.Store
	Rid          string
	LockHandle   uintptr
	StatusHandle uintptr
	// RunAs is the account user commands run as (a name or a uid); empty means the shim's own.
	RunAs string
	// RunAsPasswordFile holds the run-as account's password where switching needs one (Windows).
	RunAsPasswordFile string
	// Logf receives shim diagnostics; it never carries the job's own output.
	Logf func(format string, args ...any)
}

// ParseShimArgs reads the arguments env-agent passes to "env-agent shim" and returns the
// options without a store, plus the state directory the caller opens read-only.
func ParseShimArgs(args []string) (ShimOptions, string, error) {
	fs := flag.NewFlagSet("shim", flag.ContinueOnError)
	stateDir := fs.String("state", "", "state directory")
	rid := fs.String("rid", "", "request id")
	runAs := fs.String("run-as", "", "account user commands run as")
	password := fs.String("run-as-password-file", "", "file holding the run-as account's password")
	lock := fs.Uint64("lock-handle", 3, "inherited job lock (fd or handle value)")
	status := fs.Uint64("status-handle", 4, "inherited status pipe (fd or handle value)")
	if err := fs.Parse(args); err != nil {
		return ShimOptions{}, "", err
	}
	if *stateDir == "" || *rid == "" {
		return ShimOptions{}, "", errors.New("shim: --state and --rid are required")
	}
	return ShimOptions{
		Rid: *rid, RunAs: *runAs, RunAsPasswordFile: *password,
		LockHandle: uintptr(*lock), StatusHandle: uintptr(*status),
	}, *stateDir, nil
}

// shimArgs is the argument list Manager.launch passes to the shim, before the platform's
// handle flags.
func (m *Manager) shimArgs(rec *Record) []string {
	args := []string{"shim", "--state", m.st.Dir, "--rid", rec.Rid, "--run-as", m.RunAs}
	if m.RunAsPasswordFile != "" {
		args = append(args, "--run-as-password-file", m.RunAsPasswordFile)
	}
	return args
}

func handleArg(h uintptr) string { return strconv.FormatUint(uint64(h), 10) }

// jobProcess is the user command once it runs: the main process plus everything it starts
// (a process group on Unix, a Job Object on Windows).
type jobProcess interface {
	// wait blocks until the main process exits and returns its exit code.
	wait() int
	// kill terminates the whole job, grandchildren included.
	kill()
	// release frees what the shim holds for the job; it never stops a process.
	release()
}

// outPipe is the shim's read end of one output pipe.
type outPipe interface {
	// read returns data, errPipeEmpty when nothing is buffered right now, or io.EOF once every
	// writer has closed the pipe.
	read(buf []byte) (int, error)
	// wait returns when the pipe may be readable or after d at most.
	wait(d time.Duration)
	close() error
}

var errPipeEmpty = errors.New("jobs: pipe empty")

type pipeEvent struct {
	stream    string
	quiescent bool
}

// RunShim executes one job (protocol.md section 6.3): keep the lock out of the command, write
// the start marker before starting the command, log output into head+ring, drain on main
// exit, fsync, write the end record, notify the agent, then keep draining until every writer
// has closed its pipe so background processes survive.
func RunShim(o ShimOptions) int {
	if o.Logf == nil {
		o.Logf = func(string, ...any) {}
	}
	// The lock must not leak into the user command: a background child holding it would
	// make a dead shim look alive (design invariant 1).
	status, err := keepInheritedPrivate(o)
	if err != nil {
		o.Logf("inherited handles: %v", err)
		return 70
	}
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

	outR, outW, err := newOutPipe()
	if err != nil {
		o.Logf("output pipe: %v", err)
		return 70
	}
	errR, errW, err := newOutPipe()
	if err != nil {
		o.Logf("error pipe: %v", err)
		return 70
	}
	proc, startErr := startCommand(rec, o, outW, errW)
	outW.Close()
	errW.Close()
	if startErr != nil {
		_ = errLog.Write([]byte(fmt.Sprintf("env-agent: cannot start command: %v\n", startErr)))
		outR.close()
		errR.close()
		finish(127, started, false)
		return 0
	}
	defer proc.release()
	if shimAfterStart != nil {
		shimAfterStart()
	}

	var timedOut atomic.Bool
	var timeout *time.Timer
	if rec.TimeoutS > 0 {
		timeout = time.AfterFunc(time.Duration(rec.TimeoutS*float64(time.Second)), func() {
			timedOut.Store(true)
			proc.kill()
		})
	}

	var mainDone atomic.Bool
	events := make(chan pipeEvent, 16)
	reclaim := reclaimPath(o.Store, rec.Rid)
	var wg sync.WaitGroup
	for stream, p := range map[string]outPipe{"out": outR, "err": errR} {
		lg := out
		if stream == "err" {
			lg = errLog
		}
		wg.Add(1)
		go func() {
			defer wg.Done()
			drain(p, lg, stream, &mainDone, reclaim, events, o.Logf)
		}()
	}

	code := proc.wait()
	if timeout != nil {
		timeout.Stop()
	}
	mainDone.Store(true)

	settled := map[string]bool{}
	closed := map[string]bool{}
	for !(settled["out"] && settled["err"]) {
		ev := <-events
		settled[ev.stream] = true
		if !ev.quiescent {
			closed[ev.stream] = true
		}
	}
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

// drain copies one pipe into its log. Once the main process is done it reports the first
// moment the pipe holds nothing (quiescent), and it reports the pipe's end when every writer
// has closed it. A reclaim marker makes it discard what it reads from then on.
func drain(p outPipe, lg *Stream, stream string, mainDone *atomic.Bool, reclaim string, events chan<- pipeEvent, logf func(string, ...any)) {
	defer p.close()
	buf := make([]byte, 32<<10)
	reported, reclaimed := false, false
	for {
		n, err := p.read(buf)
		if n > 0 {
			if !reclaimed {
				if werr := lg.Write(buf[:n]); werr != nil {
					logf("log write: %v", werr)
				}
			}
			continue
		}
		if !errors.Is(err, errPipeEmpty) {
			if err != nil && !errors.Is(err, io.EOF) {
				logf("read %s pipe: %v", stream, err)
			}
			events <- pipeEvent{stream: stream}
			return
		}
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
		p.wait(100 * time.Millisecond)
	}
}

// shimAfterStart is a test-only hook that runs after the command exists and before output
// is drained. Crash-injection tests stop the shim there.
var shimAfterStart func()

func shimDuration(start time.Time) float64 { return time.Since(start).Seconds() }
