// Command envlink-relay is the stateless TLS WebSocket relay pairing env-agents and clients.
package main

import (
	"crypto/ed25519"
	"crypto/tls"
	"flag"
	"log"
	"net"
	"net/http"
	"os"
	"strings"

	"evalspleef/envlink/internal/devpki"
	"evalspleef/envlink/internal/relay"
)

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	log.SetPrefix("envlink-relay ")
	listen := flag.String("listen", envOr("ENVLINK_LISTEN", ":8443"), "TLS listen address; env ENVLINK_LISTEN")
	certFile := flag.String("cert", os.Getenv("ENVLINK_CERT_FILE"), "relay leaf certificate PEM; env ENVLINK_CERT_FILE")
	keyFile := flag.String("key", os.Getenv("ENVLINK_KEY_FILE"), "relay leaf private key PEM; env ENVLINK_KEY_FILE")
	keys := flag.String("verify-keys", os.Getenv("ENVLINK_VERIFY_KEYS"), "kid=public-key.pem entries, comma separated; env ENVLINK_VERIFY_KEYS")
	flag.Parse()
	if *certFile == "" || *keyFile == "" {
		log.Fatal("--cert and --key are required")
	}
	if *keys == "" {
		log.Fatal("--verify-keys is required (kid=/path/pub.pem[,kid2=/path/pub2.pem])")
	}
	pubs := map[string]ed25519.PublicKey{}
	for _, entry := range strings.Split(*keys, ",") {
		kid, path, ok := strings.Cut(strings.TrimSpace(entry), "=")
		if !ok || kid == "" || path == "" {
			log.Fatalf("bad verify-keys entry %q", entry)
		}
		pem, err := os.ReadFile(path)
		if err != nil {
			log.Fatal(err)
		}
		pub, err := devpki.ParsePublicKey(pem)
		if err != nil {
			log.Fatalf("%s: %v", path, err)
		}
		pubs[kid] = pub
	}
	cert, err := tls.LoadX509KeyPair(*certFile, *keyFile)
	if err != nil {
		log.Fatal(err)
	}
	srv := &http.Server{
		Addr:              *listen,
		Handler:           relay.New(relay.Config{Keys: pubs}),
		TLSConfig:         &tls.Config{Certificates: []tls.Certificate{cert}, MinVersion: tls.VersionTLS12, NextProtos: []string{"http/1.1"}},
		TLSNextProto:      map[string]func(*http.Server, *tls.Conn, http.Handler){},
		ReadHeaderTimeout: relay.HandshakeWait, // also bounds the TLS handshake
	}
	ln, err := net.Listen("tcp", *listen)
	if err != nil {
		log.Fatal(err)
	}
	log.Printf("listening on %s (wss /v1/env, /v1/client, /healthz)", ln.Addr())
	if err := srv.ServeTLS(ln, "", ""); err != nil {
		log.Fatal(err)
	}
}

func envOr(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}
