package main

import (
	"errors"
	"fmt"
	"path/filepath"
	"strings"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

const profileList = `SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList`

var procDeleteProfileW = windows.NewLazySystemDLL("userenv.dll").NewProc("DeleteProfileW")

// profileMissing reports DeleteProfileW's answer for a SID without a profile.
func profileMissing(err error) bool {
	return errors.Is(err, windows.ERROR_FILE_NOT_FOUND) || errors.Is(err, windows.ERROR_PATH_NOT_FOUND)
}

// orphanedProfiles lists the ProfileList SIDs of profiles a deleted account called name left
// behind: the profile directory is named after the account (name, or name.<suffix> when that
// name was taken) and the SID no longer resolves.
func orphanedProfiles(name string) ([]string, error) {
	k, err := registry.OpenKey(registry.LOCAL_MACHINE, profileList, registry.ENUMERATE_SUB_KEYS)
	if err != nil {
		return nil, err
	}
	defer k.Close()
	sids, err := k.ReadSubKeyNames(-1)
	if err != nil {
		return nil, err
	}
	var out []string
	for _, s := range sids {
		sk, err := registry.OpenKey(registry.LOCAL_MACHINE, profileList+`\`+s, registry.QUERY_VALUE)
		if err != nil {
			continue
		}
		path, _, err := sk.GetStringValue("ProfileImagePath")
		sk.Close()
		base := strings.ToLower(filepath.Base(path))
		if err != nil || (base != strings.ToLower(name) && !strings.HasPrefix(base, strings.ToLower(name)+".")) {
			continue
		}
		sid, err := windows.StringToSid(s)
		if err != nil {
			continue
		}
		if _, _, _, err := sid.LookupAccount(""); err == nil {
			continue // the profile still belongs to an existing account
		}
		out = append(out, s)
	}
	return out, nil
}

// deleteProfile removes the profile directory and the ProfileList entry of sid; a SID without a
// profile is fine. DeleteProfileW refuses a profile that is still loaded: a process of the
// account still runs, or a LoadUserProfile was never undone (its shim was killed) and the User
// Profile Service keeps the hive until the account's profile is unloaded or the machine restarts.
func deleteProfile(sid string) error {
	err := callDeleteProfile(sid)
	switch {
	case err == nil || profileMissing(err):
		return nil
	case errors.Is(err, windows.ERROR_SHARING_VIOLATION) || errors.Is(err, windows.ERROR_ACCESS_DENIED):
		return fmt.Errorf("DeleteProfileW: %w: the profile is still loaded; stop the account's jobs and retry (a load that was never released lasts until a restart)", err)
	default:
		return fmt.Errorf("DeleteProfileW: %w", err)
	}
}

func callDeleteProfile(sid string) error {
	sid16, err := windows.UTF16PtrFromString(sid)
	if err != nil {
		return err
	}
	if r, _, callErr := procDeleteProfileW.Call(uintptr(unsafe.Pointer(sid16)), 0, 0); r == 0 {
		return callErr
	}
	return nil
}
