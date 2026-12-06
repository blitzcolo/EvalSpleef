package agent

import (
	"os"
	"path/filepath"
	"strings"
)

// oldBinary names the file a running exe is moved to: <name>.<agent_instance>.old next to it
// (design invariant 7). Shims still run from it, so it cannot be deleted while they live.
func oldBinary(exe, instance string) string {
	return strings.TrimSuffix(exe, filepath.Ext(exe)) + "." + instance + ".old"
}

// installBinary moves the running exe aside and the staged binary into its place: Windows
// refuses to overwrite a running image but lets it be renamed.
func installBinary(staged, exe, instance string) error {
	old := oldBinary(exe, instance)
	if err := os.Rename(exe, old); err != nil {
		return err
	}
	if err := os.Rename(staged, exe); err != nil {
		_ = os.Rename(old, exe)
		return err
	}
	return nil
}

// removeOldBinaries deletes the files earlier self-updates moved aside, skipping those a live
// shim still runs from.
func removeOldBinaries(exe string) {
	olds, _ := filepath.Glob(oldBinary(exe, "*"))
	for _, old := range olds {
		_ = os.Remove(old)
	}
}
