# vUpload

One internal Cloudflare Worker written in Blood with [blood-web](https://github.com/CrowderSoup/blood-web), a D1 database, and a private R2 bucket (`crowdersoup-vupload`) that stores user files for every Crowder Cloud app.

Apps never hold storage keys. They call vUpload over a Cloudflare Worker service binding (`VUPLOAD`) for a signed link, and the file goes straight between the device and R2. vUpload signs URLs, checks what arrived, and keeps the records. File bytes never pass through it.

The API contract is in [API.md](API.md).

## Shape

- **Internal only.** No public hostname and no public route (`workersDev: false`). Apps reach it through service bindings; browsers, phones, and agents only talk to R2 via short-lived SigV4 presigned URLs.
- **Object key:** `<app>/<file id>`. Nothing a user typed is ever in a key.
- **Authorization stays in the app.** vUpload only checks that a file belongs to the calling app. Whether *this user* may see *this* attachment is the app's call, made before it asks for a URL.

## What `complete` guarantees

A presigned PUT is signed with the exact `Content-Type` and `Content-Length`, so R2 refuses anything else with a 403. `complete` then checks for itself:

1. `HEAD`: the object exists, its size is exactly what was declared, and its type is what was signed.
2. The bytes are that type. Images and PDF: magic bytes. Text: UTF-8 with no NULs. `docx`/`xlsx`/`pptx`: a real OOXML package with the right main part and no VBA project. `odt`/`ods`/`odp`: the `mimetype` member matches, with no Basic or script macros. Office files are checked by reading the ZIP directory with ranged reads, a few KB rather than the whole file.

Anything that fails is deleted (object and row) and never served. Downloads are `Content-Disposition: attachment` unless the app asks for `inline` *and* the file is a PNG, JPEG, WebP or GIF. SVG, HTML, PDF and text are never inline.

## Limits and scheduled jobs

Per app: a per-file limit, a per-owner total, and a type allowlist. Pending uploads count against the owner's total until they complete or are swept.

- **Sweep (`*/15 * * * *`):** removes pending uploads older than 24h in bounded batches, rechecking before deleting and never touching `exports/`. Optionally pings `HEARTBEAT_SWEEP_URL` on success and reports failures to `SENTRY_DSN`.
- **Nightly export (`0 3 * * *`):** writes a consistent D1 snapshot to `exports/` in R2.

## Commands

Needs Node, the Blood compiler (`0.0.28`) on your `PATH` (or installed under `~/.blood/toolchains/v0.0.28/`), and Python 3 for the local checks.

```sh
npm ci
npm run build
npm test                              # Blood unit tests (app)
npm run check                         # full Worker integration checks (dev/check_vupload.py)
python3 dev/check_batch_delete.py     # 2,500-file batch delete and sweep
python3 dev/check_orders.py           # concurrent complete/delete/sweep ordering
python3 dev/check_safety.py           # sweep safety guards and fault injection
python3 dev/check_sweep_telemetry.py  # heartbeat and GlitchTip error reporting
npm run dev                           # local Worker via cf dev on port 8791
```

## Apps and keys

Keys are stored as sha256 hashes and shown once. Manage apps via `cf d1 query` (with `VUPLOAD_D1_ID` set, or `--sqlite <file>` locally):

```sh
npm run apps -- list
npm run apps -- create vtodo --max-file 25MiB --max-owner 1GiB --preset vtodo
npm run apps -- update vtodo --max-owner 2GiB
npm run apps -- rotate-key vtodo      # old key stops working at once
```

## Deploy

Merging to `main` builds, runs `ci/test.sh`, applies D1 migrations, and deploys to Cloudflare via Forgejo Actions (`.forgejo/workflows/worker.yml` → `ci/deploy.sh`). Non-secret production settings live in `production.json`; secrets (`R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `INTERNAL_KEY`, `LOADER_TOKEN`, `HEARTBEAT_SWEEP_URL`, `SENTRY_DSN`) stay on Cloudflare.

## Where things are

- `worker.js`: edge glue for SigV4 presigning, R2 range reads/batch deletes, scheduled jobs, heartbeat/GlitchTip reporting
- `app/`: vUpload in Blood (`app.blood`, `vup_core.blood`, `vup_parse.blood`, `vup_sha256.blood`, `vup_filetype.blood`, `vup_machine.blood`, `vup_util.blood`, `vup_tests.blood`)
- `packages/worker`: zero-import `blood-web` WASM entry (`vupload_worker`), pulling `cf` and the JS runtime from `blood-web`
- `migrations/`: D1 SQL migrations applied in name order
- `admin/apps.mjs`: CLI for managing apps and keys
- `dev/`: local Miniflare test server (`serve.mjs`), D1 limit wrapper (`d1_limits.mjs`), and check scripts
- `tools/`: Blood runner (`blood.mjs`) and Worker build script (`build.mjs`)
