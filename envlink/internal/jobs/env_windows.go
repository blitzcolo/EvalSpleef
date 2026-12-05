package jobs

import (
	"os"
	"path/filepath"
	"sort"
	"strings"
)

func agentVar(name string) bool {
	return len(name) >= len("ENVLINK_") && strings.EqualFold(name[:len("ENVLINK_")], "ENVLINK_")
}

// childEnv overlays the exec request's env object on the account's own environment block
// (CreateEnvironmentBlock without inheritance). Names compare case-insensitively, as Windows
// does, and no ENVLINK_* entry of the base survives.
func childEnv(base []string, extra map[string]string) []string {
	vars := map[string]string{} // upper-cased name -> "Name=value"
	for _, kv := range base {
		name, _, ok := strings.Cut(kv, "=")
		if !ok || name == "" || agentVar(name) {
			continue
		}
		vars[strings.ToUpper(name)] = kv
	}
	for k, v := range extra {
		vars[strings.ToUpper(k)] = k + "=" + v
	}
	keys := make([]string, 0, len(vars))
	for k := range vars {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	out := make([]string, 0, len(keys))
	for _, k := range keys {
		out = append(out, vars[k])
	}
	return out
}

func envValue(env []string, name string) string {
	for _, kv := range env {
		k, v, ok := strings.Cut(kv, "=")
		if ok && strings.EqualFold(k, name) {
			return v
		}
	}
	return ""
}

// LookPathIn resolves a bare command name against the PATH and PATHEXT of env (the child
// environment), the way Go's exec.LookPath does against the process environment. Names with
// a path separator or a drive are returned unchanged.
func LookPathIn(name string, env []string) string {
	if strings.ContainsAny(name, `/\:`) {
		return name
	}
	exts := []string{".com", ".exe", ".bat", ".cmd"}
	if pe := envValue(env, "PATHEXT"); pe != "" {
		exts = nil
		for _, e := range strings.Split(strings.ToLower(pe), ";") {
			if e != "" && e[0] == '.' {
				exts = append(exts, e)
			}
		}
	}
	names := []string{}
	ext := strings.ToLower(filepath.Ext(name))
	for _, e := range exts {
		if e == ext {
			names = []string{name}
			break
		}
		names = append(names, name+e)
	}
	for _, dir := range filepath.SplitList(envValue(env, "PATH")) {
		if dir == "" {
			continue
		}
		for _, n := range names {
			candidate := filepath.Join(dir, n)
			if fi, err := os.Stat(candidate); err == nil && fi.Mode().IsRegular() {
				return candidate
			}
		}
	}
	return name
}
