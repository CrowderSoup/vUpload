<p><img src="assets/logo.svg" alt="vUpload" width="64"></p>

# vUpload

One small internal service that stores user files for every Crowder Cloud app.
Apps never hold storage keys. They ask vUpload for a signed link, and the file
goes straight between the device and Spaces. vUpload signs URLs, checks what
arrived, and keeps the records. File bytes never pass through it.

The API is in [API.md](API.md). Spec and decisions: vJournal note "vUpload spec".

## Shape

- Go, one static binary in a distroless image (~15 MB of memory). Postgres
  (`vupload` database) for records. One private, versioned Spaces bucket,
  `crowdersoup-vupload`. Infrastructure is in crowder-cloud (`docs/vupload.md`).
- **Internal only.** No public hostname and no kamal-proxy route. The container
  joins the droplet's `kamal` Docker network as `vupload`, and apps call
  `http://vupload:8080`. Browsers, phones and agents only ever talk to Spaces.
- Object key: `<app>/<file id>`. Nothing a user typed is ever in a key.
- **Authorization stays in the app.** vUpload only checks that a file belongs to
  the calling app. Whether *this user* may see *this* attachment is the app's call,
  made before it asks for a URL.

## What `complete` guarantees

A presigned PUT is signed with the exact Content-Type and Content-Length, so
Spaces refuses anything else with a 403 (tested live, `go run ./cmd/spacesprobe`).
`complete` then checks for itself:

1. HEAD: the object exists, its size is exactly what was declared, its type is
   what was signed.
2. The bytes are that type. Images, PDF: magic bytes. Text: UTF-8 with no NULs.
   docx/xlsx/pptx: a real OOXML package with the right main part and no VBA
   project. odt/ods/odp: the `mimetype` member matches, with no Basic or script
   macros. Office files are checked by reading the ZIP directory with ranged
   GETs, a few KB rather than the whole file.

Anything that fails is deleted (object and row) and never served. Downloads are
`Content-Disposition: attachment` unless the app asks for `inline` *and* the file
is a PNG, JPEG, WebP or GIF. SVG, HTML, PDF and text are never inline. Files are
served from the Spaces origin, never from `*.crowder.cloud`.

## Limits

Per app: a per-file limit, a per-owner total, and a type allowlist. Pending
uploads count against the owner's total until they complete or are swept, and
an advisory lock per owner makes the check atomic. vTodo: 25 MiB per file, 1 GiB
per owner (= per workspace), every type in `filetype.Known` (`--preset vtodo`):
jpeg/png/webp/gif/heic/heif, pdf, txt/md/csv, docx/xlsx/pptx, odt/ods/odp. No zip,
no macro-enabled formats.

Pending uploads older than 24h are removed by a sweeper inside the server
(every 15 minutes), or on demand with `vupload sweep`.

## Run

```sh
mise install                    # Go 1.27
docker run -d --rm --name vupload-pg -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=vupload -p 55432:5432 postgres:18
export DATABASE_URL='postgres://postgres:postgres@localhost:55432/vupload?sslmode=disable'
go test -race ./...             # the API tests need DATABASE_URL; they skip without it
SPACES_ACCESS_KEY_ID=… SPACES_SECRET_ACCESS_KEY=… go run ./cmd/vupload serve
```

## Apps and keys

Keys are stored as sha256 hashes and shown once. In production, run the binary
in the running container:

```sh
kamal app exec --reuse "/vupload apps list"
kamal app exec --reuse "/vupload apps create vtodo --max-file 25MiB --max-owner 1GiB --preset vtodo"
kamal app exec --reuse "/vupload apps update vtodo --max-owner 2GiB"
kamal app exec --reuse "/vupload apps rotate-key vtodo"   # old key stops working at once
```

Put a new key in the app's secrets (vTodo: `VUPLOAD_APP_KEY`) and redeploy it.

## Deploy

Merging to `main` runs the tests, then `kamal deploy` from Forgejo Actions
(also runnable by hand from the Actions tab). Migrations run when the server
starts. Images go to Forgejo's own registry,
`git.crowdersoup.com/crowdersoup/vupload`. Repository secrets:
`KAMAL_REGISTRY_PASSWORD` (a Forgejo token with package read/write), `CROWDER_CLOUD_SSH_KEY`, `DATABASE_URL`,
`SPACES_ACCESS_KEY_ID`, `SPACES_SECRET_ACCESS_KEY`. For a laptop deploy, copy
`.kamal/secrets.example` to `.kamal/secrets`.

Optional secrets, each switching on one part of `internal/telemetry`:
`SENTRY_DSN` (GlitchTip project `vupload`: errors, and a trace per request
with its queries and storage calls), `PYROSCOPE_PASSWORD` (CPU, allocation
and goroutine profiles at `pyroscope.home`, labelled by route), and
`HEARTBEAT_SWEEP_URL` (a GlitchTip heartbeat monitor the sweeper pings every
15 minutes; it alerts when the pings stop).

Without kamal-proxy, a deploy starts the new container, waits for its Docker
HEALTHCHECK, then stops the old one. Callers should retry a failed call once.

## Not in v1

Image moderation (#396, next), thumbnails, EXIF stripping, virus scanning, usage
reporting to billing, a `sha256` on files (for vJournal's sync), public files,
multipart or resumable uploads.
