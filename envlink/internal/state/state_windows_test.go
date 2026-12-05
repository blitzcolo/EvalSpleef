package state

import (
	"slices"
	"strconv"
	"testing"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"

	"evalspleef/envlink/internal/sysclock"
	"evalspleef/envlink/internal/winacl"
)

// daclOf returns whether path's DACL is protected and the SIDs it grants access to.
func daclOf(t *testing.T, path string) (bool, []string) {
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
		if ace.Header.AceType != windows.ACCESS_ALLOWED_ACE_TYPE {
			t.Fatalf("unexpected ACE type %d on %s", ace.Header.AceType, path)
		}
		sid := (*windows.SID)(unsafe.Pointer(&ace.SidStart)).String()
		if !slices.Contains(sids, sid) {
			sids = append(sids, sid)
		}
	}
	slices.Sort(sids)
	return control&windows.SE_DACL_PROTECTED != 0, sids
}

// assertPrivate checks the state directory has a protected DACL granting only SYSTEM,
// Administrators and the agent's account, and that a file inside carries the same entries.
func assertPrivate(t *testing.T, dir, file string) {
	t.Helper()
	self, err := winacl.CurrentUser()
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"S-1-5-18", "S-1-5-32-544", self.String()}
	slices.Sort(want)
	want = slices.Compact(want)
	protected, sids := daclOf(t, dir)
	if !protected || !slices.Equal(sids, want) {
		t.Fatalf("state dir DACL protected=%v grants %v, want protected and exactly %v", protected, sids, want)
	}
	if _, sids := daclOf(t, file); !slices.Equal(sids, want) {
		t.Fatalf("%s grants %v, want exactly %v", file, sids, want)
	}
}

// TestBootIDIsStableAndIsTheBootTime: repeated calls agree exactly, and the value is the moment
// the machine booted: now minus the interrupt time that has passed since boot.
func TestBootIDIsStableAndIsTheBootTime(t *testing.T) {
	first, err := platformBootID()
	if err != nil {
		t.Fatal(err)
	}
	for range 50 {
		again, err := platformBootID()
		if err != nil || again != first {
			t.Fatalf("boot id changed between calls: %q then %q (%v)", first, again, err)
		}
	}
	ticks, err := strconv.ParseInt(first, 10, 64)
	if err != nil {
		t.Fatal(err)
	}
	// 100 ns ticks since 1601-01-01; 116444736000000000 of them precede the Unix epoch.
	boot := time.Unix(0, (ticks-116444736000000000)*100)
	expected := time.Now().Add(-sysclock.BootTime())
	if d := boot.Sub(expected).Abs(); d > time.Minute {
		t.Fatalf("boot id says %s, interrupt time says %s (off by %s)", boot, expected, d)
	}
}
