package winacl

import (
	"os"
	"path/filepath"
	"slices"
	"testing"
	"unsafe"

	"golang.org/x/sys/windows"
)

func grantees(t *testing.T, path string) (bool, []string) {
	t.Helper()
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	control, _, _ := sd.Control()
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
		sids = append(sids, (*windows.SID)(unsafe.Pointer(&ace.SidStart)).String())
	}
	return control&windows.SE_DACL_PROTECTED != 0, sids
}

// TestWriteSecretGrantsOnlySystemAndAdministrators: the password and token files never pick up
// the directory's inherited entries (Users, the creator), not even on overwrite.
func TestWriteSecretGrantsOnlySystemAndAdministrators(t *testing.T) {
	path := filepath.Join(t.TempDir(), "secret")
	for _, content := range []string{"first", "second"} {
		if err := WriteSecret(path, []byte(content)); err != nil {
			t.Fatal(err)
		}
		protected, sids := grantees(t, path)
		slices.Sort(sids)
		if !protected || !slices.Equal(sids, []string{"S-1-5-18", "S-1-5-32-544"}) {
			t.Fatalf("secret DACL protected=%v grants %v", protected, sids)
		}
		if b, err := os.ReadFile(path); err != nil || string(b) != content {
			t.Fatalf("secret holds %q (%v)", b, err)
		}
	}
}

// TestProtectFileCreatesPrivateAndReprotectsExisting: a missing file is created granting only
// SYSTEM and Administrators; an existing file that grants Users loses that entry and keeps its
// contents.
func TestProtectFileCreatesPrivateAndReprotectsExisting(t *testing.T) {
	dir := t.TempDir()
	users, err := windows.CreateWellKnownSid(windows.WinBuiltinUsersSid)
	if err != nil {
		t.Fatal(err)
	}
	existing := filepath.Join(dir, "existing.log")
	if err := os.WriteFile(existing, []byte("kept"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := Grant(existing, users); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{filepath.Join(dir, "new.log"), existing} {
		if err := ProtectFile(path); err != nil {
			t.Fatal(err)
		}
		protected, sids := grantees(t, path)
		slices.Sort(sids)
		if !protected || !slices.Equal(sids, []string{"S-1-5-18", "S-1-5-32-544"}) {
			t.Fatalf("%s: DACL protected=%v grants %v", path, protected, sids)
		}
	}
	if b, err := os.ReadFile(existing); err != nil || string(b) != "kept" {
		t.Fatalf("existing file holds %q (%v)", b, err)
	}
}

// TestGrantAddsTheAccountAndKeepsTheRest: a granted directory passes the account's entry on to
// files created inside it later.
func TestGrantAddsTheAccountAndKeepsTheRest(t *testing.T) {
	dir := t.TempDir()
	_, before := grantees(t, dir)
	users, err := windows.CreateWellKnownSid(windows.WinBuiltinUsersSid)
	if err != nil {
		t.Fatal(err)
	}
	if err := Grant(dir, users); err != nil {
		t.Fatal(err)
	}
	_, after := grantees(t, dir)
	if !slices.Contains(after, users.String()) {
		t.Fatalf("grant missing: %v", after)
	}
	for _, sid := range before {
		if !slices.Contains(after, sid) {
			t.Fatalf("grant dropped %s: %v -> %v", sid, before, after)
		}
	}
	child := filepath.Join(dir, "later.txt")
	if err := os.WriteFile(child, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, sids := grantees(t, child); !slices.Contains(sids, users.String()) {
		t.Fatalf("a file created later does not inherit the grant: %v", sids)
	}
}
