package e2e_test

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"

	"evalspleef/envlink/internal/agent"
	"evalspleef/envlink/internal/client"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/relay"
	"evalspleef/envlink/internal/relaytest"
)

type world struct {
	f      *relaytest.Fixture
	agent  *agent.Agent
	client *client.Client
	dir    string
	cfg    agent.Config
	stop   func() // cancels the running agent and waits until its Run returned
}

// startAgent runs a new agent process equivalent over w.cfg; the previous one must be stopped.
func (w *world) startAgent(t *testing.T) {
	t.Helper()
	a, err := agent.New(w.cfg)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() {
		defer close(done)
		_ = a.Run(ctx)
	}()
	w.agent = a
	w.stop = func() {
		cancel()
		<-done
	}
	t.Cleanup(w.stop)
}

func newWorld(t *testing.T, mutate func(*client.Options)) *world {
	t.Helper()
	f := relaytest.Start(t, relay.Config{Hop: hop.Options{Liveness: fastLiveness(), TickEvery: 50 * time.Millisecond}})
	dir := t.TempDir()
	tokenFile := filepath.Join(dir, "env.token")
	if err := os.WriteFile(tokenFile, []byte(f.EnvToken("env-7")+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	caFile := filepath.Join(dir, "ca.pem")
	if err := os.WriteFile(caFile, f.CA.CertPEM, 0o600); err != nil {
		t.Fatal(err)
	}
	w := &world{f: f, dir: dir, cfg: agent.Config{
		Relays: []string{f.Addr}, EnvID: "env-7", StateDir: filepath.Join(dir, "state"),
		TokenFile: tokenFile, ShimPath: os.Args[0], NoReserve: true, Logf: t.Logf,
		CAFile: caFile,
		Hop:    hop.Options{Liveness: fastLiveness(), TickEvery: 50 * time.Millisecond},
	}}
	w.startAgent(t)
	opts := client.Options{
		EnvID: "env-7", SessionID: "s-1", Token: f.ClientToken("env-7"), Roots: f.Pool, Logf: t.Logf,
	}
	if mutate != nil {
		mutate(&opts)
	}
	c, err := client.New(opts)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(c.Close)
	cctx, ccancel := context.WithTimeout(context.Background(), 60*time.Second)
	t.Cleanup(ccancel)
	if err := c.Connect(cctx, f.Addr); err != nil {
		t.Fatal(err)
	}
	w.client = c
	return w
}

func fastLiveness() hop.Liveness {
	return hop.Liveness{Idle: 2 * time.Second, PongTimeout: 1 * time.Second, Failures: 3}
}
