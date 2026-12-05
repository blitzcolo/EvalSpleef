package e2e_test

import (
	"errors"
	"os"
	"os/exec"
	"testing"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

const profileList = `SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList`

func profileImagePath(t *testing.T, sid string) string {
	t.Helper()
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, profileList+`\`+sid, registry.QUERY_VALUE)
	if err != nil {
		t.Fatalf("no ProfileList entry for %s: %v", sid, err)
	}
	defer k.Close()
	path, _, err := k.GetStringValue("ProfileImagePath")
	if err != nil {
		t.Fatal(err)
	}
	return path
}

// assertAccountRemoveDeletesProfile runs `account remove` on an account whose run-as jobs created
// a profile and checks that the profile directory, its ProfileList entry and the account are gone.
func assertAccountRemoveDeletesProfile(t *testing.T, exe, account string) {
	t.Helper()
	sidObj, _, _, err := windows.LookupSID("", account)
	if err != nil {
		t.Fatal(err)
	}
	sid := sidObj.String()
	dir := profileImagePath(t, sid)
	if _, err := os.Stat(dir); err != nil {
		t.Fatalf("the run-as jobs left no profile to remove: %v", err)
	}
	out, err := exec.Command(exe, "account", "remove", "--name", account).CombinedOutput()
	t.Logf("account remove: %s", out)
	if err != nil {
		t.Fatalf("account remove: %v", err)
	}
	if _, err := os.Stat(dir); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("profile directory %s still there after account remove (%v)", dir, err)
	}
	if k, err := registry.OpenKey(registry.LOCAL_MACHINE, profileList+`\`+sid, registry.QUERY_VALUE); err == nil {
		k.Close()
		t.Fatalf("ProfileList entry %s still there after account remove", sid)
	}
	if _, _, _, err := windows.LookupSID("", account); err == nil {
		t.Fatalf("account %s still exists after account remove", account)
	}
}
