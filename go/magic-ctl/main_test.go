package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

const testToken = "tok-123"

type fakeMagicd struct {
	mu          sync.Mutex
	resumeFrom  []string
	buildBodies []map[string]any
	healthy     bool
}

func (f *fakeMagicd) handler(t *testing.T) http.Handler {
	mux := http.NewServeMux()
	auth := func(w http.ResponseWriter, r *http.Request) bool {
		if r.Header.Get("Authorization") != "Bearer "+testToken {
			http.Error(w, `{"error":"invalid or missing token"}`, http.StatusUnauthorized)
			return false
		}
		return true
	}
	mux.HandleFunc("/health", func(w http.ResponseWriter, r *http.Request) {
		if !auth(w, r) {
			return
		}
		json.NewEncoder(w).Encode(map[string]any{
			"ok": true, "healthy": f.healthy, "version": "0.2.0", "primary_model": "gemma4-26b-a4b",
			"inference": map[string]any{"mode": "native", "active_backend": "llama-server", "active_backend_url": "http://127.0.0.1:8180", "active_running": true},
		})
	})
	mux.HandleFunc("/hive/stream", func(w http.ResponseWriter, r *http.Request) {
		if !auth(w, r) {
			return
		}
		var body map[string]any
		json.NewDecoder(r.Body).Decode(&body)
		f.mu.Lock()
		f.buildBodies = append(f.buildBodies, body)
		f.mu.Unlock()
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("X-Magic-Job-Id", "hive-1")
		fmt.Fprint(w, ": keepalive\n\n")
		fmt.Fprint(w, "id: 1\ndata: {\"type\":\"activity\",\"stage\":\"WORKTREE\",\"detail\":\"created\"}\n\n")
		fmt.Fprint(w, "id: 2\ndata: {\"type\":\"activity\",\"stage\":\"BUILDER_TURN\",\"detail\":\"Turn 0: write PLAN\"}\n\n")
		// connection drops here, before `done`
	})
	mux.HandleFunc("/jobs/hive-1/stream", func(w http.ResponseWriter, r *http.Request) {
		if !auth(w, r) {
			return
		}
		f.mu.Lock()
		f.resumeFrom = append(f.resumeFrom, r.URL.Query().Get("last_event_id"))
		f.mu.Unlock()
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "id: 3\ndata: {\"type\":\"delta\",\"text\":\"writing code\"}\n\n")
		fmt.Fprint(w, "id: 4\ndata: {\"type\":\"done\",\"ok\":true,\"answer\":\"built it\"}\n\n")
	})
	mux.HandleFunc("/jobs/missing/stream", func(w http.ResponseWriter, r *http.Request) {
		http.Error(w, `{"error":"unknown job_id"}`, http.StatusNotFound)
	})
	return mux
}

func setup(t *testing.T, healthy bool) (*fakeMagicd, string, string) {
	t.Helper()
	f := &fakeMagicd{healthy: healthy}
	srv := httptest.NewServer(f.handler(t))
	t.Cleanup(srv.Close)
	tok := filepath.Join(t.TempDir(), "server_token.txt")
	os.WriteFile(tok, []byte(testToken+"\n"), 0o600)
	t.Setenv("MAGIC_TOKEN", "")
	return f, srv.URL, tok
}

func cli(t *testing.T, args ...string) (int, string, string) {
	t.Helper()
	var out, errb bytes.Buffer
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	code := run(ctx, args, &out, &errb)
	return code, out.String(), errb.String()
}

func TestStatusHealthyUnhealthyUnreachable(t *testing.T) {
	_, url, tok := setup(t, true)
	code, out, _ := cli(t, "--url", url, "--token-file", tok, "status")
	if code != exitOK || !strings.Contains(out, "inference: native  backend=llama-server") {
		t.Fatalf("code=%d out=%q", code, out)
	}
	_, url2, tok2 := setup(t, false)
	if code, _, _ := cli(t, "--url", url2, "--token-file", tok2, "status"); code != exitFailed {
		t.Fatalf("unhealthy code=%d", code)
	}
	if code, _, _ := cli(t, "--url", "http://127.0.0.1:1", "--token-file", tok, "status"); code != exitUnreachable {
		t.Fatalf("unreachable code=%d", code)
	}
	code, out, _ = cli(t, "--url", url, "--token-file", tok, "status", "--json")
	var h map[string]any
	if code != exitOK || json.Unmarshal([]byte(out), &h) != nil || h["healthy"] != true {
		t.Fatalf("json status: %d %q", code, out)
	}
}

func TestBadTokenIsRejected(t *testing.T) {
	_, url, _ := setup(t, true)
	bad := filepath.Join(t.TempDir(), "tok")
	os.WriteFile(bad, []byte("wrong"), 0o600)
	if code, _, stderr := cli(t, "--url", url, "--token-file", bad, "status"); code != exitUnreachable || !strings.Contains(stderr, "401") {
		t.Fatalf("code=%d stderr=%q", code, stderr)
	}
}

func TestBuildSubmitsTailsAndResumesAfterDrop(t *testing.T) {
	f, url, tok := setup(t, true)
	code, out, stderr := cli(t, "--url", url, "--token-file", tok, "build", "--repo-root", "/tmp/demo", "--test-cmd", "pytest -q", "--max-turns", "12", "make", "a", "cli")
	if code != exitOK {
		t.Fatalf("code=%d out=%q stderr=%q", code, out, stderr)
	}
	for _, want := range []string{"[WORKTREE] created", "[BUILDER_TURN] Turn 0: write PLAN", "writing code", "job hive-1 PASSED", "built it"} {
		if !strings.Contains(out, want) {
			t.Errorf("output missing %q:\n%s", want, out)
		}
	}
	if len(f.resumeFrom) != 1 || f.resumeFrom[0] != "2" {
		t.Fatalf("resume calls = %v, want one from event 2", f.resumeFrom)
	}
	b := f.buildBodies[0]
	if b["message"] != "make a cli" || b["repo_root"] != "/tmp/demo" || b["test_cmd"] != "pytest -q" || b["max_turns"] != float64(12) {
		t.Fatalf("build body = %v", b)
	}
}

func TestBuildJSONModeAndUsage(t *testing.T) {
	_, url, tok := setup(t, true)
	code, out, _ := cli(t, "--url", url, "--token-file", tok, "build", "--json", "x")
	if code != exitOK || !strings.Contains(out, `{"type":"done","ok":true,"answer":"built it"}`) {
		t.Fatalf("code=%d out=%q", code, out)
	}
	if code, _, _ := cli(t, "--url", url, "--token-file", tok, "build"); code != exitUsage {
		t.Fatalf("empty spec code=%d", code)
	}
	if code, _, _ := cli(t, "--url", url, "--token-file", tok, "bogus"); code != exitUsage {
		t.Fatalf("unknown command code=%d", code)
	}
}

func TestTailUnknownJobFailsFast(t *testing.T) {
	_, url, tok := setup(t, true)
	start := time.Now()
	code, _, stderr := cli(t, "--url", url, "--token-file", tok, "tail", "missing")
	if code != exitFailed || !strings.Contains(stderr, "404") || time.Since(start) > 3*time.Second {
		t.Fatalf("code=%d stderr=%q took=%s", code, stderr, time.Since(start))
	}
}

func TestReadSSE(t *testing.T) {
	body := ": ping\n\nid: 7\ndata: {\"type\":\"activity\",\ndata: \"stage\":\"X\"}\n\ndata: not json\n\n"
	var evs []Event
	if err := readSSE(strings.NewReader(body), func(e Event) bool { evs = append(evs, e); return false }); err != nil {
		t.Fatal(err)
	}
	if len(evs) != 2 || evs[0].ID != 7 || evs[0].Data["stage"] != "X" || evs[1].Type() != "raw" {
		t.Fatalf("%+v", evs)
	}
}

func TestLoadTokenEnvOverridesFile(t *testing.T) {
	f := filepath.Join(t.TempDir(), "tok")
	os.WriteFile(f, []byte("  file-token \nignored\n"), 0o600)
	t.Setenv("MAGIC_TOKEN", "")
	if tok, err := LoadToken(f); err != nil || tok != "file-token" {
		t.Fatalf("%q %v", tok, err)
	}
	t.Setenv("MAGIC_TOKEN", "env-token")
	if tok, _ := LoadToken(f); tok != "env-token" {
		t.Fatalf("%q", tok)
	}
}

func TestSnapshotDiff(t *testing.T) {
	d := t.TempDir()
	os.WriteFile(filepath.Join(d, "a.txt"), []byte("1"), 0o644)
	os.MkdirAll(filepath.Join(d, ".git"), 0o755)
	os.WriteFile(filepath.Join(d, ".git", "HEAD"), []byte("x"), 0o644)
	s1 := TakeSnapshot(d)
	if len(s1) != 1 {
		t.Fatalf(".git must be skipped: %v", s1)
	}
	os.WriteFile(filepath.Join(d, "a.txt"), []byte("22"), 0o644)
	os.WriteFile(filepath.Join(d, "b.txt"), []byte("new"), 0o644)
	if got := Diff(s1, TakeSnapshot(d)); strings.Join(got, ",") != "a.txt,b.txt" {
		t.Fatalf("diff = %v", got)
	}
}

func TestWatchExecRunsOnceOnChange(t *testing.T) {
	_, url, tok := setup(t, true)
	d := t.TempDir()
	marker := filepath.Join(t.TempDir(), "fired")
	go func() {
		time.Sleep(300 * time.Millisecond)
		os.WriteFile(filepath.Join(d, "new.strm"), []byte("http://x"), 0o644)
	}()
	code, out, stderr := cli(t, "--url", url, "--token-file", tok, "watch", "--path", d, "--interval", "100ms", "--settle", "100ms", "--once",
		"--exec", `printf '%s' "$MAGIC_CHANGED_FILES" > `+marker)
	if code != exitOK {
		t.Fatalf("code=%d out=%q stderr=%q", code, out, stderr)
	}
	if b, _ := os.ReadFile(marker); string(b) != "new.strm" {
		t.Fatalf("marker = %q", b)
	}
	if code, _, _ := cli(t, "--url", url, "--token-file", tok, "watch", "--path", d); code != exitUsage {
		t.Fatalf("watch without action code=%d", code)
	}
}
