//go:build !windows

package agent

import "os"

// installBinary renames the staged binary over exe. The running image stays mapped, and the
// shims started from it keep running.
func installBinary(staged, exe, _ string) error {
	return os.Rename(staged, exe)
}

// removeOldBinaries has nothing to do on Unix: the rename leaves no old file behind.
func removeOldBinaries(string) {}
