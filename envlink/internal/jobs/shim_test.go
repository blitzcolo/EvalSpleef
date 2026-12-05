//go:build !windows

package jobs

import (
	"os"
	"os/exec"
	"os/user"
	"strings"
	"syscall"
	"testing"
	"time"

	"evalspleef/envlink/internal/state"
)

// shimOutput starts the shim for rec with the given process environment and returns the job's
// stdout once the shim has written its end record.
func shimOutput(t *testing.T, st *state.Store, rec *Record, shimEnv []string) string {
	t.Helper()
	if err := Save(st, rec); err != nil {
		t.Fatal(err)
	}
	lk, err := openJobLock(lockPath(st, rec.Rid))
	if err != nil {
		t.Fatal(err)
	}
	if held, err := lk.try(); err != nil || !held {
		t.Fatalf("lock: %v %v", held, err)
	}
	statusR, statusW, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(os.Args[0], "shim", "--state", st.Dir, "--rid", rec.Rid)
	cmd.ExtraFiles = []*os.File{lk.f, statusW}
	cmd.Env = shimEnv
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	statusW.Close()
	lk.detach()
	done := make(chan struct{})
	go func() {
		_, _ = statusR.Read(make([]byte, 1))
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(30 * time.Second):
		t.Fatal("the shim never wrote its end record")
	}
	statusR.Close()
	_ = cmd.Wait()

	r, err := OpenReader(st.LogDir(rec.Rid), "out")
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	total, err := r.Total()
	if err != nil {
		t.Fatal(err)
	}
	ch, err := r.Read(0, total+1)
	if err != nil {
		t.Fatal(err)
	}
	return string(ch.Data)
}

// TestShimNeverLeaksParentEnv runs the shim the way a careless agent would: with the parent's
// full environment, ENVLINK_* included. The user command must still see only the minimal base
// plus the request's env object.
func TestShimNeverLeaksParentEnv(t *testing.T) {
	rec := &Record{
		Rid: "leak-1", Argv: []string{"/usr/bin/env"}, Cap: 1 << 20,
		Env: map[string]string{"REQUEST_VALUE": "kept"}, WrittenAt: time.Now().UnixNano(),
	}
	out := shimOutput(t, testStore(t), rec, append(os.Environ(),
		"ENVLINK_TOKEN=super-secret", "ENVLINK_RELAYS=wss://relay.internal",
		"ENVLINK_CA_FILE=/secret/ca.pem", "ENVLINK_STATE_DIR=/secret/state", "ENVLINK_ENV_ID=env-secret"))
	for _, name := range []string{"ENVLINK_TOKEN", "ENVLINK_RELAYS", "ENVLINK_CA_FILE", "ENVLINK_STATE_DIR", "ENVLINK_ENV_ID"} {
		if strings.Contains(out, name) {
			t.Fatalf("user command sees %s:\n%s", name, out)
		}
	}
	if !strings.Contains(out, "REQUEST_VALUE=kept") || !strings.Contains(out, "PATH=") {
		t.Fatalf("the request env or the base is missing:\n%s", out)
	}
}

// TestShimResolvesCommandsOnTheChildPath runs the shim with no PATH of its own, as when a
// carrier exec starts env-agent with only the ENVLINK_* variables: a bare command name must
// still be found on the PATH the user command gets.
func TestShimResolvesCommandsOnTheChildPath(t *testing.T) {
	rec := &Record{
		Rid: "path-1", Argv: []string{"sh", "-c", "echo resolved"}, Cap: 1 << 20,
		WrittenAt: time.Now().UnixNano(),
	}
	out := shimOutput(t, testStore(t), rec, []string{"HOME=/"})
	if strings.TrimSpace(out) != "resolved" {
		t.Fatalf("a bare command name was not found without a shim PATH: %q", out)
	}
}

// TestShimEndsWhileABackgroundWriterHoldsThePipe: the end record follows the main process, not a
// background child that keeps the output pipe open (spec 6.3 steps 4 and 5).
func TestShimEndsWhileABackgroundWriterHoldsThePipe(t *testing.T) {
	st := testStore(t)
	rec := &Record{
		Rid: "bg-pipe-1", Shell: "(sleep 5; echo late) & echo also", Cap: 1 << 20,
		WrittenAt: time.Now().UnixNano(),
	}
	shimOutput(t, st, rec, []string{"HOME=/"})
	end, err := Load(st, rec.Rid)
	if err != nil {
		t.Fatal(err)
	}
	if end.EndOff["out"] != int64(len("also\n")) {
		t.Fatalf("the end record waited for the background writer: end_off %v", end.EndOff)
	}
}

// TestCredentialForSwitchesOnlyToAnotherAccount: a command for another account gets that
// account's uid and gid with no supplementary groups; for env-agent's own uid nothing changes,
// because setgroups needs a capability an unprivileged env-agent lacks.
func TestCredentialForSwitchesOnlyToAnotherAccount(t *testing.T) {
	self, err := user.Current()
	if err != nil {
		t.Fatal(err)
	}
	if cred, err := credentialFor(self); err != nil || cred != nil {
		t.Fatalf("own account: credential %+v, error %v", cred, err)
	}
	cred, err := credentialFor(&user.User{Uid: "65534", Gid: "65533"})
	if err != nil {
		t.Fatal(err)
	}
	if cred == nil || cred.Uid != 65534 || cred.Gid != 65533 || len(cred.Groups) != 0 {
		t.Fatalf("other account: %+v", cred)
	}
}
