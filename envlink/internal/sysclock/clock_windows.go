package sysclock

import (
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
)

var queryInterruptTime = windows.NewLazySystemDLL("api-ms-win-core-realtime-l1-1-1.dll").NewProc("QueryInterruptTime")

// BootTime reads the interrupt-time count, which starts at boot, is not adjusted by the time
// service and, unlike QueryUnbiasedInterruptTime, keeps counting through sleep and hibernation.
func BootTime() time.Duration {
	var t uint64
	_, _, _ = queryInterruptTime.Call(uintptr(unsafe.Pointer(&t)))
	return time.Duration(t) * 100
}
