// Package api is vUpload's HTTP interface. Every /v1 call authenticates an
// app with its bearer key, and an app only ever sees its own files.
package api

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"sync"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/jackc/pgx/v5"

	"git.crowdersoup.com/CrowderSoup/vupload/internal/blob"
	"git.crowdersoup.com/CrowderSoup/vupload/internal/db"
	"git.crowdersoup.com/CrowderSoup/vupload/internal/filetype"
	"git.crowdersoup.com/CrowderSoup/vupload/internal/telemetry"
)

const (
	UploadTTL   = 15 * time.Minute
	DownloadTTL = 5 * time.Minute
	PendingTTL  = 24 * time.Hour
	// A ZIP check reads at most this many 64 KiB blocks (4 MiB).
	maxCheckReads = 64
)

// Server handles requests.
type Server struct {
	DB   *db.DB
	Blob blob.Store
	Log  *slog.Logger
	// SweepHeartbeat is a GlitchTip heartbeat monitor's URL, pinged after
	// each sweep that succeeds. Empty: no ping.
	SweepHeartbeat string
}

// Handler returns the routes, wrapped in request logging and tracing.
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", s.healthz)
	mux.Handle("POST /v1/uploads", s.auth(s.createUpload))
	mux.Handle("GET /v1/files/{id}", s.auth(s.getFile))
	mux.Handle("POST /v1/files/{id}/complete", s.auth(s.complete))
	mux.Handle("GET /v1/files/{id}/url", s.auth(s.downloadURL))
	mux.Handle("DELETE /v1/files/{id}", s.auth(s.deleteFile))
	mux.Handle("GET /v1/owners/{owner}/usage", s.auth(s.usage))
	mux.Handle("DELETE /v1/owners/{owner}", s.auth(s.deleteOwner))
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		writeError(w, http.StatusNotFound, "not_found", "no such endpoint")
	})
	return s.logRequests(telemetry.Middleware(mux, mux))
}

type ctxKey struct{}

type appHandler func(w http.ResponseWriter, r *http.Request, app *db.App)

func (s *Server) auth(h appHandler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		key, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		if !ok || key == "" {
			writeError(w, http.StatusUnauthorized, "unauthorized", "missing app key")
			return
		}
		app, err := s.DB.AppByKey(r.Context(), key)
		if errors.Is(err, db.ErrNotFound) {
			writeError(w, http.StatusUnauthorized, "unauthorized", "unknown app key")
			return
		}
		if err != nil {
			s.internal(w, r, err)
			return
		}
		if rec, ok := r.Context().Value(ctxKey{}).(*logRecord); ok {
			rec.app = app.Name
		}
		h(w, r, app)
	})
}

func (s *Server) healthz(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
	defer cancel()
	if err := s.DB.Pool.Ping(ctx); err != nil {
		writeError(w, http.StatusServiceUnavailable, "unavailable", "database unreachable")
		return
	}
	writeJSON(w, http.StatusOK, map[string]string{"status": "ok"})
}

// --- uploads -----------------------------------------------------------------

type uploadRequest struct {
	Owner       string `json:"owner"`
	Filename    string `json:"filename"`
	ContentType string `json:"content_type"`
	Size        *int64 `json:"size"`
}

type uploadResponse struct {
	File          *db.File          `json:"file"`
	UploadURL     string            `json:"upload_url"`
	UploadMethod  string            `json:"upload_method"`
	UploadHeaders map[string]string `json:"upload_headers"`
	ExpiresAt     time.Time         `json:"expires_at"`
}

func (s *Server) createUpload(w http.ResponseWriter, r *http.Request, app *db.App) {
	var req uploadRequest
	if !readJSON(w, r, &req) {
		return
	}
	if !validOwner(req.Owner) {
		writeError(w, http.StatusBadRequest, "invalid_request", "owner must be 1–200 characters of A–Z a–z 0–9 : . _ @ -")
		return
	}
	filename := cleanFilename(req.Filename)
	if filename == "" {
		writeError(w, http.StatusBadRequest, "invalid_request", "filename is required")
		return
	}
	if req.Size == nil || *req.Size < 0 {
		writeError(w, http.StatusBadRequest, "invalid_request", "size is required and must be ≥ 0")
		return
	}
	size := *req.Size
	ctype := filetype.Normalize(req.ContentType)
	if !app.Allows(ctype) {
		writeError(w, http.StatusUnsupportedMediaType, "unsupported_type", fmt.Sprintf("%q is not an allowed type", ctype))
		return
	}
	if size > app.MaxFileBytes {
		writeError(w, http.StatusRequestEntityTooLarge, "file_too_large", fmt.Sprintf("files are limited to %d bytes", app.MaxFileBytes))
		return
	}
	f, err := s.DB.CreatePending(r.Context(), app, req.Owner, filename, ctype, size)
	if errors.Is(err, db.ErrQuotaExceeded) {
		writeError(w, http.StatusConflict, "quota_exceeded", fmt.Sprintf("this owner's storage is limited to %d bytes", app.MaxOwnerBytes))
		return
	}
	if err != nil {
		s.internal(w, r, err)
		return
	}
	u, err := s.Blob.PresignPut(r.Context(), f.Key(), ctype, size, UploadTTL)
	if err != nil {
		_ = s.DB.DeleteFileRow(context.WithoutCancel(r.Context()), f.ID)
		s.internal(w, r, err)
		return
	}
	writeJSON(w, http.StatusCreated, uploadResponse{
		File:          f,
		UploadURL:     u,
		UploadMethod:  http.MethodPut,
		UploadHeaders: map[string]string{"Content-Type": ctype},
		ExpiresAt:     f.CreatedAt.Add(UploadTTL),
	})
}

func (s *Server) getFile(w http.ResponseWriter, r *http.Request, app *db.App) {
	f, ok := s.lookup(w, r, app)
	if ok {
		writeJSON(w, http.StatusOK, f)
	}
}

// complete is the real guarantee: the object exists, is exactly the declared
// size and type, and its bytes are that type. Anything else is deleted.
func (s *Server) complete(w http.ResponseWriter, r *http.Request, app *db.App) {
	id, ok := fileID(w, r)
	if !ok {
		return
	}
	ctx := r.Context()
	var (
		result   *db.File
		rejected error
		missing  bool
	)
	err := pgx.BeginFunc(ctx, s.DB.Pool, func(tx pgx.Tx) error {
		f, err := db.LockFile(ctx, tx, app, id)
		if err != nil {
			return err
		}
		result = f
		if f.Status == "ready" {
			return nil // idempotent: a retried complete succeeds
		}
		obj, err := s.Blob.Head(ctx, f.Key())
		if errors.Is(err, blob.ErrNotFound) {
			missing = true
			return nil
		}
		if err != nil {
			return err
		}
		switch {
		case obj.Size != f.Size:
			rejected = fmt.Errorf("uploaded %d bytes, declared %d", obj.Size, f.Size)
		case filetype.Normalize(obj.ContentType) != f.ContentType:
			rejected = fmt.Errorf("uploaded as %q, declared %q", obj.ContentType, f.ContentType)
		default:
			ra := blob.NewReaderAt(ctx, s.Blob, f.Key(), obj.Size, maxCheckReads)
			if err := filetype.Check(f.ContentType, ra, obj.Size); err != nil {
				if !errors.Is(err, filetype.ErrMismatch) && !errors.Is(err, blob.ErrTooManyReads) {
					return err
				}
				rejected = err
			}
		}
		if rejected != nil {
			if err := s.Blob.Delete(ctx, f.Key()); err != nil {
				return err
			}
			return db.DeleteFileTx(ctx, tx, f.ID)
		}
		return db.MarkReady(ctx, tx, f)
	})
	switch {
	case errors.Is(err, db.ErrNotFound):
		writeError(w, http.StatusNotFound, "not_found", "no such file")
	case err != nil:
		s.internal(w, r, err)
	case missing:
		writeError(w, http.StatusConflict, "upload_missing", "nothing has been uploaded to this file yet")
	case rejected != nil:
		s.Log.Info("upload rejected", "app", app.Name, "file", id, "reason", rejected.Error())
		writeError(w, http.StatusUnprocessableEntity, "upload_rejected", "the upload was deleted: "+rejected.Error())
	default:
		writeJSON(w, http.StatusOK, result)
	}
}

// --- downloads ---------------------------------------------------------------

type urlResponse struct {
	URL         string    `json:"url"`
	Disposition string    `json:"disposition"`
	ExpiresAt   time.Time `json:"expires_at"`
}

func (s *Server) downloadURL(w http.ResponseWriter, r *http.Request, app *db.App) {
	f, ok := s.lookup(w, r, app)
	if !ok {
		return
	}
	if f.Status != "ready" {
		writeError(w, http.StatusConflict, "not_ready", "the upload hasn't been completed")
		return
	}
	disposition := "attachment"
	if r.URL.Query().Get("disposition") == "inline" && filetype.Inline(f.ContentType) {
		disposition = "inline"
	}
	ctype := f.ContentType
	if filetype.IsText(ctype) {
		ctype += "; charset=utf-8"
	}
	u, err := s.Blob.PresignGet(r.Context(), f.Key(), DownloadTTL, ctype, contentDisposition(disposition, f.Filename))
	if err != nil {
		s.internal(w, r, err)
		return
	}
	writeJSON(w, http.StatusOK, urlResponse{URL: u, Disposition: disposition, ExpiresAt: time.Now().Add(DownloadTTL).UTC()})
}

// --- deletes and usage -------------------------------------------------------

func (s *Server) deleteFile(w http.ResponseWriter, r *http.Request, app *db.App) {
	f, ok := s.lookup(w, r, app)
	if !ok {
		return
	}
	if err := s.Remove(r.Context(), f); err != nil {
		s.internal(w, r, err)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

func (s *Server) usage(w http.ResponseWriter, r *http.Request, app *db.App) {
	owner := r.PathValue("owner")
	if !validOwner(owner) {
		writeError(w, http.StatusBadRequest, "invalid_request", "invalid owner")
		return
	}
	u, err := s.DB.Usage(r.Context(), app, owner)
	if err != nil {
		s.internal(w, r, err)
		return
	}
	writeJSON(w, http.StatusOK, u)
}

// deleteOwner removes everything an owner has in the calling app. Safe to
// retry: it works through what's left.
func (s *Server) deleteOwner(w http.ResponseWriter, r *http.Request, app *db.App) {
	owner := r.PathValue("owner")
	if !validOwner(owner) {
		writeError(w, http.StatusBadRequest, "invalid_request", "invalid owner")
		return
	}
	deleted := 0
	for {
		files, err := s.DB.OwnerFiles(r.Context(), app, owner, 200)
		if err != nil {
			s.internal(w, r, err)
			return
		}
		if len(files) == 0 {
			break
		}
		n, err := s.RemoveAll(r.Context(), files)
		deleted += n
		if err != nil {
			s.internal(w, r, err)
			return
		}
	}
	s.Log.Info("owner deleted", "app", app.Name, "owner", owner, "files", deleted)
	writeJSON(w, http.StatusOK, map[string]int{"deleted": deleted})
}

// Remove deletes the object, then the row. If the object delete fails the
// row stays, so the delete can be retried and nothing is orphaned.
func (s *Server) Remove(ctx context.Context, f *db.File) error {
	if err := s.Blob.Delete(ctx, f.Key()); err != nil {
		return err
	}
	return s.DB.DeleteFileRow(ctx, f.ID)
}

// RemoveAll removes files eight at a time and reports how many went.
func (s *Server) RemoveAll(ctx context.Context, files []*db.File) (int, error) {
	var (
		wg       sync.WaitGroup
		mu       sync.Mutex
		n        int
		firstErr error
		sem      = make(chan struct{}, 8)
	)
	for _, f := range files {
		wg.Add(1)
		sem <- struct{}{}
		go func() {
			defer wg.Done()
			defer func() { <-sem }()
			err := s.Remove(ctx, f)
			mu.Lock()
			defer mu.Unlock()
			if err != nil {
				if firstErr == nil {
					firstErr = err
				}
				return
			}
			n++
		}()
	}
	wg.Wait()
	return n, firstErr
}

// Sweep removes pending uploads older than PendingTTL: abandoned uploads
// that still reserve space. Spaces has no event notifications, so this is how
// they're found. Returns how many it removed.
func (s *Server) Sweep(ctx context.Context) (int, error) {
	total := 0
	for {
		files, err := s.DB.StalePending(ctx, time.Now().Add(-PendingTTL), 200)
		if err != nil || len(files) == 0 {
			return total, err
		}
		n, err := s.RemoveAll(ctx, files)
		total += n
		if err != nil {
			return total, err
		}
	}
}

// RunSweeper sweeps now and then every interval until ctx ends.
func (s *Server) RunSweeper(ctx context.Context, every time.Duration) {
	for {
		n, err := s.Sweep(ctx)
		if err != nil && ctx.Err() == nil {
			s.Log.Error("sweep failed", "err", err, "removed", n)
			telemetry.CaptureError(ctx, err)
		} else if err == nil {
			if n > 0 {
				s.Log.Info("swept abandoned uploads", "removed", n)
			}
			telemetry.Heartbeat(ctx, s.Log, s.SweepHeartbeat)
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(every):
		}
	}
}

// --- helpers -----------------------------------------------------------------

var (
	ownerRe = regexp.MustCompile(`^[A-Za-z0-9:._@-]{1,200}$`)
	uuidRe  = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
)

func validOwner(o string) bool { return ownerRe.MatchString(o) }

func fileID(w http.ResponseWriter, r *http.Request) (string, bool) {
	id := strings.ToLower(r.PathValue("id"))
	if !uuidRe.MatchString(id) {
		writeError(w, http.StatusNotFound, "not_found", "no such file")
		return "", false
	}
	return id, true
}

func (s *Server) lookup(w http.ResponseWriter, r *http.Request, app *db.App) (*db.File, bool) {
	id, ok := fileID(w, r)
	if !ok {
		return nil, false
	}
	f, err := s.DB.GetFile(r.Context(), app, id)
	if errors.Is(err, db.ErrNotFound) {
		writeError(w, http.StatusNotFound, "not_found", "no such file")
		return nil, false
	}
	if err != nil {
		s.internal(w, r, err)
		return nil, false
	}
	return f, true
}

// cleanFilename keeps a display name safe to show and to put in a header:
// no control characters or path separators, at most 255 characters.
func cleanFilename(name string) string {
	var b strings.Builder
	for _, r := range strings.TrimSpace(name) {
		switch {
		case r == utf8.RuneError, unicode.IsControl(r), r == ' ', r == ' ':
			continue
		case r == '/' || r == '\\':
			b.WriteRune('_')
		default:
			b.WriteRune(r)
		}
	}
	out := strings.TrimSpace(b.String())
	if utf8.RuneCountInString(out) > 255 {
		out = string([]rune(out)[:255])
	}
	if out == "." || out == ".." {
		return ""
	}
	return out
}

// contentDisposition builds an RFC 6266 header with an ASCII fallback and
// the UTF-8 name.
func contentDisposition(kind, filename string) string {
	var ascii strings.Builder
	for _, r := range filename {
		if r < 0x20 || r > 0x7e || r == '"' || r == '\\' || r == '%' || r == ';' {
			ascii.WriteRune('_')
		} else {
			ascii.WriteRune(r)
		}
	}
	return fmt.Sprintf(`%s; filename="%s"; filename*=UTF-8''%s`, kind, ascii.String(), url.PathEscape(filename))
}

const maxJSONBody = 16 << 10

func readJSON(w http.ResponseWriter, r *http.Request, v any) bool {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxJSONBody))
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_request", "invalid JSON body: "+err.Error())
		return false
	}
	return true
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

type apiError struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func writeError(w http.ResponseWriter, status int, code, msg string) {
	writeJSON(w, status, map[string]apiError{"error": {Code: code, Message: msg}})
}

func (s *Server) internal(w http.ResponseWriter, r *http.Request, err error) {
	s.Log.Error("request failed", "method", r.Method, "path", r.URL.Path, "err", err)
	telemetry.CaptureError(r.Context(), err)
	writeError(w, http.StatusInternalServerError, "internal", "internal error")
}

type logRecord struct {
	status int
	app    string
}

type statusWriter struct {
	http.ResponseWriter
	rec *logRecord
}

func (w *statusWriter) WriteHeader(code int) {
	w.rec.status = code
	w.ResponseWriter.WriteHeader(code)
}

// logRequests logs method, path, status, app and duration. Never headers or
// bodies: they hold keys and signed URLs.
func (s *Server) logRequests(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		rec := &logRecord{status: http.StatusOK}
		next.ServeHTTP(&statusWriter{w, rec}, r.WithContext(context.WithValue(r.Context(), ctxKey{}, rec)))
		if r.URL.Path == "/healthz" && rec.status == http.StatusOK {
			return
		}
		s.Log.Info("request", "method", r.Method, "path", r.URL.Path, "status", rec.status,
			"app", rec.app, "ms", time.Since(start).Milliseconds())
	})
}
