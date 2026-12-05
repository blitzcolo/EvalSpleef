// Command envlink-dev generates development and QA credentials: a root CA with an optional
// backup root, a relay leaf certificate with SANs, an Ed25519 token key pair, and env and
// client tokens.
package main

import (
	"crypto/rand"
	"flag"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strings"
	"time"

	"evalspleef/envlink/internal/devpki"
	"evalspleef/envlink/internal/token"
)

func main() {
	dir := flag.String("dir", "", "output directory (required)")
	sans := flag.String("sans", "localhost,127.0.0.1,::1", "relay leaf certificate SANs, comma separated")
	kid := flag.String("kid", "k1", "token key id")
	envID := flag.String("env-id", "env-7", "environment id for the minted tokens")
	sessionHours := flag.Int("token-hours", 24, "token lifetime in hours (at most 24 for env tokens)")
	notBefore := flag.String("not-before", "", "RFC3339 validity start for the CA and leaf (default now-1h); tests use this to make expired or not-yet-valid chains")
	notAfter := flag.String("not-after", "", "RFC3339 validity end (default now+14d)")
	flag.Parse()
	if *dir == "" {
		log.Fatal("--dir is required")
	}
	if err := os.MkdirAll(*dir, 0o700); err != nil {
		log.Fatal(err)
	}
	nb := time.Now().Add(-time.Hour)
	na := time.Now().Add(14 * 24 * time.Hour)
	var err error
	if *notBefore != "" {
		if nb, err = time.Parse(time.RFC3339, *notBefore); err != nil {
			log.Fatal(err)
		}
	}
	if *notAfter != "" {
		if na, err = time.Parse(time.RFC3339, *notAfter); err != nil {
			log.Fatal(err)
		}
	}
	ca, err := devpki.NewCA("envlink dev root", nb, na)
	if err != nil {
		log.Fatal(err)
	}
	write(*dir, "ca.pem", ca.CertPEM, 0o644)
	write(*dir, "ca-key.pem", ca.KeyPEM, 0o600)
	backup, err := devpki.NewCA("envlink dev backup root", nb, na)
	if err != nil {
		log.Fatal(err)
	}
	write(*dir, "backup-ca.pem", backup.CertPEM, 0o644)
	write(*dir, "backup-ca-key.pem", backup.KeyPEM, 0o600)

	certPEM, keyPEM, err := ca.Leaf(strings.Split(*sans, ","), nb, na)
	if err != nil {
		log.Fatal(err)
	}
	write(*dir, "relay.pem", certPEM, 0o644)
	write(*dir, "relay-key.pem", keyPEM, 0o600)

	signer, err := devpki.NewSigningKey()
	if err != nil {
		log.Fatal(err)
	}
	write(*dir, "token-"+*kid+".pub", signer.PubPEM, 0o644)
	write(*dir, "token-"+*kid+".key", signer.PrivPEM, 0o600)

	now := time.Now()
	lifetime := time.Duration(*sessionHours) * time.Hour
	if lifetime > 24*time.Hour {
		log.Fatal("env tokens live at most 24 hours")
	}
	mint := func(c token.Claims) string {
		c.V, c.Kid, c.Iat, c.Exp, c.Jti = 1, *kid, now.Unix(), now.Add(lifetime).Unix(), randomID()
		s, err := token.Sign(signer.Priv, c)
		if err != nil {
			log.Fatal(err)
		}
		return s
	}
	envTok := mint(token.Claims{Sub: token.SubEnv, EnvID: *envID})
	clientTok := mint(token.Claims{Sub: token.SubClient, EnvIDs: []string{*envID}})
	wildTok := mint(token.Claims{Sub: token.SubClient, EnvIDs: []string{"*"}})
	write(*dir, "env.token", []byte(envTok+"\n"), 0o600)
	write(*dir, "client.token", []byte(clientTok+"\n"), 0o600)
	write(*dir, "client-wildcard.token", []byte(wildTok+"\n"), 0o600)
	fmt.Printf("wrote %s: ca.pem relay.pem relay-key.pem token-%s.pub env.token client.token (env_id %s, kid %s)\n", *dir, *kid, *envID, *kid)
}

func write(dir, name string, data []byte, perm os.FileMode) {
	path := filepath.Join(dir, name)
	if err := os.WriteFile(path, data, perm); err != nil {
		log.Fatal(err)
	}
	if err := os.Chmod(path, perm); err != nil {
		log.Fatal(err)
	}
}

func randomID() string {
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		log.Fatal(err)
	}
	return fmt.Sprintf("%x", b)
}
