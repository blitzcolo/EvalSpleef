package jobs

import (
	"os"
	"os/user"
	"sort"
	"strings"
)

// ChildEnv builds the user command's environment from scratch (TECH-DESIGN 7.7, invariant
// I8): a minimal base for the run-as account plus exactly the exec request's env object.
// Nothing of env-agent's own environment is inherited, so ENVLINK_TOKEN, ENVLINK_RELAYS,
// ENVLINK_CA_FILE, ENVLINK_STATE_DIR and ENVLINK_ENV_ID can never leak into a user command.
func ChildEnv(extra map[string]string) []string {
	base := map[string]string{
		"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
		"LANG": "C.UTF-8",
		"TERM": "dumb",
		"HOME": "/",
	}
	if u, err := user.Current(); err == nil {
		base["USER"] = u.Username
		if u.HomeDir != "" {
			base["HOME"] = u.HomeDir
		}
	}
	for k, v := range extra {
		base[k] = v
	}
	keys := make([]string, 0, len(base))
	for k := range base {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	out := make([]string, 0, len(keys))
	for _, k := range keys {
		out = append(out, k+"="+base[k])
	}
	return out
}

// ScrubOwnEnv removes the agent's secrets from its own process environment so no child of
// the agent itself (including the shim) can read them from /proc or a crash dump.
func ScrubOwnEnv() {
	for _, k := range os.Environ() {
		name, _, _ := strings.Cut(k, "=")
		if strings.HasPrefix(name, "ENVLINK_") {
			_ = os.Unsetenv(name)
		}
	}
}
