package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httputil"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

type bufferedEvent struct {
	Seq     int64
	Payload string // Raw SSE data payload or multi-line data block without `id:`
}

type jobStream struct {
	id      string
	cap     int
	mu      sync.Mutex
	nextSeq int64
	events  []bufferedEvent
	done    bool
	subs    map[chan bufferedEvent]struct{}
}

func newJobStream(id string, ringCap int) *jobStream {
	if ringCap < 16 {
		ringCap = 16
	}
	return &jobStream{
		id:   id,
		cap:  ringCap,
		subs: make(map[chan bufferedEvent]struct{}),
	}
}

func (j *jobStream) publish(payload string, isDone bool) int64 {
	j.mu.Lock()
	j.nextSeq++
	ev := bufferedEvent{Seq: j.nextSeq, Payload: payload}
	j.events = append(j.events, ev)
	if len(j.events) > j.cap {
		j.events = j.events[len(j.events)-j.cap:]
	}
	if isDone {
		j.done = true
	}
	subs := make([]chan bufferedEvent, 0, len(j.subs))
	for ch := range j.subs {
		subs = append(subs, ch)
	}
	j.mu.Unlock()

	for _, ch := range subs {
		select {
		case ch <- ev:
		default:
			// Drop slow subscriber only if channel buffer is saturated; client can replay via Last-Event-ID.
		}
	}
	return ev.Seq
}

func (j *jobStream) markDone() {
	j.mu.Lock()
	j.done = true
	j.mu.Unlock()
}

func (j *jobStream) subscribeSince(lastID int64) ([]bufferedEvent, chan bufferedEvent, bool) {
	j.mu.Lock()
	defer j.mu.Unlock()

	var replay []bufferedEvent
	for _, ev := range j.events {
		if ev.Seq > lastID {
			replay = append(replay, ev)
		}
	}
	if j.done {
		return replay, nil, true
	}
	ch := make(chan bufferedEvent, 256)
	j.subs[ch] = struct{}{}
	return replay, ch, false
}

func (j *jobStream) unsubscribe(ch chan bufferedEvent) {
	if ch == nil {
		return
	}
	j.mu.Lock()
	delete(j.subs, ch)
	close(ch)
	j.mu.Unlock()
}

// Gateway sits in front of magic_core, adding resilient 10s SSE keepalives and job replay buffers.
type Gateway struct {
	upstream          *url.URL
	proxy             *httputil.ReverseProxy
	httpClient        *http.Client
	keepaliveInterval time.Duration
	ringCapacity      int
	mu                sync.RWMutex
	jobs              map[string]*jobStream
	seqCounter        atomic.Uint64
}

func NewGateway(upstreamURL string, keepaliveInterval time.Duration, ringCapacity int) (*Gateway, error) {
	u, err := url.Parse(strings.TrimSpace(upstreamURL))
	if err != nil || u.Scheme == "" || u.Host == "" {
		return nil, fmt.Errorf("invalid upstream URL %q", upstreamURL)
	}
	if keepaliveInterval <= 0 {
		keepaliveInterval = 10 * time.Second
	}
	if ringCapacity <= 0 {
		ringCapacity = 2048
	}
	rp := httputil.NewSingleHostReverseProxy(u)
	return &Gateway{
		upstream:          u,
		proxy:             rp,
		httpClient:        &http.Client{Timeout: 0}, // infinite for active SSE streams; keepalive maintains socket liveness
		keepaliveInterval: keepaliveInterval,
		ringCapacity:      ringCapacity,
		jobs:              make(map[string]*jobStream),
	}, nil
}

func (g *Gateway) newJobID() string {
	var b [6]byte
	_, _ = rand.Read(b[:])
	n := g.seqCounter.Add(1)
	return fmt.Sprintf("gw-%d-%s", n, hex.EncodeToString(b[:]))
}

func (g *Gateway) getOrCreateJob(id string) *jobStream {
	g.mu.Lock()
	defer g.mu.Unlock()
	if j, ok := g.jobs[id]; ok {
		return j
	}
	j := newJobStream(id, g.ringCapacity)
	g.jobs[id] = j
	return j
}

func (g *Gateway) getJob(id string) *jobStream {
	g.mu.RLock()
	defer g.mu.RUnlock()
	return g.jobs[id]
}

func parseLastEventID(r *http.Request, bodyJSON map[string]any) int64 {
	raw := strings.TrimSpace(r.Header.Get("Last-Event-ID"))
	if raw == "" {
		raw = strings.TrimSpace(r.URL.Query().Get("last_event_id"))
	}
	if raw == "" && bodyJSON != nil {
		if v, ok := bodyJSON["last_event_id"]; ok && v != nil {
			raw = strings.TrimSpace(fmt.Sprint(v))
		}
	}
	if raw == "" {
		return 0
	}
	n, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || n < 0 {
		return 0
	}
	return n
}

func isStreamingRoute(r *http.Request) bool {
	p := r.URL.Path
	if p == "/chat/stream" || p == "/deep/stream" || p == "/build/stream" || p == "/hive/stream" {
		return true
	}
	if strings.HasPrefix(p, "/jobs/") && strings.HasSuffix(p, "/stream") {
		return true
	}
	if strings.HasPrefix(p, "/build/stream/") {
		return true
	}
	if p == "/build" && strings.Contains(strings.ToLower(r.Header.Get("Accept")), "text/event-stream") {
		return true
	}
	return false
}

func extractJobIDFromPath(path string) string {
	if strings.HasPrefix(path, "/jobs/") && strings.HasSuffix(path, "/stream") {
		trim := strings.TrimPrefix(path, "/jobs/")
		trim = strings.TrimSuffix(trim, "/stream")
		return strings.Trim(trim, "/")
	}
	if strings.HasPrefix(path, "/build/stream/") {
		return strings.Trim(strings.TrimPrefix(path, "/build/stream/"), "/")
	}
	return ""
}

func (g *Gateway) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == "/gateway/health" {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true,"service":"magic-gateway"}`))
		return
	}
	if !isStreamingRoute(r) {
		g.proxy.ServeHTTP(w, r)
		return
	}
	g.handleSSE(w, r)
}

func (g *Gateway) handleSSE(w http.ResponseWriter, r *http.Request) {
	var bodyBytes []byte
	var bodyMap map[string]any
	if r.Body != nil {
		bodyBytes, _ = io.ReadAll(io.LimitReader(r.Body, 4*1024*1024))
		_ = r.Body.Close()
		if len(bytes.TrimSpace(bodyBytes)) > 0 {
			_ = json.Unmarshal(bodyBytes, &bodyMap)
		}
	}

	lastID := parseLastEventID(r, bodyMap)
	jobID := extractJobIDFromPath(r.URL.Path)
	if jobID == "" {
		jobID = strings.TrimSpace(r.URL.Query().Get("job_id"))
	}
	if jobID == "" && bodyMap != nil {
		if v, ok := bodyMap["job_id"].(string); ok {
			jobID = strings.TrimSpace(v)
		}
	}

	// Reconnect / replay path when an active or finished job exists in gateway ring buffer.
	if jobID != "" {
		if existing := g.getJob(jobID); existing != nil {
			g.streamJobToClient(w, r, existing, lastID)
			return
		}
		if strings.HasPrefix(r.URL.Path, "/jobs/") || strings.HasPrefix(r.URL.Path, "/build/stream/") {
			// Fall back transparently to upstream if job originated before gateway restart.
			r.Body = io.NopCloser(bytes.NewReader(bodyBytes))
			g.proxySSEWithKeepalive(w, r, jobID, lastID)
			return
		}
	}

	// Start new upstream SSE stream backed by a persistent gateway job ring buffer.
	upReq, err := http.NewRequestWithContext(context.Background(), r.Method, g.upstream.String()+r.URL.RequestURI(), bytes.NewReader(bodyBytes))
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadGateway)
		return
	}
	for k, vals := range r.Header {
		if strings.EqualFold(k, "Host") {
			continue
		}
		for _, v := range vals {
			upReq.Header.Add(k, v)
		}
	}
	upReq.Header.Set("Accept", "text/event-stream")

	upResp, err := g.httpClient.Do(upReq)
	if err != nil {
		http.Error(w, fmt.Sprintf("upstream connect failed: %v", err), http.StatusBadGateway)
		return
	}
	if upResp.StatusCode < 200 || upResp.StatusCode >= 300 {
		defer upResp.Body.Close()
		for k, vals := range upResp.Header {
			for _, v := range vals {
				w.Header().Add(k, v)
			}
		}
		w.WriteHeader(upResp.StatusCode)
		_, _ = io.Copy(w, upResp.Body)
		return
	}

	resolvedJobID := strings.TrimSpace(upResp.Header.Get("X-Magic-Job-Id"))
	if resolvedJobID == "" {
		if jobID != "" {
			resolvedJobID = jobID
		} else {
			resolvedJobID = g.newJobID()
		}
	}
	job := g.getOrCreateJob(resolvedJobID)

	// Pump upstream SSE frames continuously in background so client disconnects don't abort job buffering.
	go g.pumpUpstreamSSE(upResp.Body, job)

	g.streamJobToClient(w, r, job, lastID)
}

func (g *Gateway) pumpUpstreamSSE(body io.ReadCloser, job *jobStream) {
	defer body.Close()
	defer job.markDone()

	scanner := bufio.NewScanner(body)
	scanner.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	var dataLines []string

	flushEvent := func() {
		if len(dataLines) == 0 {
			return
		}
		joined := strings.Join(dataLines, "\n")
		dataLines = nil

		isDone := false
		if strings.HasPrefix(joined, "data:") {
			rawJSON := strings.TrimSpace(strings.TrimPrefix(joined, "data:"))
			var obj map[string]any
			if json.Unmarshal([]byte(rawJSON), &obj) == nil {
				if t, _ := obj["type"].(string); t == "done" {
					isDone = true
				}
				if _, hasJ := obj["job_id"]; !hasJ {
					obj["job_id"] = job.id
					if rewritten, err := json.Marshal(obj); err == nil {
						joined = "data: " + string(rewritten)
					}
				}
			}
		}
		job.publish(joined, isDone)
	}

	for scanner.Scan() {
		line := scanner.Text()
		if line == "" {
			flushEvent()
			continue
		}
		if strings.HasPrefix(line, ":") || strings.HasPrefix(line, "id:") {
			// Upstream keepalive comments and upstream IDs do not carry data; gateway emits monotonic IDs + 10s pings.
			continue
		}
		if strings.HasPrefix(line, "data:") || strings.HasPrefix(line, "event:") {
			dataLines = append(dataLines, line)
		}
	}
	flushEvent()
}

func writeSSEFrame(w io.Writer, seq int64, payload string) error {
	var b strings.Builder
	b.WriteString("id: ")
	b.WriteString(strconv.FormatInt(seq, 10))
	b.WriteByte('\n')
	b.WriteString(payload)
	b.WriteString("\n\n")
	_, err := io.WriteString(w, b.String())
	return err
}

func (g *Gateway) streamJobToClient(w http.ResponseWriter, r *http.Request, job *jobStream, lastID int64) {
	rc := http.NewResponseController(w)
	_ = rc.SetWriteDeadline(time.Time{})

	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.Header().Set("Connection", "keep-alive")
	w.Header().Set("X-Accel-Buffering", "no")
	w.Header().Set("X-Magic-Job-Id", job.id)
	w.WriteHeader(http.StatusOK)
	_ = rc.Flush()

	replay, ch, alreadyDone := job.subscribeSince(lastID)
	defer job.unsubscribe(ch)

	for _, ev := range replay {
		if err := writeSSEFrame(w, ev.Seq, ev.Payload); err != nil {
			return
		}
		_ = rc.Flush()
	}
	if alreadyDone {
		return
	}

	ticker := time.NewTicker(g.keepaliveInterval)
	defer ticker.Stop()

	for {
		select {
		case <-r.Context().Done():
			return
		case ev, ok := <-ch:
			if !ok {
				return
			}
			if err := writeSSEFrame(w, ev.Seq, ev.Payload); err != nil {
				return
			}
			_ = rc.Flush()
			if strings.Contains(ev.Payload, `"type":"done"`) || strings.Contains(ev.Payload, `"type": "done"`) {
				return
			}
		case <-ticker.C:
			if _, err := io.WriteString(w, ": keepalive\n\n"); err != nil {
				return
			}
			_ = rc.Flush()
		}
	}
}

func (g *Gateway) proxySSEWithKeepalive(w http.ResponseWriter, r *http.Request, fallbackJobID string, lastID int64) {
	rc := http.NewResponseController(w)
	_ = rc.SetWriteDeadline(time.Time{})

	upReq, err := http.NewRequestWithContext(r.Context(), r.Method, g.upstream.String()+r.URL.RequestURI(), r.Body)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadGateway)
		return
	}
	for k, vals := range r.Header {
		if strings.EqualFold(k, "Host") {
			continue
		}
		for _, v := range vals {
			upReq.Header.Add(k, v)
		}
	}
	if lastID > 0 {
		upReq.Header.Set("Last-Event-ID", strconv.FormatInt(lastID, 10))
	}

	upResp, err := g.httpClient.Do(upReq)
	if err != nil {
		http.Error(w, fmt.Sprintf("upstream connect failed: %v", err), http.StatusBadGateway)
		return
	}
	defer upResp.Body.Close()

	w.Header().Set("Content-Type", upResp.Header.Get("Content-Type"))
	if jid := upResp.Header.Get("X-Magic-Job-Id"); jid != "" {
		w.Header().Set("X-Magic-Job-Id", jid)
	} else if fallbackJobID != "" {
		w.Header().Set("X-Magic-Job-Id", fallbackJobID)
	}
	w.WriteHeader(upResp.StatusCode)
	_ = rc.Flush()

	job := g.getOrCreateJob(fallbackJobID)
	go g.pumpUpstreamSSE(upResp.Body, job)
	g.streamJobToClient(w, r, job, lastID)
}
