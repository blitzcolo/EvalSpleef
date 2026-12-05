package agent

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sync"
	"testing"

	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/jobs"
	"evalspleef/envlink/internal/state"
)

func copyHeader(h frame.Header) frame.Header {
	c := frame.Header{}
	for k, v := range h {
		c[k] = v
	}
	return c
}

type fileCapture struct {
	mu    sync.Mutex
	ctls  []frame.Header
	datas []frame.Frame
}

func (c *fileCapture) SendCtl(h frame.Header) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.ctls = append(c.ctls, copyHeader(h))
}

func (c *fileCapture) SendData(_ context.Context, h frame.Header, payload []byte, _ hop.Prio) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.datas = append(c.datas, frame.Frame{H: copyHeader(h), Payload: append([]byte(nil), payload...)})
	return nil
}

func (c *fileCapture) last() frame.Header {
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.ctls) == 0 {
		return nil
	}
	return c.ctls[len(c.ctls)-1]
}

func (c *fileCapture) collected(rid, ch string) ([]byte, frame.Header) {
	c.mu.Lock()
	defer c.mu.Unlock()
	var out []byte
	var last frame.Header
	for _, f := range c.datas {
		if f.H.Str("rid") == rid && f.H.Str("ch") == ch {
			off, _ := f.H.Int("off")
			if off != int64(len(out)) {
				panic(fmt.Sprintf("non-contiguous %s chunk at %d", ch, off))
			}
			out = append(out, f.Payload...)
			last = f.H
		}
	}
	return out, last
}

func testFiles(t *testing.T) (*files, *fileCapture) {
	t.Helper()
	st, err := state.Open(state.Options{Dir: t.TempDir(), NoReserve: true, BootID: func() (string, error) { return "b", nil }})
	if err != nil {
		t.Fatal(err)
	}
	cap := &fileCapture{}
	return newFiles(st, cap, nil), cap
}

func beginFrame(rid, path string, data []byte) frame.Header {
	sum := sha256.Sum256(data)
	return frame.Header{"k": "fput.begin", "rid": rid, "path": path, "size": len(data), "sha256": hex.EncodeToString(sum[:]), "mode": "0644"}
}

func TestFputContiguousOffsetsAndCommit(t *testing.T) {
	f, cap := testFiles(t)
	dir := t.TempDir()
	target := filepath.Join(dir, "out.bin")
	data := []byte("hello world, this is a file")
	ctx := context.Background()
	f.handle(ctx, beginFrame("w1", target, data))
	h := cap.last()
	if h.Str("k") != "fput.r" {
		t.Fatalf("%v", h)
	}
	if have, _ := h.Int("have"); have != 0 {
		t.Fatalf("have %d", have)
	}

	// A chunk at the wrong offset must be dropped, not written.
	f.data(frame.Header{"ch": "fput", "rid": "w1", "off": 3}, []byte("junk"))
	f.data(frame.Header{"ch": "fput", "rid": "w1", "off": 0}, data[:10])
	f.data(frame.Header{"ch": "fput", "rid": "w1", "off": 10}, data[10:])
	if _, err := os.Stat(target); !os.IsNotExist(err) {
		t.Fatal("the target must not exist before commit")
	}
	f.handle(ctx, frame.Header{"k": "fput.commit", "rid": "w1"})
	if h := cap.last(); h.Str("k") != "fput.done" || !h.Bool("ok") {
		t.Fatalf("commit: %v", h)
	}
	got, err := os.ReadFile(target)
	if err != nil || !bytes.Equal(got, data) {
		t.Fatalf("target %q %v", got, err)
	}
	if _, err := os.Stat(filepath.Join(dir, ".tmp.w1")); !os.IsNotExist(err) {
		t.Fatal("temporary file left behind")
	}
	if st, err := os.Stat(target); err != nil || st.Mode().Perm() != modeAfterChmod(0o644) {
		t.Fatalf("mode %v", st.Mode())
	}
}

func TestFputResumeWithPrefixHashMismatch(t *testing.T) {
	f, cap := testFiles(t)
	dir := t.TempDir()
	target := filepath.Join(dir, "out.bin")
	good := []byte("correct-prefix-and-rest")
	wrong := append([]byte("corrupted-XX"), good[12:]...)
	ctx := context.Background()

	// A previous attempt left 12 bytes that differ from what the client holds.
	if err := os.WriteFile(filepath.Join(dir, ".tmp.w2"), wrong[:12], 0o600); err != nil {
		t.Fatal(err)
	}
	f.handle(ctx, beginFrame("w2", target, good))
	h := cap.last()
	have, _ := h.Int("have")
	if have != 12 {
		t.Fatalf("have %d, want the 12 bytes on disk", have)
	}
	want := sha256.Sum256(good[:12])
	if h.Str("prefix_sha256") == hex.EncodeToString(want[:]) {
		t.Fatal("the agent must report the on-disk prefix hash, which differs here")
	}
	got := sha256.Sum256(wrong[:12])
	if h.Str("prefix_sha256") != hex.EncodeToString(got[:]) {
		t.Fatal("prefix hash does not describe the bytes on disk")
	}

	// The client aborts, then starts again with a new rid; the temporary file is removed.
	f.handle(ctx, frame.Header{"k": "fput.abort", "rid": "w2"})
	if h := cap.last(); h.Str("code") != "aborted" {
		t.Fatalf("abort: %v", h)
	}
	if _, err := os.Stat(filepath.Join(dir, ".tmp.w2")); !os.IsNotExist(err) {
		t.Fatal("aborted temporary file still present")
	}
	f.handle(ctx, beginFrame("w3", target, good))
	h = cap.last()
	if have, _ := h.Int("have"); have != 0 {
		t.Fatalf("new rid resumes at %d, want 0", have)
	}
	f.data(frame.Header{"ch": "fput", "rid": "w3", "off": 0}, good)
	f.handle(ctx, frame.Header{"k": "fput.commit", "rid": "w3"})
	if h := cap.last(); !h.Bool("ok") {
		t.Fatalf("commit after abort+retry: %v", h)
	}
}

func TestFputCommitHashMismatchRemovesTemp(t *testing.T) {
	f, cap := testFiles(t)
	dir := t.TempDir()
	target := filepath.Join(dir, "x")
	data := []byte("expected")
	ctx := context.Background()
	f.handle(ctx, beginFrame("w4", target, data))
	f.data(frame.Header{"ch": "fput", "rid": "w4", "off": 0}, []byte("tampered"))
	f.handle(ctx, frame.Header{"k": "fput.commit", "rid": "w4"})
	h := cap.last()
	if h.Str("k") != "fput.done" || h.Bool("ok") || h.Str("code") != "hash_mismatch" {
		t.Fatalf("commit of corrupted data: %v", h)
	}
	if _, err := os.Stat(target); !os.IsNotExist(err) {
		t.Fatal("a corrupted upload must never reach the target path")
	}
	if _, err := os.Stat(filepath.Join(dir, ".tmp.w4")); !os.IsNotExist(err) {
		t.Fatal("corrupted temporary file must be dropped so the next begin starts at 0")
	}
}

func TestFputIncompleteCommit(t *testing.T) {
	f, cap := testFiles(t)
	target := filepath.Join(t.TempDir(), "x")
	data := []byte("0123456789")
	ctx := context.Background()
	f.handle(ctx, beginFrame("w5", target, data))
	f.data(frame.Header{"ch": "fput", "rid": "w5", "off": 0}, data[:4])
	f.handle(ctx, frame.Header{"k": "fput.commit", "rid": "w5"})
	if h := cap.last(); h.Str("k") != "error" {
		t.Fatalf("committing a partial file must fail, got %v", h)
	}
	if _, err := os.Stat(target); !os.IsNotExist(err) {
		t.Fatal("partial file at the target")
	}
	// The client gives the write up; that closes and removes the temporary file.
	f.handle(ctx, frame.Header{"k": "fput.abort", "rid": "w5"})
	if h := cap.last(); h.Str("code") != "aborted" {
		t.Fatalf("abort: %v", h)
	}
}

func TestFgetWindowsAndHash(t *testing.T) {
	f, cap := testFiles(t)
	path := filepath.Join(t.TempDir(), "big.bin")
	data := make([]byte, 100000)
	for i := range data {
		data[i] = byte(i * 31)
	}
	if err := os.WriteFile(path, data, 0o644); err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	// Two windows; each must be contiguous and only the last frame carries eof.
	f.handle(ctx, frame.Header{"k": "fget", "rid": "r1", "path": path, "off": 0, "max": 60000})
	got, last := cap.collected("r1", "fget")
	if !bytes.Equal(got, data[:60000]) {
		t.Fatalf("first window %d bytes", len(got))
	}
	if last.Bool("eof") {
		t.Fatal("window end is not eof")
	}
	f.handle(ctx, frame.Header{"k": "fget", "rid": "r1", "path": path, "off": 60000, "max": 1 << 20})
	got, last = cap.collected("r1", "fget")
	if !bytes.Equal(got, data) {
		t.Fatal("windows do not reassemble the file")
	}
	if !last.Bool("eof") {
		t.Fatal("no eof at the end of the file")
	}
	sum := sha256.Sum256(data)
	if last.Str("sha256") != hex.EncodeToString(sum[:]) {
		t.Fatal("whole-file hash missing or wrong on eof")
	}
	if size, _ := last.Int("size"); size != int64(len(data)) {
		t.Fatal("size on eof")
	}
	for _, f := range cap.datas {
		if len(f.Payload)+256 > 32000 {
			t.Fatalf("data frame too large: %d", len(f.Payload))
		}
	}
}

func TestFgetMissingAndPathChecks(t *testing.T) {
	f, cap := testFiles(t)
	ctx := context.Background()
	missing := filepath.Join(t.TempDir(), "does", "not", "exist")
	f.handle(ctx, frame.Header{"k": "fget", "rid": "r2", "path": missing, "off": 0, "max": 10})
	if h := cap.last(); h.Str("code") != "not_found" {
		t.Fatalf("%v", h)
	}
	f.handle(ctx, frame.Header{"k": "fput.begin", "rid": "r3", "path": "relative/path", "size": 1, "sha256": "00"})
	if h := cap.last(); h.Str("code") != "path_denied" {
		t.Fatalf("%v", h)
	}
	f.handle(ctx, frame.Header{"k": "fstat", "rid": "r4", "path": missing})
	if h := cap.last(); h.Str("k") != "fstat.r" || h.Bool("exists") {
		t.Fatalf("%v", h)
	}
}

func TestFputRegistrySurvivesAgentRestart(t *testing.T) {
	st, err := state.Open(state.Options{Dir: t.TempDir(), NoReserve: true, BootID: func() (string, error) { return "b", nil }})
	if err != nil {
		t.Fatal(err)
	}
	cap1 := &fileCapture{}
	f1 := newFiles(st, cap1, nil)
	dir := t.TempDir()
	target := filepath.Join(dir, "f")
	data := []byte("persistent-upload")
	ctx := context.Background()
	f1.handle(ctx, beginFrame("w6", target, data))
	f1.data(frame.Header{"ch": "fput", "rid": "w6", "off": 0}, data[:7])

	// A new files instance over the same state directory: the old agent process is gone, and its
	// handles with it (Windows would refuse the rename while one stayed open).
	if err := f1.ups["w6"].f.Close(); err != nil {
		t.Fatal(err)
	}
	cap2 := &fileCapture{}
	f2 := newFiles(st, cap2, nil)
	f2.handle(ctx, beginFrame("w6", target, data))
	h := cap2.last()
	if have, _ := h.Int("have"); have != 7 {
		t.Fatalf("after a restart have=%d, want 7", have)
	}
	f2.data(frame.Header{"ch": "fput", "rid": "w6", "off": 7}, data[7:])
	f2.handle(ctx, frame.Header{"k": "fput.commit", "rid": "w6"})
	if h := cap2.last(); !h.Bool("ok") {
		t.Fatalf("commit after restart: %v", h)
	}
	got, err := os.ReadFile(target)
	if err != nil || !bytes.Equal(got, data) {
		t.Fatalf("%q %v", got, err)
	}
}

func TestUnknownRidCode(t *testing.T) {
	f, cap := testFiles(t)
	f.handle(context.Background(), frame.Header{"k": "fput.commit", "rid": "nope"})
	if h := cap.last(); h.Str("code") != "unknown_rid" {
		t.Fatalf("%v", h)
	}
	if !jobs.IsUnknownRid(jobs.UnknownRid("x")) || !errors.Is(jobs.UnknownRid("x"), jobs.UnknownRid("x")) {
		t.Fatal("unknown rid error type")
	}
}
