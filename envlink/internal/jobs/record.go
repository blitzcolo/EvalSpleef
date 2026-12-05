package jobs

import (
	"errors"
	"fmt"
	"io/fs"
	"path/filepath"
	"strconv"
	"strings"

	"evalspleef/envlink/internal/state"
)

// Record is meta/jobs/<rid>.json: intent, start marker, end record and acknowledgement state
// in one atomically replaced document. The shim owns it from the start marker to the end
// record; the agent owns it before and after.
type Record struct {
	Rid        string            `json:"rid"`
	Argv       []string          `json:"argv,omitempty"`
	Shell      string            `json:"shell,omitempty"`
	Cwd        string            `json:"cwd,omitempty"`
	Env        map[string]string `json:"env,omitempty"`
	TimeoutS   float64           `json:"timeout_s,omitempty"`
	Background bool              `json:"background,omitempty"`
	Cap        int64             `json:"cap"`
	WrittenAt  int64             `json:"written_at"`

	Started    bool             `json:"started"`
	StartedAt  int64            `json:"started_at,omitempty"`
	Finished   bool             `json:"finished"`
	ExitCode   int              `json:"exit_code"`
	DurationS  float64          `json:"duration_s"`
	TimedOut   bool             `json:"timed_out,omitempty"`
	EndOff     map[string]int64 `json:"end_off,omitempty"`
	Truncated  bool             `json:"truncated"`
	EventAcked bool             `json:"event_acked"`
	Reclaimed  bool             `json:"reclaimed"`
	Unknown    bool             `json:"unknown"`
}

// Command returns the argv to execute: the request's argv, or a shell running its script.
func (r *Record) Command() ([]string, error) {
	if len(r.Argv) > 0 {
		return r.Argv, nil
	}
	if r.Shell != "" {
		return []string{shellPath, "-c", r.Shell}, nil
	}
	return nil, errors.New("jobs: exec needs argv or shell")
}

// Final reports whether the job has a terminal state to report.
func (r *Record) Final() bool { return r.Finished || r.Unknown }

// State is the job event state of protocol.md section 5.3.
func (r *Record) State() string {
	switch {
	case r.Unknown:
		return "unknown"
	case r.Finished && r.Reclaimed:
		return "reclaimed"
	case r.Finished:
		return "exited"
	case r.Started:
		return "running"
	default:
		return "accepted"
	}
}

// ValidateExecRequest checks an exec control frame at the trust boundary.
func ValidateExecRequest(rid string, argv []string, shell string, env map[string]string, timeout float64) error {
	if !state.RidRe.MatchString(rid) {
		return fmt.Errorf("bad rid %q", rid)
	}
	if len(argv) == 0 && shell == "" {
		return errors.New("exec needs argv or shell")
	}
	if len(argv) > 0 && shell != "" {
		return errors.New("exec takes argv or shell, not both")
	}
	if timeout < 0 {
		return errors.New("negative timeout_s")
	}
	for k := range env {
		if k == "" || strings.Contains(k, "=") || strings.ContainsRune(k, 0) {
			return fmt.Errorf("bad env key %q", k)
		}
	}
	return nil
}

// recordPath is the job record; the ".reclaim" sibling tells a live shim to close its logs.
func recordPath(st *state.Store, rid string) string {
	return filepath.Join(st.JobsDir(), rid+".json")
}

func lockPath(st *state.Store, rid string) string {
	return filepath.Join(st.JobsDir(), rid+".lock")
}

func reclaimPath(st *state.Store, rid string) string {
	return filepath.Join(st.JobsDir(), rid+".reclaim")
}

// Load reads a job record; a missing record returns nil, nil.
func Load(st *state.Store, rid string) (*Record, error) {
	if !state.RidRe.MatchString(rid) {
		return nil, fmt.Errorf("jobs: bad rid %q", rid)
	}
	var r Record
	err := state.ReadJSON(recordPath(st, rid), &r)
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &r, nil
}

// Save persists the record atomically.
func Save(st *state.Store, r *Record) error {
	return st.WriteJSON(recordPath(st, r.Rid), r)
}

// List returns every job record in the state directory.
func List(st *state.Store) ([]*Record, error) {
	entries, err := filepath.Glob(filepath.Join(st.JobsDir(), "*.json"))
	if err != nil {
		return nil, err
	}
	out := make([]*Record, 0, len(entries))
	for _, p := range entries {
		var r Record
		if err := state.ReadJSON(p, &r); err != nil {
			return nil, err
		}
		out = append(out, &r)
	}
	return out, nil
}

func (r *Record) String() string {
	return r.Rid + ":" + r.State() + ":" + strconv.Itoa(r.ExitCode)
}
