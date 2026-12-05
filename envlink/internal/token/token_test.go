package token

import (
	"crypto/ed25519"
	"crypto/rand"
	"errors"
	"strings"
	"testing"
	"time"
)

func TestVerify(t *testing.T) {
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	otherPub, _, _ := ed25519.GenerateKey(rand.Reader)
	keys := map[string]ed25519.PublicKey{"k1": pub, "k2": otherPub}
	now := time.Unix(1796440390, 0)
	base := Claims{V: 1, Kid: "k1", Sub: SubEnv, EnvID: "env-7", Iat: now.Unix(), Exp: now.Unix() + 3600, Jti: "j"}

	sign := func(c Claims) string {
		s, err := Sign(priv, c)
		if err != nil {
			t.Fatal(err)
		}
		return s
	}
	got, err := Verify(sign(base), keys, now)
	if err != nil || got.EnvID != "env-7" {
		t.Fatalf("valid token rejected: %v %+v", err, got)
	}

	cases := map[string]string{}
	c := base
	c.Exp = now.Unix()
	cases["exp not after now"] = sign(c)
	c = base
	c.Iat = now.Unix() + 301
	cases["iat too far ahead"] = sign(c)
	c = base
	c.Kid = "k2"
	cases["wrong key for kid"] = sign(c)
	c = base
	c.Kid = "nope"
	cases["unknown kid"] = sign(c)
	c = base
	c.V = 2
	cases["version"] = sign(c)
	c = base
	c.Sub = "admin"
	cases["sub"] = sign(c)
	good := sign(base)
	first, sig, _ := strings.Cut(good, ".")
	tampered := []byte(first)
	tampered[3] ^= 1
	cases["tampered payload"] = string(tampered) + "." + sig
	cases["no dot"] = first

	for name, tok := range cases {
		if _, err := Verify(tok, keys, now); !errors.Is(err, ErrInvalid) {
			t.Errorf("%s: want ErrInvalid, got %v", name, err)
		}
	}

	c = base
	c.Iat = now.Unix() + 300
	if _, err := Verify(sign(c), keys, now); err != nil {
		t.Fatalf("iat exactly 300 s ahead must pass: %v", err)
	}
}

func TestCovers(t *testing.T) {
	c := Claims{Sub: SubClient, EnvIDs: []string{"env-7"}}
	if !c.Covers("env-7") || c.Covers("env-8") {
		t.Fatal("explicit list")
	}
	c.EnvIDs = []string{"*"}
	if !c.Covers("anything") {
		t.Fatal("wildcard")
	}
	if (Claims{Sub: SubEnv, EnvIDs: []string{"*"}}).Covers("x") {
		t.Fatal("env tokens never cover subscriptions")
	}
}
