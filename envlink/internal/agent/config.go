package agent

import (
	"errors"
	"os"
	"strings"
	"time"

	"evalspleef/envlink/internal/hop"
)

// Config is the agent configuration; ConfigFromEnv fills it from ENVLINK_* variables.
type Config struct {
	Relays       []string
	CAFile       string
	BackupCAFile string
	EnvID        string
	StateDir     string
	TokenFile    string
	Token        string // already read; TokenFile is preferred
	ShimPath     string
	// Executable is the binary a self-update replaces; empty means this process's own.
	Executable string
	RunAs      string // account user commands run as; empty = env-agent's own
	// RunAsPasswordFile holds the run-as account's password; Windows needs it to log on.
	RunAsPasswordFile string
	NoReserve         bool // tests skip the 16 MiB metadata reserve
	Hop               hop.Options
	PollEvery         time.Duration
	Logf              func(string, ...any)
}

// ConfigFromEnv reads the documented environment variables.
func ConfigFromEnv() Config {
	return Config{
		Relays:       strings.FieldsFunc(os.Getenv("ENVLINK_RELAYS"), func(r rune) bool { return r == ',' || r == ' ' }),
		CAFile:       os.Getenv("ENVLINK_CA_FILE"),
		BackupCAFile: os.Getenv("ENVLINK_BACKUP_CA_FILE"),
		EnvID:        os.Getenv("ENVLINK_ENV_ID"),
		StateDir:     os.Getenv("ENVLINK_STATE_DIR"),
		TokenFile:    os.Getenv("ENVLINK_TOKEN_FILE"),
		Token:        os.Getenv("ENVLINK_TOKEN"),
		RunAs:        os.Getenv("ENVLINK_RUN_AS"),

		RunAsPasswordFile: os.Getenv("ENVLINK_RUN_AS_PASSWORD_FILE"),
	}
}

// Environ returns the ENVLINK_* variables that reproduce c through ConfigFromEnv, so a process
// that re-executes itself after a self-update starts with the same configuration although it
// scrubbed those variables from its own environment.
func (c *Config) Environ() []string {
	vars := map[string]string{
		"ENVLINK_RELAYS": strings.Join(c.Relays, ","), "ENVLINK_CA_FILE": c.CAFile,
		"ENVLINK_BACKUP_CA_FILE": c.BackupCAFile, "ENVLINK_ENV_ID": c.EnvID,
		"ENVLINK_STATE_DIR": c.StateDir, "ENVLINK_TOKEN_FILE": c.TokenFile, "ENVLINK_RUN_AS": c.RunAs,
		"ENVLINK_RUN_AS_PASSWORD_FILE": c.RunAsPasswordFile,
	}
	if c.TokenFile == "" {
		vars["ENVLINK_TOKEN"] = c.Token
	}
	var out []string
	for k, v := range vars {
		if v != "" {
			out = append(out, k+"="+v)
		}
	}
	return out
}

// ReadToken loads the token, preferring the file that only env-agent's account can read.
func (c *Config) ReadToken() (string, error) {
	if c.TokenFile != "" {
		b, err := os.ReadFile(c.TokenFile)
		if err != nil {
			return "", err
		}
		return strings.TrimSpace(string(b)), nil
	}
	if c.Token == "" {
		return "", errors.New("agent: no token; set ENVLINK_TOKEN_FILE or ENVLINK_TOKEN")
	}
	return strings.TrimSpace(c.Token), nil
}
