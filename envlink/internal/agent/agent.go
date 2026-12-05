// Package agent is the env-agent: it dials out to relays, runs the end-to-end session of
// protocol.md section 5 and executes commands and file transfers on the environment.
package agent

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net/url"
	"os"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/coder/websocket"

	"evalspleef/envlink/internal/ctlflow"
	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/hop"
	"evalspleef/envlink/internal/jobs"
	"evalspleef/envlink/internal/state"
	"evalspleef/envlink/internal/sysclock"
	"evalspleef/envlink/internal/token"
)

// Config is the agent configuration; ConfigFromEnv fills it from ENVLINK_* variables.
type Config struct {
	Relays       []string
	CAFile       string
	BackupCAFile string
	EnvID        string
	StateDir     string
	TokenFile    string
	Token        string // already read; TokenFile is preferred
	ShimPath     string
	RunAs        string // account user commands run as; empty = env-agent's own
	// RunAsPasswordFile holds the run-as account's password; Windows needs it to log on.
	RunAsPasswordFile string
	NoReserve         bool // tests skip the 16 MiB metadata reserve
	Hop               hop.Options
	PollEvery         time.Duration
	Logf              func(string, ...any)
}

// ConfigFromEnv reads the documented environment variables.
func ConfigFromEnv() Config {
	return Config{
		Relays:       strings.FieldsFunc(os.Getenv("ENVLINK_RELAYS"), func(r rune) bool { return r == ',' || r == ' ' }),
		CAFile:       os.Getenv("ENVLINK_CA_FILE"),
		BackupCAFile: os.Getenv("ENVLINK_BACKUP_CA_FILE"),
		EnvID:        os.Getenv("ENVLINK_ENV_ID"),
		StateDir:     os.Getenv("ENVLINK_STATE_DIR"),
		TokenFile:    os.Getenv("ENVLINK_TOKEN_FILE"),
		Token:        os.Getenv("ENVLINK_TOKEN"),
		RunAs:        os.Getenv("ENVLINK_RUN_AS"),

		RunAsPasswordFile: os.Getenv("ENVLINK_RUN_AS_PASSWORD_FILE"),
	}
}

// ReadToken loads the token, preferring the file that only env-agent's account can read.
func (c *Config) ReadToken() (string, error) {
	if c.TokenFile != "" {
		b, err := os.ReadFile(c.TokenFile)
		if err != nil {
			return "", err
		}
		return strings.TrimSpace(string(b)), nil
	}
	if c.Token == "" {
		return "", errors.New("agent: no token; set ENVLINK_TOKEN_FILE or ENVLINK_TOKEN")
	}
	return strings.TrimSpace(c.Token), nil
}

// Agent is one env-agent process.
type Agent struct {
	cfg      Config
	st       *state.Store
	dialer   *Dialer
	jobs     *jobs.Manager
	files    *files
	instance string
	logf     func(string, ...any)
	bound    *sysclock.LowerBound

	mu     sync.Mutex
	snd    *ctlflow.Sender
	rcv    ctlflow.Receiver
	active *path
	live   *path
}

// New opens the state directory, computes the incarnation, builds the dialer and reconciles
// the job table.
func New(cfg Config) (*Agent, error) {
	if !state.EnvIDRe.MatchString(cfg.EnvID) {
		return nil, fmt.Errorf("agent: bad env_id %q", cfg.EnvID)
	}
	if len(cfg.Relays) == 0 {
		return nil, errors.New("agent: no relays configured")
	}
	if runtime.GOOS == "windows" && cfg.RunAs != "" && cfg.RunAsPasswordFile == "" {
		return nil, errors.New("agent: a run-as account on windows needs ENVLINK_RUN_AS_PASSWORD_FILE")
	}
	if cfg.Logf == nil {
		cfg.Logf = log.Printf
	}
	tok, err := cfg.ReadToken()
	if err != nil {
		return nil, err
	}
	claims, err := token.Parse(tok)
	if err != nil {
		return nil, fmt.Errorf("agent: own token: %w", err)
	}
	if claims.Sub == token.SubEnv && claims.EnvID != cfg.EnvID {
		return nil, errors.New("agent: token env_id does not match ENVLINK_ENV_ID")
	}
	st, err := state.Open(state.Options{Dir: cfg.StateDir, NoReserve: cfg.NoReserve})
	if err != nil {
		return nil, err
	}
	inst, err := state.RandomInstance()
	if err != nil {
		return nil, err
	}
	roots, err := LoadRoots(cfg.CAFile, cfg.BackupCAFile)
	if err != nil {
		return nil, err
	}
	a := &Agent{
		cfg:      cfg,
		st:       st,
		instance: inst,
		logf:     cfg.Logf,
		bound:    sysclock.NewLowerBound(claims.Iat, sysclock.BootTime),
		snd:      ctlflow.NewSender(ctlflow.ReplayLimit),
	}
	a.dialer = &Dialer{
		EnvID:      cfg.EnvID,
		Instance:   inst,
		Roots:      roots,
		LowerBound: a.bound,
		Token: func() (string, error) {
			t, err := cfg.ReadToken()
			if err == nil {
				if c, perr := token.Parse(t); perr == nil {
					a.bound.Observe(c.Iat)
				}
			}
			return t, err
		},
		ProxyFunc: ProxyFromEnvironment,
		Logf:      cfg.Logf,
		HopOpts:   cfg.Hop,
	}
	if a.dialer.HopOpts.Clock == nil {
		a.dialer.HopOpts.Clock = sysclock.BootTime
	}
	a.jobs = jobs.NewManager(st, a)
	a.jobs.ShimPath = cfg.ShimPath
	a.jobs.RunAs = cfg.RunAs
	a.jobs.RunAsPasswordFile = cfg.RunAsPasswordFile
	if a.jobs.ShimPath == "" {
		exe, err := os.Executable()
		if err != nil {
			return nil, err
		}
		a.jobs.ShimPath = exe
	}
	if cfg.PollEvery > 0 {
		a.jobs.PollEvery = cfg.PollEvery
	}
	a.jobs.Logf = cfg.Logf
	own, err := newOwner(cfg.RunAs)
	if err != nil {
		return nil, fmt.Errorf("agent: run-as account %q: %w", cfg.RunAs, err)
	}
	a.files = newFiles(st, a, own)
	if err := a.jobs.Reconcile(); err != nil {
		return nil, err
	}
	return a, nil
}

// Store exposes the state store for tests.
func (a *Agent) Store() *state.Store { return a.st }

// Instance returns this process's agent_instance.
func (a *Agent) Instance() string { return a.instance }

// Run dials and re-dials until ctx is done. A failed relay moves to the end of the round;
// only a whole failed round backs off.
func (a *Agent) Run(ctx context.Context) error {
	var relays []*url.URL
	for _, r := range a.cfg.Relays {
		u, err := RelayURL(r)
		if err != nil {
			return err
		}
		relays = append(relays, u)
	}
	if len(relays) == 0 {
		return errors.New("agent: no usable relays")
	}
	go a.suspendWatch(ctx)
	failed, round := 0, 0
	for ctx.Err() == nil {
		a.dialer.Budget = AttemptBudgetFor(round)
		conn, err := a.dialer.Dial(ctx, relays[0])
		if err != nil {
			a.logf("relay %s: %v", relays[0], err)
			relays = Rotate(relays)
			failed++
			if failed < len(relays) {
				continue // no waiting inside a round
			}
			delay := Backoff(round, nil)
			round++
			failed = 0
			a.logf("whole round failed; retrying in %s", delay)
			select {
			case <-ctx.Done():
				return ctx.Err()
			case <-time.After(delay):
			}
			continue
		}
		failed, round = 0, 0
		p := &path{c: conn, relayURL: relays[0].String()}
		err = a.servePath(ctx, p)
		hopErr := conn.Err()
		a.dialer.Widen.Ended(p.relayURL, hopErr)
		conn.Close(websocket.StatusGoingAway, "reconnect")
		a.mu.Lock()
		if a.active == p {
			a.active = nil
		}
		if a.live == p {
			a.live = nil
		}
		a.mu.Unlock()
		if ctx.Err() == nil {
			a.logf("path %s ended: %v (hop: %v); redialling", p.relayURL, err, hopErr)
		}
	}
	return ctx.Err()
}

// suspendWatch reconnects at once after a wall-clock jump or resume from sleep instead of
// waiting for the ping failures to pile up.
func (a *Agent) suspendWatch(ctx context.Context) {
	var d sysclock.Detector
	t := time.NewTicker(time.Second)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			if d.Check(time.Now(), sysclock.BootTime()) {
				a.logf("wall-clock jump or resume detected; reconnecting")
				a.mu.Lock()
				p := a.live
				a.mu.Unlock()
				if p != nil {
					p.c.Close(websocket.StatusGoingAway, "suspend detected")
				}
			}
		}
	}
}

func (a *Agent) onData(ctx context.Context, h frame.Header, payload []byte) {
	switch h.Str("ch") {
	case "fput":
		a.files.data(h, payload)
	default:
		// Unexpected data from the client is dropped; only fput flows C to E.
		a.logf("unexpected data channel %q", h.Str("ch"))
	}
}
