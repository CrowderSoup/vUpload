// Command spacesprobe checks, against real Spaces, that a presigned PUT
// refuses a wrong Content-Type or Content-Length. Run it after changing
// the S3 client: SPACES_ACCESS_KEY_ID=… SPACES_SECRET_ACCESS_KEY=… go run ./cmd/spacesprobe
package main

import (
	"bytes"
	"context"
	"fmt"
	"net/http"
	"os"
	"time"

	"git.crowdersoup.com/CrowderSoup/vupload/internal/blob"
)

func main() {
	ctx := context.Background()
	bucket := envOr("SPACES_BUCKET", "crowdersoup-vupload")
	s := blob.NewS3(envOr("SPACES_ENDPOINT", "https://sfo3.digitaloceanspaces.com"), envOr("SPACES_REGION", "sfo3"),
		os.Getenv("SPACES_ACCESS_KEY_ID"), os.Getenv("SPACES_SECRET_ACCESS_KEY"), bucket)
	key := "_probe/" + time.Now().Format("20060102T150405")
	body := []byte("hello world\n")
	failed := false
	try := func(name, ctype string, data []byte, wantOK bool) {
		url, err := s.PresignPut(ctx, key, "text/plain", int64(len(body)), time.Minute)
		if err != nil {
			fmt.Println(name, "presign error:", err)
			failed = true
			return
		}
		req, _ := http.NewRequest(http.MethodPut, url, bytes.NewReader(data))
		req.Header.Set("Content-Type", ctype)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			fmt.Println(name, "error:", err)
			failed = true
			return
		}
		resp.Body.Close()
		ok := resp.StatusCode == 200
		fmt.Printf("%-12s %d (want ok=%v)\n", name, resp.StatusCode, wantOK)
		if ok != wantOK {
			failed = true
		}
	}
	try("wrong type", "image/png", body, false)
	try("too big", "text/plain", append(body, body...), false)
	try("too small", "text/plain", body[:4], false)
	try("correct", "text/plain", body, true)
	if o, err := s.Head(ctx, key); err != nil || o.Size != int64(len(body)) || o.ContentType != "text/plain" {
		fmt.Println("head mismatch:", o, err)
		failed = true
	}
	if b, err := s.ReadRange(ctx, key, 6, 5); err != nil || string(b) != "world" {
		fmt.Printf("range mismatch: %q %v\n", b, err)
		failed = true
	}
	if _, err := s.PresignGet(ctx, key, time.Minute, "text/plain; charset=utf-8", "attachment"); err != nil {
		fmt.Println("presign get:", err)
		failed = true
	}
	_ = s.Delete(ctx, key)
	if _, err := s.Head(ctx, key); err != blob.ErrNotFound {
		fmt.Println("after delete, head:", err)
		failed = true
	}
	if failed {
		os.Exit(1)
	}
	fmt.Println("ok")
}

func envOr(k, d string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return d
}
