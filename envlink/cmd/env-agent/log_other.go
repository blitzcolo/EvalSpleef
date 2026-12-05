//go:build !windows

package main

// protectLog has nothing to add elsewhere: openLog creates the file with mode 0600.
func protectLog(string) error { return nil }
