package agent

import (
	"bufio"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync/atomic"
	"time"

	"github.com/coder/websocket"

	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/sysclock"
)

// Defaults from protocol.md section 8.
const (
	AttemptBudget    = 6 * time.Second
	AttemptBudgetMax = 120 * time.Second
	BackoffInitial   = 500 * time.Millisecond
	BackoffMax       = 30 * time.Second
	SocketSendBuf    = 128 << 10
	KeepAlivePeriod  = 30 * time.Second
)

// Dialer dials one env connection to a relay: pinned roots, optional HTTPS_PROXY CONNECT,
// a 6 s attempt budget and hello/welcome inside that budget.
type Dialer struct {
	EnvID      string
	Instance   string
	Token      func() (string, error) // re-read on every attempt so rotation works
	Roots      *x509.CertPool         // pinned root CA plus the optional backup root
	LowerBound *sysclock.LowerBound
	Budget     time.Duration
	// ProxyFunc returns the HTTPS proxy for a relay URL, nil for a direct connection.
	ProxyFunc func(*url.URL) (*url.URL, error)
	Logf      func(string, ...any)
	HopOpts   hop.Options
	Widen     hop.Widen // pong windows per relay URL

	connSeq atomic.Int64
}

// LoadRoots reads the pinned root CA and the optional backup root; system roots are never
// used for the relay itself.
func LoadRoots(caFile, backupFile string) (*x509.CertPool, error) {
	pool := x509.NewCertPool()
	for _, p := range []string{caFile, backupFile} {
		if p == "" {
			continue
		}
		pem, err := os.ReadFile(p)
		if err != nil {
			return nil, err
		}
		if !pool.AppendCertsFromPEM(pem) {
			return nil, fmt.Errorf("agent: no certificates in %s", p)
		}
	}
	if caFile == "" {
		return nil, errors.New("agent: a pinned root CA is required")
	}
	return pool, nil
}

// RelayURL normalises a relay list entry to a wss URL for the env endpoint.
func RelayURL(entry string) (*url.URL, error) {
	if !strings.Contains(entry, "://") {
		entry = "wss://" + entry
	}
	u, err := url.Parse(entry)
	if err != nil {
		return nil, err
	}
	if u.Scheme != "wss" && u.Scheme != "https" {
		return nil, fmt.Errorf("agent: relay %q must be wss", entry)
	}
	if u.Hostname() == "" {
		return nil, fmt.Errorf("agent: relay %q has no host", entry)
	}
	u.Scheme = "wss"
	u.Path = "/v1/env"
	return u, nil
}

// ProxyFromEnvironment uses HTTPS_PROXY/https_proxy (and NO_PROXY) only.
func ProxyFromEnvironment(u *url.URL) (*url.URL, error) {
	proxyURL := &url.URL{Scheme: "https", Host: u.Host}
	return httpproxy(proxyURL)
}

func httpproxy(u *url.URL) (*url.URL, error) {
	p, err := http.ProxyFromEnvironment(&http.Request{URL: u})
	return p, err
}

// Dial performs one attempt against relay.
func (d *Dialer) Dial(ctx context.Context, relay *url.URL) (*hop.Conn, error) {
	if d.Budget == 0 {
		d.Budget = AttemptBudget
	}
	if d.Logf == nil {
		d.Logf = func(string, ...any) {}
	}
	ctx, cancel := context.WithTimeout(ctx, d.Budget)
	defer cancel()
	proxy, err := d.proxyFor(relay)
	if err != nil {
		return nil, err
	}
	conn, err := d.connect(ctx, relay, proxy)
	if err != nil {
		return nil, err
	}
	ok := false
	defer func() {
		if !ok {
			_ = conn.Close()
		}
	}()

	// TLS to the relay is checked against the pinned roots, first with the system clock and
	// then, for validity-period failures only, with the trusted lower bound (section 3.3).
	host := relay.Hostname()
	tcfg := &tls.Config{
		RootCAs:    d.Roots,
		ServerName: host,
		MinVersion: tls.VersionTLS12,
		NextProtos: []string{"http/1.1"},
		// The callback below performs the complete verification itself: Go only calls
		// VerifyPeerCertificate after its own verification succeeds, which would make the
		// trusted-lower-bound retry of section 3.3 unreachable.
		InsecureSkipVerify: true,
		VerifyPeerCertificate: func(rawCerts [][]byte, _ [][]*x509.Certificate) error {
			if len(rawCerts) == 0 {
				return errors.New("agent: no server certificate")
			}
			leaf, err := x509.ParseCertificate(rawCerts[0])
			if err != nil {
				return err
			}
			opts := x509.VerifyOptions{Roots: d.Roots, DNSName: host, Intermediates: x509.NewCertPool()}
			for _, raw := range rawCerts[1:] {
				c, err := x509.ParseCertificate(raw)
				if err != nil {
					return err
				}
				opts.Intermediates.AddCert(c)
			}
			opts.CurrentTime = time.Now()
			if _, err := leaf.Verify(opts); err != nil {
				var ve x509.CertificateInvalidError
				if !errors.As(err, &ve) || ve.Reason != x509.Expired || d.LowerBound == nil {
					return err
				}
				opts.CurrentTime = d.LowerBound.Now()
				_, err = leaf.Verify(opts)
				return err
			}
			return nil
		},
	}
	tconn := tls.Client(conn, tcfg)
	if err := tconn.HandshakeContext(ctx); err != nil {
		return nil, fmt.Errorf("agent: tls: %w", err)
	}
	tr := &http.Transport{DialTLSContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return tconn, nil
	}}
	ws, _, err := websocket.Dial(ctx, relay.String(), &websocket.DialOptions{
		HTTPClient: &http.Client{Transport: tr},
		Host:       relay.Host,
	})
	if err != nil {
		return nil, fmt.Errorf("agent: websocket: %w", err)
	}
	opts := d.HopOpts
	opts.Liveness = d.Widen.For(relay.String(), d.HopOpts.Liveness)
	hc := hop.New(ws, opts)
	tok, err := d.Token()
	if err != nil {
		hc.Close(websocket.StatusInternalError, "token")
		return nil, err
	}
	hello := frame.Header{"t": "hello", "v": 1, "role": "env", "token": tok, "env_id": d.EnvID, "agent_instance": d.Instance, "conn_seq": d.nextSeq()}
	if err := hc.SendFrame(hop.PrioHop, hello, nil); err != nil {
		return nil, err
	}
	f, err := hc.Read(ctx)
	if err != nil {
		hc.Close(websocket.StatusGoingAway, "")
		return nil, fmt.Errorf("agent: hello: %w", err)
	}
	switch f.H.T() {
	case "welcome":
	case "error":
		hc.Close(websocket.StatusPolicyViolation, "")
		return nil, fmt.Errorf("agent: relay rejected hello: %s %s", f.H.Str("code"), f.H.Str("msg"))
	default:
		hc.Close(websocket.StatusProtocolError, "")
		return nil, fmt.Errorf("agent: expected welcome, got %s", f.H.T())
	}
	ok = true
	return hc, nil
}

// bufferedConn keeps bytes the CONNECT response reader already pulled off the socket.
type bufferedConn struct {
	net.Conn
	r io.Reader
}

func (c *bufferedConn) Read(p []byte) (int, error) { return c.r.Read(p) }

func (d *Dialer) nextSeq() int64 { return d.connSeq.Add(1) }

func (d *Dialer) proxyFor(relay *url.URL) (*url.URL, error) {
	if d.ProxyFunc == nil {
		return nil, nil
	}
	return d.ProxyFunc(relay)
}

// connect opens TCP to the relay, directly or through an HTTPS/HTTP proxy CONNECT tunnel.
// The proxy's own TLS session uses system roots; only the tunnelled session is pinned.
func (d *Dialer) connect(ctx context.Context, relay, proxy *url.URL) (net.Conn, error) {
	target := relay.Host
	if relay.Port() == "" {
		target = net.JoinHostPort(relay.Hostname(), "443")
	}
	dial := target
	if proxy != nil {
		dial = proxy.Host
		if proxy.Port() == "" {
			if proxy.Scheme == "https" {
				dial = net.JoinHostPort(proxy.Hostname(), "443")
			} else {
				dial = net.JoinHostPort(proxy.Hostname(), "80")
			}
		}
	}
	nd := net.Dialer{KeepAlive: KeepAlivePeriod}
	conn, err := nd.DialContext(ctx, "tcp", dial)
	if err != nil {
		return nil, fmt.Errorf("agent: dial %s: %w", dial, err)
	}
	if tc, ok := conn.(*net.TCPConn); ok {
		_ = tc.SetWriteBuffer(SocketSendBuf)
		_ = tc.SetReadBuffer(SocketSendBuf)
		_ = tc.SetKeepAliveConfig(net.KeepAliveConfig{Enable: true, Idle: KeepAlivePeriod, Interval: KeepAlivePeriod, Count: 3})
	}
	if proxy == nil {
		return conn, nil
	}
	if proxy.Scheme == "https" {
		pc := tls.Client(conn, &tls.Config{ServerName: proxy.Hostname(), MinVersion: tls.VersionTLS12})
		if err := pc.HandshakeContext(ctx); err != nil {
			conn.Close()
			return nil, fmt.Errorf("agent: proxy tls: %w", err)
		}
		conn = pc
	} else if proxy.Scheme != "http" {
		conn.Close()
		return nil, fmt.Errorf("agent: unsupported proxy scheme %q", proxy.Scheme)
	}
	if err := conn.SetDeadline(deadlineOf(ctx)); err != nil {
		conn.Close()
		return nil, err
	}
	req := &http.Request{Method: http.MethodConnect, URL: &url.URL{Opaque: target}, Host: target, Header: http.Header{}}
	if proxy.User != nil {
		req.Header.Set("Proxy-Authorization", "Basic "+basicAuth(proxy.User))
	}
	if err := req.Write(conn); err != nil {
		conn.Close()
		return nil, err
	}
	br := bufio.NewReader(conn)
	resp, err := http.ReadResponse(br, req)
	if err != nil {
		conn.Close()
		return nil, fmt.Errorf("agent: proxy connect: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		conn.Close()
		return nil, fmt.Errorf("agent: proxy connect: %s", resp.Status)
	}
	_ = conn.SetDeadline(time.Time{})
	return &bufferedConn{Conn: conn, r: br}, nil
}

func deadlineOf(ctx context.Context) time.Time {
	if d, ok := ctx.Deadline(); ok {
		return d
	}
	return time.Now().Add(AttemptBudget)
}

func basicAuth(u *url.Userinfo) string {
	pw, _ := u.Password()
	return base64.StdEncoding.EncodeToString([]byte(u.Username() + ":" + pw))
}

// AttemptBudgetFor is the budget of an attempt after round whole failed rounds: 6 s, doubling,
// capped at 120 s. A fixed 6 s budget can never complete TCP, TLS and hello on a path with a 2 s
// one-way delay (about four delayed flights), and with 30% loss on top SYN and TLS retransmission
// backoff push one handshake past 30 s, so an endpoint cut off there would never return.
func AttemptBudgetFor(round int) time.Duration {
	d := AttemptBudget << min(round, 8)
	if d > AttemptBudgetMax || d <= 0 {
		return AttemptBudgetMax
	}
	return d
}

// Backoff is the full-jitter delay after a whole round of relays failed. Within a round a
// failed relay just moves to the end; there is no waiting between relays of one round.
func Backoff(round int, rnd *rand.Rand) time.Duration {
	d := BackoffInitial << min(round, 20)
	if d > BackoffMax || d <= 0 {
		d = BackoffMax
	}
	if rnd == nil {
		return time.Duration(rand.Int64N(int64(d) + 1))
	}
	return time.Duration(rnd.Int64N(int64(d) + 1))
}

// Rotate moves a failed relay to the end of the round.
func Rotate(relays []*url.URL) []*url.URL {
	if len(relays) < 2 {
		return relays
	}
	return append(append([]*url.URL{}, relays[1:]...), relays[0])
}
