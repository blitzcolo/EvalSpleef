package agent

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strconv"
	"sync"

	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/jobs"
	"evalspleef/envlink/internal/state"
)

var (
	errNotFound   = errors.New("not found")
	errPathDenied = errors.New("path denied")
	errTargetBusy = errors.New("target busy")
)

// upload is one registered in-progress write: meta/uploads/<rid>.json plus the temporary
// file .tmp.<rid> next to the target, so a rename is atomic on the same filesystem.
type upload struct {
	Rid      string `json:"rid"`
	Path     string `json:"path"`
	Size     int64  `json:"size"`
	SHA256   string `json:"sha256"`
	Mode     string `json:"mode,omitempty"`
	Complete bool   `json:"-"` // the target already holds exactly these bytes

	f *os.File
}

type files struct {
	st    *state.Store
	send  jobs.Sender
	owner *owner
	mu    sync.Mutex
	ups   map[string]*upload
}

func newFiles(st *state.Store, send jobs.Sender, own *owner) *files {
	return &files{st: st, send: send, owner: own, ups: map[string]*upload{}}
}

func (f *files) reply(rid string, h frame.Header) {
	h["rid"] = rid
	f.send.SendCtl(h)
}

func (f *files) fail(rid, code, msg string) {
	f.send.SendCtl(errorHeader(rid, code, msg))
}

func (f *files) handle(ctx context.Context, h frame.Header) {
	rid := h.Str("rid")
	if !state.RidRe.MatchString(rid) {
		f.fail(rid, "bad_request", "bad rid")
		return
	}
	var err error
	switch h.Str("k") {
	case "fstat":
		err = f.stat(rid, h.Str("path"))
	case "fput.begin":
		err = f.begin(ctx, h)
	case "fput.commit":
		err = f.commit(rid)
	case "fput.abort":
		err = f.abort(rid)
	case "fget":
		off, _ := h.Int("off")
		window, _ := h.Int("max")
		err = f.get(ctx, rid, h.Str("path"), off, window)
	default:
		err = errors.New("unknown file kind")
	}
	if err != nil {
		f.fail(rid, codeFor(err), err.Error())
	}
}

// checkPath accepts absolute, clean paths only. The sandbox side is trusted to name paths,
// but a relative or unclean path would make the temporary file land somewhere unintended.
func checkPath(p string) (string, error) {
	if p == "" || !filepath.IsAbs(p) {
		return "", fmt.Errorf("%w: %q must be absolute", errPathDenied, p)
	}
	clean := filepath.Clean(p)
	if clean != p {
		return "", fmt.Errorf("%w: %q is not clean", errPathDenied, p)
	}
	return clean, nil
}

func tmpPath(rid, path string) string {
	return filepath.Join(filepath.Dir(path), ".tmp."+rid)
}

func (f *files) registryPath(rid string) string {
	return filepath.Join(f.st.UploadsDir(), rid+".json")
}

func (f *files) stat(rid, path string) error {
	path, err := checkPath(path)
	if err != nil {
		return err
	}
	st, err := os.Stat(path)
	if errors.Is(err, fs.ErrNotExist) {
		f.reply(rid, frame.Header{"k": "fstat.r", "exists": false})
		return nil
	}
	if err != nil {
		return err
	}
	h := frame.Header{"k": "fstat.r", "exists": true, "size": st.Size(), "dir": st.IsDir()}
	if !st.IsDir() {
		sum, err := fileHash(path)
		if err != nil {
			return err
		}
		h["sha256"] = sum
	}
	f.reply(rid, h)
	return nil
}

func (f *files) begin(ctx context.Context, h frame.Header) error {
	rid, path := h.Str("rid"), h.Str("path")
	path, err := checkPath(path)
	if err != nil {
		return err
	}
	size, _ := h.Int("size")
	sum := h.Str("sha256")
	if size < 0 || len(sum) != sha256.Size*2 {
		return errors.New("bad size or sha256")
	}
	if _, err := hex.DecodeString(sum); err != nil {
		return errors.New("sha256 must be hex")
	}
	mode := h.Str("mode")
	if mode != "" {
		if _, err := strconv.ParseUint(mode, 8, 32); err != nil {
			return fmt.Errorf("bad mode %q", mode)
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	up := f.ups[rid]
	if up == nil {
		var reg upload
		err := state.ReadJSON(f.registryPath(rid), &reg)
		switch {
		case err == nil:
			if reg.Path != path || reg.Size != size || reg.SHA256 != sum {
				return errors.New("rid already names a different transfer")
			}
			up = &reg
		case errors.Is(err, fs.ErrNotExist):
			up = &upload{Rid: rid, Path: path, Size: size, SHA256: sum, Mode: mode}
		default:
			return err
		}
	}
	if up.Path != path || up.Size != size || up.SHA256 != sum {
		return errors.New("rid already names a different transfer")
	}
	if up.f == nil && !up.Complete {
		// A target that already holds exactly these bytes (a commit whose answer was lost)
		// completes the transfer without writing anything again.
		if st, err := os.Stat(path); err == nil && st.Size() == size && st.Mode().IsRegular() {
			if targetSum, err := fileHash(path); err == nil && targetSum == sum {
				up.Complete = true
				f.ups[rid] = up
				f.reply(rid, frame.Header{"k": "fput.r", "have": size, "prefix_sha256": sum})
				return nil
			}
		}
		if err := f.owner.mkdirAll(filepath.Dir(path)); err != nil {
			return err
		}
		file, err := os.OpenFile(tmpPath(rid, path), os.O_CREATE|os.O_RDWR, 0o600)
		if err != nil {
			return err
		}
		up.f = file
	}
	st, err := up.f.Stat()
	if err != nil {
		return err
	}
	have := st.Size()
	prefix, err := hashPrefix(up.f, have)
	if err != nil {
		return err
	}
	if err := f.st.WriteJSON(f.registryPath(rid), up); err != nil {
		return err
	}
	f.ups[rid] = up
	f.reply(rid, frame.Header{"k": "fput.r", "have": have, "prefix_sha256": prefix})
	return nil
}

// data accepts a chunk only when its offset is exactly the current length; anything else is
// dropped, so a reconnect never duplicates or skips bytes.
func (f *files) data(h frame.Header, payload []byte) {
	rid := h.Str("rid")
	off, _ := h.Int("off")
	f.mu.Lock()
	defer f.mu.Unlock()
	up := f.ups[rid]
	if up == nil || up.f == nil {
		return
	}
	st, err := up.f.Stat()
	if err != nil || st.Size() != off {
		return
	}
	if off+int64(len(payload)) > up.Size {
		return
	}
	if _, err := up.f.WriteAt(payload, off); err != nil {
		f.fail(rid, "internal", err.Error())
	}
}

func (f *files) commit(rid string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	up := f.ups[rid]
	if up == nil {
		return jobs.UnknownRid(rid)
	}
	if up.f == nil && !up.Complete {
		// A commit whose rename failed closed the temporary file; fput.begin reopens it.
		return errors.New("no open write for this rid; send fput.begin again")
	}
	if up.Complete {
		if sum, err := fileHash(up.Path); err != nil || sum != up.SHA256 {
			return errors.New("target changed under a completed transfer")
		}
		delete(f.ups, rid)
		_ = os.Remove(f.registryPath(rid))
		rev, err := f.st.Bump()
		if err != nil {
			return err
		}
		f.send.SendCtl(frame.Header{"k": "fput.done", "rid": rid, "ok": true, "state_rev": rev})
		return nil
	}
	st, err := up.f.Stat()
	if err != nil {
		return err
	}
	if st.Size() != up.Size {
		return fmt.Errorf("incomplete write: %d of %d bytes", st.Size(), up.Size)
	}
	sum, err := hashPrefix(up.f, st.Size())
	if err != nil {
		return err
	}
	if sum != up.SHA256 {
		_ = f.dropLocked(up)
		f.send.SendCtl(frame.Header{"k": "fput.done", "rid": rid, "ok": false, "code": "hash_mismatch", "msg": "whole-file sha256 differs", "state_rev": f.st.Snapshot().StateRev})
		return nil
	}
	if up.Mode != "" {
		mode, _ := strconv.ParseUint(up.Mode, 8, 32)
		if err := up.f.Chmod(fs.FileMode(mode)); err != nil {
			return err
		}
	}
	if err := f.owner.give(up.f); err != nil {
		return err
	}
	if err := up.f.Sync(); err != nil {
		return err
	}
	err = up.f.Close()
	up.f = nil
	if err != nil {
		return err
	}
	if err := renameIntoPlace(tmpPath(rid, up.Path), up.Path); err != nil {
		return err
	}
	if d, err := os.Open(filepath.Dir(up.Path)); err == nil {
		_ = d.Sync()
		_ = d.Close()
	}
	delete(f.ups, rid)
	if err := os.Remove(f.registryPath(rid)); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	rev, err := f.st.Bump()
	if err != nil {
		return err
	}
	f.send.SendCtl(frame.Header{"k": "fput.done", "rid": rid, "ok": true, "state_rev": rev})
	return nil
}

func (f *files) abort(rid string) error {
	f.mu.Lock()
	up := f.ups[rid]
	if up == nil {
		// The registry may exist without an in-memory handle after an agent restart.
		var reg upload
		if err := state.ReadJSON(f.registryPath(rid), &reg); err == nil {
			up = &reg
		}
	}
	var err error
	if up != nil {
		err = f.dropLocked(up)
	}
	f.mu.Unlock()
	if err != nil {
		return err
	}
	f.send.SendCtl(frame.Header{"k": "fput.done", "rid": rid, "ok": false, "code": "aborted", "msg": "write aborted", "state_rev": f.st.Snapshot().StateRev})
	return nil
}

// dropLocked removes the temporary file and the registry; the caller holds f.mu.
func (f *files) dropLocked(up *upload) error {
	delete(f.ups, up.Rid)
	if up.f != nil {
		_ = up.f.Close()
	}
	_ = os.Remove(tmpPath(up.Rid, up.Path))
	err := os.Remove(f.registryPath(up.Rid))
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	return err
}

// endSession removes every registered write with its temporary file. An attach supersedes the
// previous client's session, whose epoch is fenced from then on, so none of its writes can
// resume (section 5.5: temporary files of a session are removed when the session ends).
func (f *files) endSession() error {
	f.mu.Lock()
	defer f.mu.Unlock()
	var errs []error
	for _, up := range f.ups {
		errs = append(errs, f.dropLocked(up))
	}
	// Writes registered before an agent restart have no in-memory handle.
	regs, err := filepath.Glob(filepath.Join(f.st.UploadsDir(), "*.json"))
	if err != nil {
		return err
	}
	for _, p := range regs {
		var reg upload
		if err := state.ReadJSON(p, &reg); err != nil {
			errs = append(errs, err)
			continue
		}
		errs = append(errs, f.dropLocked(&reg))
	}
	return errors.Join(errs...)
}

func (f *files) get(ctx context.Context, rid, path string, off, window int64) error {
	path, err := checkPath(path)
	if err != nil {
		return err
	}
	if off < 0 || window <= 0 {
		return errors.New("bad read window")
	}
	window = min(window, jobs.MaxWindow)
	file, err := os.Open(path)
	if errors.Is(err, fs.ErrNotExist) {
		return fmt.Errorf("%w: %s", errNotFound, path)
	}
	if err != nil {
		return err
	}
	defer file.Close()
	st, err := file.Stat()
	if err != nil {
		return err
	}
	if st.IsDir() {
		return errors.New("is a directory")
	}
	size := st.Size()
	sum, err := fileHash(path)
	if err != nil {
		return err
	}
	sentEOF := false
	h := frame.Header{"t": "data", "ch": "fget", "rid": rid, "off": off}
	for sent := int64(0); sent < window && off < size; {
		n := min(int64(jobs.DataPayload), min(window-sent, size-off))
		buf := make([]byte, n)
		if _, err := file.ReadAt(buf, off); err != nil && !errors.Is(err, io.EOF) {
			return err
		}
		h["off"] = off
		if off+int64(len(buf)) >= size {
			h["eof"] = true
			h["size"] = size
			h["sha256"] = sum
			sentEOF = true
		}
		if err := f.send.SendData(ctx, h, buf, hop.PrioFile); err != nil {
			return err
		}
		off += int64(len(buf))
		sent += int64(len(buf))
	}
	if off >= size && !sentEOF {
		h["off"] = off
		h["eof"] = true
		h["size"] = size
		h["sha256"] = sum
		if err := f.send.SendData(ctx, h, nil, hop.PrioFile); err != nil {
			return err
		}
	}
	return nil
}

func hashPrefix(f *os.File, n int64) (string, error) {
	h := sha256.New()
	if _, err := f.Seek(0, 0); err != nil {
		return "", err
	}
	if _, err := io.CopyN(h, f, n); err != nil && !errors.Is(err, io.EOF) {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

func fileHash(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}
