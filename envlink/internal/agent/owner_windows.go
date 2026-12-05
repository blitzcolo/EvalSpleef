package agent

import (
	"errors"
	"fmt"
	"os"
	"time"

	"golang.org/x/sys/windows"

	"evalspleef/envlink/internal/winacl"
)

// owner is the run-as account's SID. Its files keep env-agent as owner and get an explicit
// full-control entry for the account instead.
type owner struct{ sid *windows.SID }

func newOwner(runAs string) (*owner, error) {
	if runAs == "" {
		return nil, nil
	}
	sid, _, _, err := windows.LookupSID("", runAs)
	if err != nil {
		return nil, err
	}
	self, err := winacl.CurrentUser()
	if err != nil {
		return nil, err
	}
	if sid.Equals(self) {
		return nil, nil
	}
	return &owner{sid: sid}, nil
}

func (o *owner) claimDir(dir string) error { return winacl.Grant(dir, o.sid) }

func (o *owner) claimFile(f *os.File) error { return winacl.Grant(f.Name(), o.sid) }

// renameRetryFor is how long a busy target is retried (protocol.md section 5.5).
var renameRetryFor = 5 * time.Second

// renameAttemptFailed is a test-only hook that sees every failed attempt.
var renameAttemptFailed func(error)

// renameIntoPlace clears a read-only target, then renames, retrying while another process holds
// the target open (sharing violation or access denied); after renameRetryFor it reports
// target_busy.
func renameIntoPlace(tmp, target string) error {
	if t16, err := windows.UTF16PtrFromString(target); err == nil {
		if attrs, err := windows.GetFileAttributes(t16); err == nil && attrs&windows.FILE_ATTRIBUTE_READONLY != 0 {
			if err := windows.SetFileAttributes(t16, attrs&^windows.FILE_ATTRIBUTE_READONLY); err != nil {
				return err
			}
		}
	}
	deadline := time.Now().Add(renameRetryFor)
	delay := 10 * time.Millisecond
	for {
		err := winacl.Replace(tmp, target)
		if err == nil {
			return nil
		}
		if !errors.Is(err, windows.ERROR_SHARING_VIOLATION) && !errors.Is(err, windows.ERROR_ACCESS_DENIED) && !errors.Is(err, windows.ERROR_LOCK_VIOLATION) {
			return err
		}
		if renameAttemptFailed != nil {
			renameAttemptFailed(err)
		}
		if time.Now().After(deadline) {
			return fmt.Errorf("%w: %s held open for %s: %v", errTargetBusy, target, renameRetryFor, err)
		}
		time.Sleep(delay)
		delay = min(2*delay, 250*time.Millisecond)
	}
}
