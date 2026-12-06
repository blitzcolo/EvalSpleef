//go:build !windows

package e2e_test

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"evalspleef/envlink/internal/client"
	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/relay"
	"evalspleef/envlink/internal/relaytest"
)

// agentBinary returns a freshly built env-agent (or ENVLINK_TEST_AGENT_EXE) copied into dir: the
// self-update replaces that copy.
func agentBinary(t *testing.T, dir string) string {
	t.Helper()
	exe := filepath.Join(dir, "env-agent")
	if src := os.Getenv("ENVLINK_TEST_AGENT_EXE"); src != "" {
		b, err := os.ReadFile(src)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(exe, b, 0o755); err != nil {
			t.Fatal(err)
		}
		return exe
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()
	out, err := exec.CommandContext(ctx, "go", "build", "-o", exe, "evalspleef/envlink/cmd/env-agent").CombinedOutput()
	if err != nil {
		t.Fatalf("build env-agent: %v\n%s", err, out)
	}
	return exe
}

// TestSelfUpdateWithARunningJob runs the real env-agent binary, starts a job, and updates the
// agent twice while the job runs: each update re-executes the new binary in the same process,
// the job keeps running under its shim, and it completes once with its whole output.
func TestSelfUpdateWithARunningJob(t *testing.T) {
	dir := t.TempDir()
	exe := agentBinary(t, dir)
	f := relaytest.Start(t, relay.Config{})
	tokenFile, caFile := filepath.Join(dir, "env.token"), filepath.Join(dir, "ca.pem")
	if err := os.WriteFile(tokenFile, []byte(f.EnvToken("env-u")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(caFile, f.CA.CertPEM, 0o600); err != nil {
		t.Fatal(err)
	}
	logFile := filepath.Join(dir, "agent.log")
	agentCmd := exec.Command(exe, "-relays", f.Addr, "-ca", caFile, "-env-id", "env-u",
		"-state", filepath.Join(dir, "state"), "-token-file", tokenFile, "-log-file", logFile)
	if err := agentCmd.Start(); err != nil {
		t.Fatal(err)
	}
	agentDone := make(chan error, 1)
	go func() { agentDone <- agentCmd.Wait() }()
	t.Cleanup(func() {
		_ = agentCmd.Process.Signal(syscall.SIGTERM)
		<-agentDone
		if t.Failed() {
			log, _ := os.ReadFile(logFile)
			t.Logf("agent log:\n%s", log)
		}
	})

	running := make(chan struct{}, 1)
	c, err := client.New(client.Options{EnvID: "env-u", SessionID: "s-u", Token: f.ClientToken("env-u"), Roots: f.Pool, Logf: t.Logf,
		OnCtl: func(h frame.Header) {
			if h.Str("rid") == "long-1" && h.Str("state") == "running" {
				select {
				case running <- struct{}{}:
				default:
				}
			}
		}})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(c.Close)
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	if err := c.Connect(ctx, f.Addr); err != nil {
		t.Fatal(err)
	}

	// The job prints a first line, records its run, waits for the release file the test creates
	// after both updates, then prints 2000 more lines.
	work := filepath.Join(dir, "work")
	if err := os.Mkdir(work, 0o755); err != nil {
		t.Fatal(err)
	}
	counter, release, jobPID := filepath.Join(work, "counter"), filepath.Join(work, "release"), filepath.Join(work, "job.pid")
	// Whatever the outcome, the job must not outlive the test. The shim made the job's shell the
	// leader of a new session, so killing that process group ends the job, and the shim exits
	// once every writer of its pipes is gone.
	t.Cleanup(func() {
		b, err := os.ReadFile(jobPID)
		if err != nil {
			return
		}
		if pid, err := strconv.Atoi(strings.TrimSpace(string(b))); err == nil {
			_ = syscall.Kill(-pid, syscall.SIGKILL)
		}
	})
	script := fmt.Sprintf(`echo $$ > %s; echo start; echo run >> %s; while [ ! -e %s ]; do sleep 0.1; done; i=1; while [ $i -le 2000 ]; do echo line-$i; i=$((i+1)); done`, jobPID, counter, release)
	type execResult struct {
		ev  client.JobEvent
		err error
	}
	done := make(chan execResult, 1)
	go func() {
		ev, err := c.Exec(ctx, frame.Header{"rid": "long-1", "shell": script})
		done <- execResult{ev, err}
	}()
	// A read sent before the exec is answered unknown_rid; the read starts once the job runs.
	select {
	case <-running:
	case res := <-done:
		t.Fatalf("job ended before it ran: %v %v", res.ev, res.err)
	}
	if st, err := c.ReadOutput(ctx, "long-1", "out", int64(len("start\n"))); err != nil || string(st.Data) != "start\n" {
		t.Fatalf("job never started: %v %v", st, err)
	}

	original, err := os.ReadFile(exe)
	if err != nil {
		t.Fatal(err)
	}
	instances := []string{c.AgentInstance()}
	for i := 1; i <= 2; i++ {
		// A trailing marker gives each update a distinct hash; the binary runs unchanged.
		next := append(bytes.Clone(original), fmt.Sprintf("\nenvlink-update-%d\n", i)...)
		staged := filepath.Join(work, fmt.Sprintf("env-agent-%d", i))
		if err := c.WriteFile(ctx, fmt.Sprintf("stage-%d", i), staged, next); err != nil {
			t.Fatal(err)
		}
		r, err := c.Update(ctx, fmt.Sprintf("update-%d", i), staged, next)
		if err != nil {
			t.Fatalf("update %d: %v", i, err)
		}
		installed, err := os.ReadFile(exe)
		if err != nil || !bytes.Equal(installed, next) {
			t.Fatalf("update %d: %s does not hold the new binary (%v)", i, exe, err)
		}
		inst := r.Str("agent_instance")
		if inst == "" || inst == instances[len(instances)-1] || inst != c.AgentInstance() {
			t.Fatalf("update %d answered by agent %q; before %v, client resumed with %s", i, inst, instances, c.AgentInstance())
		}
		instances = append(instances, inst)
		select {
		case err := <-agentDone:
			t.Fatalf("update %d: the agent process exited (%v) instead of re-executing", i, err)
		default:
		}
	}
	if err := os.WriteFile(release, nil, 0o644); err != nil {
		t.Fatal(err)
	}

	res := <-done
	if res.err != nil || res.ev.State != "exited" || res.ev.ExitCode != 0 {
		t.Fatalf("job across two self-updates: %v %v", res.ev, res.err)
	}
	var want strings.Builder
	want.WriteString("start\n")
	for i := 1; i <= 2000; i++ {
		fmt.Fprintf(&want, "line-%d\n", i)
	}
	out, err := c.ReadOutput(ctx, "long-1", "out", res.ev.EndOff["out"])
	if err != nil || string(out.Data) != want.String() {
		t.Fatalf("output across the updates: %d bytes (want %d), %v", len(out.Data), want.Len(), err)
	}
	if n := runs(counter); n != 1 {
		t.Fatalf("job ran %d times across two self-updates, want once", n)
	}
	t.Logf("agent instances across the updates: %v (pid %d throughout)", instances, agentCmd.Process.Pid)
}
