package e2e_test

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"testing"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"

	"evalspleef/envlink/internal/client"
	"evalspleef/envlink/internal/frame"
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

// assertHKCUIsTheAccounts writes a value under HKCU from a command and finds it in the account's
// own hive, which only a loaded profile provides.
func assertHKCUIsTheAccounts(t *testing.T, ctx context.Context, c *client.Client, account string) {
	t.Helper()
	ev, out, errOut := execOut(t, ctx, c, frame.Header{"rid": "hkcu-1", "argv": []any{"reg.exe", "add", `HKCU\Software\EnvlinkTest`, "/v", "marker", "/d", "hkcu-1", "/f"}})
	if ev.ExitCode != 0 {
		t.Fatalf("reg add under HKCU: exit %d %q %q", ev.ExitCode, out, errOut)
	}
	sid, _, _, err := windows.LookupSID("", account)
	if err != nil {
		t.Fatal(err)
	}
	k, err := registry.OpenKey(registry.USERS, sid.String()+`\Software\EnvlinkTest`, registry.QUERY_VALUE)
	if err != nil {
		t.Fatalf("the command's HKCU is not the account's hive: %v", err)
	}
	defer k.Close()
	if v, _, err := k.GetStringValue("marker"); err != nil || v != "hkcu-1" {
		t.Fatalf("marker in the account's hive: %q %v", v, err)
	}
}

// killShimMidJob kills every shim of a running job, which then ends as unknown. The command keeps
// running in its Job Object; with the profile held by the agent the dead shim leaves no profile
// load behind.
func killShimMidJob(t *testing.T, ctx context.Context, c *client.Client, running <-chan string, agentPID uint32) {
	t.Helper()
	done := make(chan error, 1)
	go func() {
		_, err := c.Exec(ctx, frame.Header{"rid": "long-1", "argv": []any{"ping.exe", "-n", "6", "127.0.0.1"}})
		done <- err
	}()
	for rid := range running {
		if rid == "long-1" {
			break
		}
	}
	// running is reported once the shim is launched, before it logs the account on; output from
	// the command proves the logon (and any profile load a shim would make) has happened.
	if _, err := c.ReadOutput(ctx, "long-1", "out", 1); err != nil {
		t.Fatal(err)
	}
	shims := childProcesses(t, agentPID)
	if len(shims) == 0 {
		t.Fatal("no shim runs under the agent")
	}
	for _, pid := range shims {
		h, err := windows.OpenProcess(windows.PROCESS_TERMINATE, false, pid)
		if err != nil {
			t.Fatal(err)
		}
		err = windows.TerminateProcess(h, 1)
		windows.CloseHandle(h)
		if err != nil {
			t.Fatal(err)
		}
	}
	if err := <-done; !errors.Is(err, client.ErrUnknownJob) {
		t.Fatalf("job whose shim was killed: %v, want %v", err, client.ErrUnknownJob)
	}
	t.Logf("killed shims %v of the agent %d mid-job", shims, agentPID)
}

// childProcesses lists the processes whose parent is pid: the shims of an agent.
func childProcesses(t *testing.T, pid uint32) []uint32 {
	t.Helper()
	snap, err := windows.CreateToolhelp32Snapshot(windows.TH32CS_SNAPPROCESS, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer windows.CloseHandle(snap)
	var pe windows.ProcessEntry32
	pe.Size = uint32(unsafe.Sizeof(pe))
	var out []uint32
	for err = windows.Process32First(snap, &pe); err == nil; err = windows.Process32Next(snap, &pe) {
		if pe.ParentProcessID == pid {
			out = append(out, pe.ProcessID)
		}
	}
	return out
}
