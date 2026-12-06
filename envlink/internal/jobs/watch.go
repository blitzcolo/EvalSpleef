package jobs

import (
	"os"
	"os/exec"
	"time"
)

// shimStarted is a test-only hook: it receives each launched shim's pid and a channel closed
// once that process is gone, so tests kill and await a shim without searching for it.
var shimStarted func(rid string, pid int, exited <-chan struct{})

// reap waits for a launched shim so it never lingers as a zombie.
func reap(rid string, cmd *exec.Cmd) {
	exited := make(chan struct{})
	if shimStarted != nil {
		shimStarted(rid, cmd.Process.Pid, exited)
	}
	go func() {
		_ = cmd.Wait()
		close(exited)
	}()
}

func (m *Manager) watchLaunched(rid string, status *os.File) {
	buf := make([]byte, 1)
	_, _ = status.Read(buf)
	_ = status.Close()
	m.mu.Lock()
	defer m.mu.Unlock()
	rec, err := Load(m.st, rid)
	if err != nil || rec == nil {
		m.Logf("watch %s: %v", rid, err)
		return
	}
	if rec.Final() {
		_ = m.finalizeLocked(rec)
		return
	}
	// This agent launched the shim and is still alive, so a shim gone without its start marker
	// failed by itself (it cannot start); starting it again would loop forever.
	if !rec.Started {
		m.Logf("shim for %s exited before its start marker", rid)
		if err := m.markUnknownLocked(rec); err != nil {
			m.Logf("mark %s unknown: %v", rid, err)
		}
		return
	}
	// The shim died after its start marker: the reconcile rules report it unknown. Its lock can
	// outlive the status pipe for a moment (the dying process's handles close after the pipe's
	// EOF); reconcile then attaches a poll watcher, which this launch watch must not shadow.
	delete(m.watching, rid)
	if err := m.reconcileLocked(rec); err != nil {
		m.Logf("reconcile after shim exit %s: %v", rid, err)
	}
}

func (m *Manager) attachWatcherLocked(rid string) {
	if m.watching[rid] {
		return
	}
	m.watching[rid] = true
	go m.pollWatch(rid)
}

// pollWatch adopts a job this process did not launch (after an agent restart) and discovers
// the shim's exit or death on its own.
func (m *Manager) pollWatch(rid string) {
	t := time.NewTicker(m.PollEvery)
	defer t.Stop()
	for range t.C {
		m.mu.Lock()
		rec, err := Load(m.st, rid)
		if err != nil || rec == nil {
			m.Logf("poll %s: %v", rid, err)
			delete(m.watching, rid)
			m.mu.Unlock()
			return
		}
		if rec.Final() {
			_ = m.finalizeLocked(rec)
			m.mu.Unlock()
			return
		}
		lk, err := openJobLock(lockPath(m.st, rid))
		if err != nil {
			m.mu.Unlock()
			continue
		}
		held, err := lk.try()
		lk.close()
		m.mu.Unlock()
		if err != nil || !held {
			continue
		}
		m.mu.Lock()
		rec, err = Load(m.st, rid)
		if err == nil && rec != nil && !rec.Final() {
			err = m.reconcileLocked(rec)
		}
		// A reconcile that settled the job (unknown) stopped watching it; finalizing it again on
		// the next tick would repeat its event.
		settled := !m.watching[rid]
		m.mu.Unlock()
		if err != nil {
			m.Logf("adopt %s: %v", rid, err)
		}
		if settled {
			return
		}
	}
}
