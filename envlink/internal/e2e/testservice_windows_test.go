package e2e_test

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/svc/mgr"

	"evalspleef/envlink/internal/client"
	"evalspleef/envlink/internal/frame"
	"evalspleef/envlink/internal/relay"
	"evalspleef/envlink/internal/relaytest"
	"evalspleef/envlink/internal/winacl"
)

// testService is env-agent installed as the service testServiceName, the way a carrier does it.
type testService struct {
	f         *relaytest.Fixture
	src       string // ENVLINK_TEST_AGENT_EXE
	exe       string // the installed copy, which a self-update replaces
	base      string
	tokenFile string
	logFile   string
	envID     string
	account   string
}

// installTestService ensures the run-as account and installs a copy of the agent binary as a
// LocalSystem service against a relay on loopback, its credentials in a fresh protected
// directory.
func installTestService(t *testing.T, envID string) *testService {
	t.Helper()
	src := os.Getenv("ENVLINK_TEST_AGENT_EXE")
	account := os.Getenv("ENVLINK_TEST_RUN_AS")
	password := os.Getenv("ENVLINK_TEST_RUN_AS_PASSWORD_FILE")
	if os.Getenv("ENVLINK_TEST_SERVICE") != "1" || src == "" || account == "" || password == "" {
		t.Skip("set ENVLINK_TEST_SERVICE=1, ENVLINK_TEST_AGENT_EXE, ENVLINK_TEST_RUN_AS and ENVLINK_TEST_RUN_AS_PASSWORD_FILE")
	}
	if out, err := exec.Command(src, "account", "ensure", "--name", account, "--password-file", password).CombinedOutput(); err != nil {
		t.Fatalf("account ensure: %v\n%s", err, out)
	}
	ts := &testService{f: relaytest.Start(t, relay.Config{}), src: src, envID: envID, account: account}
	base, err := os.MkdirTemp(filepath.Dir(src), "svc-")
	if err != nil {
		t.Fatal(err)
	}
	ts.base = base
	t.Cleanup(func() { _ = os.RemoveAll(base) })
	// Only SYSTEM and Administrators reach base: the run-as account can use what is inside only
	// through the entries the agent grants it.
	if err := winacl.Protect(base); err != nil {
		t.Fatal(err)
	}
	binary, err := os.ReadFile(src)
	if err != nil {
		t.Fatal(err)
	}
	ts.exe = filepath.Join(base, "bin", "env-agent.exe")
	if err := os.MkdirAll(filepath.Dir(ts.exe), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(ts.exe, binary, 0o700); err != nil {
		t.Fatal(err)
	}
	ts.tokenFile = filepath.Join(base, "env.token")
	caFile := filepath.Join(base, "ca.pem")
	if err := os.WriteFile(ts.tokenFile, []byte(ts.f.EnvToken(envID)+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(caFile, ts.f.CA.CertPEM, 0o600); err != nil {
		t.Fatal(err)
	}
	// The log lies outside base, where it would inherit entries for Users: only the agent's own
	// protection keeps the run-as account out of it.
	ts.logFile = base + ".log"
	t.Cleanup(func() { _ = os.Remove(ts.logFile) })
	t.Cleanup(func() {
		out, err := ts.uninstall()
		t.Logf("cleanup uninstall: %s %v", out, err)
		if t.Failed() {
			if log, err := os.ReadFile(ts.logFile); err == nil {
				t.Logf("agent log:\n%s", log)
			}
		}
	})
	out, err := exec.Command(ts.exe, "service", "install", "-name", testServiceName,
		"-relays", ts.f.Addr, "-ca", caFile, "-env-id", envID, "-state", filepath.Join(base, "state"),
		"-token-file", ts.tokenFile, "-run-as", account, "-run-as-password-file", password, "-log-file", ts.logFile).CombinedOutput()
	if err != nil {
		log, _ := os.ReadFile(ts.logFile)
		t.Fatalf("service install: %v\n%s\nlog:\n%s", err, out, log)
	}
	t.Logf("install: %s", out)
	return ts
}

func (ts *testService) uninstall() ([]byte, error) {
	return exec.Command(ts.exe, "service", "uninstall", "-name", testServiceName).CombinedOutput()
}

func (ts *testService) connect(t *testing.T, ctx context.Context, onCtl func(frame.Header)) *client.Client {
	t.Helper()
	c, err := client.New(client.Options{EnvID: ts.envID, SessionID: "s-" + ts.envID, Token: ts.f.ClientToken(ts.envID), Roots: ts.f.Pool, Logf: t.Logf, OnCtl: onCtl})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(c.Close)
	if err := c.Connect(ctx, ts.f.Addr); err != nil {
		t.Fatal(err)
	}
	return c
}

// removeAll uninstalls the service, which unloads the profile the agent held, and checks that
// `account remove` then deletes the account and its profile without a restart.
func (ts *testService) removeAll(t *testing.T) {
	t.Helper()
	if out, err := ts.uninstall(); err != nil {
		t.Fatalf("uninstall: %v %s", err, out)
	}
	m, err := mgr.Connect()
	if err != nil {
		t.Fatal(err)
	}
	defer m.Disconnect()
	if _, err := m.OpenService(testServiceName); !errors.Is(err, windows.ERROR_SERVICE_DOES_NOT_EXIST) {
		t.Fatalf("service still registered after uninstall: %v", err)
	}
	assertAccountRemoveDeletesProfile(t, ts.src, ts.account)
}

func openTestService(t *testing.T) (*mgr.Mgr, *mgr.Service) {
	t.Helper()
	m, err := mgr.Connect()
	if err != nil {
		t.Fatal(err)
	}
	s, err := m.OpenService(testServiceName)
	if err != nil {
		m.Disconnect()
		t.Fatal(err)
	}
	return m, s
}
