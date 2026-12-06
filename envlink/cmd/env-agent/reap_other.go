//go:build !linux

package main

// reapInherited has nothing to do here: Windows has no zombies, and on other Unix systems
// (development only) a shim inherited across a re-exec stays a zombie until the agent exits.
func reapInherited() {}
