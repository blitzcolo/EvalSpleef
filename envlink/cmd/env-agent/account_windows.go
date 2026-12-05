package main

import (
	"crypto/rand"
	"encoding/base64"
	"errors"
	"flag"
	"fmt"
	"os"
	"strings"
	"unsafe"

	"golang.org/x/sys/windows"

	"evalspleef/envlink/internal/winacl"
)

var (
	netapi32                           = windows.NewLazySystemDLL("netapi32.dll")
	procNetUserAdd                     = netapi32.NewProc("NetUserAdd")
	procNetUserDel                     = netapi32.NewProc("NetUserDel")
	procNetUserSetInfo                 = netapi32.NewProc("NetUserSetInfo")
	procNetLocalGroupAddMembers        = netapi32.NewProc("NetLocalGroupAddMembers")
	procNetUserGetLocalGroups          = netapi32.NewProc("NetUserGetLocalGroups")
	procLogonUserW                     = windows.NewLazySystemDLL("advapi32.dll").NewProc("LogonUserW")
	errAccountIsAdministrator          = errors.New("the account is a member of Administrators; refusing to use it as the run-as account")
	errNetUserNotFound                 = windows.Errno(2221) // NERR_UserNotFound
	errMemberInAlias                   = windows.Errno(1378) // ERROR_MEMBER_IN_ALIAS
	userPrivUser                uint32 = 1                   // USER_PRIV_USER
	ufScript                    uint32 = 0x0001
	ufDontExpirePasswd          uint32 = 0x10000
	ufPasswdCantChange          uint32 = 0x0040
)

// userInfo1 is USER_INFO_1.
type userInfo1 struct {
	Name        *uint16
	Password    *uint16
	PasswordAge uint32
	Priv        uint32
	HomeDir     *uint16
	Comment     *uint16
	Flags       uint32
	ScriptPath  *uint16
}

func accountMain(args []string) int {
	if len(args) == 0 {
		fmt.Fprintln(os.Stderr, "usage: env-agent account ensure --name N --password-file F | remove --name N")
		return 64
	}
	fs := flag.NewFlagSet("account "+args[0], flag.ContinueOnError)
	name := fs.String("name", "", "local account name")
	passwordFile := fs.String("password-file", "", "file receiving the password (ensure)")
	if err := fs.Parse(args[1:]); err != nil {
		return 64
	}
	var err error
	switch {
	case *name == "":
		err = errors.New("--name is required")
	case args[0] == "ensure" && *passwordFile == "":
		err = errors.New("--password-file is required")
	case args[0] == "ensure":
		err = ensureAccount(*name, *passwordFile)
	case args[0] == "remove":
		err = removeAccount(*name)
	default:
		err = fmt.Errorf("unknown account command %q", args[0])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "env-agent account:", err)
		return 1
	}
	return 0
}

// ensureAccount makes name a local standard user (Users only, never Administrators) whose
// password is in passwordFile, readable only by SYSTEM and Administrators. An account whose
// stored password still logs on is left as it is; otherwise a fresh random password is set.
func ensureAccount(name, passwordFile string) error {
	_, _, _, lookupErr := windows.LookupSID("", name)
	exists := lookupErr == nil
	if exists {
		admin, err := inGroup(name, windows.WinBuiltinAdministratorsSid)
		if err != nil {
			return err
		}
		if admin {
			return errAccountIsAdministrator
		}
		if raw, err := os.ReadFile(passwordFile); err == nil && logonWorks(name, strings.TrimRight(string(raw), "\r\n")) {
			fmt.Printf("account %s present\n", name)
			return addToUsers(name)
		}
	}
	password, err := randomPassword()
	if err != nil {
		return err
	}
	name16, _ := windows.UTF16PtrFromString(name)
	pw16, _ := windows.UTF16PtrFromString(password)
	if exists {
		info := struct{ Password *uint16 }{pw16} // USER_INFO_1003
		if err := netStatus(procNetUserSetInfo.Call(0, uintptr(unsafe.Pointer(name16)), 1003, uintptr(unsafe.Pointer(&info)), 0)); err != nil {
			return fmt.Errorf("NetUserSetInfo: %w", err)
		}
	} else {
		comment, _ := windows.UTF16PtrFromString("envlink run-as account")
		info := userInfo1{Name: name16, Password: pw16, Priv: userPrivUser, Comment: comment,
			Flags: ufScript | ufDontExpirePasswd | ufPasswdCantChange}
		if err := netStatus(procNetUserAdd.Call(0, 1, uintptr(unsafe.Pointer(&info)), 0)); err != nil {
			return fmt.Errorf("NetUserAdd: %w", err)
		}
	}
	if err := addToUsers(name); err != nil {
		return err
	}
	if err := winacl.WriteSecret(passwordFile, []byte(password)); err != nil {
		return err
	}
	fmt.Printf("account %s ready; password in %s\n", name, passwordFile)
	return nil
}

// removeAccount deletes the account's profile (directory and ProfileList entry) and then the
// account. The SID is looked up while the account exists; an account already deleted leaves its
// profile findable only through ProfileList, so those orphans are removed as well. A profile that
// cannot be deleted fails the removal and keeps the account, so a retry finds it again.
func removeAccount(name string) error {
	sid, _, _, lookupErr := windows.LookupSID("", name)
	var sids []string
	if lookupErr == nil {
		sids = []string{sid.String()}
	} else {
		orphans, err := orphanedProfiles(name)
		if err != nil {
			return fmt.Errorf("profile list: %w", err)
		}
		if len(orphans) == 0 {
			fmt.Printf("account %s not present\n", name)
			return nil
		}
		sids = orphans
	}
	var failed []error
	for _, s := range sids {
		if err := deleteProfile(s); err != nil {
			failed = append(failed, fmt.Errorf("profile of %s (%s): %w", name, s, err))
			continue
		}
		fmt.Printf("profile %s of %s removed\n", s, name)
	}
	if len(failed) > 0 {
		return errors.Join(failed...)
	}
	if lookupErr == nil {
		name16, _ := windows.UTF16PtrFromString(name)
		if err := netStatus(procNetUserDel.Call(0, uintptr(unsafe.Pointer(name16)))); err != nil && !errors.Is(err, errNetUserNotFound) {
			return fmt.Errorf("NetUserDel: %w", err)
		}
	}
	fmt.Printf("account %s removed\n", name)
	return nil
}

func addToUsers(name string) error {
	usersName, err := groupName(windows.WinBuiltinUsersSid)
	if err != nil {
		return err
	}
	sid, _, _, err := windows.LookupSID("", name)
	if err != nil {
		return err
	}
	group16, _ := windows.UTF16PtrFromString(usersName)
	member := struct{ Sid *windows.SID }{sid} // LOCALGROUP_MEMBERS_INFO_0
	err = netStatus(procNetLocalGroupAddMembers.Call(0, uintptr(unsafe.Pointer(group16)), 0, uintptr(unsafe.Pointer(&member)), 1))
	if err != nil && !errors.Is(err, errMemberInAlias) {
		return fmt.Errorf("add %s to %s: %w", name, usersName, err)
	}
	return nil
}

// groupName is the local (possibly localised) name of a built-in group.
func groupName(t windows.WELL_KNOWN_SID_TYPE) (string, error) {
	sid, err := windows.CreateWellKnownSid(t)
	if err != nil {
		return "", err
	}
	account, _, _, err := sid.LookupAccount("")
	return account, err
}

func inGroup(name string, t windows.WELL_KNOWN_SID_TYPE) (bool, error) {
	want, err := groupName(t)
	if err != nil {
		return false, err
	}
	name16, _ := windows.UTF16PtrFromString(name)
	var buf *byte
	var read, total uint32
	if err := netStatus(procNetUserGetLocalGroups.Call(0, uintptr(unsafe.Pointer(name16)), 0, 0,
		uintptr(unsafe.Pointer(&buf)), 0xFFFFFFFF, uintptr(unsafe.Pointer(&read)), uintptr(unsafe.Pointer(&total)))); err != nil {
		return false, fmt.Errorf("NetUserGetLocalGroups: %w", err)
	}
	defer windows.NetApiBufferFree(buf)
	groups := unsafe.Slice((**uint16)(unsafe.Pointer(buf)), read)
	for _, g := range groups {
		if strings.EqualFold(windows.UTF16PtrToString(g), want) {
			return true, nil
		}
	}
	return false, nil
}

func logonWorks(name, password string) bool {
	name16, _ := windows.UTF16PtrFromString(name)
	dot16, _ := windows.UTF16PtrFromString(".")
	pw16, _ := windows.UTF16PtrFromString(password)
	var tok windows.Token
	r, _, _ := procLogonUserW.Call(uintptr(unsafe.Pointer(name16)), uintptr(unsafe.Pointer(dot16)), uintptr(unsafe.Pointer(pw16)),
		2 /* LOGON32_LOGON_INTERACTIVE, as the shim uses */, 0, uintptr(unsafe.Pointer(&tok)))
	if r == 0 {
		return false
	}
	tok.Close()
	return true
}

// randomPassword is 32 random URL-safe characters plus one of each class that complexity
// policies ask for.
func randomPassword() (string, error) {
	b := make([]byte, 24)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(b) + "aZ7!", nil
}

func netStatus(r uintptr, _ uintptr, _ error) error {
	if r == 0 {
		return nil
	}
	return windows.Errno(r)
}
