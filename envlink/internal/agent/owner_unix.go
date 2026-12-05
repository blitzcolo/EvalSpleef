//go:build !windows

package agent

import (
	"os"
	"strconv"

	"evalspleef/envlink/internal/jobs"
)

// owner is the run-as account's uid and gid.
type owner struct{ uid, gid int }

func newOwner(runAs string) (*owner, error) {
	account, err := jobs.RunAccount(runAs)
	if err != nil || account == nil {
		return nil, err
	}
	uid, err := strconv.Atoi(account.Uid)
	if err != nil {
		return nil, err
	}
	gid, err := strconv.Atoi(account.Gid)
	if err != nil {
		return nil, err
	}
	if uid == os.Getuid() {
		return nil, nil
	}
	return &owner{uid: uid, gid: gid}, nil
}

func (o *owner) claimDir(dir string) error { return os.Lchown(dir, o.uid, o.gid) }

func (o *owner) claimFile(f *os.File) error { return f.Chown(o.uid, o.gid) }

func renameIntoPlace(tmp, target string) error { return os.Rename(tmp, target) }
