// Package token signs and verifies envlink registration tokens (protocol.md section 3.2).
package token

import (
	"crypto/ed25519"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"time"
)

// MaxIatSkew is how far a token's iat may lie ahead of the verifier's clock.
const MaxIatSkew = 300 * time.Second

// ErrInvalid is wrapped by every verification failure.
var ErrInvalid = errors.New("token: invalid")

// Sub is the token subject.
type Sub string

const (
	SubEnv    Sub = "env"
	SubClient Sub = "client"
)

// Claims is the token payload.
type Claims struct {
	V      int      `json:"v"`
	Kid    string   `json:"kid"`
	Sub    Sub      `json:"sub"`
	EnvID  string   `json:"env_id,omitempty"`
	EnvIDs []string `json:"env_ids,omitempty"`
	Iat    int64    `json:"iat"`
	Exp    int64    `json:"exp"`
	Jti    string   `json:"jti"`
}

// Covers reports whether a client token may subscribe to envID.
func (c Claims) Covers(envID string) bool {
	return c.Sub == SubClient && (slices.Contains(c.EnvIDs, "*") || slices.Contains(c.EnvIDs, envID))
}

var b64 = base64.RawURLEncoding

// Sign returns the token for c signed with key.
func Sign(key ed25519.PrivateKey, c Claims) (string, error) {
	body, err := json.Marshal(c)
	if err != nil {
		return "", err
	}
	first := b64.EncodeToString(body)
	return first + "." + b64.EncodeToString(ed25519.Sign(key, []byte(first))), nil
}

// Parse decodes the payload without checking the signature. Endpoints use it to read their
// own token's iat (section 3.3); they never verify tokens.
func Parse(tok string) (Claims, error) {
	first, _, ok := strings.Cut(tok, ".")
	if !ok {
		return Claims{}, fmt.Errorf("%w: no signature part", ErrInvalid)
	}
	body, err := b64.DecodeString(first)
	if err != nil {
		return Claims{}, fmt.Errorf("%w: payload encoding", ErrInvalid)
	}
	var c Claims
	if err := json.Unmarshal(body, &c); err != nil {
		return Claims{}, fmt.Errorf("%w: payload json", ErrInvalid)
	}
	return c, nil
}

// Verify checks signature, version, subject shape and the clock rules against now.
func Verify(tok string, keys map[string]ed25519.PublicKey, now time.Time) (Claims, error) {
	first, sig64, ok := strings.Cut(tok, ".")
	if !ok {
		return Claims{}, fmt.Errorf("%w: no signature part", ErrInvalid)
	}
	c, err := Parse(tok)
	if err != nil {
		return Claims{}, err
	}
	pub, ok := keys[c.Kid]
	if !ok {
		return Claims{}, fmt.Errorf("%w: unknown kid %q", ErrInvalid, c.Kid)
	}
	sig, err := b64.DecodeString(sig64)
	if err != nil || !ed25519.Verify(pub, []byte(first), sig) {
		return Claims{}, fmt.Errorf("%w: signature", ErrInvalid)
	}
	if c.V != 1 {
		return Claims{}, fmt.Errorf("%w: version %d", ErrInvalid, c.V)
	}
	switch c.Sub {
	case SubEnv:
		if c.EnvID == "" {
			return Claims{}, fmt.Errorf("%w: env token without env_id", ErrInvalid)
		}
	case SubClient:
		if len(c.EnvIDs) == 0 {
			return Claims{}, fmt.Errorf("%w: client token without env_ids", ErrInvalid)
		}
	default:
		return Claims{}, fmt.Errorf("%w: sub %q", ErrInvalid, c.Sub)
	}
	if c.Exp <= now.Unix() {
		return Claims{}, fmt.Errorf("%w: expired", ErrInvalid)
	}
	if time.Unix(c.Iat, 0).After(now.Add(MaxIatSkew)) {
		return Claims{}, fmt.Errorf("%w: iat in the future", ErrInvalid)
	}
	return c, nil
}
