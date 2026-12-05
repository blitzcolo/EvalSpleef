package main

import (
	"context"
	"flag"
	"log"
	"time"

	"golang.org/x/sys/windows/svc"
)

// serviceRun is what the SCM starts: the agent with the stored flags, stopped on a stop or
// shutdown request. An agent that ends on its own reports a service-specific error, which
// the recovery actions answer with a restart.
func serviceRun(args []string) error {
	fs := flag.NewFlagSet("service run", flag.ContinueOnError)
	name := fs.String("name", defaultServiceName, "service name")
	rf := addRunFlags(fs)
	if err := fs.Parse(args); err != nil {
		return err
	}
	if err := rf.openLog(); err != nil {
		return err
	}
	return svc.Run(*name, &agentService{rf: rf})
}

type agentService struct{ rf *runFlags }

func (h *agentService) Execute(_ []string, req <-chan svc.ChangeRequest, status chan<- svc.Status) (bool, uint32) {
	status <- svc.Status{State: svc.StartPending}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- runAgent(ctx, h.rf.config()) }()
	running := svc.Status{State: svc.Running, Accepts: svc.AcceptStop | svc.AcceptShutdown}
	status <- running
	for {
		select {
		case err := <-done:
			log.Printf("agent ended: %v", err)
			return true, 1
		case c := <-req:
			switch c.Cmd {
			case svc.Interrogate:
				status <- c.CurrentStatus
			case svc.Stop, svc.Shutdown:
				status <- svc.Status{State: svc.StopPending}
				cancel()
				select {
				case <-done:
				case <-time.After(20 * time.Second):
					log.Print("agent did not stop within 20s")
				}
				return false, 0
			default:
				log.Printf("unexpected service control %d", c.Cmd)
			}
		}
	}
}
