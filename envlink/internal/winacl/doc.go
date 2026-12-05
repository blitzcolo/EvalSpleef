// Package winacl owns the access-control lists env-agent sets on Windows: protected DACLs on
// its state directory and secrets, and explicit grants for the run-as account. os.Chmod only
// toggles the read-only attribute there. The package is empty on other platforms.
package winacl
