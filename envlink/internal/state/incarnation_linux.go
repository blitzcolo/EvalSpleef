//go:build linux

package state

import (
	"os"
	"strings"
)

func platformBootID() (string, error) {
	b, err := os.ReadFile("/proc/sys/kernel/random/boot_id")
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(string(b)), nil
}

// platformVMGenerationID reads the VM generation counter where the hypervisor exposes one;
// it is empty on platforms that do not provide it (protocol.md section 6.2).
func platformVMGenerationID() string {
	for _, p := range []string{
		"/sys/hypervisor/generation_id",
		"/var/lib/hyperv/.kvp_pool_1",
	} {
		if b, err := os.ReadFile(p); err == nil {
			return strings.TrimSpace(string(b))
		}
	}
	return ""
}
