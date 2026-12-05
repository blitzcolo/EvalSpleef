package e2e_test

import "strings"

const nl = "\r\n"

func shellScript(cmds ...string) string { return strings.Join(cmds, "& ") }
func appendRun(counter string) string   { return `echo run>>"` + counter + `"` }
func echo(s string) string              { return "echo " + s }
func echoErr(s string) string           { return "1>&2 echo " + s }
func pause() string                     { return "ping -n 2 127.0.0.1 >nul" }
