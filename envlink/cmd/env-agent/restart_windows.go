package main

import "evalspleef/envlink/internal/agent"

// restart ends the agent after a self-update. Windows cannot replace a process image in place:
// under the service manager the agent stops with a service-specific error and the recovery
// actions start the new binary; a plain run has nothing that restarts it.
func restart(agent.Config) error { return agent.ErrUpdated }
