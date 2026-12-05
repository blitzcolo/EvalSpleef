// Package state owns the env-agent state directory (protocol.md section 6.1): meta/ with
// session and job records behind a reserved 16 MiB, logs/ with per-job output, atomic
// fsync-then-rename writes and incarnation-based clearing (section 6.2).
package state

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"sync"
	"syscall"
)

const (
	// MetaReserve is the preallocated metadata region.
	MetaReserve = 16 << 20
	// LogsBudget is the total log region budget.
	LogsBudget = 240 << 20
	// JobCap is the default per-job output cap.
	JobCap = 64 << 20
	// MinJobCap keeps a job runnable when the log budget is nearly exhausted.
	MinJobCap = 1 << 20
)

// Session is meta/session.json.
type Session struct {
	SessionID   string `json:"session_id,omitempty"`
	Epoch       int64  `json:"epoch"`
	StateRev    int64  `json:"state_rev"`
	Nonce       string `json:"nonce"`
	Incarnation string `json:"incarnation"`
}

// Store is one state directory.
type Store struct {
	Dir  string
	Meta string
	Logs string

	mu      sync.Mutex
	session Session
	reserve *os.File
}

// Options lets tests fix the incarnation inputs.
type Options struct {
	Dir       string
	BootID    func() (string, error)
	VMGenID   func() string
	NoReserve bool // tests that do not exercise the reserve skip the 16 MiB write
}

// RidRe is the request id grammar of section 3.1.
var RidRe = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)

// EnvIDRe is the env id grammar of section 3.1.
var EnvIDRe = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)

// Open opens or creates the state directory, computes the incarnation and clears everything
// when the stored incarnation differs from the computed one.
func Open(opts Options) (*Store, error) {
	if opts.Dir == "" {
		return nil, errors.New("state: no directory")
	}
	if opts.BootID == nil {
		opts.BootID = platformBootID
	}
	if opts.VMGenID == nil {
		opts.VMGenID = platformVMGenerationID
	}
	if err := os.MkdirAll(opts.Dir, 0o700); err != nil {
		return nil, err
	}
	if err := os.Chmod(opts.Dir, 0o700); err != nil {
		return nil, err
	}
	s := &Store{Dir: opts.Dir, Meta: filepath.Join(opts.Dir, "meta"), Logs: filepath.Join(opts.Dir, "logs")}
	var stored Session
	raw, err := os.ReadFile(s.sessionPath())
	switch {
	case err == nil:
		if err := json.Unmarshal(raw, &stored); err != nil {
			return nil, fmt.Errorf("state: session.json: %w", err)
		}
	case !errors.Is(err, fs.ErrNotExist):
		return nil, err
	}
	nonce := stored.Nonce
	if !validNonce(nonce) {
		nonce, err = randomHex(16)
		if err != nil {
			return nil, err
		}
	}
	inc, err := incarnation(nonce, opts)
	if err != nil {
		return nil, err
	}
	fresh := stored.Incarnation == "" || stored.Incarnation != inc
	if fresh {
		if err := s.clear(); err != nil {
			return nil, err
		}
		s.session = Session{Nonce: nonce, Incarnation: inc, StateRev: 1}
	} else {
		stored.Nonce, stored.Incarnation = nonce, inc
		s.session = stored
	}
	if err := s.layout(); err != nil {
		return nil, err
	}
	if !opts.NoReserve {
		if err := s.reserveMeta(); err != nil {
			return nil, err
		}
	}
	if !fresh {
		// A new agent_instance must advance state_rev (design: identifiers).
		s.session.StateRev++
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s, s.saveLocked()
}

func validNonce(s string) bool {
	if len(s) != 32 {
		return false
	}
	_, err := hex.DecodeString(s)
	return err == nil
}

func incarnation(nonce string, opts Options) (string, error) {
	boot, err := opts.BootID()
	if err != nil {
		return "", fmt.Errorf("state: boot id: %w", err)
	}
	h := sha256.New()
	fmt.Fprintf(h, "%s/%s/%s", boot, opts.VMGenID(), nonce)
	return hex.EncodeToString(h.Sum(nil)), nil
}

func randomHex(n int) (string, error) {
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return hex.EncodeToString(b), nil
}

// RandomInstance is the 128-bit hex instance identifier of section 3.1.
func RandomInstance() (string, error) { return randomHex(16) }

func (s *Store) layout() error {
	for _, d := range []string{s.Meta, s.JobsDir(), s.UploadsDir(), s.Logs} {
		if err := os.MkdirAll(d, 0o700); err != nil {
			return err
		}
		if err := os.Chmod(d, 0o700); err != nil {
			return err
		}
	}
	return nil
}

func (s *Store) clear() error {
	// Registered upload temporaries live next to their target, outside the state directory;
	// a session that ends with a new generation must not leave them behind (section 5.5).
	type reg struct {
		Rid  string `json:"rid"`
		Path string `json:"path"`
	}
	entriesGlob, _ := filepath.Glob(filepath.Join(s.UploadsDir(), "*.json"))
	for _, p := range entriesGlob {
		var r reg
		if err := ReadJSON(p, &r); err == nil && RidRe.MatchString(r.Rid) && filepath.IsAbs(r.Path) {
			_ = os.Remove(filepath.Join(filepath.Dir(r.Path), ".tmp."+r.Rid))
		}
	}
	entries, err := os.ReadDir(s.Dir)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	for _, e := range entries {
		if err := os.RemoveAll(filepath.Join(s.Dir, e.Name())); err != nil {
			return err
		}
	}
	return nil
}

// reserveMeta preallocates the 16 MiB metadata region so log growth cannot take that space.
// When a later metadata write fails for lack of space the reserve is released (Release).
func (s *Store) reserveMeta() error {
	p := filepath.Join(s.Meta, "reserve.bin")
	f, err := os.OpenFile(p, os.O_CREATE|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	st, err := f.Stat()
	if err != nil {
		f.Close()
		return err
	}
	if st.Size() < MetaReserve {
		if err := f.Truncate(MetaReserve); err != nil {
			f.Close()
			return err
		}
		if _, err := f.Seek(0, 0); err != nil {
			f.Close()
			return err
		}
		zero := make([]byte, 1<<20)
		for i := int64(0); i < MetaReserve; i += int64(len(zero)) {
			if _, err := f.Write(zero); err != nil {
				f.Close()
				return err
			}
		}
		if err := f.Sync(); err != nil {
			f.Close()
			return err
		}
	}
	s.reserve = f
	return nil
}

// Release frees the metadata reserve so a metadata write that ran out of space can be retried.
func (s *Store) Release() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.reserve == nil {
		return nil
	}
	p := s.reserve.Name()
	if err := s.reserve.Close(); err != nil {
		return err
	}
	s.reserve = nil
	return os.Remove(p)
}

func (s *Store) sessionPath() string { return filepath.Join(s.Meta, "session.json") }

// JobsDir returns meta/jobs.
func (s *Store) JobsDir() string { return filepath.Join(s.Meta, "jobs") }

// UploadsDir returns the registry of in-progress fput transfers.
func (s *Store) UploadsDir() string { return filepath.Join(s.Meta, "uploads") }

// LogDir returns logs/<rid>.
func (s *Store) LogDir(rid string) string { return filepath.Join(s.Logs, rid) }

// Snapshot returns a copy of the session state.
func (s *Store) Snapshot() Session {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.session
}

// Update mutates the session under the store lock and persists it atomically.
func (s *Store) Update(fn func(*Session)) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	fn(&s.session)
	return s.saveLocked()
}

// Bump advances state_rev and persists it.
func (s *Store) Bump() (int64, error) {
	var rev int64
	err := s.Update(func(se *Session) { se.StateRev++; rev = se.StateRev })
	return rev, err
}

func (s *Store) saveLocked() error {
	raw, err := json.Marshal(s.session)
	if err != nil {
		return err
	}
	return AtomicWrite(s.sessionPath(), raw, 0o600)
}

// AtomicWrite writes a temporary file in the same directory, fsyncs, renames onto path and
// fsyncs the directory.
func AtomicWrite(path string, data []byte, perm fs.FileMode) error {
	dir := filepath.Dir(path)
	tmp, err := os.CreateTemp(dir, ".write-*")
	if err != nil {
		return err
	}
	name := tmp.Name()
	defer os.Remove(name)
	if err := tmp.Chmod(perm); err != nil {
		tmp.Close()
		return err
	}
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Rename(name, path); err != nil {
		return err
	}
	d, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}

// WriteJSON persists v atomically with 0600 permissions.
func WriteJSON(path string, v any) error {
	raw, err := json.Marshal(v)
	if err != nil {
		return err
	}
	return AtomicWrite(path, raw, 0o600)
}

// WriteJSON is WriteJSON plus the reserve release: when the metadata region runs out of space
// the preallocated 16 MiB is given back and the write retried once, so a full log region can
// never make a new command's intent unwritable.
func (s *Store) WriteJSON(path string, v any) error {
	err := WriteJSON(path, v)
	if err == nil || !errors.Is(err, syscall.ENOSPC) {
		return err
	}
	if rerr := s.Release(); rerr != nil {
		return errors.Join(err, rerr)
	}
	return WriteJSON(path, v)
}

// ReadJSON decodes a JSON file; a missing file returns fs.ErrNotExist.
func ReadJSON(path string, v any) error {
	raw, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	return json.Unmarshal(raw, v)
}
