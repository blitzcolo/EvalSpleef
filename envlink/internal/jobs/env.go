package jobs

import (
	"os"
	"os/user"
	"strings"
)

// RunAccount resolves the account user commands run as (ENVLINK_RUN_AS: a name or a numeric
// uid; on Windows a local account name). An empty spec means env-agent's own account and
// returns nil.
func RunAccount(spec string) (*user.User, error) {
	if spec == "" {
		return nil, nil
	}
	if u, err := user.Lookup(spec); err == nil {
		return u, nil
	}
	return user.LookupId(spec)
}

// ScrubOwnEnv removes the agent's secrets from its own process environment so no child of
// the agent itself (including the shim) can read them from /proc or a crash dump.
func ScrubOwnEnv() {
	for _, k := range os.Environ() {
		name, _, _ := strings.Cut(k, "=")
		if agentVar(name) {
			_ = os.Unsetenv(name)
		}
	}
}
