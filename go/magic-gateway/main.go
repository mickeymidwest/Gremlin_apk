package main

import (
	"flag"
	"log"
	"net/http"
	"os"
	"time"
)

func envOr(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}

func main() {
	listenAddr := flag.String("listen", envOr("MAGIC_GATEWAY_LISTEN", ":8766"), "HTTP listen address")
	upstreamURL := flag.String("upstream", envOr("MAGIC_GATEWAY_UPSTREAM", "http://127.0.0.1:8765"), "Upstream magic_core server URL")
	keepaliveSec := flag.Int("keepalive-sec", 10, "SSE keepalive interval in seconds")
	ringCap := flag.Int("ring-cap", 2048, "Per-job SSE event ring buffer capacity")
	flag.Parse()

	gw, err := NewGateway(*upstreamURL, time.Duration(*keepaliveSec)*time.Second, *ringCap)
	if err != nil {
		log.Fatalf("magic-gateway init failed: %v", err)
	}

	srv := &http.Server{
		Addr:              *listenAddr,
		Handler:           gw,
		ReadHeaderTimeout: 15 * time.Second,
		WriteTimeout:      0, // cleared per-stream via ResponseController as well
		IdleTimeout:       120 * time.Second,
	}
	log.Printf("magic-gateway listening on %s -> upstream %s (keepalive=%ds)", *listenAddr, *upstreamURL, *keepaliveSec)
	if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Fatalf("magic-gateway error: %v", err)
	}
}
