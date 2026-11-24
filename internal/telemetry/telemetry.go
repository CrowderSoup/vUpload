// Package telemetry sends vUpload's errors and request traces to GlitchTip
// (errors.crowder.cloud, Sentry SDK compatible), its CPU and allocation
// profiles to Pyroscope, and pings a GlitchTip heartbeat monitor when the
// sweeper runs.
//
// Each part is off unless its setting is there: SENTRY_DSN for GlitchTip,
// PYROSCOPE_SERVER and PYROSCOPE_PASSWORD for profiles, HEARTBEAT_SWEEP_URL
// for the heartbeat. Tests and local runs send nothing.
//
// Sent: a transaction per request, named by its route ("GET /v1/files/{id}"),
// with a span per database query and per storage call; errors behind a 500;
// a failed sweep. Never headers, bodies, keys or signed URLs: the SDK's
// request data is dropped before sending (scrub).
package telemetry

import (
	"context"
	"log/slog"
	"net/http"
	"os"
	"time"

	"github.com/getsentry/sentry-go"
	"github.com/grafana/pyroscope-go"
)

// Service is the name in GlitchTip and Pyroscope.
const Service = "vupload"

var tracing bool

// Start turns on what's configured. Call Flush before the process exits.
func Start(log *slog.Logger) {
	release := os.Getenv("SENTRY_RELEASE")
	environment := envOr("SENTRY_ENVIRONMENT", "production")
	if dsn := os.Getenv("SENTRY_DSN"); dsn != "" {
		err := sentry.Init(sentry.ClientOptions{
			Dsn:              dsn,
			Release:          release,
			Environment:      environment,
			ServerName:       Service,
			EnableTracing:    true,
			TracesSampleRate: 1.0,
			// Signed URLs and keys never leave: no request data at all.
			SendDefaultPII:        false,
			BeforeSend:            scrub,
			BeforeSendTransaction: scrub,
		})
		if err != nil {
			log.Error("glitchtip didn't start", "err", err)
		} else {
			tracing = true
		}
	}
	server, password := os.Getenv("PYROSCOPE_SERVER"), os.Getenv("PYROSCOPE_PASSWORD")
	if server != "" && password != "" {
		_, err := pyroscope.Start(pyroscope.Config{
			ApplicationName:   Service,
			ServerAddress:     server,
			BasicAuthUser:     envOr("PYROSCOPE_USER", "vsuite"),
			BasicAuthPassword: password,
			Tags: map[string]string{
				"component":   "web",
				"release":     envOr("SENTRY_RELEASE", "unknown"),
				"environment": environment,
			},
			ProfileTypes: []pyroscope.ProfileType{
				pyroscope.ProfileCPU,
				pyroscope.ProfileAllocObjects,
				pyroscope.ProfileAllocSpace,
				pyroscope.ProfileInuseObjects,
				pyroscope.ProfileInuseSpace,
				pyroscope.ProfileGoroutines,
			},
		})
		if err != nil {
			log.Error("pyroscope didn't start", "err", err)
		}
	}
}

// Flush sends what's queued, for a clean exit.
func Flush() {
	if tracing {
		sentry.Flush(2 * time.Second)
	}
}

func scrub(event *sentry.Event, _ *sentry.EventHint) *sentry.Event {
	event.Request = nil
	return event
}

func envOr(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

// Middleware wraps the router: a transaction per request named by the route
// it matches, and profile samples labelled with the same name. Health checks
// and paths no route matches aren't traced (the latter's profile samples
// share the label "unmatched").
func Middleware(mux *http.ServeMux, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, pattern := mux.Handler(r)
		if pattern == "" || pattern == "/" {
			pattern = "unmatched"
		}
		if r.URL.Path == "/healthz" {
			next.ServeHTTP(w, r)
			return
		}
		pyroscope.TagWrapper(r.Context(), pyroscope.Labels("endpoint", pattern), func(ctx context.Context) {
			if !tracing || pattern == "unmatched" {
				next.ServeHTTP(w, r.WithContext(ctx))
				return
			}
			hub := sentry.CurrentHub().Clone()
			ctx = sentry.SetHubOnContext(ctx, hub)
			txn := sentry.StartTransaction(ctx, pattern,
				sentry.WithOpName("http.server"),
				sentry.ContinueFromRequest(r),
				sentry.WithTransactionSource(sentry.SourceRoute),
			)
			defer txn.Finish()
			rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
			defer func() {
				if err := recover(); err != nil {
					hub.RecoverWithContext(txn.Context(), err)
					txn.Status = sentry.SpanStatusInternalError
					panic(err)
				}
			}()
			next.ServeHTTP(rec, r.WithContext(txn.Context()))
			txn.Status = sentry.HTTPtoSpanStatus(rec.status)
			txn.SetData("http.response.status_code", rec.status)
		})
	})
}

type statusRecorder struct {
	http.ResponseWriter
	status int
}

func (w *statusRecorder) WriteHeader(code int) {
	w.status = code
	w.ResponseWriter.WriteHeader(code)
}

// CaptureError reports err to GlitchTip with the request's trace, if on.
func CaptureError(ctx context.Context, err error) {
	if !tracing || err == nil {
		return
	}
	hub := sentry.GetHubFromContext(ctx)
	if hub == nil {
		hub = sentry.CurrentHub()
	}
	hub.CaptureException(err)
}

// Span times one step (a query, a storage call) inside the request's
// transaction. It does nothing outside one. Call the returned func when the
// step ends.
func Span(ctx context.Context, op, description string) (context.Context, func()) {
	if !tracing || sentry.TransactionFromContext(ctx) == nil {
		return ctx, func() {}
	}
	span := sentry.StartSpan(ctx, op, sentry.WithDescription(description))
	return span.Context(), span.Finish
}

// Heartbeat tells a GlitchTip heartbeat monitor its job ran. Failures are
// logged, never returned: a missed ping is what the monitor is for.
func Heartbeat(ctx context.Context, log *slog.Logger, url string) {
	if url == "" {
		return
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, nil)
	if err != nil {
		log.Warn("heartbeat ping failed", "err", err)
		return
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		log.Warn("heartbeat ping failed", "err", err)
		return
	}
	resp.Body.Close()
	if resp.StatusCode >= 300 {
		log.Warn("heartbeat ping failed", "status", resp.StatusCode)
	}
}
