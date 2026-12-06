package jobs

import (
	"context"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"sync"
	"time"

	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/state"
)

// MaxWindow is the largest read/fget window (protocol.md section 8).
const MaxWindow = 4 << 20

// DataPayload leaves room for the data header inside a 32000-byte end-to-end frame.
const DataPayload = 30000

// Sender is the agent's end-to-end session.
type Sender interface {
	// SendCtl sequences and retains a control frame; it is safe with no live path.
	SendCtl(h frame.Header)
	// SendData queues an unsequenced data frame, honouring hop back-pressure.
	SendData(ctx context.Context, h frame.Header, payload []byte, prio hop.Prio) error
}

// ExecRequest is a parsed exec control frame.
type ExecRequest struct {
	Rid        string
	Argv       []string
	Shell      string
	Cwd        string
	Env        map[string]string
	TimeoutS   float64
	Background bool
	GC         []string
}

// Manager owns the job table: write-ahead intent, the shim lock, idempotent repeats,
// proactive unknown detection and scheduler-driven log reclamation (section 5.4).
type Manager struct {
	st       *state.Store
	send     Sender
	ShimPath string
	// RunAs is the account user commands run as; empty means env-agent's own account.
	RunAs string
	// RunAsPasswordFile holds the run-as account's password on Windows, where the shim logs on.
	RunAsPasswordFile string
	Now               func() time.Time
	// PollEvery is how often an attached watcher re-checks a job it did not launch itself.
	PollEvery time.Duration
	Logf      func(format string, args ...any)

	mu       sync.Mutex
	watching map[string]bool
	prof     *heldProfile // the run-as profile this agent holds (HoldProfile)
}

// NewManager returns a manager over st reporting through send.
func NewManager(st *state.Store, send Sender) *Manager {
	return &Manager{st: st, send: send, Now: time.Now, PollEvery: 100 * time.Millisecond, watching: map[string]bool{}, Logf: func(string, ...any) {}}
}

// Store returns the state store.
func (m *Manager) Store() *state.Store { return m.st }

// Exec applies mechanism 4 of the design: a new rid gets a WAL intent and a shim; a repeat
// gets the stored result, an attach, a start or an unknown verdict.
func (m *Manager) Exec(ctx context.Context, req ExecRequest) error {
	if err := ValidateExecRequest(req.Rid, req.Argv, req.Shell, req.Env, req.TimeoutS); err != nil {
		return err
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	rec, err := Load(m.st, req.Rid)
	if err != nil {
		return err
	}
	if rec == nil {
		rec = &Record{
			Rid: req.Rid, Argv: req.Argv, Shell: req.Shell, Cwd: req.Cwd, Env: req.Env,
			TimeoutS: req.TimeoutS, Background: req.Background,
			Cap: m.capForNewJob(), WrittenAt: m.Now().UnixNano(),
		}
		// The intent is durable before anything runs.
		if err := Save(m.st, rec); err != nil {
			return err
		}
		if _, err := m.st.Bump(); err != nil {
			return err
		}
	}
	if rec.Final() {
		m.emitFinal(rec)
	} else if err := m.reconcileLocked(rec); err != nil {
		return err
	}
	m.reclaimLocked(req.GC)
	return nil
}

// reconcileLocked inspects the lock and the markers to decide between attach, start and
// unknown. It is the one place those rules live, used by Exec, by watchers and at start.
func (m *Manager) reconcileLocked(rec *Record) error {
	lk, err := openJobLock(lockPath(m.st, rec.Rid))
	if err != nil {
		return err
	}
	held, err := lk.try()
	if err != nil {
		lk.close()
		return err
	}
	if !held {
		lk.close()
		m.emit(rec, "running")
		m.attachWatcherLocked(rec.Rid)
		return nil
	}
	if rec.Started {
		// A free lock with a start marker and no end record means the shim died.
		lk.close()
		return m.markUnknownLocked(rec)
	}
	m.emit(rec, "accepted")
	status, err := m.launch(rec, lk)
	if err != nil {
		lk.close()
		return fmt.Errorf("launch shim: %w", err)
	}
	m.emit(rec, "running")
	m.watching[rec.Rid] = true
	go m.watchLaunched(rec.Rid, status)
	return nil
}

func (m *Manager) markUnknownLocked(rec *Record) error {
	rec.Unknown = true
	if err := Save(m.st, rec); err != nil {
		return err
	}
	if _, err := m.st.Bump(); err != nil {
		return err
	}
	m.emitFinal(rec)
	delete(m.watching, rec.Rid)
	return nil
}

func (m *Manager) finalizeLocked(rec *Record) error {
	if _, err := m.st.Bump(); err != nil {
		return err
	}
	m.emitFinal(rec)
	delete(m.watching, rec.Rid)
	return nil
}

func (m *Manager) emit(rec *Record, state string) {
	m.send.SendCtl(EventHeader(rec, state, m.st.Snapshot().StateRev))
}

func (m *Manager) emitFinal(rec *Record) {
	m.send.SendCtl(EventHeader(rec, rec.State(), m.st.Snapshot().StateRev))
}

// EventHeader builds a job event control header (before seq/ack are assigned).
func EventHeader(rec *Record, state string, stateRev int64) frame.Header {
	h := frame.Header{
		"t": "ctl", "k": "job", "rid": rec.Rid, "state": state,
		"state_rev": stateRev,
	}
	if rec.Final() {
		h["exit_code"] = rec.ExitCode
		h["duration_s"] = rec.DurationS
		h["truncated"] = rec.Truncated
		h["timed_out"] = rec.TimedOut
		end := rec.EndOff
		if end == nil {
			end = map[string]int64{"out": 0, "err": 0}
		}
		h["end_off"] = end
	}
	return h
}

// Reconcile runs at agent start: unfinished jobs are attached, restarted or marked unknown
// without waiting for a repeated rid (section 6.4, design invariant 3).
func (m *Manager) Reconcile() error {
	recs, err := List(m.st)
	if err != nil {
		return err
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	for _, rec := range recs {
		if rec.Final() {
			continue
		}
		if err := m.reconcileLocked(rec); err != nil {
			m.Logf("reconcile %s: %v", rec.Rid, err)
		}
	}
	return nil
}

// UnackedFinals returns terminal job events whose delivery was never acknowledged; they are
// re-sent after a control-flow reset.
func (m *Manager) UnackedFinals() ([]*Record, error) {
	recs, err := List(m.st)
	if err != nil {
		return nil, err
	}
	out := []*Record{}
	for _, r := range recs {
		if r.Final() && !r.EventAcked {
			out = append(out, r)
		}
	}
	return out, nil
}

// MarkAcked records that the client acknowledged the frame carrying the final event.
func (m *Manager) MarkAcked(rid string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	rec, err := Load(m.st, rid)
	if err != nil || rec == nil || !rec.Final() || rec.EventAcked {
		return err
	}
	rec.EventAcked = true
	return Save(m.st, rec)
}

// Reclaim discards the logs of the listed finished jobs, always keeping the most recent
// finished one. Live shims close their handles through the reclaim marker.
func (m *Manager) Reclaim(rids []string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.reclaimLocked(rids)
}

func (m *Manager) reclaimLocked(rids []string) error {
	if len(rids) == 0 {
		return nil
	}
	recs, err := List(m.st)
	if err != nil {
		return err
	}
	newest := ""
	var newestAt int64
	for _, r := range recs {
		if r.Finished && r.WrittenAt > newestAt {
			newestAt, newest = r.WrittenAt, r.Rid
		}
	}
	for _, rid := range rids {
		if !state.RidRe.MatchString(rid) || rid == newest {
			continue
		}
		rec, err := Load(m.st, rid)
		if err != nil {
			return err
		}
		if rec == nil || !rec.Finished || rec.Reclaimed {
			continue
		}
		rec.Reclaimed = true
		if err := Save(m.st, rec); err != nil {
			return err
		}
		if err := os.WriteFile(reclaimPath(m.st, rid), []byte("1"), 0o600); err != nil {
			return err
		}
		if err := os.RemoveAll(m.st.LogDir(rid)); err != nil {
			return err
		}
	}
	_, err = m.st.Bump()
	return err
}

// ReadWindow answers a read request from the requested virtual offset. While the job is
// running and no new bytes exist, the request is long-polled with a bound, so a client never
// busy-polls an idle stream and every request eventually gets an answer.
func (m *Manager) ReadWindow(ctx context.Context, rid, stream string, off, window int64) error {
	deadline := time.Now().Add(20 * time.Second)
	for {
		sent, err := m.readWindow(ctx, rid, stream, off, window)
		if err != nil || sent || time.Now().After(deadline) {
			if !sent && err == nil {
				_, err = m.readWindow(context.WithoutCancel(ctx), rid, stream, off, window)
			}
			return err
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(50 * time.Millisecond):
		}
	}
}

// readWindow sends whatever exists now and reports whether a frame went out.
func (m *Manager) readWindow(ctx context.Context, rid, stream string, off, window int64) (bool, error) {
	if stream != "out" && stream != "err" {
		return false, errors.New("stream must be out or err")
	}
	if off < 0 || window <= 0 {
		return false, errors.New("bad read window")
	}
	window = min(window, MaxWindow)
	m.mu.Lock()
	rec, err := Load(m.st, rid)
	m.mu.Unlock()
	if err != nil {
		return false, err
	}
	if rec == nil {
		return false, errUnknownRid{rid}
	}
	h := frame.Header{"t": "data", "ch": stream, "rid": rid, "off": off}
	if rec.Reclaimed {
		h["reclaimed"] = true
		return true, m.send.SendData(ctx, h, nil, hop.PrioOutput)
	}
	dir := m.st.LogDir(rid)
	if !Exists(dir, stream) {
		if !rec.Finished {
			return false, nil // the shim has not created its logs yet
		}
		h["eof"] = true
		return true, m.send.SendData(ctx, h, nil, hop.PrioOutput)
	}
	r, err := OpenReader(dir, stream)
	if err != nil {
		return false, err
	}
	defer r.Close()
	ch, err := r.Read(off, window)
	if err != nil {
		return false, err
	}
	if ch.Gap != nil {
		h["off"] = ch.Gap[0]
		h["gap"] = ch.Gap[:]
		return true, m.send.SendData(ctx, h, nil, hop.PrioOutput)
	}
	if len(ch.Data) == 0 && !rec.Finished {
		return false, nil
	}
	data := ch.Data
	endOff := ch.Total
	if rec.EndOff != nil {
		endOff = rec.EndOff[stream]
	}
	if rec.Finished {
		// A background writer keeps the log growing after the end record; the job's output is
		// what it reported, and the client rejects bytes past that end.
		data = data[:min(int64(len(data)), max(0, endOff-off))]
	}
	empty := len(data) == 0
	for len(data) > 0 {
		n := min(len(data), DataPayload)
		h["off"] = off
		h["eof"] = rec.Finished && off+int64(n) >= endOff
		if err := m.send.SendData(ctx, h, data[:n], hop.PrioOutput); err != nil {
			return true, err
		}
		off += int64(n)
		data = data[n:]
	}
	if empty {
		h["eof"] = rec.Finished && off >= endOff
		return true, m.send.SendData(ctx, h, nil, hop.PrioOutput)
	}
	return true, nil
}

// UnknownRid reports a request for a rid this agent has no record of.
func UnknownRid(rid string) error { return errUnknownRid{rid} }

type errUnknownRid struct{ rid string }

func (e errUnknownRid) Error() string { return "unknown rid " + e.rid }

// IsUnknownRid reports whether the error is an unknown_rid condition.
func IsUnknownRid(err error) bool {
	var e errUnknownRid
	return errors.As(err, &e)
}

// capForNewJob gives a new job half of the log budget the other jobs leave free, at most JobCap
// and never below the floor that keeps a command runnable. A job whose shim lives can still fill
// its whole cap, even after it ended (a background process keeps writing), so it counts with its
// cap; any other job's log can no longer grow and counts with the bytes it holds. Halving keeps
// room for the jobs that follow, so the caps of jobs started together stay within the budget.
func (m *Manager) capForNewJob() int64 {
	recs, err := List(m.st)
	if err != nil {
		m.Logf("log budget: %v", err)
	}
	var committed int64
	for _, r := range recs {
		if r.Reclaimed {
			continue
		}
		if m.shimLiveLocked(r.Rid) {
			committed += r.Cap
			continue
		}
		used, err := logUsage(m.st.LogDir(r.Rid))
		if err != nil {
			m.Logf("log usage of %s: %v", r.Rid, err)
		}
		committed += used
	}
	free := int64(state.LogsBudget) - committed
	return max(min(int64(state.JobCap), free/2), int64(state.MinJobCap))
}

// shimLiveLocked reports whether a shim holds rid's job lock; a lock that cannot be probed
// counts as held.
func (m *Manager) shimLiveLocked(rid string) bool {
	lk, err := openJobLock(lockPath(m.st, rid))
	if err != nil {
		return true
	}
	defer lk.close()
	free, err := lk.try()
	return err != nil || !free
}

func logUsage(dir string) (int64, error) {
	var total int64
	err := filepath.WalkDir(dir, func(_ string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return err
		}
		info, err := d.Info()
		if err != nil {
			return nil
		}
		total += info.Size()
		return nil
	})
	if errors.Is(err, fs.ErrNotExist) {
		return 0, nil
	}
	return total, err
}
