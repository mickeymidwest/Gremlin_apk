package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// Client talks to magicd over HTTP/SSE only (no SQLite, no Python).
type Client struct {
	BaseURL string
	Token   string
	HTTP    *http.Client
}

// LoadToken returns $MAGIC_TOKEN, else the first line of tokenFile.
func LoadToken(tokenFile string) (string, error) {
	if t := strings.TrimSpace(os.Getenv("MAGIC_TOKEN")); t != "" {
		return t, nil
	}
	data, err := os.ReadFile(tokenFile)
	if err != nil {
		return "", fmt.Errorf("read token %s: %w", tokenFile, err)
	}
	line, _, _ := strings.Cut(string(data), "\n")
	if t := strings.TrimSpace(line); t != "" {
		return t, nil
	}
	return "", fmt.Errorf("token file %s is empty", tokenFile)
}

// DefaultTokenFile is $MAGIC_TOKEN_FILE, else $MAGIC_ROOT/data/server_token.txt
// (MAGIC_ROOT defaults to ~/Downloads/gremlin).
func DefaultTokenFile() string {
	if f := os.Getenv("MAGIC_TOKEN_FILE"); f != "" {
		return f
	}
	root := os.Getenv("MAGIC_ROOT")
	if root == "" {
		home, _ := os.UserHomeDir()
		root = filepath.Join(home, "Downloads", "gremlin")
	}
	return filepath.Join(root, "data", "server_token.txt")
}

func (c *Client) req(ctx context.Context, method, path string, body any) (*http.Request, error) {
	var rdr io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		rdr = bytes.NewReader(b)
	}
	r, err := http.NewRequestWithContext(ctx, method, strings.TrimRight(c.BaseURL, "/")+path, rdr)
	if err != nil {
		return nil, err
	}
	if c.Token != "" {
		r.Header.Set("Authorization", "Bearer "+c.Token)
	}
	if body != nil {
		r.Header.Set("Content-Type", "application/json")
	}
	return r, nil
}

// HTTPError is a non-2xx reply from magicd.
type HTTPError struct {
	Code int
	Body string
}

func (e *HTTPError) Error() string { return fmt.Sprintf("HTTP %d: %s", e.Code, e.Body) }

// permanent reports errors that retrying cannot fix (unknown job, bad auth).
func permanent(err error) bool {
	var he *HTTPError
	return errors.As(err, &he) && (he.Code == http.StatusNotFound || he.Code == http.StatusUnauthorized || he.Code == http.StatusForbidden)
}

func httpErr(resp *http.Response) error {
	b, _ := io.ReadAll(io.LimitReader(resp.Body, 2048))
	return &HTTPError{Code: resp.StatusCode, Body: strings.TrimSpace(string(b))}
}

// Health fetches GET /health.
func (c *Client) Health(ctx context.Context) (map[string]any, error) {
	r, err := c.req(ctx, http.MethodGet, "/health", nil)
	if err != nil {
		return nil, err
	}
	resp, err := c.HTTP.Do(r)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, httpErr(resp)
	}
	var out map[string]any
	return out, json.NewDecoder(resp.Body).Decode(&out)
}

// Event is one SSE frame from magicd.
type Event struct {
	ID   uint64
	Data map[string]any
	Raw  string
}

// Type is the payload's "type" (activity | delta | done | ...).
func (e Event) Type() string { s, _ := e.Data["type"].(string); return s }

// readSSE parses an SSE body, calling fn per event; it returns when the
// body ends, fn returns stop=true, or an error occurs.
func readSSE(body io.Reader, fn func(Event) (stop bool)) error {
	sc := bufio.NewScanner(body)
	sc.Buffer(make([]byte, 64*1024), 8*1024*1024)
	var id uint64
	var data []string
	flush := func() bool {
		if len(data) == 0 {
			return false
		}
		raw := strings.Join(data, "\n")
		data = data[:0]
		ev := Event{ID: id, Raw: raw}
		if err := json.Unmarshal([]byte(raw), &ev.Data); err != nil {
			ev.Data = map[string]any{"type": "raw", "text": raw}
		}
		return fn(ev)
	}
	for sc.Scan() {
		line := sc.Text()
		switch {
		case line == "":
			if flush() {
				return nil
			}
		case strings.HasPrefix(line, ":"):
			// keepalive comment
		case strings.HasPrefix(line, "id:"):
			if n, err := strconv.ParseUint(strings.TrimSpace(line[3:]), 10, 64); err == nil {
				id = n
			}
		case strings.HasPrefix(line, "data:"):
			data = append(data, strings.TrimPrefix(strings.TrimPrefix(line, "data:"), " "))
		}
	}
	if err := sc.Err(); err != nil {
		return err
	}
	flush()
	return nil
}

// BuildRequest is the /hive/stream payload.
type BuildRequest struct {
	Message  string `json:"message"`
	RepoRoot string `json:"repo_root,omitempty"`
	TestCmd  string `json:"test_cmd,omitempty"`
	MaxTurns int    `json:"max_turns,omitempty"`
	Thread   string `json:"thread,omitempty"`
	Model    string `json:"model,omitempty"`
}

// ErrStreamEnded means the stream closed before a `done` event.
var ErrStreamEnded = errors.New("stream ended before job finished")

// Follow streams one connection, tracking the last event id; returns the
// final `done` event when seen.
func (c *Client) follow(resp *http.Response, lastID *uint64, on func(Event)) (*Event, error) {
	defer resp.Body.Close()
	var done *Event
	err := readSSE(resp.Body, func(ev Event) bool {
		if ev.ID > 0 {
			*lastID = ev.ID
		}
		on(ev)
		if ev.Type() == "done" || ev.Type() == "error" {
			e := ev
			done = &e
			return true
		}
		return false
	})
	if done != nil {
		return done, nil
	}
	if err != nil {
		return nil, err
	}
	return nil, ErrStreamEnded
}

// Resume opens GET /jobs/{id}/stream?last_event_id=N.
func (c *Client) Resume(ctx context.Context, jobID string, lastID uint64) (*http.Response, error) {
	path := "/jobs/" + url.PathEscape(jobID) + "/stream?last_event_id=" + strconv.FormatUint(lastID, 10)
	r, err := c.req(ctx, http.MethodGet, path, nil)
	if err != nil {
		return nil, err
	}
	r.Header.Set("Accept", "text/event-stream")
	r.Header.Set("Last-Event-ID", strconv.FormatUint(lastID, 10))
	resp, err := c.HTTP.Do(r)
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		return nil, httpErr(resp)
	}
	return resp, nil
}

// Tail follows a job to completion, reconnecting from the last event id.
func (c *Client) Tail(ctx context.Context, jobID string, first *http.Response, on func(Event)) (*Event, error) {
	var lastID uint64
	resp := first
	backoff := 500 * time.Millisecond
	for attempt := 0; ; attempt++ {
		if resp == nil {
			var err error
			resp, err = c.Resume(ctx, jobID, lastID)
			if err != nil {
				if permanent(err) || attempt >= 8 || ctx.Err() != nil {
					return nil, err
				}
				time.Sleep(backoff)
				backoff = min(backoff*2, 10*time.Second)
				continue
			}
		}
		done, err := c.follow(resp, &lastID, on)
		resp = nil
		if done != nil {
			return done, nil
		}
		if attempt >= 8 || ctx.Err() != nil {
			return nil, fmt.Errorf("job %s: %w (last event %d)", jobID, err, lastID)
		}
		time.Sleep(backoff)
		backoff = min(backoff*2, 10*time.Second)
	}
}

// Build submits POST /hive/stream and tails it; returns job id and final event.
func (c *Client) Build(ctx context.Context, b BuildRequest, on func(Event)) (string, *Event, error) {
	r, err := c.req(ctx, http.MethodPost, "/hive/stream", b)
	if err != nil {
		return "", nil, err
	}
	r.Header.Set("Accept", "text/event-stream")
	resp, err := c.HTTP.Do(r)
	if err != nil {
		return "", nil, err
	}
	if resp.StatusCode != http.StatusOK {
		defer resp.Body.Close()
		return "", nil, httpErr(resp)
	}
	jobID := resp.Header.Get("X-Magic-Job-Id")
	if jobID == "" {
		// Without an id we cannot resume; just follow this one connection.
		var last uint64
		done, err := c.follow(resp, &last, on)
		return "", done, err
	}
	done, err := c.Tail(ctx, jobID, resp, on)
	return jobID, done, err
}
