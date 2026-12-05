package state

import (
	"errors"
	"strings"
)

// initStartTime returns the start time (field 22, clock ticks since boot) of a
// /proc/<pid>/stat line. The command name in field 2 may hold spaces and parentheses, so the
// fields are counted from the last closing parenthesis.
func initStartTime(stat string) (string, error) {
	i := strings.LastIndexByte(stat, ')')
	if i < 0 {
		return "", errors.New("state: malformed /proc/1/stat")
	}
	fields := strings.Fields(stat[i+1:])
	const startTime = 22 - 3 // fields after the command name start at field 3
	if len(fields) <= startTime {
		return "", errors.New("state: truncated /proc/1/stat")
	}
	return fields[startTime], nil
}
