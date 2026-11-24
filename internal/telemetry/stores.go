package telemetry

import (
	"context"
	"time"

	"github.com/jackc/pgx/v5"

	"git.crowdersoup.com/CrowderSoup/vupload/internal/blob"
)

// QueryTracer makes a "db.sql.query" span per query (pgx's ConnConfig.Tracer).
// The span carries the SQL text, which is parameterized: never values.
type QueryTracer struct{}

type spanEnd struct{}

func (QueryTracer) TraceQueryStart(ctx context.Context, _ *pgx.Conn, data pgx.TraceQueryStartData) context.Context {
	ctx, end := Span(ctx, "db.sql.query", data.SQL)
	return context.WithValue(ctx, spanEnd{}, end)
}

func (QueryTracer) TraceQueryEnd(ctx context.Context, _ *pgx.Conn, _ pgx.TraceQueryEndData) {
	if end, ok := ctx.Value(spanEnd{}).(func()); ok {
		end()
	}
}

// Store wraps a blob.Store with a span per call ("blob.<call>"). The span
// names the call only: object keys are file ids, and URLs are signed.
func Store(s blob.Store) blob.Store { return tracedStore{s} }

type tracedStore struct{ next blob.Store }

func (t tracedStore) PresignPut(ctx context.Context, key, contentType string, size int64, ttl time.Duration) (string, error) {
	ctx, end := Span(ctx, "blob.presign", "PresignPut")
	defer end()
	return t.next.PresignPut(ctx, key, contentType, size, ttl)
}

func (t tracedStore) PresignGet(ctx context.Context, key string, ttl time.Duration, contentType, disposition string) (string, error) {
	ctx, end := Span(ctx, "blob.presign", "PresignGet")
	defer end()
	return t.next.PresignGet(ctx, key, ttl, contentType, disposition)
}

func (t tracedStore) Head(ctx context.Context, key string) (blob.Object, error) {
	ctx, end := Span(ctx, "http.client", "blob Head")
	defer end()
	return t.next.Head(ctx, key)
}

func (t tracedStore) ReadRange(ctx context.Context, key string, off, n int64) ([]byte, error) {
	ctx, end := Span(ctx, "http.client", "blob ReadRange")
	defer end()
	return t.next.ReadRange(ctx, key, off, n)
}

func (t tracedStore) Delete(ctx context.Context, key string) error {
	ctx, end := Span(ctx, "http.client", "blob Delete")
	defer end()
	return t.next.Delete(ctx, key)
}
