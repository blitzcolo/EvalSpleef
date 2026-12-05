package agent

import (
	"os"
	"path/filepath"
	"strconv"

	"evalspleef/envlink/internal/jobs"
)

// owner is the run-as account the files a session writes belong to, so the agent under test
// can read and edit what was uploaded for it. nil keeps env-agent's own account.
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

// mkdirAll creates dir and hands every directory it created to the owner.
func (o *owner) mkdirAll(dir string) error {
	var created []string
	for d := dir; ; d = filepath.Dir(d) {
		if _, err := os.Lstat(d); err == nil || filepath.Dir(d) == d {
			break
		}
		created = append(created, d)
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	if o == nil {
		return nil
	}
	for _, d := range created {
		if err := os.Lchown(d, o.uid, o.gid); err != nil {
			return err
		}
	}
	return nil
}

// give hands a finished file to the owner; it runs just before the atomic rename, so a
// resumable write keeps a temporary file env-agent itself can reopen.
func (o *owner) give(f *os.File) error {
	if o == nil {
		return nil
	}
	return f.Chown(o.uid, o.gid)
}
