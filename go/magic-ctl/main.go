// magic-ctl: a decoupled command-line client and watcher for magicd.
//
//	magic-ctl status [--json]
//	magic-ctl build [--repo-root DIR] [--test-cmd CMD] [--max-turns N] [--thread T] [--model M] [--json] SPEC...
//	magic-ctl tail [--json] JOB_ID
//	magic-ctl watch --path DIR [--interval 10s] [--settle 2s] [--once] (--exec CMD | --build SPEC [--repo-root DIR])
//
// Global flags (before the command): --url (env MAGIC_URL, default
// http://127.0.0.1:8765) and --token-file (env MAGIC_TOKEN_FILE, default
// $MAGIC_ROOT/data/server_token.txt); env MAGIC_TOKEN overrides the file.
//
// Exit codes: 0 ok, 1 job failed / unhealthy, 2 usage error, 3 magicd unreachable.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"strings"
	"syscall"
	"time"
)

const (
	exitOK          = 0
	exitFailed      = 1
	exitUsage       = 2
	exitUnreachable = 3
)

type app struct {
	stdout, stderr io.Writer
	client         *Client
}

func envOr(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

func topUsage(w io.Writer) {
	fmt.Fprint(w, `usage: magic-ctl [--url URL] [--token-file FILE] <command> [flags]

commands:
  status   show magicd health and the active inference backend
  build    submit a Hive /build job and tail its live events
  tail     follow (or resume) a job's event stream
  watch    poll a directory and run a command or submit a build on change
`)
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	os.Exit(run(ctx, os.Args[1:], os.Stdout, os.Stderr))
}

func run(ctx context.Context, args []string, stdout, stderr io.Writer) int {
	g := flag.NewFlagSet("magic-ctl", flag.ContinueOnError)
	g.SetOutput(stderr)
	g.Usage = func() { topUsage(stderr) }
	baseURL := g.String("url", envOr("MAGIC_URL", "http://127.0.0.1:8765"), "magicd base URL")
	tokenFile := g.String("token-file", DefaultTokenFile(), "pairing token file")
	if err := g.Parse(args); err != nil {
		return exitUsage
	}
	rest := g.Args()
	if len(rest) == 0 {
		topUsage(stderr)
		return exitUsage
	}
	token, err := LoadToken(*tokenFile)
	if err != nil {
		fmt.Fprintf(stderr, "magic-ctl: %v (continuing without auth)\n", err)
	}
	a := &app{stdout: stdout, stderr: stderr, client: &Client{BaseURL: *baseURL, Token: token, HTTP: &http.Client{}}}
	switch rest[0] {
	case "status":
		return a.status(ctx, rest[1:])
	case "build":
		return a.build(ctx, rest[1:])
	case "tail":
		return a.tail(ctx, rest[1:])
	case "watch":
		return a.watch(ctx, rest[1:])
	case "help", "-h", "--help":
		topUsage(stdout)
		return exitOK
	default:
		fmt.Fprintf(stderr, "magic-ctl: unknown command %q\n", rest[0])
		topUsage(stderr)
		return exitUsage
	}
}

func (a *app) status(ctx context.Context, args []string) int {
	fs := flag.NewFlagSet("status", flag.ContinueOnError)
	fs.SetOutput(a.stderr)
	asJSON := fs.Bool("json", false, "print the raw /health JSON")
	if fs.Parse(args) != nil {
		return exitUsage
	}
	cctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	h, err := a.client.Health(cctx)
	if err != nil {
		fmt.Fprintf(a.stderr, "magicd unreachable at %s: %v\n", a.client.BaseURL, err)
		return exitUnreachable
	}
	healthy, _ := h["healthy"].(bool)
	if *asJSON {
		b, _ := json.MarshalIndent(h, "", "  ")
		fmt.Fprintln(a.stdout, string(b))
	} else {
		fmt.Fprintf(a.stdout, "magicd %v  healthy=%v  primary=%v\n", h["version"], healthy, h["primary_model"])
		if inf, ok := h["inference"].(map[string]any); ok {
			fmt.Fprintf(a.stdout, "inference: %v  backend=%v  url=%v  running=%v\n",
				inf["mode"], inf["active_backend"], inf["active_backend_url"], inf["active_running"])
		}
	}
	if !healthy {
		return exitFailed
	}
	return exitOK
}

// printer renders events: activity lines to stderr-ish status, deltas inline.
func (a *app) printer(asJSON bool) func(Event) {
	inDelta := false
	return func(ev Event) {
		if asJSON {
			fmt.Fprintln(a.stdout, ev.Raw)
			return
		}
		switch ev.Type() {
		case "delta":
			if t, ok := ev.Data["text"].(string); ok {
				fmt.Fprint(a.stdout, t)
				inDelta = true
			}
		case "activity":
			if inDelta {
				fmt.Fprintln(a.stdout)
				inDelta = false
			}
			stage, _ := ev.Data["stage"].(string)
			detail, _ := ev.Data["detail"].(string)
			if len(detail) > 220 {
				detail = detail[:220] + "..."
			}
			fmt.Fprintf(a.stdout, "[%s] %s\n", stage, detail)
		}
	}
}

func (a *app) finish(jobID string, done *Event, err error) int {
	if err != nil {
		fmt.Fprintf(a.stderr, "magic-ctl: %v\n", err)
		var he *HTTPError
		if errors.Is(err, ErrStreamEnded) || errors.As(err, &he) {
			return exitFailed
		}
		return exitUnreachable
	}
	ok, _ := done.Data["ok"].(bool)
	answer, _ := done.Data["answer"].(string)
	if errText, _ := done.Data["error"].(string); errText != "" && answer == "" {
		answer = errText
	}
	fmt.Fprintf(a.stdout, "\n== job %s %s ==\n%s\n", jobID, map[bool]string{true: "PASSED", false: "FAILED"}[ok], answer)
	if !ok {
		return exitFailed
	}
	return exitOK
}

func (a *app) build(ctx context.Context, args []string) int {
	fs := flag.NewFlagSet("build", flag.ContinueOnError)
	fs.SetOutput(a.stderr)
	repo := fs.String("repo-root", "", "repository the Hive works on (default: magicd's)")
	testCmd := fs.String("test-cmd", "", "acceptance test command")
	maxTurns := fs.Int("max-turns", 0, "Builder turn budget (default: magicd's)")
	thread := fs.String("thread", "", "conversation thread id")
	model := fs.String("model", "", "model override")
	asJSON := fs.Bool("json", false, "print raw event JSON lines")
	if fs.Parse(args) != nil {
		return exitUsage
	}
	spec := strings.TrimSpace(strings.Join(fs.Args(), " "))
	if spec == "" {
		fmt.Fprintln(a.stderr, "magic-ctl build: a build spec is required")
		return exitUsage
	}
	jobID, done, err := a.client.Build(ctx, BuildRequest{
		Message: spec, RepoRoot: *repo, TestCmd: *testCmd, MaxTurns: *maxTurns, Thread: *thread, Model: *model,
	}, a.printer(*asJSON))
	return a.finish(jobID, done, err)
}

func (a *app) tail(ctx context.Context, args []string) int {
	fs := flag.NewFlagSet("tail", flag.ContinueOnError)
	fs.SetOutput(a.stderr)
	asJSON := fs.Bool("json", false, "print raw event JSON lines")
	if fs.Parse(args) != nil {
		return exitUsage
	}
	if fs.NArg() != 1 {
		fmt.Fprintln(a.stderr, "magic-ctl tail: exactly one JOB_ID is required")
		return exitUsage
	}
	jobID := fs.Arg(0)
	done, err := a.client.Tail(ctx, jobID, nil, a.printer(*asJSON))
	return a.finish(jobID, done, err)
}

func (a *app) watch(ctx context.Context, args []string) int {
	fs := flag.NewFlagSet("watch", flag.ContinueOnError)
	fs.SetOutput(a.stderr)
	path := fs.String("path", "", "directory to watch")
	interval := fs.Duration("interval", 10*time.Second, "poll interval")
	settle := fs.Duration("settle", 2*time.Second, "quiet period before triggering")
	once := fs.Bool("once", false, "exit after the first trigger")
	execCmd := fs.String("exec", "", "shell command to run on change (gets MAGIC_CHANGED_FILES)")
	buildSpec := fs.String("build", "", "Hive build spec to submit on change")
	repo := fs.String("repo-root", "", "repo for --build")
	if fs.Parse(args) != nil {
		return exitUsage
	}
	if *path == "" || (*execCmd == "") == (*buildSpec == "") {
		fmt.Fprintln(a.stderr, "magic-ctl watch: --path and exactly one of --exec / --build are required")
		return exitUsage
	}
	fmt.Fprintf(a.stdout, "watching %s every %s\n", *path, *interval)
	lastCode := exitOK
	err := Watch(ctx, *path, *interval, *settle, *once, func(changed []string) error {
		fmt.Fprintf(a.stdout, "change detected (%d files): %s\n", len(changed), preview(changed, 5))
		if *execCmd != "" {
			cmd := exec.CommandContext(ctx, "sh", "-c", *execCmd)
			cmd.Stdout, cmd.Stderr = a.stdout, a.stderr
			cmd.Env = append(os.Environ(), "MAGIC_CHANGED_FILES="+strings.Join(changed, "\n"), "MAGIC_WATCH_PATH="+*path)
			if err := cmd.Run(); err != nil {
				fmt.Fprintf(a.stderr, "exec failed: %v\n", err)
				lastCode = exitFailed
			} else {
				lastCode = exitOK
			}
			return nil
		}
		spec := *buildSpec + "\n\nChanged files:\n" + preview(changed, 50)
		jobID, done, err := a.client.Build(ctx, BuildRequest{Message: spec, RepoRoot: *repo}, a.printer(false))
		lastCode = a.finish(jobID, done, err)
		return nil
	})
	if err != nil && !errors.Is(err, context.Canceled) {
		fmt.Fprintf(a.stderr, "magic-ctl watch: %v\n", err)
		return exitFailed
	}
	return lastCode
}

func preview(items []string, n int) string {
	if len(items) <= n {
		return strings.Join(items, ", ")
	}
	return strings.Join(items[:n], ", ") + fmt.Sprintf(", ... (+%d more)", len(items)-n)
}
