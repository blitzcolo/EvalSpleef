//go:build !windows

package main

import (
	"os"
	"syscall"

	"evalspleef/envlink/internal/agent"
)

// restart re-executes the new binary in this process after a self-update. The pid stays, so a
// container whose entry point is env-agent keeps running and the shims stay its children; the
// configuration travels as ENVLINK_* variables because this process scrubbed its own.
func restart(cfg agent.Config) error {
	return syscall.Exec(cfg.Executable, os.Args, append(os.Environ(), cfg.Environ()...))
}
