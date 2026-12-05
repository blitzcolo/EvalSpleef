package main

import "evalspleef/envlink/internal/winacl"

// protectLog gives the log file the token's protected DACL (SYSTEM and Administrators).
func protectLog(path string) error { return winacl.ProtectFile(path) }
