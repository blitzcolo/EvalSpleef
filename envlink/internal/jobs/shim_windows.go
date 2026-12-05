//go:build windows

package jobs

// runShim is not available on Windows in version 1: it needs Job Object handling and handle
// inheritance rules that this version does not implement. It fails loudly instead of running
// a job without the lock and timeout guarantees.
func runShim(o ShimOptions) int {
	o.Logf("env-agent shim is not implemented on windows (Job Object handling missing)")
	return 70
}
