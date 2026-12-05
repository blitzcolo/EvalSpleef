//go:build !windows

package jobs

import (
	"os"
	"os/exec"
	"syscall"
	"time"
)

// launch starts the shim with the job lock and a status pipe inherited as fd 3 and fd 4. The
// parent drops its own lock copy, so the lock's lifetime is exactly the shim's.
func (m *Manager) launch(rec *Record, lk *jobLock) (*os.File, error) {
	statusR, statusW, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	cmd := exec.Command(m.ShimPath, "shim", "--state", m.st.Dir, "--rid", rec.Rid, "--run-as", m.RunAs)
	cmd.ExtraFiles = []*os.File{lk.f, statusW}
	// The shim gets an empty environment: no ENVLINK_* value can travel through it.
	cmd.Env = []string{}
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	// Shim diagnostics go to the agent's stderr; the job's own output stays in its logs.
	cmd.Stdout = os.Stderr
	cmd.Stderr = os.Stderr
	err = cmd.Start()
	statusW.Close()
	// Closing the parent's descriptor releases nothing while the shim holds the same open
	// file description; an explicit LOCK_UN here would drop the shim's lock.
	lk.detach()
	if err != nil {
		statusR.Close()
		return nil, err
	}
	go func() {
		_ = cmd.Wait()
	}()
	return statusR, nil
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
	// The shim died after its start marker: the reconcile rules report it unknown.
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
		m.mu.Unlock()
		if err != nil {
			m.Logf("adopt %s: %v", rid, err)
		}
	}
}
