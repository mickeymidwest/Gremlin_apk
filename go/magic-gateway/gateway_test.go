package main

import (
	"bufio"
	"bytes"
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

func TestGatewayKeepaliveHeartbeats(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("X-Magic-Job-Id", "job-slow-1")
		w.WriteHeader(http.StatusOK)
		rc := http.NewResponseController(w)
		_, _ = io.WriteString(w, "data: {\"type\":\"activity\",\"stage\":\"worktree\",\"label\":\"WORKTREE\"}\n\n")
		_ = rc.Flush()
		time.Sleep(160 * time.Millisecond)
		_, _ = io.WriteString(w, "data: {\"type\":\"done\",\"answer\":\"completed\",\"ok\":true}\n\n")
		_ = rc.Flush()
	}))
	defer upstream.Close()

	gw, err := NewGateway(upstream.URL, 40*time.Millisecond, 64)
	if err != nil {
		t.Fatalf("NewGateway failed: %v", err)
	}
	gwSrv := httptest.NewServer(gw)
	defer gwSrv.Close()

	resp, err := http.Post(gwSrv.URL+"/build/stream", "application/json", bytes.NewBufferString(`{"message":"/build slow"}`))
	if err != nil {
		t.Fatalf("POST /build/stream failed: %v", err)
	}
	defer resp.Body.Close()

	if resp.Header.Get("X-Magic-Job-Id") != "job-slow-1" {
		t.Fatalf("expected X-Magic-Job-Id=job-slow-1, got %q", resp.Header.Get("X-Magic-Job-Id"))
	}

	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("ReadAll failed: %v", err)
	}
	body := string(raw)
	if count := strings.Count(body, ": keepalive"); count < 2 {
		t.Fatalf("expected >=2 keepalive pings, got %d in %q", count, body)
	}
	if !strings.Contains(body, `"answer":"completed"`) {
		t.Fatalf("missing done frame in %q", body)
	}
}

func TestGatewayLastEventIDReplayAfterDisconnect(t *testing.T) {
	allowFinish := make(chan struct{})
	firstDelivered := make(chan struct{})

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("X-Magic-Job-Id", "job-replay-42")
		w.WriteHeader(http.StatusOK)
		rc := http.NewResponseController(w)
		_, _ = io.WriteString(w, "data: {\"type\":\"activity\",\"label\":\"WORKTREE\"}\n\n")
		_, _ = io.WriteString(w, "data: {\"type\":\"activity\",\"label\":\"VERIFIER\"}\n\n")
		_ = rc.Flush()
		<-allowFinish
		_, _ = io.WriteString(w, "data: {\"type\":\"activity\",\"label\":\"BUILDER\"}\n\n")
		_, _ = io.WriteString(w, "data: {\"type\":\"activity\",\"label\":\"GATE 1\"}\n\n")
		_, _ = io.WriteString(w, "data: {\"type\":\"done\",\"answer\":\"all green\",\"ok\":true}\n\n")
		_ = rc.Flush()
	}))
	defer upstream.Close()

	gw, err := NewGateway(upstream.URL, 50*time.Millisecond, 128)
	if err != nil {
		t.Fatalf("NewGateway failed: %v", err)
	}
	gwSrv := httptest.NewServer(gw)
	defer gwSrv.Close()

	ctx, cancel := context.WithCancel(context.Background())
	req, _ := http.NewRequestWithContext(ctx, http.MethodPost, gwSrv.URL+"/build/stream", bytes.NewBufferString(`{"message":"/build x"}`))
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("initial connect failed: %v", err)
	}

	go func() {
		sc := bufio.NewScanner(resp.Body)
		for sc.Scan() {
			if strings.Contains(sc.Text(), "VERIFIER") {
				close(firstDelivered)
				return
			}
		}
	}()

	select {
	case <-firstDelivered:
	case <-time.After(3 * time.Second):
		t.Fatal("timed out waiting for initial VERIFIER event")
	}

	// Simulate mid-build mobile disconnect after event #2 (VERIFIER)
	cancel()
	_ = resp.Body.Close()

	// Allow upstream to emit BUILDER, GATE 1, done while disconnected
	close(allowFinish)
	time.Sleep(100 * time.Millisecond)

	// Reconnect using Last-Event-ID: 2 -> must replay only BUILDER (#3), GATE 1 (#4), done (#5)
	req2, _ := http.NewRequest(http.MethodGet, gwSrv.URL+"/jobs/job-replay-42/stream", nil)
	req2.Header.Set("Last-Event-ID", "2")
	resp2, err := http.DefaultClient.Do(req2)
	if err != nil {
		t.Fatalf("reconnect failed: %v", err)
	}
	defer resp2.Body.Close()
	raw2, _ := io.ReadAll(resp2.Body)
	replayed := string(raw2)

	if strings.Contains(replayed, "WORKTREE") || strings.Contains(replayed, "VERIFIER") {
		t.Fatalf("replayed already-seen events unexpectedly: %q", replayed)
	}
	for _, want := range []string{"id: 3", "BUILDER", "id: 4", "GATE 1", "id: 5", "all green"} {
		if !strings.Contains(replayed, want) {
			t.Fatalf("missing %q in replay %q", want, replayed)
		}
	}

	// Also verify query param form ?job_id=...&last_event_id=3
	resp3, err := http.Get(gwSrv.URL + "/build/stream?job_id=job-replay-42&last_event_id=3")
	if err != nil {
		t.Fatalf("query reconnect failed: %v", err)
	}
	defer resp3.Body.Close()
	raw3, _ := io.ReadAll(resp3.Body)
	replayed3 := string(raw3)
	if strings.Contains(replayed3, "BUILDER") {
		t.Fatalf("should skip event #3 when last_event_id=3: %q", replayed3)
	}
	if !strings.Contains(replayed3, "GATE 1") || !strings.Contains(replayed3, "all green") {
		t.Fatalf("missing events 4-5 in query replay: %q", replayed3)
	}
}

func TestGatewayProxiesNormalRestRoutes(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"ok":true,"path":"`+r.URL.Path+`"}`)
	}))
	defer upstream.Close()

	gw, err := NewGateway(upstream.URL, 10*time.Second, 64)
	if err != nil {
		t.Fatalf("NewGateway failed: %v", err)
	}
	gwSrv := httptest.NewServer(gw)
	defer gwSrv.Close()

	resp, err := http.Get(gwSrv.URL + "/builds")
	if err != nil {
		t.Fatalf("GET /builds failed: %v", err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if !strings.Contains(string(body), `"/builds"`) {
		t.Fatalf("unexpected REST proxy response: %q", string(body))
	}
}
