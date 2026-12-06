package agent

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"

	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/state"
)

// ErrUpdated ends Run after a self-update installed a new binary. The caller restarts the
// process on it (re-exec on Unix, the service manager on Windows); shims keep running and the
// next agent adopts them from the state directory (design mechanism 5).
var ErrUpdated = errors.New("agent: binary updated; restart required")

var errHashMismatch = errors.New("hash_mismatch")

// update handles the update control kind: replace the agent's binary with the staged file named
// by path once its size and SHA-256 match, then restart. The answer comes from the agent that
// runs the requested binary: the client re-sends the request after the restart's control-flow
// reset, and an agent whose own binary already has the requested hash answers update.r. That makes
// a repeated rid idempotent without any stored record.
func (a *Agent) update(h frame.Header) {
	rid, src, want := h.Str("rid"), h.Str("path"), strings.ToLower(h.Str("sha256"))
	size, _ := h.Int("size")
	if !state.RidRe.MatchString(rid) || !filepath.IsAbs(src) || len(want) != sha256.Size*2 || size <= 0 {
		a.SendCtl(errorHeader(rid, "bad_request", "update needs rid, an absolute path, size and sha256"))
		return
	}
	have, err := fileSHA256(a.exe)
	if err != nil {
		a.SendCtl(errorHeader(rid, "internal", "hash own binary: "+err.Error()))
		return
	}
	if have == want {
		a.SendCtl(frame.Header{"k": "update.r", "rid": rid, "sha256": have, "agent_instance": a.instance})
		return
	}
	staged, err := stageBinary(src, a.exe, rid, size, want)
	if err != nil {
		code := "internal"
		switch {
		case errors.Is(err, fs.ErrNotExist):
			code = "not_found"
		case errors.Is(err, errHashMismatch):
			code = "hash_mismatch"
		}
		a.SendCtl(errorHeader(rid, code, err.Error()))
		return
	}
	if err := installBinary(staged, a.exe, a.instance); err != nil {
		_ = os.Remove(staged)
		a.SendCtl(errorHeader(rid, "internal", "install: "+err.Error()))
		return
	}
	_ = os.Remove(src)
	a.logf("update %s: installed %s over %s; restarting", rid, want, a.exe)
	a.mu.Lock()
	a.updated = true
	stop := a.stopRun
	a.mu.Unlock()
	stop(ErrUpdated)
}

// stageBinary copies src next to exe and checks the copy, not src: src belongs to the run-as
// account, which could change it after any check made on src itself.
func stageBinary(src, exe, rid string, size int64, want string) (string, error) {
	in, err := os.Open(src)
	if err != nil {
		return "", err
	}
	defer in.Close()
	staged := filepath.Join(filepath.Dir(exe), "."+filepath.Base(exe)+"."+rid+".new")
	out, err := os.OpenFile(staged, os.O_CREATE|os.O_TRUNC|os.O_WRONLY, 0o700)
	if err != nil {
		return "", err
	}
	sum := sha256.New()
	n, err := io.Copy(io.MultiWriter(out, sum), io.LimitReader(in, size+1))
	if err == nil {
		err = out.Sync()
	}
	if cerr := out.Close(); err == nil {
		err = cerr
	}
	if err == nil && (n != size || hex.EncodeToString(sum.Sum(nil)) != want) {
		err = fmt.Errorf("%w: staged file has %d bytes, sha256 %x; want %d bytes, %s", errHashMismatch, n, sum.Sum(nil), size, want)
	}
	if err != nil {
		_ = os.Remove(staged)
		return "", err
	}
	return staged, nil
}

func fileSHA256(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	sum := sha256.New()
	if _, err := io.Copy(sum, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(sum.Sum(nil)), nil
}
