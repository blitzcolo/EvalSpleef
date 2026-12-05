//go:build windows

package jobs

import (
	"errors"
	"os"
	"time"
)

// launch cannot run jobs on Windows in version 1; runShim explains why.
func (m *Manager) launch(rec *Record, lk *jobLock) (*os.File, error) {
	return nil, errors.New("jobs: launching a shim is not implemented on windows")
}

func (m *Manager) watchLaunched(rid string, status *os.File) {}

func (m *Manager) attachWatcherLocked(rid string) {
	m.watching[rid] = true
	go func() {
		t := time.NewTicker(m.PollEvery)
		defer t.Stop()
		for range t.C {
			m.mu.Lock()
			rec, err := Load(m.st, rid)
			m.mu.Unlock()
			if err != nil || rec == nil || rec.Final() {
				return
			}
		}
	}()
}
