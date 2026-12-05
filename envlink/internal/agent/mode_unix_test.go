//go:build !windows

package agent

import "io/fs"

func modeAfterChmod(m fs.FileMode) fs.FileMode { return m }
