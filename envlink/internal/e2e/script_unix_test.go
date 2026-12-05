//go:build !windows

package e2e_test

import "strings"

const nl = "\n"

func shellScript(cmds ...string) string { return strings.Join(cmds, "; ") }
func appendRun(counter string) string   { return "echo run >> " + counter }
func echo(s string) string              { return "echo " + s }
func echoErr(s string) string           { return "echo " + s + " >&2" }
func pause() string                     { return "sleep 1" }
