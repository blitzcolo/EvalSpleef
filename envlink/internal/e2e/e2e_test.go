// Package e2e_test runs a real relay, a real env-agent and a Go test client over TLS
// WebSockets on loopback.
package e2e_test

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"evalspleef/envlink/internal/client"
	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/jobs"
	"evalspleef/envlink/internal/state"
)

func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == "shim" {
		os.Exit(shimHelper(os.Args[2:]))
	}
	os.Exit(m.Run())
}

func shimHelper(args []string) int {
	o, dir, err := jobs.ParseShimArgs(args)
	if err != nil {
		return 64
	}
	st, err := state.OpenExisting(dir)
	if err != nil {
		return 70
	}
	o.Store = st
	return jobs.RunShim(o)
}

func TestEndToEndCommandAndFiles(t *testing.T) {
	w := newWorld(t, nil)
	ctx, cancel := context.WithTimeout(context.Background(), 90*time.Second)
	defer cancel()
	counter := filepath.Join(w.dir, "counter")
	script := shellScript(appendRun(counter), echo("hello"), echoErr("oops"))
	ev, err := w.client.Exec(ctx, frame.Header{"rid": "r-1", "shell": script})
	if err != nil {
		t.Fatal(err)
	}
	if ev.State != "exited" || ev.ExitCode != 0 {
		t.Fatalf("job %v", ev)
	}
	out, err := w.client.ReadOutput(ctx, "r-1", "out", ev.EndOff["out"])
	if err != nil || string(out.Data) != "hello"+nl {
		t.Fatalf("stdout %q %v", out.Data, err)
	}
	errOut, err := w.client.ReadOutput(ctx, "r-1", "err", ev.EndOff["err"])
	if err != nil || string(errOut.Data) != "oops"+nl {
		t.Fatalf("stderr %q %v", errOut.Data, err)
	}

	data := make([]byte, 3<<20)
	if _, err := rand.Read(data); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(w.dir, "payload.bin")
	if err := w.client.WriteFile(ctx, "w-1", target, data); err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(target)
	if err != nil || !bytes.Equal(got, data) {
		t.Fatalf("written file differs: %d bytes %v", len(got), err)
	}
	back, err := w.client.ReadFile(ctx, "dl-0", target)
	if err != nil || !bytes.Equal(back, data) {
		t.Fatalf("read back %d bytes %v", len(back), err)
	}

	// Repeating the rid returns the stored result and never runs the command again.
	ev, err = w.client.Exec(ctx, frame.Header{"rid": "r-1", "shell": script})
	if err != nil || ev.State != "exited" {
		t.Fatalf("repeat: %v %v", ev, err)
	}
	if n := runs(counter); n != 1 {
		t.Fatalf("command ran %d times", n)
	}
}

// TestRelayKilledMidTransfer kills the relay listener while a download and a command are in
// flight. Both must complete after the reconnect, the file hash identical and the command run
// exactly once.
func TestRelayKilledMidTransfer(t *testing.T) {
	kill := make(chan struct{}, 1)
	var once sync.Once
	doKill := func() {
		once.Do(func() { kill <- struct{}{} })
	}
	w := newWorld(t, func(o *client.Options) {
		o.OnData = func(h frame.Header, n int) {
			if h.Str("rid") == "dl-1" {
				doKill()
			}
		}
		o.OnCtl = func(h frame.Header) {
			if h.Str("rid") == "crash-1" && h.Str("state") == "running" {
				doKill()
			}
		}
	})
	ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
	defer cancel()

	data := make([]byte, 8<<20)
	if _, err := rand.Read(data); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(w.dir, "big.bin")
	if err := w.client.WriteFile(ctx, "w-big", target, data); err != nil {
		t.Fatal(err)
	}

	counter := filepath.Join(w.dir, "counter")
	script := shellScript(pause(), appendRun(counter), echo("finished"))
	type execResult struct {
		ev  client.JobEvent
		err error
	}
	execDone := make(chan execResult, 1)
	go func() {
		ev, err := w.client.Exec(ctx, frame.Header{"rid": "crash-1", "shell": script})
		execDone <- execResult{ev, err}
	}()
	dlDone := make(chan error, 1)
	var downloaded []byte
	go func() {
		b, err := w.client.ReadFile(ctx, "dl-1", target)
		downloaded = b
		dlDone <- err
	}()

	// Kill the relay process equivalent: the listener and every connection go away, then a
	// fresh stateless relay comes back on the same address.
	<-kill
	w.f.Stop()
	w.f.Restart()

	if err := <-dlDone; err != nil {
		t.Fatalf("download after relay restart: %v", err)
	}
	sum := sha256.Sum256(downloaded)
	want := sha256.Sum256(data)
	if !bytes.Equal(downloaded, data) {
		diff := -1
		for i := range min(len(downloaded), len(data)) {
			if downloaded[i] != data[i] {
				diff = i
				break
			}
		}
		t.Fatalf("downloaded %d bytes (want %d), first diff at %d, hash %s want %s", len(downloaded), len(data), diff, hex.EncodeToString(sum[:]), hex.EncodeToString(want[:]))
	}
	res := <-execDone
	if res.err != nil || res.ev.State != "exited" {
		t.Fatalf("command across the relay restart: %v %v", res.ev, res.err)
	}
	if n := runs(counter); n != 1 {
		t.Fatalf("command ran %d times across a relay restart, want exactly once", n)
	}
	out, err := w.client.ReadOutput(ctx, "crash-1", "out", res.ev.EndOff["out"])
	if err != nil || string(out.Data) != "finished"+nl {
		t.Fatalf("output after reconnect: %q %v", out.Data, err)
	}
}

// TestReconnectResumesWithoutReset drives a reconnect with both processes alive: the control
// flows must be replayed, not reset, and a repeat rid must stay idempotent.
func TestReconnectResumesWithoutReset(t *testing.T) {
	w := newWorld(t, nil)
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	counter := filepath.Join(w.dir, "counter")
	script := shellScript(appendRun(counter), echo("hi"))
	if _, err := w.client.Exec(ctx, frame.Header{"rid": "r-1", "shell": script}); err != nil {
		t.Fatal(err)
	}
	// The agent's relay connection drops; the client notices through presence and reconnects.
	w.f.Relay.CloseAll()
	w.f.Restart()
	ev, err := w.client.Exec(ctx, frame.Header{"rid": "r-2", "shell": script})
	if err != nil || ev.State != "exited" {
		t.Fatalf("after reconnect: %v %v", ev, err)
	}
	if n := runs(counter); n != 2 {
		t.Fatalf("counter %d, want one run per distinct rid", n)
	}
	out, err := w.client.ReadOutput(ctx, "r-1", "out", int64(len("hi"+nl)))
	if err != nil || string(out.Data) != "hi"+nl {
		t.Fatalf("old job output after reconnect: %q %v", out.Data, err)
	}
}

// TestClientResumesAfterAgentRestart restarts the agent while the client's own relay connection
// stays up: the client learns of the new agent only through presence and must resume on that
// connection. A job running across the restart completes once with its whole output.
func TestClientResumesAfterAgentRestart(t *testing.T) {
	running := make(chan struct{}, 1)
	w := newWorld(t, func(o *client.Options) {
		o.OnCtl = func(h frame.Header) {
			if h.Str("rid") == "across-1" && h.Str("state") == "running" {
				select {
				case running <- struct{}{}:
				default:
				}
			}
		}
	})
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	counter := filepath.Join(w.dir, "counter")
	before := w.client.AgentInstance()
	type execResult struct {
		ev  client.JobEvent
		err error
	}
	done := make(chan execResult, 1)
	go func() {
		ev, err := w.client.Exec(ctx, frame.Header{"rid": "across-1", "shell": shellScript(pause(), appendRun(counter), echo("finished"))})
		done <- execResult{ev, err}
	}()
	<-running
	w.stop()
	w.startAgent(t)

	res := <-done
	if res.err != nil || res.ev.State != "exited" || res.ev.ExitCode != 0 {
		t.Fatalf("job across the agent restart: %v %v", res.ev, res.err)
	}
	if after := w.client.AgentInstance(); after == before || after != w.agent.Instance() {
		t.Fatalf("client resumed with agent %s; before %s, now running %s", after, before, w.agent.Instance())
	}
	out, err := w.client.ReadOutput(ctx, "across-1", "out", res.ev.EndOff["out"])
	if err != nil || string(out.Data) != "finished"+nl {
		t.Fatalf("output after the restart: %q %v", out.Data, err)
	}
	ev, err := w.client.Exec(ctx, frame.Header{"rid": "after-1", "shell": shellScript(appendRun(counter))})
	if err != nil || ev.State != "exited" {
		t.Fatalf("new command after the restart: %v %v", ev, err)
	}
	if n := runs(counter); n != 2 {
		t.Fatalf("counter %d, want one run per rid", n)
	}
}

func runs(counter string) int {
	b, err := os.ReadFile(counter)
	if err != nil {
		return 0
	}
	return len(strings.Fields(string(b)))
}
