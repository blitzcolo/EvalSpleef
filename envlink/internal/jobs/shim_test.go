package jobs

import (
	"os"
	"os/exec"
	"strings"
	"syscall"
	"testing"
	"time"
)

// TestShimNeverLeaksParentEnv runs the shim the way a careless agent would: with the parent's
// full environment, ENVLINK_* included. The user command must still see only the minimal base
// plus the request's env object.
func TestShimNeverLeaksParentEnv(t *testing.T) {
	st := testStore(t)
	rec := &Record{
		Rid: "leak-1", Argv: []string{"/usr/bin/env"}, Cap: 1 << 20,
		Env: map[string]string{"REQUEST_VALUE": "kept"}, WrittenAt: time.Now().UnixNano(),
	}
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
	cmd.Env = append(os.Environ(),
		"ENVLINK_TOKEN=super-secret", "ENVLINK_RELAYS=wss://relay.internal",
		"ENVLINK_CA_FILE=/secret/ca.pem", "ENVLINK_STATE_DIR=/secret/state", "ENVLINK_ENV_ID=env-secret")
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
	out := string(ch.Data)
	for _, name := range []string{"ENVLINK_TOKEN", "ENVLINK_RELAYS", "ENVLINK_CA_FILE", "ENVLINK_STATE_DIR", "ENVLINK_ENV_ID"} {
		if strings.Contains(out, name) {
			t.Fatalf("user command sees %s:\n%s", name, out)
		}
	}
	if !strings.Contains(out, "REQUEST_VALUE=kept") || !strings.Contains(out, "PATH=") {
		t.Fatalf("the request env or the base is missing:\n%s", out)
	}
}
