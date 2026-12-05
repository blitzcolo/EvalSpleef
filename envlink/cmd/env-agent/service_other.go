//go:build !windows

package main

import (
	"fmt"
	"os"
)

func serviceMain([]string) int {
	fmt.Fprintln(os.Stderr, "env-agent service: Windows only; use a systemd unit elsewhere")
	return 64
}

func accountMain([]string) int {
	fmt.Fprintln(os.Stderr, "env-agent account: Windows only")
	return 64
}
