//go:build !windows

package state

import (
	"os"
	"testing"
)

// assertPrivate checks the state directory is 0700 and a file in it 0600.
func assertPrivate(t *testing.T, dir, file string) {
	t.Helper()
	info, err := os.Stat(dir)
	if err != nil || info.Mode().Perm() != 0o700 {
		t.Fatalf("state dir mode %v", info.Mode())
	}
	sess, err := os.Stat(file)
	if err != nil || sess.Mode().Perm() != 0o600 {
		t.Fatalf("session.json mode %v", sess.Mode())
	}
}
