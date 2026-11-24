package telemetry

import (
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/getsentry/sentry-go"
)

func startWithMock(t *testing.T) *sentry.MockTransport {
	t.Helper()
	transport := &sentry.MockTransport{}
	if err := sentry.Init(sentry.ClientOptions{
		Dsn:                   "https://key@errors.example.test/1",
		Transport:             transport,
		EnableTracing:         true,
		TracesSampleRate:      1.0,
		BeforeSend:            scrub,
		BeforeSendTransaction: scrub,
	}); err != nil {
		t.Fatal(err)
	}
	tracing = true
	t.Cleanup(func() {
		tracing = false
		_ = sentry.Init(sentry.ClientOptions{})
	})
	return transport
}

func routes() *http.ServeMux {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {})
	mux.HandleFunc("GET /v1/files/{id}", func(w http.ResponseWriter, r *http.Request) {
		_, end := Span(r.Context(), "db.sql.query", "select 1")
		end()
		CaptureError(r.Context(), errors.New("broke"))
		w.WriteHeader(http.StatusInternalServerError)
	})
	return mux
}

func TestRequestsAreTracedByRouteWithoutRequestData(t *testing.T) {
	transport := startWithMock(t)
	mux := routes()
	h := Middleware(mux, mux)
	for _, path := range []string{"/v1/files/abc123?sig=secret", "/healthz", "/backup.zip"} {
		req := httptest.NewRequest(http.MethodGet, path, nil)
		req.Header.Set("Authorization", "Bearer app-key")
		h.ServeHTTP(httptest.NewRecorder(), req)
	}
	sentry.Flush(time.Second)

	var names []string
	var errs int
	for _, e := range transport.Events() {
		if e.Request != nil {
			t.Errorf("request data was sent: %+v", e.Request)
		}
		switch e.Type {
		case "transaction":
			names = append(names, e.Transaction)
			if e.Transaction == "GET /v1/files/{id}" && len(e.Spans) != 1 {
				t.Errorf("want the query span, got %d spans", len(e.Spans))
			}
		default:
			errs++
		}
	}
	if len(names) != 1 || names[0] != "GET /v1/files/{id}" {
		t.Errorf("transactions = %v, want only the route (no health check, no unmatched path)", names)
	}
	if errs != 1 {
		t.Errorf("want the one error, got %d", errs)
	}
}

func TestHeartbeatPingsAndNeverFails(t *testing.T) {
	var pings atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			pings.Add(1)
		}
	}))
	defer srv.Close()
	log := slog.New(slog.NewTextHandler(io.Discard, nil))
	Heartbeat(t.Context(), log, srv.URL)
	Heartbeat(t.Context(), log, "")                    // off
	Heartbeat(t.Context(), log, "http://127.0.0.1:1/") // down: logged only
	if pings.Load() != 1 {
		t.Errorf("pings = %d, want 1", pings.Load())
	}
}
