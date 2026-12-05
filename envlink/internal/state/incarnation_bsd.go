//go:build darwin || freebsd

package state

import (
	"strconv"

	"golang.org/x/sys/unix"
)

func platformBootID() (string, error) {
	tv, err := unix.SysctlTimeval("kern.boottime")
	if err != nil {
		return "", err
	}
	return strconv.FormatInt(tv.Sec, 10), nil
}

func platformVMGenerationID() string { return "" }
