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
	procLogonUserW         = advapi32.NewProc("LogonUserW")
	errNoRunAsPasswordFile = errors.New("no password file configured (ENVLINK_RUN_AS_PASSWORD_FILE)")
)

const (
	// logonInteractive is LOGON32_LOGON_INTERACTIVE. A standard local user holds the interactive
	// logon right through the Users group by default; the batch and service logon rights are
	// not granted to Users, and a network logon is often denied to local accounts by security
	// baselines and yields a token with no credentials of its own.
	logonInteractive = 2
	logonProvider    = 0 // LOGON32_PROVIDER_DEFAULT
)

// logonUser logs the run-as account on with the password from its file. The shim uses the token
// to create the command; the account's profile is not loaded here but held by the agent for its
// whole life (HoldProfile), so the token's environment block and HKCU are the account's own and a
// shim killed mid-job leaves no profile load behind.
func logonUser(name, passwordFile string) (windows.Token, error) {
	if passwordFile == "" {
		return 0, errNoRunAsPasswordFile
	}
	raw, err := os.ReadFile(passwordFile)
	if err != nil {
		return 0, err
	}
	password := strings.TrimRight(string(raw), "\r\n")
	clear(raw)
	domain, user := ".", name
	if d, u, ok := strings.Cut(name, `\`); ok {
		domain, user = d, u
	}
	user16, err := windows.UTF16PtrFromString(user)
	if err != nil {
		return 0, err
	}
	domain16, err := windows.UTF16PtrFromString(domain)
	if err != nil {
		return 0, err
	}
	password16, err := windows.UTF16FromString(password)
	if err != nil {
		return 0, err
	}
	defer clear(password16)
	var tok windows.Token
	r, _, callErr := procLogonUserW.Call(uintptr(unsafe.Pointer(user16)), uintptr(unsafe.Pointer(domain16)),
		uintptr(unsafe.Pointer(&password16[0])), logonInteractive, logonProvider, uintptr(unsafe.Pointer(&tok)))
	if r == 0 {
		return 0, fmt.Errorf("LogonUserW: %w", callErr)
	}
	return tok, nil
}
