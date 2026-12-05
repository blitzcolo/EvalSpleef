package winacl

import (
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"os"
	"strings"
	"unsafe"

	"golang.org/x/sys/windows"
)

// fileAllAccess is FILE_ALL_ACCESS; generic rights are not mapped in ACEs on files.
const fileAllAccess = 0x1F01FF

// CurrentUser returns the SID of the account this process runs as.
func CurrentUser() (*windows.SID, error) {
	tu, err := windows.GetCurrentProcessToken().GetTokenUser()
	if err != nil {
		return nil, err
	}
	return tu.User.Sid.Copy()
}

// protectedSDDL grants full control to SYSTEM, Administrators and extra, and nobody else;
// "P" stops inheritance from the parent. Directory ACEs are inherited by everything inside.
func protectedSDDL(dir bool, extra []*windows.SID) string {
	flags := ""
	if dir {
		flags = "OICI"
	}
	var b strings.Builder
	b.WriteString("D:P")
	trustees := []string{"SY", "BA"}
	for _, sid := range extra {
		trustees = append(trustees, sid.String())
	}
	for _, t := range trustees {
		fmt.Fprintf(&b, "(A;%s;FA;;;%s)", flags, t)
	}
	return b.String()
}

// Protect replaces the DACL of path with a protected one granting full control to SYSTEM,
// Administrators and extra. On a directory the ACEs propagate to what it already holds.
func Protect(path string, extra ...*windows.SID) error {
	fi, err := os.Stat(path)
	if err != nil {
		return err
	}
	sd, err := windows.SecurityDescriptorFromString(protectedSDDL(fi.IsDir(), extra))
	if err != nil {
		return err
	}
	dacl, _, err := sd.DACL()
	if err != nil {
		return err
	}
	if err := windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT,
		windows.DACL_SECURITY_INFORMATION|windows.PROTECTED_DACL_SECURITY_INFORMATION, nil, nil, dacl, nil); err != nil {
		return fmt.Errorf("winacl: protect %s: %w", path, err)
	}
	return nil
}

// Grant adds an explicit full-control ACE for sid to path's DACL, inherited by the contents
// of a directory. The owner and the other entries stay as they are.
func Grant(path string, sid *windows.SID) error {
	fi, err := os.Stat(path)
	if err != nil {
		return err
	}
	sd, err := windows.GetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION)
	if err != nil {
		return err
	}
	old, _, err := sd.DACL()
	if err != nil {
		return err
	}
	inherit := uint32(windows.NO_INHERITANCE)
	if fi.IsDir() {
		inherit = windows.SUB_CONTAINERS_AND_OBJECTS_INHERIT
	}
	acl, err := windows.ACLFromEntries([]windows.EXPLICIT_ACCESS{{
		AccessPermissions: fileAllAccess,
		AccessMode:        windows.GRANT_ACCESS,
		Inheritance:       inherit,
		Trustee: windows.TRUSTEE{
			TrusteeForm:  windows.TRUSTEE_IS_SID,
			TrusteeType:  windows.TRUSTEE_IS_USER,
			TrusteeValue: windows.TrusteeValueFromSID(sid),
		},
	}}, old)
	if err != nil {
		return err
	}
	if err := windows.SetNamedSecurityInfo(path, windows.SE_FILE_OBJECT, windows.DACL_SECURITY_INFORMATION, nil, nil, acl, nil); err != nil {
		return fmt.Errorf("winacl: grant %s: %w", path, err)
	}
	return nil
}

// WriteSecret writes data to path readable only by SYSTEM and Administrators. The file is
// created with that DACL (never with an inherited one first) and renamed into place.
func WriteSecret(path string, data []byte) error {
	sd, err := windows.SecurityDescriptorFromString(protectedSDDL(false, nil))
	if err != nil {
		return err
	}
	sa := &windows.SecurityAttributes{Length: uint32(unsafe.Sizeof(windows.SecurityAttributes{})), SecurityDescriptor: sd}
	suffix := make([]byte, 8)
	if _, err := rand.Read(suffix); err != nil {
		return err
	}
	tmp := path + ".tmp-" + hex.EncodeToString(suffix)
	tmp16, err := windows.UTF16PtrFromString(tmp)
	if err != nil {
		return err
	}
	h, err := windows.CreateFile(tmp16, windows.GENERIC_WRITE, 0, sa, windows.CREATE_NEW, windows.FILE_ATTRIBUTE_NORMAL, 0)
	if err != nil {
		return fmt.Errorf("winacl: create %s: %w", tmp, err)
	}
	f := os.NewFile(uintptr(h), tmp)
	_, err = f.Write(data)
	if err == nil {
		err = f.Sync()
	}
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = Replace(tmp, path)
	}
	if err != nil {
		_ = os.Remove(tmp)
	}
	return err
}

// ProtectFile makes sure path exists and grants only SYSTEM and Administrators: a missing file
// is created with that DACL (never with an inherited one first), an existing one gets it, and
// what the file holds stays.
func ProtectFile(path string) error {
	sd, err := windows.SecurityDescriptorFromString(protectedSDDL(false, nil))
	if err != nil {
		return err
	}
	sa := &windows.SecurityAttributes{Length: uint32(unsafe.Sizeof(windows.SecurityAttributes{})), SecurityDescriptor: sd}
	p16, err := windows.UTF16PtrFromString(path)
	if err != nil {
		return err
	}
	h, err := windows.CreateFile(p16, windows.GENERIC_READ,
		windows.FILE_SHARE_READ|windows.FILE_SHARE_WRITE|windows.FILE_SHARE_DELETE, sa,
		windows.OPEN_ALWAYS, windows.FILE_ATTRIBUTE_NORMAL, 0)
	if err != nil {
		return fmt.Errorf("winacl: open %s: %w", path, err)
	}
	windows.CloseHandle(h)
	return Protect(path)
}

// Replace renames from onto to, replacing to and writing the change through to disk. A
// renamed file keeps its own DACL.
func Replace(from, to string) error {
	f16, err := windows.UTF16PtrFromString(from)
	if err != nil {
		return err
	}
	t16, err := windows.UTF16PtrFromString(to)
	if err != nil {
		return err
	}
	if err := windows.MoveFileEx(f16, t16, windows.MOVEFILE_REPLACE_EXISTING|windows.MOVEFILE_WRITE_THROUGH); err != nil {
		return &os.LinkError{Op: "rename", Old: from, New: to, Err: err}
	}
	return nil
}
