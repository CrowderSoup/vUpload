# vUpload

Go 1.27 (`mise install`). Read README.md, then API.md: API.md is the contract
apps code against, so change it in the same commit as any API change.

- Tests: `go test -race ./...`. The API tests need Postgres
  (`DATABASE_URL=postgres://postgres:postgres@localhost:55432/vupload?sslmode=disable`,
  see README) and skip without it. CI also runs `gofmt -l` and `go vet`.
- Migrations are plain SQL in `internal/db/migrations`, applied in name order
  at startup. Never edit one that has shipped; add the next number.
- `internal/filetype` decides what's allowed and what's served inline. A new
  type needs a real content check there, and a test. Never make SVG, HTML, PDF
  or text inline.
- After touching `internal/blob`, run `go run ./cmd/spacesprobe` with the real
  key (crowder-cloud: `terraform output -raw vupload_spaces_*`). It proves a
  presigned PUT still pins Content-Type and Content-Length.
- Never log headers, bodies, keys or signed URLs.
- Merging to main deploys (Forgejo Actions → `kamal deploy`).
