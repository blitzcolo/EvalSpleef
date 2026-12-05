package state

import (
	"os"
	"path/filepath"
	"testing"
)

func boot(id string) func() (string, error) {
	return func() (string, error) { return id, nil }
}

func TestIncarnationChangeClearsState(t *testing.T) {
	dir := t.TempDir()
	s1, err := Open(Options{Dir: dir, BootID: boot("boot-a"), NoReserve: true})
	if err != nil {
		t.Fatal(err)
	}
	if err := s1.Update(func(s *Session) { s.SessionID = "s-1"; s.Epoch = 3 }); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(s1.JobsDir(), "r1.json"), []byte(`{"rid":"r1"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(s1.LogDir("r1"), 0o700); err != nil {
		t.Fatal(err)
	}

	// The same boot keeps the state and advances state_rev for the new agent instance.
	s2, err := Open(Options{Dir: dir, BootID: boot("boot-a"), NoReserve: true})
	if err != nil {
		t.Fatal(err)
	}
	if s2.Snapshot().SessionID != "s-1" || s2.Snapshot().Epoch != 3 {
		t.Fatalf("state lost without an incarnation change: %+v", s2.Snapshot())
	}
	if s2.Snapshot().Incarnation != s1.Snapshot().Incarnation {
		t.Fatal("incarnation must be stable across agent restarts")
	}
	if s2.Snapshot().StateRev <= s1.Snapshot().StateRev {
		t.Fatal("a new agent instance must advance state_rev")
	}

	// A new boot is a new generation: nothing is inherited.
	s3, err := Open(Options{Dir: dir, BootID: boot("boot-b"), NoReserve: true})
	if err != nil {
		t.Fatal(err)
	}
	if s3.Snapshot().SessionID != "" || s3.Snapshot().Epoch != 0 {
		t.Fatalf("old session inherited after a reboot: %+v", s3.Snapshot())
	}
	if s3.Snapshot().Incarnation == s1.Snapshot().Incarnation {
		t.Fatal("incarnation did not change")
	}
	if s3.Snapshot().Nonce != s1.Snapshot().Nonce {
		t.Fatal("the nonce is stored and must survive")
	}
	if _, err := os.Stat(filepath.Join(s3.JobsDir(), "r1.json")); !os.IsNotExist(err) {
		t.Fatal("old job records survived an incarnation change")
	}
	if _, err := os.Stat(s3.LogDir("r1")); !os.IsNotExist(err) {
		t.Fatal("old logs survived an incarnation change")
	}
}

// TestInitStartTimeTellsContainerGenerationsApart: a restarted container has a new init process,
// so its /proc/1/stat start time differs even though the host kernel's boot_id does not.
func TestInitStartTimeTellsContainerGenerationsApart(t *testing.T) {
	first := "1 (docker-init) S 0 1 1 0 -1 4194560 433 0 0 0 0 0 0 0 20 0 1 0 98765 1105920 1 18446744073709551615"
	restarted := "1 (docker-init) S 0 1 1 0 -1 4194560 433 0 0 0 0 0 0 0 20 0 1 0 1234567 1105920 1 18446744073709551615"
	tricky := "1 (a) b (c) S 0 1 1 0 -1 4194560 433 0 0 0 0 0 0 0 20 0 1 0 42 1105920 1 0"
	for stat, want := range map[string]string{first: "98765", restarted: "1234567", tricky: "42"} {
		if got, err := initStartTime(stat); err != nil || got != want {
			t.Fatalf("initStartTime(%q) = %q, %v; want %q", stat, got, err, want)
		}
	}
	if _, err := initStartTime("1 (init) S 0"); err == nil {
		t.Fatal("a truncated stat line was accepted")
	}
}

func TestReserveAndPermissions(t *testing.T) {
	dir := t.TempDir()
	s, err := Open(Options{Dir: dir})
	if err != nil {
		t.Fatal(err)
	}
	st, err := os.Stat(filepath.Join(s.Meta, "reserve.bin"))
	if err != nil || st.Size() != MetaReserve {
		t.Fatalf("reserve %v %v", st, err)
	}
	info, err := os.Stat(dir)
	if err != nil || info.Mode().Perm() != 0o700 {
		t.Fatalf("state dir mode %v", info.Mode())
	}
	sess, err := os.Stat(s.sessionPath())
	if err != nil || sess.Mode().Perm() != 0o600 {
		t.Fatalf("session.json mode %v", sess.Mode())
	}
	if err := s.Release(); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(s.Meta, "reserve.bin")); !os.IsNotExist(err) {
		t.Fatal("reserve not released")
	}
}

func TestOpenExistingRejectsAStaleGeneration(t *testing.T) {
	dir := t.TempDir()
	if _, err := Open(Options{Dir: dir, BootID: boot("boot-a"), NoReserve: true}); err != nil {
		t.Fatal(err)
	}
	s, err := openExisting(dir, boot("boot-a"), func() string { return "" })
	if err != nil {
		t.Fatal(err)
	}
	if s.Snapshot().Incarnation == "" {
		t.Fatal("no incarnation")
	}
	if _, err := openExisting(dir, boot("boot-b"), func() string { return "" }); err == nil {
		t.Fatal("a shim from an old generation must refuse to run")
	}
	// OpenExisting never writes: state_rev is unchanged.
	rev := s.Snapshot().StateRev
	if _, err := openExisting(dir, boot("boot-a"), func() string { return "" }); err != nil {
		t.Fatal(err)
	}
	after, err := Open(Options{Dir: dir, BootID: boot("boot-a"), NoReserve: true})
	if err != nil {
		t.Fatal(err)
	}
	if after.Snapshot().StateRev != rev+1 {
		t.Fatalf("read-only opens mutated state: rev %d -> %d", rev, after.Snapshot().StateRev)
	}
}

func TestIncarnationChangeRemovesRegisteredTemps(t *testing.T) {
	dir := t.TempDir()
	work := t.TempDir()
	target := filepath.Join(work, "result.bin")
	tmp := filepath.Join(work, ".tmp.r-9")
	if err := os.WriteFile(tmp, []byte("partial"), 0o600); err != nil {
		t.Fatal(err)
	}
	s1, err := Open(Options{Dir: dir, BootID: boot("boot-a"), NoReserve: true})
	if err != nil {
		t.Fatal(err)
	}
	if err := s1.WriteJSON(filepath.Join(s1.UploadsDir(), "r-9.json"), map[string]string{"rid": "r-9", "path": target}); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(Options{Dir: dir, BootID: boot("boot-a"), NoReserve: true}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(tmp); err != nil {
		t.Fatal("the same incarnation must keep the resumable temporary file")
	}
	if _, err := Open(Options{Dir: dir, BootID: boot("boot-b"), NoReserve: true}); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(tmp); !os.IsNotExist(err) {
		t.Fatal("a new generation inherited a registered temporary file")
	}
}

func TestAtomicWriteReplaces(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "f.json")
	if err := AtomicWrite(p, []byte("one"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := AtomicWrite(p, []byte("two"), 0o600); err != nil {
		t.Fatal(err)
	}
	b, err := os.ReadFile(p)
	if err != nil || string(b) != "two" {
		t.Fatalf("%q %v", b, err)
	}
	left, err := os.ReadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(left) != 1 {
		t.Fatalf("temporary files left: %v", left)
	}
}
