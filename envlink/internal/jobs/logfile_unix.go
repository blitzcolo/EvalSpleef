//go:build !windows

package jobs

import "os"

func openLogFile(path string, flag int) (*os.File, error) { return os.OpenFile(path, flag, 0o600) }
