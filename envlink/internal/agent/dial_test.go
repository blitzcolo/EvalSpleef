package agent

import (
	"bufio"
	"context"
	"crypto/x509"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"evalspleef/envlink/internal/devpki"
	"evalspleef/envlink/internal/relay"
	"evalspleef/envlink/internal/relaytest"
	"evalspleef/envlink/internal/state"
	"evalspleef/envlink/internal/sysclock"
)

func testDialer(t *testing.T, f *relaytest.Fixture, caFile string) *Dialer {
	t.Helper()
	var roots *x509.CertPool
	if caFile != "" {
		var err error
		roots, err = LoadRoots(caFile, "")
		if err != nil {
			t.Fatal(err)
		}
	}
	inst, err := state.RandomInstance()
	if err != nil {
		t.Fatal(err)
	}
	return &Dialer{
		EnvID: "env-7", Instance: inst, Roots: roots,
		Token: func() (string, error) { return f.EnvToken("env-7"), nil },
		Logf:  t.Logf,
	}
}

func TestDialDirect(t *testing.T) {
	f := relaytest.Start(t, relay.Config{})
	dir := t.TempDir()
	caFile := filepath.Join(dir, "ca.pem")
	if err := os.WriteFile(caFile, f.CA.CertPEM, 0o600); err != nil {
		t.Fatal(err)
	}
	d := testDialer(t, f, caFile)
	u, err := RelayURL(f.Addr)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	conn, err := d.Dial(ctx, u)
	if err != nil {
		t.Fatal(err)
	}
	conn.Close(1000, "done")
}

func TestDialRejectsUnpinnedRoot(t *testing.T) {
	f := relaytest.Start(t, relay.Config{})
	d := testDialer(t, f, "")
	if _, err := LoadRoots("", ""); err == nil {
		t.Fatal("a missing pinned root must be an error")
	}
	other, err := devpki.NewCA("other root", time.Now().Add(-time.Hour), time.Now().Add(time.Hour))
	if err != nil {
		t.Fatal(err)
	}
	d.Roots = x509.NewCertPool()
	d.Roots.AddCert(other.Cert)
	u, _ := RelayURL(f.Addr)
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if _, err := d.Dial(ctx, u); err == nil {
		t.Fatal("a certificate from an unpinned root must be rejected")
	}
}

// TestDialUsesTrustedLowerBound issues a chain that is expired by the system clock but valid
// at the token's trusted lower bound.
func TestDialUsesTrustedLowerBound(t *testing.T) {
	f := relaytest.Start(t, relay.Config{})
	past := time.Now().Add(-48 * time.Hour)
	caFile := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(caFile, f.CA.CertPEM, 0o600); err != nil {
		t.Fatal(err)
	}
	f2 := relaytest.StartValid(t, relay.Config{}, past, past.Add(24*time.Hour))
	// The fixture's CA differs; use the second fixture's credentials throughout.
	caFile2 := filepath.Join(t.TempDir(), "ca2.pem")
	if err := os.WriteFile(caFile2, f2.CA.CertPEM, 0o600); err != nil {
		t.Fatal(err)
	}
	d := testDialer(t, f2, caFile2)
	u, _ := RelayURL(f2.Addr)
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if _, err := d.Dial(ctx, u); err == nil {
		t.Fatal("an expired chain must fail against the system clock alone")
	}
	// The token was issued while the chain was valid.
	d.LowerBound = sysclock.NewLowerBound(past.Add(time.Hour).Unix(), func() time.Duration { return 0 })
	conn, err := d.Dial(ctx, u)
	if err != nil {
		t.Fatalf("the trusted lower bound must rescue a validity-period failure: %v", err)
	}
	conn.Close(1000, "")
	_ = f
}

// TestDialThroughConnectProxy runs a plain HTTP CONNECT proxy and checks the tunnel target.
func TestDialThroughConnectProxy(t *testing.T) {
	f := relaytest.Start(t, relay.Config{})
	caFile := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(caFile, f.CA.CertPEM, 0o600); err != nil {
		t.Fatal(err)
	}
	targets := make(chan string, 4)
	proxy := startConnectProxy(t, targets)
	d := testDialer(t, f, caFile)
	d.ProxyFunc = func(*url.URL) (*url.URL, error) { return url.Parse("http://" + proxy) }
	u, _ := RelayURL(f.Addr)
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	conn, err := d.Dial(ctx, u)
	if err != nil {
		t.Fatal(err)
	}
	conn.Close(1000, "")
	select {
	case target := <-targets:
		if target != f.Addr {
			t.Fatalf("CONNECT target %q, want %q", target, f.Addr)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the proxy never saw a CONNECT")
	}
}

func startConnectProxy(t *testing.T, targets chan<- string) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go func(conn net.Conn) {
				defer conn.Close()
				br := bufio.NewReader(conn)
				line, err := br.ReadString('\n')
				if err != nil {
					return
				}
				parts := strings.Fields(line)
				if len(parts) < 2 || parts[0] != "CONNECT" {
					return
				}
				targets <- parts[1]
				for {
					l, err := br.ReadString('\n')
					if err != nil || l == "\r\n" || l == "\n" {
						break
					}
				}
				up, err := net.Dial("tcp", parts[1])
				if err != nil {
					return
				}
				defer up.Close()
				if _, err := fmt.Fprintf(conn, "HTTP/1.1 200 Connection Established\r\n\r\n"); err != nil {
					return
				}
				go func() { _, _ = io.Copy(up, br) }()
				_, _ = io.Copy(conn, up)
			}(conn)
		}
	}()
	return ln.Addr().String()
}

// TestAttemptBudgetGrowsAfterFailedRounds: the first attempt keeps the 6 s budget, each whole
// failed round doubles it, and it never exceeds 120 s, so a slow path is eventually reachable.
func TestAttemptBudgetGrowsAfterFailedRounds(t *testing.T) {
	want := []time.Duration{6 * time.Second, 12 * time.Second, 24 * time.Second, 48 * time.Second, 96 * time.Second, 120 * time.Second, 120 * time.Second}
	for round, w := range want {
		if got := AttemptBudgetFor(round); got != w {
			t.Fatalf("round %d: budget %s, want %s", round, got, w)
		}
	}
	if got := AttemptBudgetFor(1 << 20); got != AttemptBudgetMax {
		t.Fatalf("a huge round count gives %s", got)
	}
}

func TestBackoffFullJitterAndRotation(t *testing.T) {
	rnd := rand.New(rand.NewPCG(1, 2))
	for round := range 12 {
		want := 500 * time.Millisecond << min(round, 20)
		if want > BackoffMax {
			want = BackoffMax
		}
		for range 20 {
			d := Backoff(round, rnd)
			if d < 0 || d > want {
				t.Fatalf("round %d: delay %s outside [0,%s]", round, d, want)
			}
		}
	}
	var relays []*url.URL
	for _, h := range []string{"a:1", "b:2", "c:3"} {
		u, err := RelayURL(h)
		if err != nil {
			t.Fatal(err)
		}
		relays = append(relays, u)
	}
	relays = Rotate(relays)
	if relays[0].Host != "b:2" || relays[2].Host != "a:1" {
		t.Fatalf("rotation %v", relays)
	}
	if relays[0].Path != "/v1/env" {
		t.Fatal("relay URL must point at the env endpoint")
	}
}

func TestTokenFilePreferred(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "tok")
	if err := os.WriteFile(path, []byte("from-file\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg := Config{TokenFile: path, Token: "from-env"}
	tok, err := cfg.ReadToken()
	if err != nil || tok != "from-file" {
		t.Fatalf("%q %v", tok, err)
	}
	if _, err := (&Config{}).ReadToken(); err == nil {
		t.Fatal("no token must be an error")
	}
}
