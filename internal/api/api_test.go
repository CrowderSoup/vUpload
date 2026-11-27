package api

import (
	"archive/zip"
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"strings"
	"sync"
	"testing"

	"git.crowdersoup.com/CrowderSoup/vupload/internal/blob"
	"git.crowdersoup.com/CrowderSoup/vupload/internal/db"
	"git.crowdersoup.com/CrowderSoup/vupload/internal/filetype"
)

// The tests need Postgres: DATABASE_URL=postgres://postgres:postgres@localhost:55432/vupload?sslmode=disable
// Each test starts from an empty schema.

type env struct {
	t     *testing.T
	srv   *Server
	h     http.Handler
	mem   *blob.Memory
	key   string // app "vtodo"
	other string // app "vother"
	vtodo *db.App
}

var png = append([]byte("\x89PNG\r\n\x1a\n"), bytes.Repeat([]byte{1}, 92)...) // 100 bytes

func setup(t *testing.T) *env {
	t.Helper()
	url := os.Getenv("DATABASE_URL")
	if url == "" {
		t.Skip("DATABASE_URL not set")
	}
	ctx := context.Background()
	d, err := db.Open(ctx, url, db.Options{})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(d.Close)
	if _, err := d.Pool.Exec(ctx, `DROP SCHEMA public CASCADE; CREATE SCHEMA public`); err != nil {
		t.Fatal(err)
	}
	if err := d.Migrate(ctx); err != nil {
		t.Fatal(err)
	}
	vtodo, key, err := d.CreateApp(ctx, db.App{Name: "vtodo", MaxFileBytes: 1000, MaxOwnerBytes: 1000, AllowedTypes: filetype.Known})
	if err != nil {
		t.Fatal(err)
	}
	_, other, err := d.CreateApp(ctx, db.App{Name: "vother", MaxFileBytes: 1000, MaxOwnerBytes: 5000, AllowedTypes: []string{"image/png"}})
	if err != nil {
		t.Fatal(err)
	}
	mem := blob.NewMemory()
	s := &Server{DB: d, Blob: mem, Log: slog.New(slog.NewTextHandler(io.Discard, nil))}
	return &env{t: t, srv: s, h: s.Handler(), mem: mem, key: key, other: other, vtodo: vtodo}
}

type resp struct {
	status int
	body   map[string]any
}

func (r resp) errCode() string {
	if e, ok := r.body["error"].(map[string]any); ok {
		return e["code"].(string)
	}
	return ""
}

func (e *env) do(key, method, path string, body any) resp {
	e.t.Helper()
	var rd io.Reader
	if body != nil {
		b, _ := json.Marshal(body)
		rd = bytes.NewReader(b)
	}
	req := httptest.NewRequest(method, path, rd)
	if key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	rec := httptest.NewRecorder()
	e.h.ServeHTTP(rec, req)
	out := resp{status: rec.Code}
	if rec.Body.Len() > 0 {
		if err := json.Unmarshal(rec.Body.Bytes(), &out.body); err != nil {
			e.t.Fatalf("%s %s: non-JSON response %q", method, path, rec.Body.String())
		}
	}
	return out
}

// upload declares a file and returns its id and object key.
func (e *env) upload(key, owner, ctype string, size int) (string, string) {
	e.t.Helper()
	r := e.do(key, "POST", "/v1/uploads", map[string]any{"owner": owner, "filename": "f", "content_type": ctype, "size": size})
	if r.status != http.StatusCreated {
		e.t.Fatalf("upload: %d %v", r.status, r.body)
	}
	id := r.body["file"].(map[string]any)["id"].(string)
	app := "vtodo"
	if key == e.other {
		app = "vother"
	}
	return id, app + "/" + id
}

func TestHappyPath(t *testing.T) {
	e := setup(t)
	r := e.do(e.key, "POST", "/v1/uploads", map[string]any{
		"owner": "workspace:12", "filename": "  ../cat\x00 photo.png ", "content_type": "Image/PNG", "size": len(png),
	})
	if r.status != http.StatusCreated {
		t.Fatalf("%d %v", r.status, r.body)
	}
	file := r.body["file"].(map[string]any)
	id := file["id"].(string)
	if file["status"] != "pending" || file["content_type"] != "image/png" || file["filename"] != ".._cat photo.png" {
		t.Fatalf("file: %v", file)
	}
	if r.body["upload_method"] != "PUT" || r.body["upload_headers"].(map[string]any)["Content-Type"] != "image/png" {
		t.Fatalf("upload: %v", r.body)
	}
	u := r.body["upload_url"].(string)
	if !strings.Contains(u, "/vtodo/"+id+"?") || !strings.Contains(u, "size=100") || !strings.Contains(u, "ttl=900") {
		t.Fatalf("upload url %s", u)
	}

	// Not uploaded yet: complete says so and keeps the file pending.
	if r := e.do(e.key, "POST", "/v1/files/"+id+"/complete", nil); r.status != http.StatusConflict || r.errCode() != "upload_missing" {
		t.Fatalf("early complete: %d %v", r.status, r.body)
	}
	if r := e.do(e.key, "GET", "/v1/files/"+id+"/url", nil); r.status != http.StatusConflict || r.errCode() != "not_ready" {
		t.Fatalf("url before ready: %d %v", r.status, r.body)
	}

	e.mem.Put("vtodo/"+id, "image/png", png)
	r = e.do(e.key, "POST", "/v1/files/"+id+"/complete", nil)
	if r.status != http.StatusOK || r.body["status"] != "ready" || r.body["completed_at"] == nil {
		t.Fatalf("complete: %d %v", r.status, r.body)
	}
	// Retrying complete is fine.
	if r := e.do(e.key, "POST", "/v1/files/"+id+"/complete", nil); r.status != http.StatusOK {
		t.Fatalf("second complete: %d", r.status)
	}

	r = e.do(e.key, "GET", "/v1/files/"+id+"/url?disposition=inline", nil)
	if r.status != http.StatusOK || r.body["disposition"] != "inline" {
		t.Fatalf("url: %d %v", r.status, r.body)
	}
	dl, _ := url.Parse(r.body["url"].(string))
	if dl.Query().Get("ttl") != "300" || !strings.HasPrefix(dl.Query().Get("disposition"), `inline; filename=".._cat photo.png"`) {
		t.Fatalf("download url %s", dl)
	}
	// Default is attachment.
	if r := e.do(e.key, "GET", "/v1/files/"+id+"/url", nil); r.body["disposition"] != "attachment" {
		t.Fatalf("default disposition %v", r.body)
	}

	if r := e.do(e.key, "GET", "/v1/files/"+id, nil); r.status != 200 || r.body["size"].(float64) != 100 {
		t.Fatalf("get: %v", r.body)
	}
	if r := e.do(e.key, "DELETE", "/v1/files/"+id, nil); r.status != http.StatusNoContent {
		t.Fatalf("delete: %d", r.status)
	}
	if e.mem.Has("vtodo/" + id) {
		t.Fatal("object survived delete")
	}
	if r := e.do(e.key, "GET", "/v1/files/"+id, nil); r.status != http.StatusNotFound {
		t.Fatalf("after delete: %d", r.status)
	}
}

func TestAuth(t *testing.T) {
	e := setup(t)
	for _, key := range []string{"", "nope", e.key + "x"} {
		if r := e.do(key, "POST", "/v1/uploads", map[string]any{}); r.status != http.StatusUnauthorized {
			t.Fatalf("key %q: %d", key, r.status)
		}
	}
	if r := e.do("", "GET", "/healthz", nil); r.status != 200 {
		t.Fatalf("healthz %d", r.status)
	}
	if r := e.do(e.key, "GET", "/nope", nil); r.status != 404 || r.errCode() != "not_found" {
		t.Fatalf("unknown route %d %v", r.status, r.body)
	}
}

func TestValidation(t *testing.T) {
	e := setup(t)
	base := func() map[string]any {
		return map[string]any{"owner": "workspace:1", "filename": "a.png", "content_type": "image/png", "size": 10}
	}
	cases := []struct {
		name   string
		change func(map[string]any)
		status int
		code   string
	}{
		{"owner with slash", func(m map[string]any) { m["owner"] = "a/b" }, 400, "invalid_request"},
		{"empty owner", func(m map[string]any) { m["owner"] = "" }, 400, "invalid_request"},
		{"long owner", func(m map[string]any) { m["owner"] = strings.Repeat("a", 201) }, 400, "invalid_request"},
		{"empty filename", func(m map[string]any) { m["filename"] = " \x01 " }, 400, "invalid_request"},
		{"dotdot filename", func(m map[string]any) { m["filename"] = ".." }, 400, "invalid_request"},
		{"no size", func(m map[string]any) { delete(m, "size") }, 400, "invalid_request"},
		{"negative size", func(m map[string]any) { m["size"] = -1 }, 400, "invalid_request"},
		{"unknown field", func(m map[string]any) { m["key"] = "x" }, 400, "invalid_request"},
		{"svg", func(m map[string]any) { m["content_type"] = "image/svg+xml" }, 415, "unsupported_type"},
		{"zip", func(m map[string]any) { m["content_type"] = "application/zip" }, 415, "unsupported_type"},
		{"html", func(m map[string]any) { m["content_type"] = "text/html" }, 415, "unsupported_type"},
		{"too large", func(m map[string]any) { m["size"] = 1001 }, 413, "file_too_large"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			m := base()
			c.change(m)
			r := e.do(e.key, "POST", "/v1/uploads", m)
			if r.status != c.status || r.errCode() != c.code {
				t.Fatalf("%d %v", r.status, r.body)
			}
		})
	}
	if r := e.do(e.key, "GET", "/v1/files/not-a-uuid", nil); r.status != 404 {
		t.Fatalf("bad id: %d", r.status)
	}
	// Per-app allowlist: vother only takes png.
	m := base()
	m["content_type"] = "application/pdf"
	if r := e.do(e.other, "POST", "/v1/uploads", m); r.status != 415 {
		t.Fatalf("vother pdf: %d", r.status)
	}
}

func TestQuotaCountsPendingAndFreesOnDelete(t *testing.T) {
	e := setup(t)
	id, _ := e.upload(e.key, "workspace:1", "image/png", 600)
	r := e.do(e.key, "POST", "/v1/uploads", map[string]any{"owner": "workspace:1", "filename": "b", "content_type": "image/png", "size": 401})
	if r.status != http.StatusConflict || r.errCode() != "quota_exceeded" {
		t.Fatalf("over quota: %d %v", r.status, r.body)
	}
	// Exactly at the limit is fine; another owner is unaffected.
	e.upload(e.key, "workspace:1", "image/png", 400)
	e.upload(e.key, "workspace:2", "image/png", 1000)

	u := e.do(e.key, "GET", "/v1/owners/workspace:1/usage", nil)
	if u.body["bytes"].(float64) != 1000 || u.body["files"].(float64) != 0 || u.body["limit_bytes"].(float64) != 1000 {
		t.Fatalf("usage %v", u.body)
	}
	e.do(e.key, "DELETE", "/v1/files/"+id, nil)
	e.upload(e.key, "workspace:1", "image/png", 600)
}

func TestQuotaUnderConcurrency(t *testing.T) {
	e := setup(t)
	var wg sync.WaitGroup
	var mu sync.Mutex
	ok := 0
	for range 25 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			req := httptest.NewRequest("POST", "/v1/uploads", strings.NewReader(`{"owner":"workspace:9","filename":"x","content_type":"image/png","size":100}`))
			req.Header.Set("Authorization", "Bearer "+e.key)
			rec := httptest.NewRecorder()
			e.h.ServeHTTP(rec, req)
			if rec.Code == http.StatusCreated {
				mu.Lock()
				ok++
				mu.Unlock()
			}
		}()
	}
	wg.Wait()
	if ok != 10 {
		t.Fatalf("%d uploads fit in a 1000-byte limit at 100 bytes each, want 10", ok)
	}
}

func docx(macro bool) []byte {
	var buf bytes.Buffer
	w := zip.NewWriter(&buf)
	files := map[string]string{
		"[Content_Types].xml": `<Types><Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>`,
		"word/document.xml":   "<w:document/>",
	}
	if macro {
		files["word/vbaProject.bin"] = "x"
	}
	for n, c := range files {
		f, _ := w.Create(n)
		f.Write([]byte(c))
	}
	w.Close()
	return buf.Bytes()
}

func TestCompleteRejectsAndDeletes(t *testing.T) {
	const docxType = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
	good := docx(false)
	macro := docx(true)
	cases := []struct {
		name      string
		declared  string
		size      int
		putType   string
		data      []byte
		wantReady bool
	}{
		{"wrong size", "image/png", 99, "image/png", png, false},
		{"wrong stored type", "image/png", 100, "image/jpeg", png, false},
		{"bytes aren't the type", "application/pdf", 100, "application/pdf", png, false},
		{"docx", docxType, len(good), docxType, good, true},
		{"macro docx", docxType, len(macro), docxType, macro, false},
		{"stored type with params", "text/plain", 5, "text/plain; charset=utf-8", []byte("hello"), true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			e := setup(t)
			id, key := e.upload(e.key, "workspace:1", c.declared, c.size)
			e.mem.Put(key, c.putType, c.data)
			r := e.do(e.key, "POST", "/v1/files/"+id+"/complete", nil)
			if c.wantReady {
				if r.status != 200 {
					t.Fatalf("%d %v", r.status, r.body)
				}
				return
			}
			if r.status != http.StatusUnprocessableEntity || r.errCode() != "upload_rejected" {
				t.Fatalf("%d %v", r.status, r.body)
			}
			if e.mem.Has(key) {
				t.Fatal("rejected object was kept")
			}
			if r := e.do(e.key, "GET", "/v1/files/"+id, nil); r.status != 404 {
				t.Fatalf("rejected row was kept: %d", r.status)
			}
		})
	}
}

func TestDownloadDisposition(t *testing.T) {
	e := setup(t)
	ready := func(ctype string, data []byte) string {
		id, key := e.upload(e.key, "o", ctype, len(data))
		e.mem.Put(key, ctype, data)
		if r := e.do(e.key, "POST", "/v1/files/"+id+"/complete", nil); r.status != 200 {
			t.Fatalf("complete %s: %v", ctype, r.body)
		}
		return id
	}
	pdf := ready("application/pdf", []byte("%PDF-1.7 xx"))
	txt := ready("text/plain", []byte("hi"))
	for _, id := range []string{pdf, txt} {
		r := e.do(e.key, "GET", "/v1/files/"+id+"/url?disposition=inline", nil)
		if r.body["disposition"] != "attachment" {
			t.Fatalf("non-image served inline: %v", r.body)
		}
	}
	r := e.do(e.key, "GET", "/v1/files/"+txt+"/url", nil)
	u, _ := url.Parse(r.body["url"].(string))
	if u.Query().Get("type") != "text/plain; charset=utf-8" {
		t.Fatalf("text type %q", u.Query().Get("type"))
	}
}

func TestCrossAppIsolation(t *testing.T) {
	e := setup(t)
	id, key := e.upload(e.key, "workspace:1", "image/png", 100)
	e.mem.Put(key, "image/png", png)
	for _, c := range []struct{ method, path string }{
		{"GET", "/v1/files/" + id},
		{"POST", "/v1/files/" + id + "/complete"},
		{"GET", "/v1/files/" + id + "/url"},
		{"DELETE", "/v1/files/" + id},
	} {
		if r := e.do(e.other, c.method, c.path, nil); r.status != http.StatusNotFound {
			t.Fatalf("other app %s %s: %d", c.method, c.path, r.status)
		}
	}
	// Same owner string in another app is a different owner.
	if r := e.do(e.other, "DELETE", "/v1/owners/workspace:1", nil); r.body["deleted"].(float64) != 0 {
		t.Fatalf("other app deleted %v", r.body)
	}
	if !e.mem.Has(key) {
		t.Fatal("other app's owner delete removed the object")
	}
	if r := e.do(e.key, "POST", "/v1/files/"+id+"/complete", nil); r.status != 200 {
		t.Fatalf("owner app complete: %d", r.status)
	}
}

func TestOwnerDelete(t *testing.T) {
	e := setup(t)
	var keys []string
	for i := range 5 {
		id, key := e.upload(e.key, "workspace:7", "image/png", 100)
		keys = append(keys, key)
		if i%2 == 0 { // mix ready and pending
			e.mem.Put(key, "image/png", png)
			e.do(e.key, "POST", "/v1/files/"+id+"/complete", nil)
		}
	}
	_, keep := e.upload(e.key, "workspace:8", "image/png", 100)
	e.mem.Put(keep, "image/png", png)

	r := e.do(e.key, "DELETE", "/v1/owners/workspace:7", nil)
	if r.status != 200 || r.body["deleted"].(float64) != 5 {
		t.Fatalf("%d %v", r.status, r.body)
	}
	for _, k := range keys {
		if e.mem.Has(k) {
			t.Fatalf("%s survived", k)
		}
	}
	if !e.mem.Has(keep) {
		t.Fatal("another owner's file was deleted")
	}
	if r := e.do(e.key, "DELETE", "/v1/owners/workspace:7", nil); r.body["deleted"].(float64) != 0 {
		t.Fatalf("repeat: %v", r.body)
	}
	if u := e.do(e.key, "GET", "/v1/owners/workspace:7/usage", nil); u.body["bytes"].(float64) != 0 {
		t.Fatalf("usage after delete %v", u.body)
	}
}

func TestSweep(t *testing.T) {
	e := setup(t)
	ctx := context.Background()
	stale, staleKey := e.upload(e.key, "o", "image/png", 100)
	e.mem.Put(staleKey, "image/png", png) // uploaded, never completed
	fresh, _ := e.upload(e.key, "o", "image/png", 100)
	done, doneKey := e.upload(e.key, "o", "image/png", 100)
	e.mem.Put(doneKey, "image/png", png)
	e.do(e.key, "POST", "/v1/files/"+done+"/complete", nil)
	if _, err := e.srv.DB.Pool.Exec(ctx, `UPDATE files SET created_at = now() - interval '25 hours' WHERE id IN ($1::uuid, $2::uuid)`, stale, done); err != nil {
		t.Fatal(err)
	}
	n, err := e.srv.Sweep(ctx)
	if err != nil || n != 1 {
		t.Fatalf("swept %d, %v", n, err)
	}
	if e.mem.Has(staleKey) {
		t.Fatal("stale object kept")
	}
	for id, want := range map[string]int{stale: 404, fresh: 200, done: 200} {
		if r := e.do(e.key, "GET", "/v1/files/"+id, nil); r.status != want {
			t.Fatalf("%s: %d, want %d", id, r.status, want)
		}
	}
}

func TestKeyRotation(t *testing.T) {
	e := setup(t)
	newKey, err := e.srv.DB.RotateKey(context.Background(), "vtodo")
	if err != nil {
		t.Fatal(err)
	}
	if r := e.do(e.key, "GET", "/v1/owners/o/usage", nil); r.status != 401 {
		t.Fatalf("old key: %d", r.status)
	}
	if r := e.do(newKey, "GET", "/v1/owners/o/usage", nil); r.status != 200 {
		t.Fatalf("new key: %d", r.status)
	}
	if !strings.HasPrefix(newKey, "vu_vtodo_") {
		t.Fatal(newKey)
	}
}

func TestContentDisposition(t *testing.T) {
	got := contentDisposition("attachment", `résumé "final"; v2.pdf`)
	want := `attachment; filename="r_sum_ _final__ v2.pdf"; filename*=UTF-8''r%C3%A9sum%C3%A9%20%22final%22%3B%20v2.pdf`
	if got != want {
		t.Fatalf("\n got %s\nwant %s", got, want)
	}
}

func TestLargeOOXMLReadsAreBounded(t *testing.T) {
	// A .docx padded to ~3 MiB is checked from its directory, not downloaded.
	e := setup(t)
	e.vtodo.MaxFileBytes = 8 << 20
	e.vtodo.MaxOwnerBytes = 8 << 20
	if err := e.srv.DB.UpdateApp(context.Background(), e.vtodo); err != nil {
		t.Fatal(err)
	}
	var buf bytes.Buffer
	w := zip.NewWriter(&buf)
	f, _ := w.CreateHeader(&zip.FileHeader{Name: "word/media/big.bin", Method: zip.Store})
	f.Write(bytes.Repeat([]byte{7}, 3<<20))
	for n, c := range map[string]string{
		"[Content_Types].xml": `wordprocessingml.document.main+xml`,
		"word/document.xml":   "<w:document/>",
	} {
		f, _ := w.Create(n)
		f.Write([]byte(c))
	}
	w.Close()
	const docxType = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
	id, key := e.upload(e.key, "o", docxType, buf.Len())
	e.mem.Put(key, docxType, buf.Bytes())
	e.mem.Reads = 0
	if r := e.do(e.key, "POST", "/v1/files/"+id+"/complete", nil); r.status != 200 {
		t.Fatalf("%d %v", r.status, r.body)
	}
	if e.mem.Reads > 4 {
		t.Fatalf("%d ranged reads for a 3 MiB docx", e.mem.Reads)
	}
}
