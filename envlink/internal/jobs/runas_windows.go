package jobs

import (
	"errors"
	"fmt"
	"os"
	"strings"
	"unsafe"

	"golang.org/x/sys/windows"
)

var (
	advapi32               = windows.NewLazySystemDLL("advapi32.dll")
	userenv                = windows.NewLazySystemDLL("userenv.dll")
	procLogonUserW         = advapi32.NewProc("LogonUserW")
	procLoadUserProfileW   = userenv.NewProc("LoadUserProfileW")
	procUnloadUserProfile  = userenv.NewProc("UnloadUserProfile")
	errNoRunAsPasswordFile = errors.New("no password file configured (ENVLINK_RUN_AS_PASSWORD_FILE)")
)

const (
	// logonInteractive is LOGON32_LOGON_INTERACTIVE. A standard local user holds the interactive
	// logon right through the Users group by default; the batch and service logon rights are
	// not granted to Users, and a network logon is often denied to local accounts by security
	// baselines and yields a token with no credentials of its own.
	logonInteractive = 2
	logonProvider    = 0 // LOGON32_PROVIDER_DEFAULT
	piNoUI           = 1 // PI_NOUI
)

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

// logon switches to the run-as account: LogonUserW with the password from its file, then the
// account's profile, so its environment block and registry hive are the account's own.
func (p *winProcess) logon(name, passwordFile string) error {
	if passwordFile == "" {
		return errNoRunAsPasswordFile
	}
	raw, err := os.ReadFile(passwordFile)
	if err != nil {
		return err
	}
	password := strings.TrimRight(string(raw), "\r\n")
	clear(raw)
	domain, user := ".", name
	if d, u, ok := strings.Cut(name, `\`); ok {
		domain, user = d, u
	}
	user16, err := windows.UTF16PtrFromString(user)
	if err != nil {
		return err
	}
	domain16, err := windows.UTF16PtrFromString(domain)
	if err != nil {
		return err
	}
	password16, err := windows.UTF16FromString(password)
	if err != nil {
		return err
	}
	defer clear(password16)
	var tok windows.Token
	r, _, callErr := procLogonUserW.Call(uintptr(unsafe.Pointer(user16)), uintptr(unsafe.Pointer(domain16)),
		uintptr(unsafe.Pointer(&password16[0])), logonInteractive, logonProvider, uintptr(unsafe.Pointer(&tok)))
	if r == 0 {
		return fmt.Errorf("LogonUserW: %w", callErr)
	}
	p.token = tok
	prof := profileInfo{Flags: piNoUI, UserName: user16}
	prof.Size = uint32(unsafe.Sizeof(prof))
	r, _, callErr = procLoadUserProfileW.Call(uintptr(tok), uintptr(unsafe.Pointer(&prof)))
	if r == 0 {
		return fmt.Errorf("LoadUserProfileW: %w", callErr)
	}
	p.profile = prof.Profile
	return nil
}
