//go:build !windows

package state

import (
	"errors"
	"os"
	"path/filepath"
	"syscall"
)

func diskFull(err error) bool { return errors.Is(err, syscall.ENOSPC) }

// protectDir restricts a state directory to env-agent's own account.
func protectDir(dir string) error { return os.Chmod(dir, 0o700) }

func replaceFile(tmp, path string) error {
	if err := os.Rename(tmp, path); err != nil {
		return err
	}
	d, err := os.Open(filepath.Dir(path))
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}

func readFile(path string) ([]byte, error) { return os.ReadFile(path) }
