// Command env-agent runs inside the environment and dials out to the relays.
package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"strings"
	"syscall"

	"evalspleef/envlink/internal/agent"
	"evalspleef/envlink/internal/jobs"
	"evalspleef/envlink/internal/state"
)

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	log.SetPrefix("env-agent ")
	if len(os.Args) > 1 && os.Args[1] == "shim" {
		os.Exit(shimMain(os.Args[2:]))
	}
	fs := flag.NewFlagSet("env-agent", flag.ExitOnError)
	relays := fs.String("relays", "", "comma-separated relay list (wss://host:port or host:port); env ENVLINK_RELAYS")
	ca := fs.String("ca", "", "pinned relay root CA PEM; env ENVLINK_CA_FILE")
	backupCA := fs.String("backup-ca", "", "optional offline backup root CA PEM; env ENVLINK_BACKUP_CA_FILE")
	envID := fs.String("env-id", "", "environment id; env ENVLINK_ENV_ID")
	stateDir := fs.String("state", "", "state directory; env ENVLINK_STATE_DIR")
	tokenFile := fs.String("token-file", "", "file holding the env token; env ENVLINK_TOKEN_FILE")
	runAs := fs.String("run-as", "", "account user commands run as (name or uid); env ENVLINK_RUN_AS")
	_ = fs.Parse(os.Args[1:])

	cfg := agent.ConfigFromEnv()
	if *relays != "" {
		cfg.Relays = splitList(*relays)
	}
	setString(&cfg.CAFile, *ca)
	setString(&cfg.BackupCAFile, *backupCA)
	setString(&cfg.EnvID, *envID)
	setString(&cfg.StateDir, *stateDir)
	setString(&cfg.TokenFile, *tokenFile)
	setString(&cfg.RunAs, *runAs)
	// The token is read once here; nothing ENVLINK_* stays in this process's environment,
	// so neither the shim nor any user command can read it back.
	if _, err := cfg.ReadToken(); err != nil {
		log.Fatal(err)
	}
	jobs.ScrubOwnEnv()
	if cfg.StateDir == "" {
		log.Fatal("state directory required (--state or ENVLINK_STATE_DIR)")
	}
	a, err := agent.New(cfg)
	if err != nil {
		log.Fatal(err)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := a.Run(ctx); err != nil && ctx.Err() == nil {
		log.Fatal(err)
	}
}

func shimMain(args []string) int {
	fs := flag.NewFlagSet("shim", flag.ExitOnError)
	stateDir := fs.String("state", "", "state directory")
	rid := fs.String("rid", "", "request id")
	runAs := fs.String("run-as", "", "account user commands run as")
	_ = fs.Parse(args)
	if *stateDir == "" || *rid == "" {
		fmt.Fprintln(os.Stderr, "shim: --state and --rid are required")
		return 64
	}
	st, err := state.OpenExisting(*stateDir)
	if err != nil {
		fmt.Fprintln(os.Stderr, "shim:", err)
		return 70
	}
	return jobs.RunShim(jobs.ShimOptions{Store: st, Rid: *rid, RunAs: *runAs, LockFD: 3, StatusFD: 4, Logf: log.Printf})
}

func setString(dst *string, v string) {
	if v != "" {
		*dst = v
	}
}

func splitList(s string) []string {
	out := []string{}
	for _, part := range strings.Split(s, ",") {
		if p := strings.TrimSpace(part); p != "" {
			out = append(out, p)
		}
	}
	return out
}
