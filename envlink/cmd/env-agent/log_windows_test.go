package main

import (
	"flag"
	"log"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"unsafe"

	"golang.org/x/sys/windows"

	"evalspleef/envlink/internal/winacl"
)

func grantees(t *testing.T, path string) (bool, []string) {
	t.Helper()
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		t.Fatal(err)
	}
	control, _, err := sd.Control()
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
		sids = append(sids, (*windows.SID)(unsafe.Pointer(&ace.SidStart)).String())
	}
	slices.Sort(sids)
	return control&windows.SE_DACL_PROTECTED != 0, slices.Compact(sids)
}

// TestOpenLogGivesTheLogFileTheTokensDACL: whether the log file is new or already exists with
// entries for other accounts (here Users), the agent writes it only after it grants SYSTEM and
// Administrators and nobody else, so the run-as account cannot read the agent's diagnostics.
func TestOpenLogGivesTheLogFileTheTokensDACL(t *testing.T) {
	stderr, out := os.Stderr, log.Writer()
	t.Cleanup(func() {
		if os.Stderr != stderr {
			os.Stderr.Close()
		}
		os.Stderr = stderr
		log.SetOutput(out)
	})
	users, err := windows.CreateWellKnownSid(windows.WinBuiltinUsersSid)
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	existing := filepath.Join(dir, "existing.log")
	if err := os.WriteFile(existing, []byte("earlier line\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := winacl.Grant(existing, users); err != nil {
		t.Fatal(err)
	}
	if _, sids := grantees(t, existing); !slices.Contains(sids, users.String()) {
		t.Fatalf("setup: Users not granted on %s: %v", existing, sids)
	}
	for _, path := range []string{filepath.Join(dir, "new.log"), existing} {
		rf := addRunFlags(flag.NewFlagSet("test", flag.ContinueOnError))
		*rf.logFile = path
		if err := rf.openLog(); err != nil {
			t.Fatal(err)
		}
		log.Print("agent diagnostics")
		protected, sids := grantees(t, path)
		if !protected || !slices.Equal(sids, []string{"S-1-5-18", "S-1-5-32-544"}) {
			t.Fatalf("%s: DACL protected=%v grants %v, want protected and only SYSTEM and Administrators", path, protected, sids)
		}
		os.Stderr.Close()
		os.Stderr = stderr
	}
	if b, err := os.ReadFile(existing); err != nil || !strings.HasPrefix(string(b), "earlier line\n") {
		t.Fatalf("the existing log lost its contents: %q %v", b, err)
	}
}
