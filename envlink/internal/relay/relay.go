// Package relay pairs env-agents and clients by env_id and forwards end-to-end frames
// between them without parsing them (protocol.md section 4). It holds no durable state.
package relay

import (
	"context"
	"crypto/ed25519"
	"encoding/json"
	"errors"
	"fmt"
	"hash/fnv"
	"log"
	"net/http"
	"regexp"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/coder/websocket"

	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/token"
)

var envIDRe = regexp.MustCompile(`^[A-Za-z0-9._-]{1,128}$`)

// Config configures a Server.
// HandshakeWait bounds TLS, the WebSocket upgrade and hello on one connection. It must not be
// shorter than the longest attempt budget an endpoint may use (120 s, protocol.md 4.7): a relay
// cannot know which round an endpoint is in, and a shorter wait would cut off every attempt on a
// slow path, so that endpoint could never come back.
const HandshakeWait = 120 * time.Second

type Config struct {
	Keys         map[string]ed25519.PublicKey
	Now          func() time.Time
	Hop          hop.Options // WriteLimit is the per-connection write buffer (1 MiB)
	CloneProbe   time.Duration
	HelloTimeout time.Duration
	Logf         func(format string, args ...any)
	// OnBlocked is called when a reader pauses because its destination is above the
	// write limit. Tests use it to observe back-pressure.
	OnBlocked func()
}

// Server is the relay. It is an http.Handler.
type Server struct {
	cfg     Config
	mux     *http.ServeMux
	mu      sync.Mutex
	envs    map[string]*envConn
	clients map[string]*clientConn
	subs    map[string]map[string]*sub
	conns   map[*hop.Conn]struct{}
	regMu   [64]sync.Mutex // registration of one env_id is serialised by its stripe
	nextID  atomic.Int64
	widen   hop.Widen // pong windows per env_id and client_instance
}

type envConn struct {
	c        *hop.Conn
	envID    string
	instance string
	connSeq  int64
	errs     *errLimiter
}

type clientConn struct {
	c        *hop.Conn
	instance string
	connSeq  int64
	claims   token.Claims
	subs     map[string]*sub
	errs     *errLimiter
}

type sub struct {
	id     string
	envID  string
	client *clientConn
}

// New returns a relay with defaults filled in.
func New(cfg Config) *Server {
	if cfg.Now == nil {
		cfg.Now = time.Now
	}
	if cfg.Hop.WriteLimit == 0 {
		cfg.Hop.WriteLimit = 1 << 20
	}
	if cfg.CloneProbe == 0 {
		cfg.CloneProbe = 2 * time.Second
	}
	if cfg.HelloTimeout == 0 {
		cfg.HelloTimeout = HandshakeWait
	}
	if cfg.Logf == nil {
		cfg.Logf = log.Printf
	}
	s := &Server{
		cfg:     cfg,
		mux:     http.NewServeMux(),
		envs:    map[string]*envConn{},
		clients: map[string]*clientConn{},
		subs:    map[string]map[string]*sub{},
		conns:   map[*hop.Conn]struct{}{},
	}
	s.mux.HandleFunc("GET /healthz", s.healthz)
	s.mux.HandleFunc("GET /v1/env", func(w http.ResponseWriter, r *http.Request) { s.serve(w, r, token.SubEnv) })
	s.mux.HandleFunc("GET /v1/client", func(w http.ResponseWriter, r *http.Request) { s.serve(w, r, token.SubClient) })
	return s
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) { s.mux.ServeHTTP(w, r) }

// CloseAll drops every WebSocket the relay holds, as a crash would.
func (s *Server) CloseAll() {
	s.mu.Lock()
	conns := make([]*hop.Conn, 0, len(s.conns))
	for c := range s.conns {
		conns = append(conns, c)
	}
	s.mu.Unlock()
	for _, c := range conns {
		c.Close(websocket.StatusGoingAway, "relay stopping")
	}
}

func (s *Server) healthz(w http.ResponseWriter, _ *http.Request) {
	s.mu.Lock()
	body := map[string]any{"ok": true, "envs": len(s.envs), "clients": len(s.clients)}
	s.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(body)
}

func (s *Server) id(prefix string) string {
	return prefix + strconv.FormatInt(s.nextID.Add(1), 10)
}

func (s *Server) serve(w http.ResponseWriter, r *http.Request, role token.Sub) {
	ws, err := websocket.Accept(w, r, nil)
	if err != nil {
		return
	}
	c := hop.New(ws, s.cfg.Hop)
	s.mu.Lock()
	s.conns[c] = struct{}{}
	s.mu.Unlock()
	defer func() {
		c.Close(websocket.StatusGoingAway, "")
		s.mu.Lock()
		delete(s.conns, c)
		s.mu.Unlock()
	}()

	ctx, cancel := context.WithTimeout(r.Context(), s.cfg.HelloTimeout)
	f, err := c.Read(ctx)
	cancel()
	if err != nil {
		reject(c, readErrCode(err), "no hello")
		return
	}
	h := f.H
	if h.T() != "hello" {
		reject(c, "bad_frame", "first frame must be hello")
		return
	}
	if v, _ := h.Int("v"); v != 1 {
		reject(c, "version", "unsupported version")
		return
	}
	if h.Str("role") != string(role) {
		reject(c, "bad_frame", "role does not match the endpoint path")
		return
	}
	claims, err := token.Verify(h.Str("token"), s.cfg.Keys, s.cfg.Now())
	if err != nil || claims.Sub != role {
		reject(c, "auth", "token rejected")
		return
	}
	connSeq, _ := h.Int("conn_seq")
	switch role {
	case token.SubEnv:
		envID := h.Str("env_id")
		inst := h.Str("agent_instance")
		if !envIDRe.MatchString(envID) || inst == "" {
			reject(c, "bad_frame", "env_id or agent_instance missing")
			return
		}
		if claims.EnvID != envID {
			reject(c, "forbidden", "token does not name this env_id")
			return
		}
		peer := "env/" + envID
		c.SetLiveness(s.widen.For(peer, s.cfg.Hop.Liveness))
		ec := &envConn{c: c, envID: envID, instance: inst, connSeq: connSeq, errs: newErrLimiter()}
		if !s.registerEnv(ec) {
			return
		}
		s.envLoop(r.Context(), ec)
		s.dropEnv(ec)
		s.widen.Ended(peer, c.Err())
	case token.SubClient:
		inst := h.Str("client_instance")
		if inst == "" {
			reject(c, "bad_frame", "client_instance missing")
			return
		}
		peer := "client/" + inst
		c.SetLiveness(s.widen.For(peer, s.cfg.Hop.Liveness))
		cc := &clientConn{c: c, instance: inst, connSeq: connSeq, claims: claims, subs: map[string]*sub{}, errs: newErrLimiter()}
		if !s.registerClient(cc) {
			return
		}
		s.clientLoop(r.Context(), cc)
		s.dropClient(cc)
		s.widen.Ended(peer, c.Err())
	}
}

func readErrCode(err error) string {
	var re *hop.ReadError
	if errors.As(err, &re) && re.Code != "" {
		return re.Code
	}
	return "bad_frame"
}

func reject(c *hop.Conn, code, msg string) {
	_ = c.SendFrame(hop.PrioHop, frame.Header{"t": "error", "code": code, "msg": msg}, nil)
	c.CloseAfterFlush(websocket.StatusPolicyViolation, code, time.Second)
}

func (s *Server) welcome(c *hop.Conn) {
	_ = c.SendFrame(hop.PrioHop, frame.Header{"t": "welcome", "v": 1, "now": s.cfg.Now().Unix(), "conn_id": s.id("c-")}, nil)
}

func kick(c *hop.Conn) {
	_ = c.SendFrame(hop.PrioHop, frame.Header{"t": "kick", "reason": "superseded"}, nil)
	c.CloseAfterFlush(websocket.StatusPolicyViolation, "superseded", time.Second)
}

func (s *Server) regLock(envID string) *sync.Mutex {
	h := fnv.New32a()
	_, _ = h.Write([]byte(envID))
	return &s.regMu[int(h.Sum32())%len(s.regMu)]
}

// registerEnv applies the section 4.2 rules. Registrations of one env_id are serialised so
// the clone probe can wait without holding the global lock.
func (s *Server) registerEnv(ec *envConn) bool {
	lock := s.regLock(ec.envID)
	lock.Lock()
	defer lock.Unlock()
	s.mu.Lock()
	old := s.envs[ec.envID]
	s.mu.Unlock()
	if old != nil {
		if old.instance == ec.instance {
			if ec.connSeq <= old.connSeq {
				reject(ec.c, "stale_conn", "an equal or newer connection of this instance is live")
				return false
			}
		} else if old.c.Probe(s.cfg.CloneProbe) {
			s.cfg.Logf("ALERT clone_suspected env_id=%s live_instance=%s new_instance=%s", ec.envID, old.instance, ec.instance)
			reject(ec.c, "clone_suspected", "another instance answers for "+ec.envID)
			return false
		}
	}
	s.welcome(ec.c)
	s.mu.Lock()
	s.envs[ec.envID] = ec
	var notify []*clientConn
	for _, sb := range s.subs[ec.envID] {
		notify = append(notify, sb.client)
	}
	s.mu.Unlock()
	if old != nil {
		kick(old.c)
	}
	for _, cc := range notify {
		_ = cc.c.SendFrame(hop.PrioHop, frame.Header{"t": "peer", "env_id": ec.envID, "online": true}, nil)
	}
	return true
}

func (s *Server) dropEnv(ec *envConn) {
	s.mu.Lock()
	if s.envs[ec.envID] != ec {
		s.mu.Unlock()
		return
	}
	delete(s.envs, ec.envID)
	var notify []*clientConn
	for _, sb := range s.subs[ec.envID] {
		notify = append(notify, sb.client)
	}
	s.mu.Unlock()
	for _, cc := range notify {
		_ = cc.c.SendFrame(hop.PrioHop, frame.Header{"t": "peer", "env_id": ec.envID, "online": false}, nil)
	}
}

func (s *Server) registerClient(cc *clientConn) bool {
	s.mu.Lock()
	old := s.clients[cc.instance]
	if old != nil && cc.connSeq <= old.connSeq {
		s.mu.Unlock()
		reject(cc.c, "stale_conn", "an equal or newer connection of this instance is live")
		return false
	}
	s.welcome(cc.c)
	s.clients[cc.instance] = cc
	s.mu.Unlock()
	if old != nil {
		s.dropClientSubs(old)
		kick(old.c)
	}
	return true
}

func (s *Server) dropClient(cc *clientConn) {
	s.mu.Lock()
	if s.clients[cc.instance] == cc {
		delete(s.clients, cc.instance)
	}
	s.mu.Unlock()
	s.dropClientSubs(cc)
}

func (s *Server) dropClientSubs(cc *clientConn) {
	s.mu.Lock()
	var gone []*sub
	for envID, sb := range cc.subs {
		delete(cc.subs, envID)
		if s.subs[envID][sb.id] == sb {
			delete(s.subs[envID], sb.id)
			gone = append(gone, sb)
		}
	}
	s.mu.Unlock()
	for _, sb := range gone {
		s.peerToEnv(sb, false)
	}
}

func (s *Server) peerToEnv(sb *sub, online bool) {
	s.mu.Lock()
	ec := s.envs[sb.envID]
	s.mu.Unlock()
	if ec != nil {
		_ = ec.c.SendFrame(hop.PrioHop, frame.Header{"t": "peer", "sub_id": sb.id, "online": online}, nil)
	}
}

func (s *Server) envLoop(ctx context.Context, ec *envConn) {
	for {
		f, err := ec.c.Read(ctx)
		if err != nil {
			s.readFailed(ec.c, ec.errs, err)
			return
		}
		switch f.H.T() {
		case "fwd":
			s.fromEnv(ctx, ec, f)
		case "activate":
			s.activate(ec, f.H.Str("sub_id"))
		default:
			reject(ec.c, "unknown_type", "unknown hop frame type "+strconv.Quote(f.H.T()))
			return
		}
	}
}

func (s *Server) readFailed(c *hop.Conn, errs *errLimiter, err error) {
	var re *hop.ReadError
	if errors.As(err, &re) && re.Code != "" {
		if errs.allow(time.Now()) {
			_ = c.SendFrame(hop.PrioHop, frame.Header{"t": "error", "code": re.Code, "msg": re.Err.Error()}, nil)
		}
		c.CloseAfterFlush(re.Status, re.Code, time.Second)
	}
}

func (s *Server) sendErr(c *hop.Conn, errs *errLimiter, h frame.Header) {
	now := time.Now()
	if errs.allow(now) {
		h["t"] = "error"
		_ = c.SendFrame(hop.PrioHop, h, nil)
	} else if errs.firstDenied() {
		_ = c.SendFrame(hop.PrioHop, frame.Header{"t": "error", "code": "rate_limited", "msg": "further errors suppressed"}, nil)
	}
}

func (s *Server) fromEnv(ctx context.Context, ec *envConn, f frame.Frame) {
	if len(f.Payload) > frame.MaxInner {
		s.sendErr(ec.c, ec.errs, frame.Header{"code": "frame_too_large", "msg": fmt.Sprintf("inner frame %d bytes", len(f.Payload))})
		return
	}
	s.mu.Lock()
	sb := s.subs[ec.envID][f.H.Str("sub_id")]
	current := s.envs[ec.envID] == ec
	s.mu.Unlock()
	if sb == nil || !current {
		return
	}
	out, err := frame.Encode(frame.Header{"t": "fwd", "env_id": ec.envID}, f.Payload)
	if err != nil {
		s.sendErr(ec.c, ec.errs, frame.Header{"code": "frame_too_large", "msg": err.Error()})
		return
	}
	_ = sb.client.c.SendWait(ctx, hop.PrioCtl, out, s.cfg.OnBlocked)
}

// activate ends every other subscription of the env with reason fenced (section 4.3).
func (s *Server) activate(ec *envConn, subID string) {
	s.mu.Lock()
	if s.envs[ec.envID] != ec || s.subs[ec.envID][subID] == nil {
		s.mu.Unlock()
		return
	}
	var fenced []*sub
	for id, sb := range s.subs[ec.envID] {
		if id == subID {
			continue
		}
		delete(s.subs[ec.envID], id)
		if sb.client.subs[ec.envID] == sb {
			delete(sb.client.subs, ec.envID)
		}
		fenced = append(fenced, sb)
	}
	s.mu.Unlock()
	for _, sb := range fenced {
		_ = sb.client.c.SendFrame(hop.PrioHop, frame.Header{"t": "unsub", "env_id": sb.envID, "reason": "fenced"}, nil)
	}
}

func (s *Server) clientLoop(ctx context.Context, cc *clientConn) {
	for {
		f, err := cc.c.Read(ctx)
		if err != nil {
			s.readFailed(cc.c, cc.errs, err)
			return
		}
		switch f.H.T() {
		case "sub":
			s.subscribe(cc, f.H.Str("env_id"))
		case "unsub":
			s.unsubscribe(cc, f.H.Str("env_id"))
		case "fwd":
			s.fromClient(ctx, cc, f)
		default:
			reject(cc.c, "unknown_type", "unknown hop frame type "+strconv.Quote(f.H.T()))
			return
		}
	}
}

func (s *Server) subscribe(cc *clientConn, envID string) {
	if !envIDRe.MatchString(envID) {
		s.sendErr(cc.c, cc.errs, frame.Header{"code": "bad_frame", "msg": "bad env_id", "env_id": envID})
		return
	}
	if !cc.claims.Covers(envID) {
		s.sendErr(cc.c, cc.errs, frame.Header{"code": "forbidden", "msg": "token does not cover env_id", "env_id": envID})
		return
	}
	sb := &sub{id: s.id("u"), envID: envID, client: cc}
	s.mu.Lock()
	if s.clients[cc.instance] != cc {
		s.mu.Unlock()
		return
	}
	prev := cc.subs[envID]
	if prev != nil {
		delete(s.subs[envID], prev.id)
	}
	if s.subs[envID] == nil {
		s.subs[envID] = map[string]*sub{}
	}
	s.subs[envID][sb.id] = sb
	cc.subs[envID] = sb
	online := s.envs[envID] != nil
	s.mu.Unlock()
	if prev != nil {
		s.peerToEnv(prev, false)
	}
	_ = cc.c.SendFrame(hop.PrioHop, frame.Header{"t": "subbed", "env_id": envID, "sub_id": sb.id, "env_online": online}, nil)
}

func (s *Server) unsubscribe(cc *clientConn, envID string) {
	s.mu.Lock()
	sb := cc.subs[envID]
	if sb != nil {
		delete(cc.subs, envID)
		delete(s.subs[envID], sb.id)
	}
	s.mu.Unlock()
	if sb != nil {
		s.peerToEnv(sb, false)
		_ = cc.c.SendFrame(hop.PrioHop, frame.Header{"t": "unsub", "env_id": envID, "reason": "client"}, nil)
	}
}

func (s *Server) fromClient(ctx context.Context, cc *clientConn, f frame.Frame) {
	envID := f.H.Str("env_id")
	if len(f.Payload) > frame.MaxInner {
		s.sendErr(cc.c, cc.errs, frame.Header{"code": "frame_too_large", "msg": fmt.Sprintf("inner frame %d bytes", len(f.Payload)), "env_id": envID})
		return
	}
	s.mu.Lock()
	sb := cc.subs[envID]
	ec := s.envs[envID]
	s.mu.Unlock()
	if sb == nil {
		s.sendErr(cc.c, cc.errs, frame.Header{"code": "forbidden", "msg": "not subscribed", "env_id": envID})
		return
	}
	if ec == nil {
		s.sendErr(cc.c, cc.errs, frame.Header{"code": "env_offline", "msg": "env has no live connection", "env_id": envID})
		return
	}
	out, err := frame.Encode(frame.Header{"t": "fwd", "sub_id": sb.id, "client_instance": cc.instance}, f.Payload)
	if err != nil {
		s.sendErr(cc.c, cc.errs, frame.Header{"code": "frame_too_large", "msg": err.Error(), "env_id": envID})
		return
	}
	_ = ec.c.SendWait(ctx, hop.PrioCtl, out, s.cfg.OnBlocked)
}
