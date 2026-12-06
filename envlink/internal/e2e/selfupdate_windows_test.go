package e2e_test

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"evalspleef/envlink/internal/client"
	"evalspleef/envlink/internal/frame"
)

// TestWindowsServiceSelfUpdateWithARunningJob updates the agent service twice while a job runs
// as the run-as account: each update moves the running exe aside, puts the new one in its place
// and ends the agent, the SCM starts the new binary, the job keeps running under its shim, and it
// completes once with its whole output. The profile is handed from agent to agent, so
// `account remove` still succeeds afterwards.
func TestWindowsServiceSelfUpdateWithARunningJob(t *testing.T) {
	ts := installTestService(t, "env-u")
	ctx, cancel := context.WithTimeout(context.Background(), 4*time.Minute)
	defer cancel()
	running := make(chan struct{}, 1)
	c := ts.connect(t, ctx, func(h frame.Header) {
		if h.Str("rid") == "long-1" && h.Str("state") == "running" {
			select {
			case running <- struct{}{}:
			default:
			}
		}
	})
	m, s := openTestService(t)
	defer m.Disconnect()
	defer s.Close()

	// The job prints a first line, records its run, waits for the release file the test creates
	// after both updates, then prints 2000 more lines.
	work := filepath.Join(ts.base, "work")
	counter, release, script := filepath.Join(work, "counter"), filepath.Join(work, "release"), filepath.Join(work, "job.cmd")
	batch := "@echo off\r\necho start\r\necho run>>\"" + counter + "\"\r\n:wait\r\nif not exist \"" + release +
		"\" (\r\n  ping -n 2 127.0.0.1 >nul\r\n  goto wait\r\n)\r\nfor /l %%i in (1,1,2000) do echo line-%%i\r\n"
	// Whatever the outcome, no shim or job process outlives the test.
	t.Cleanup(func() { ts.killStrays(t) })
	if err := c.WriteFile(ctx, "script-1", script, []byte(batch)); err != nil {
		t.Fatal(err)
	}
	type execResult struct {
		ev  client.JobEvent
		err error
	}
	done := make(chan execResult, 1)
	go func() {
		ev, err := c.Exec(ctx, frame.Header{"rid": "long-1", "argv": []any{"cmd.exe", "/d", "/c", script}})
		done <- execResult{ev, err}
	}()
	// A read sent before the exec is answered unknown_rid; the read starts once the job runs.
	select {
	case <-running:
	case res := <-done:
		t.Fatalf("job ended before it ran: %v %v", res.ev, res.err)
	}
	if st, err := c.ReadOutput(ctx, "long-1", "out", int64(len("start\r\n"))); err != nil || string(st.Data) != "start\r\n" {
		t.Fatalf("job never started: %v %v", st, err)
	}

	original, err := os.ReadFile(ts.exe)
	if err != nil {
		t.Fatal(err)
	}
	instances := []string{c.AgentInstance()}
	st, err := s.Query()
	if err != nil {
		t.Fatal(err)
	}
	pids := []uint32{st.ProcessId}
	for i := 1; i <= 2; i++ {
		// A trailing marker gives each update a distinct hash; the binary runs unchanged.
		next := append(bytes.Clone(original), fmt.Sprintf("\r\nenvlink-update-%d\r\n", i)...)
		staged := filepath.Join(work, fmt.Sprintf("env-agent-%d.exe", i))
		if err := c.WriteFile(ctx, fmt.Sprintf("stage-%d", i), staged, next); err != nil {
			t.Fatal(err)
		}
		r, err := c.Update(ctx, fmt.Sprintf("update-%d", i), staged, next)
		if err != nil {
			t.Fatalf("update %d: %v", i, err)
		}
		installed, err := os.ReadFile(ts.exe)
		if err != nil || !bytes.Equal(installed, next) {
			t.Fatalf("update %d: %s does not hold the new binary (%v)", i, ts.exe, err)
		}
		inst := r.Str("agent_instance")
		if inst == "" || inst == instances[len(instances)-1] || inst != c.AgentInstance() {
			t.Fatalf("update %d answered by agent %q; before %v, client resumed with %s", i, inst, instances, c.AgentInstance())
		}
		instances = append(instances, inst)
		if st, err = s.Query(); err != nil || st.ProcessId == pids[len(pids)-1] {
			t.Fatalf("update %d: service pid %d, before %v (%v)", i, st.ProcessId, pids, err)
		}
		pids = append(pids, st.ProcessId)
	}
	// The first agent's exe still backs the job's shim, so it stays; the second agent's was
	// deleted when the third one started (design invariant 7).
	olds, _ := filepath.Glob(filepath.Join(filepath.Dir(ts.exe), "env-agent.*.old"))
	if len(olds) != 1 || !strings.Contains(olds[0], instances[0]) {
		t.Fatalf("old binaries %v, want only the one of agent %s, which the shim runs from", olds, instances[0])
	}
	if err := os.WriteFile(release, nil, 0o644); err != nil {
		t.Fatal(err)
	}

	res := <-done
	if res.err != nil || res.ev.State != "exited" || res.ev.ExitCode != 0 {
		t.Fatalf("job across two self-updates: %v %v", res.ev, res.err)
	}
	var want strings.Builder
	want.WriteString("start\r\n")
	for i := 1; i <= 2000; i++ {
		fmt.Fprintf(&want, "line-%d\r\n", i)
	}
	out, err := c.ReadOutput(ctx, "long-1", "out", res.ev.EndOff["out"])
	if err != nil || string(out.Data) != want.String() {
		t.Fatalf("output across the updates: %d bytes (want %d), %v", len(out.Data), want.Len(), err)
	}
	if n := runs(counter); n != 1 {
		t.Fatalf("job ran %d times across two self-updates, want once", n)
	}
	t.Logf("agent instances %v, service pids %v", instances, pids)
	s.Close()
	ts.removeAll(t)
}
