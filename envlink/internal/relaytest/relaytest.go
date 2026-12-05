// Package relaytest runs a real relay over TLS on loopback for tests, with a dev CA, a leaf
// certificate and a token signing key.
package relaytest

import (
	"context"
	"crypto/ed25519"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"net"
	"net/http"
	"sync"
	"testing"
	"time"

	"github.com/coder/websocket"

	"evalspleef/envlink/internal/devpki"
	"evalspleef/envlink/internal/relay"
	"evalspleef/envlink/internal/token"
)

// Fixture is a running relay and the credentials that reach it.
type Fixture struct {
	t      testing.TB
	CA     *devpki.CA
	Pool   *x509.CertPool
	Signer *devpki.SigningKey
	Addr   string
	Cfg    relay.Config
	cert   tls.Certificate

	mu    sync.Mutex
	Relay *relay.Server
	srv   *http.Server
	ln    net.Listener
}

// Start creates credentials and a relay listening on 127.0.0.1 at a free port.
func Start(t testing.TB, cfg relay.Config) *Fixture {
	t.Helper()
	now := time.Now()
	return StartValid(t, cfg, now.Add(-time.Hour), now.Add(24*time.Hour))
}

// StartValid is Start with an explicit certificate validity window, for clock tests.
func StartValid(t testing.TB, cfg relay.Config, notBefore, notAfter time.Time) *Fixture {
	t.Helper()
	ca, err := devpki.NewCA("envlink test root", notBefore, notAfter)
	if err != nil {
		t.Fatal(err)
	}
	certPEM, keyPEM, err := ca.Leaf([]string{"127.0.0.1", "localhost"}, notBefore, notAfter)
	if err != nil {
		t.Fatal(err)
	}
	cert, err := tls.X509KeyPair(certPEM, keyPEM)
	if err != nil {
		t.Fatal(err)
	}
	signer, err := devpki.NewSigningKey()
	if err != nil {
		t.Fatal(err)
	}
	pool := x509.NewCertPool()
	pool.AddCert(ca.Cert)
	cfg.Keys = map[string]ed25519.PublicKey{"k1": signer.Pub}
	if cfg.Logf == nil {
		cfg.Logf = t.Logf
	}
	f := &Fixture{t: t, CA: ca, Pool: pool, Signer: signer, Cfg: cfg, cert: cert}
	f.listen("127.0.0.1:0")
	t.Cleanup(f.Stop)
	return f
}

func (f *Fixture) listen(addr string) {
	ln, err := net.Listen("tcp", addr)
	if err != nil {
		f.t.Fatal(err)
	}
	r := relay.New(f.Cfg)
	srv := &http.Server{
		Handler:      r,
		TLSConfig:    &tls.Config{Certificates: []tls.Certificate{f.cert}, NextProtos: []string{"http/1.1"}},
		TLSNextProto: map[string]func(*http.Server, *tls.Conn, http.Handler){},
	}
	f.mu.Lock()
	f.Relay, f.srv, f.ln, f.Addr = r, srv, ln, ln.Addr().String()
	f.mu.Unlock()
	go func() {
		if err := srv.ServeTLS(ln, "", ""); err != nil && !errors.Is(err, http.ErrServerClosed) {
			f.t.Logf("relay serve: %v", err)
		}
	}()
}

// Stop closes the listener and every connection, as if the relay process died.
func (f *Fixture) Stop() {
	f.mu.Lock()
	srv, r := f.srv, f.Relay
	f.srv = nil
	f.mu.Unlock()
	if srv == nil {
		return
	}
	_ = srv.Close()
	r.CloseAll()
}

// Restart starts a fresh relay, with no state, on the same address.
func (f *Fixture) Restart() {
	f.Stop()
	f.listen(f.Addr)
}

// URL returns the wss URL of path on the relay.
func (f *Fixture) URL(path string) string { return "wss://" + f.Addr + path }

// EnvToken mints an env token for envID.
func (f *Fixture) EnvToken(envID string) string {
	return f.mint(token.Claims{Sub: token.SubEnv, EnvID: envID})
}

// ClientToken mints a client token covering envIDs.
func (f *Fixture) ClientToken(envIDs ...string) string {
	return f.mint(token.Claims{Sub: token.SubClient, EnvIDs: envIDs})
}

func (f *Fixture) mint(c token.Claims) string {
	now := time.Now().Unix()
	c.V, c.Kid, c.Iat, c.Exp, c.Jti = 1, "k1", now, now+3600, "test"
	s, err := token.Sign(f.Signer.Priv, c)
	if err != nil {
		f.t.Fatal(err)
	}
	return s
}

// Dial opens a WebSocket to path trusting only the fixture CA.
func (f *Fixture) Dial(ctx context.Context, path string) (*websocket.Conn, error) {
	tr := &http.Transport{TLSClientConfig: &tls.Config{RootCAs: f.Pool}}
	ws, _, err := websocket.Dial(ctx, f.URL(path), &websocket.DialOptions{HTTPClient: &http.Client{Transport: tr}})
	return ws, err
}
