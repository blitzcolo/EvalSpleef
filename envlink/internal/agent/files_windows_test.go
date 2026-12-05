package agent

import (
	"bufio"
	"bytes"
	"context"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"testing"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"

	"evalspleef/envlink/internal/frame"
)

// modeAfterChmod is what os.Stat reports on Windows, where a mode only sets or clears the
// read-only attribute.
func modeAfterChmod(m fs.FileMode) fs.FileMode {
	if m&0o200 != 0 {
		return 0o666
	}
	return 0o444
}

// TestMain lets the test binary hold a file open from another process: with ENVLINK_TEST_HOLD
// set it opens that path without FILE_SHARE_DELETE, prints "held" and keeps it open until its
// stdin closes.
func TestMain(m *testing.M) {
	if path := os.Getenv("ENVLINK_TEST_HOLD"); path != "" {
		p16, _ := windows.UTF16PtrFromString(path)
		h, err := windows.CreateFile(p16, windows.GENERIC_READ, windows.FILE_SHARE_READ, nil, windows.OPEN_EXISTING, 0, 0)
		if err != nil {
			os.Exit(1)
		}
		os.Stdout.WriteString("held\n")
		_, _ = io.Copy(io.Discard, os.Stdin)
		windows.CloseHandle(h)
		os.Exit(0)
	}
	os.Exit(m.Run())
}

// holder is another process keeping path open; release closes it and waits for its exit.
type holder struct {
	cmd   *exec.Cmd
	stdin io.WriteCloser
}

func holdOpen(t *testing.T, path string) *holder {
	t.Helper()
	cmd := exec.Command(os.Args[0])
	cmd.Env = append(os.Environ(), "ENVLINK_TEST_HOLD="+path)
	stdin, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	h := &holder{cmd: cmd, stdin: stdin}
	t.Cleanup(h.release)
	line, err := bufio.NewReader(stdout).ReadString('\n')
	if err != nil || line != "held\n" {
		t.Fatalf("holder did not open %s: %q %v", path, line, err)
	}
	return h
}

func (h *holder) release() {
	if h.stdin != nil {
		h.stdin.Close()
		h.stdin = nil
		_ = h.cmd.Wait()
	}
}

func uploadAll(t *testing.T, f *files, rid, target string, data []byte) {
	t.Helper()
	f.handle(context.Background(), beginFrame(rid, target, data))
	f.data(frame.Header{"ch": "fput", "rid": rid, "off": 0}, data)
}

func failedAttempts(t *testing.T) <-chan error {
	attempts := make(chan error, 64)
	renameAttemptFailed = func(err error) {
		select {
		case attempts <- err:
		default:
		}
	}
	t.Cleanup(func() { renameAttemptFailed = nil })
	return attempts
}

// TestWindowsCommitRetriesWhileTheTargetIsHeldOpen: another process holds the target open, so
// the rename fails; the commit keeps retrying and lands once the holder lets go.
func TestWindowsCommitRetriesWhileTheTargetIsHeldOpen(t *testing.T) {
	f, cap := testFiles(t)
	target := filepath.Join(t.TempDir(), "busy.txt")
	if err := os.WriteFile(target, []byte("old"), 0o644); err != nil {
		t.Fatal(err)
	}
	h := holdOpen(t, target)
	attempts := failedAttempts(t)
	data := []byte("new contents")
	uploadAll(t, f, "w-busy", target, data)
	committed := make(chan frame.Header, 1)
	go func() {
		f.handle(context.Background(), frame.Header{"k": "fput.commit", "rid": "w-busy"})
		committed <- cap.last()
	}()
	select {
	case err := <-attempts:
		t.Logf("first attempt failed as expected: %v", err)
	case <-time.After(10 * time.Second):
		t.Fatal("the rename never hit the held target")
	}
	h.release()
	select {
	case done := <-committed:
		if done.Str("k") != "fput.done" || !done.Bool("ok") {
			t.Fatalf("commit after the holder let go: %v", done)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("the commit did not finish after the holder let go")
	}
	if got, err := os.ReadFile(target); err != nil || !bytes.Equal(got, data) {
		t.Fatalf("target %q %v", got, err)
	}
}

// TestWindowsCommitReportsTargetBusy: a target held past the retry window fails with
// target_busy; a later begin and commit of the same rid then succeed.
func TestWindowsCommitReportsTargetBusy(t *testing.T) {
	f, cap := testFiles(t)
	renameRetryFor = 300 * time.Millisecond
	t.Cleanup(func() { renameRetryFor = 5 * time.Second })
	target := filepath.Join(t.TempDir(), "busy.txt")
	if err := os.WriteFile(target, []byte("old"), 0o644); err != nil {
		t.Fatal(err)
	}
	h := holdOpen(t, target)
	data := []byte("new contents")
	uploadAll(t, f, "w-busy2", target, data)
	f.handle(context.Background(), frame.Header{"k": "fput.commit", "rid": "w-busy2"})
	if got := cap.last(); got.Str("code") != "target_busy" {
		t.Fatalf("commit against a held target: %v", got)
	}
	h.release()
	f.handle(context.Background(), beginFrame("w-busy2", target, data))
	if have, _ := cap.last().Int("have"); have != int64(len(data)) {
		t.Fatalf("begin after target_busy: %v", cap.last())
	}
	f.handle(context.Background(), frame.Header{"k": "fput.commit", "rid": "w-busy2"})
	if done := cap.last(); !done.Bool("ok") {
		t.Fatalf("commit after release: %v", done)
	}
	if got, _ := os.ReadFile(target); !bytes.Equal(got, data) {
		t.Fatalf("target %q", got)
	}
}

func TestWindowsCommitReplacesAReadOnlyTarget(t *testing.T) {
	f, cap := testFiles(t)
	target := filepath.Join(t.TempDir(), "ro.txt")
	if err := os.WriteFile(target, []byte("old"), 0o444); err != nil {
		t.Fatal(err)
	}
	data := []byte("replaced")
	uploadAll(t, f, "w-ro", target, data)
	f.handle(context.Background(), frame.Header{"k": "fput.commit", "rid": "w-ro"})
	if done := cap.last(); !done.Bool("ok") {
		t.Fatalf("commit over a read-only target: %v", done)
	}
	if got, _ := os.ReadFile(target); !bytes.Equal(got, data) {
		t.Fatalf("target %q", got)
	}
}

func aceSIDs(t *testing.T, path string) []string {
	t.Helper()
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	dacl, _, err := sd.DACL()
	if err != nil {
		t.Fatal(err)
	}
	var sids []string
	for i := uint32(0); i < uint32(dacl.AceCount); i++ {
		var ace *windows.ACCESS_ALLOWED_ACE
		if err := windows.GetAce(dacl, i, &ace); err != nil {
			t.Fatal(err)
		}
		if ace.Header.AceType == windows.ACCESS_ALLOWED_ACE_TYPE && ace.Mask&0x1F01FF == 0x1F01FF {
			sids = append(sids, (*windows.SID)(unsafe.Pointer(&ace.SidStart)).String())
		}
	}
	return sids
}

// TestWindowsWrittenFilesBelongToTheRunAsAccount: directories the write creates and the finished
// file give the run-as account full control. Needs an existing account (ENVLINK_TEST_RUN_AS).
func TestWindowsWrittenFilesBelongToTheRunAsAccount(t *testing.T) {
	account := os.Getenv("ENVLINK_TEST_RUN_AS")
	if account == "" {
		t.Skip("ENVLINK_TEST_RUN_AS names no local account")
	}
	own, err := newOwner(account)
	if err != nil || own == nil {
		t.Fatalf("owner for %s: %v %v", account, own, err)
	}
	f, cap := testFiles(t)
	f.owner = own
	base := t.TempDir()
	target := filepath.Join(base, "new", "deeper", "file.txt")
	uploadAll(t, f, "w-owner", target, []byte("for the run-as account"))
	f.handle(context.Background(), frame.Header{"k": "fput.commit", "rid": "w-owner"})
	if done := cap.last(); !done.Bool("ok") {
		t.Fatalf("commit: %v", done)
	}
	for _, p := range []string{filepath.Join(base, "new"), filepath.Join(base, "new", "deeper"), target} {
		if !slices.Contains(aceSIDs(t, p), own.sid.String()) {
			t.Fatalf("%s gives %s no full control: %v", p, account, aceSIDs(t, p))
		}
	}
	if slices.Contains(aceSIDs(t, base), own.sid.String()) {
		t.Fatalf("a directory the write did not create was handed over: %s", base)
	}
}
