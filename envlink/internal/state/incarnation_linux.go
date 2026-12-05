//go:build linux

package state

import (
	"os"
	"strings"
)

// platformBootID identifies this boot of the environment: the kernel's boot_id and the start
// time of PID 1 in env-agent's PID namespace. A container shares the host kernel's boot_id, so
// a restarted container (state directory kept) differs only by its new init process; on a VM
// PID 1 lives exactly as long as the boot.
func platformBootID() (string, error) {
	b, err := os.ReadFile("/proc/sys/kernel/random/boot_id")
	if err != nil {
		return "", err
	}
	stat, err := os.ReadFile("/proc/1/stat")
	if err != nil {
		return "", err
	}
	start, err := initStartTime(string(stat))
	if err != nil {
		return "", err
	}
	return strings.TrimSpace(string(b)) + "/" + start, nil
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
