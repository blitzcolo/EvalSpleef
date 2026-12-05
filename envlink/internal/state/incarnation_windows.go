package state

import (
	"strconv"
	"unsafe"

	"golang.org/x/sys/windows"
)

// systemTimeOfDay is SYSTEM_TIMEOFDAY_INFORMATION.
type systemTimeOfDay struct {
	BootTime      int64
	CurrentTime   int64
	TimeZoneBias  int64
	TimeZoneID    uint32
	Reserved      uint32
	BootTimeBias  uint64
	SleepTimeBias uint64
}

// platformBootID is the kernel's boot time (100 ns units since 1601) with the clock
// corrections applied to it since boot taken out again: BootTime moves when the system time is
// stepped and BootTimeBias accumulates those steps, so the difference is fixed for one boot. It
// is a stored kernel value, not uptime arithmetic, so repeated calls agree exactly.
func platformBootID() (string, error) {
	var tod systemTimeOfDay
	if err := windows.NtQuerySystemInformation(windows.SystemTimeOfDayInformation, unsafe.Pointer(&tod), uint32(unsafe.Sizeof(tod)), nil); err != nil {
		return "", err
	}
	return strconv.FormatInt(tod.BootTime-int64(tod.BootTimeBias), 10), nil
}

// platformVMGenerationID is empty: Windows exposes the VM generation id to kernel drivers
// (vmgencounter) but has no documented user-mode interface to read it.
func platformVMGenerationID() string { return "" }
