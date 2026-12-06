package jobs

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"

	"evalspleef/envlink/internal/state"
)

var (
	userenv               = windows.NewLazySystemDLL("userenv.dll")
	procLoadUserProfileW  = userenv.NewProc("LoadUserProfileW")
	procUnloadUserProfile = userenv.NewProc("UnloadUserProfile")
)

const piNoUI = 1 // PI_NOUI

// profileInfo is PROFILEINFOW.
type profileInfo struct {
	Size        uint32
	Flags       uint32
	UserName    *uint16
	ProfilePath *uint16
	DefaultPath *uint16
	ServerName  *uint16
	PolicyPath  *uint16
	Profile     windows.Handle
}

// heldProfile is the agent's load of the run-as account's profile.
type heldProfile struct {
	token   windows.Token
	profile windows.Handle // the HKEY of the account's hive under HKEY_USERS
}

// profileMarker records a profile load that no agent has released yet.
type profileMarker struct {
	SID string `json:"sid"`
}

func (m *Manager) profileMarkerPath() string { return filepath.Join(m.st.Meta, "profile.json") }

// HoldProfile loads the run-as account's profile for as long as this agent runs, so every
// command gets the account's environment and HKCU without its shim loading the profile itself:
// the User Profile Service keeps a load that is never undone until the machine restarts, and a
// shim killed mid-job never undoes one. The load is recorded in meta/profile.json; an agent that
// was killed or replaced by a self-update leaves the record, and the next agent adopts that load
// instead of adding another.
func (m *Manager) HoldProfile() error {
	if m.RunAs == "" {
		return nil
	}
	tok, err := logonUser(m.RunAs, m.RunAsPasswordFile)
	if err != nil {
		return err
	}
	tu, err := tok.GetTokenUser()
	if err != nil {
		tok.Close()
		return err
	}
	sid := tu.User.Sid.String()
	var mk profileMarker
	err = state.ReadJSON(m.profileMarkerPath(), &mk)
	if err != nil && !errors.Is(err, fs.ErrNotExist) {
		tok.Close()
		return err
	}
	if mk.SID == sid {
		if k, err := registry.OpenKey(registry.USERS, sid, registry.READ); err == nil {
			m.prof = &heldProfile{token: tok, profile: windows.Handle(k)}
			m.Logf("run-as profile %s: adopted the load of the previous agent", sid)
			return nil
		}
		// The hive is gone (someone unloaded it): load it afresh.
	}
	user16, err := windows.UTF16PtrFromString(m.RunAs)
	if err != nil {
		tok.Close()
		return err
	}
	prof := profileInfo{Flags: piNoUI, UserName: user16}
	prof.Size = uint32(unsafe.Sizeof(prof))
	if r, _, callErr := procLoadUserProfileW.Call(uintptr(tok), uintptr(unsafe.Pointer(&prof))); r == 0 {
		tok.Close()
		return fmt.Errorf("LoadUserProfileW: %w", callErr)
	}
	m.prof = &heldProfile{token: tok, profile: prof.Profile}
	if err := m.st.WriteJSON(m.profileMarkerPath(), profileMarker{SID: sid}); err != nil {
		return fmt.Errorf("record the profile load: %w", err)
	}
	return nil
}

// ReleaseProfile ends the agent's hold. With handover (a self-update) the load and its record
// stay for the next agent and only the handles close. Otherwise the record goes first and the
// profile is unloaded: a crash in between leaks one load instead of unloading one that is not
// this agent's.
func (m *Manager) ReleaseProfile(handover bool) error {
	p := m.prof
	if p == nil {
		return nil
	}
	m.prof = nil
	defer p.token.Close()
	if handover {
		return windows.RegCloseKey(windows.Handle(p.profile))
	}
	if err := os.Remove(m.profileMarkerPath()); err != nil && !errors.Is(err, fs.ErrNotExist) {
		_ = windows.RegCloseKey(windows.Handle(p.profile))
		return err
	}
	if r, _, callErr := procUnloadUserProfile.Call(uintptr(p.token), uintptr(p.profile)); r == 0 {
		return fmt.Errorf("UnloadUserProfile: %w", callErr)
	}
	return nil
}
