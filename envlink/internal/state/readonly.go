package state

import (
	"errors"
	"fmt"
	"path/filepath"
)

// OpenExisting opens a state directory without mutating it. The shim uses this: only the
// agent writes session.json, and a shim that finds a different incarnation belongs to an old
// generation and must not run.
func OpenExisting(dir string) (*Store, error) {
	return openExisting(dir, platformBootID, platformVMGenerationID)
}

func openExisting(dir string, bootID func() (string, error), vmgen func() string) (*Store, error) {
	s := &Store{Dir: dir, Meta: filepath.Join(dir, "meta"), Logs: filepath.Join(dir, "logs")}
	var stored Session
	if err := ReadJSON(s.sessionPath(), &stored); err != nil {
		return nil, err
	}
	inc, err := incarnation(stored.Nonce, Options{BootID: bootID, VMGenID: vmgen})
	if err != nil {
		return nil, err
	}
	if inc != stored.Incarnation {
		return nil, fmt.Errorf("state: incarnation changed; %w", errors.New("stale state directory"))
	}
	s.session = stored
	return s, nil
}
