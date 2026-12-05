//go:build !windows

package jobs

import (
	"os"
	"os/user"
	"path/filepath"
	"sort"
	"strings"
)

func agentVar(name string) bool { return strings.HasPrefix(name, "ENVLINK_") }

// ChildEnv builds the user command's environment from scratch (TECH-DESIGN 7.7, invariant
// I8): a minimal base for the run-as account plus exactly the exec request's env object.
// Nothing of env-agent's own environment is inherited, so ENVLINK_TOKEN, ENVLINK_RELAYS,
// ENVLINK_CA_FILE, ENVLINK_STATE_DIR and ENVLINK_ENV_ID can never leak into a user command.
// account is the run-as account; nil means the account env-agent itself runs as.
func ChildEnv(extra map[string]string, account *user.User) []string {
	base := map[string]string{
		"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
		"LANG": "C.UTF-8",
		"TERM": "dumb",
		"HOME": "/",
	}
	if account == nil {
		account, _ = user.Current()
	}
	if account != nil {
		base["USER"] = account.Username
		if account.HomeDir != "" {
			base["HOME"] = account.HomeDir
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

// LookPathIn resolves a bare command name against the PATH of env (the child environment),
// not the agent's own PATH, which may be empty when a carrier started env-agent with only its
// ENVLINK_* variables. Names containing a slash are returned unchanged.
func LookPathIn(name string, env []string) string {
	if strings.Contains(name, "/") {
		return name
	}
	for _, kv := range env {
		path, ok := strings.CutPrefix(kv, "PATH=")
		if !ok {
			continue
		}
		for _, dir := range filepath.SplitList(path) {
			candidate := filepath.Join(dir, name)
			if fi, err := os.Stat(candidate); err == nil && fi.Mode().IsRegular() && fi.Mode().Perm()&0o111 != 0 {
				return candidate
			}
		}
	}
	return name
}
