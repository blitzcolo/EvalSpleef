//go:build windows

package state

import "errors"

// Windows boot identification needs a WMI or ntdll call that version 1 does not implement;
// env-agent refuses to run rather than risk reusing state across a reboot.
func platformBootID() (string, error) {
	return "", errors.New("state: boot id is not implemented on windows")
}

func platformVMGenerationID() string { return "" }
