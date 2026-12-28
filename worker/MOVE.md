# Moving vUpload from Go/Postgres/Spaces to the Worker/D1/R2

This is the runbook for the one-way move. Nothing here touches production until someone runs it
against production credentials; the proof and all tests use throwaway Postgres and a local S3
stand-in only.

## Tools (`worker/move/`)

- `export.mjs` reads old Postgres (apps with key hashes, limits, allowlists, dates; files with exact
  ids, status, sizes and UTC timestamps to the microsecond; and `apps_id_seq` `last_value`/
  `is_called`). It never writes raw keys because only hashes exist there.
- `load.mjs` replaces `apps`/`files` in D1 in repeatable batches (each SQL statement at most
  50,000 bytes, below D1's 100 KB statement and Linux's 128 KB argument limits), sets
  `sqlite_sequence` from `apps_id_seq` **last_value/is_called** (never `MAX(id)`; if D1 refuses
  `sqlite_sequence` writes it falls back to explicit AUTOINCREMENT ids without touching that table),
  and verifies every row and the sequence before committing locally. A missing/lower sequence or an
  extra/missing/different row is refused.
- `copy.mjs` copies Spaces objects to R2 with the same `<app>/<id>` key, content type and bytes.
  It is restartable and skips objects already present with matching size/etag/type. Run the first
  pass while the old server runs; run `--prune` on the short second pass after it stops.
- `verify.mjs` compares every Postgres row by content with D1, checks the apps sequence, and compares
  every object key in both directions by size, content type and sha256. Anything extra, missing or
  different prints the difference and exits non-zero (cutover stops).
- `load.mjs`, `copy.mjs` and `verify.mjs` all read D1 (`--d1-id`/`VUPLOAD_D1_ID` or
  `--sqlite`/`VUPLOAD_D1_SQLITE`) and refuse once opened. `open.mjs` is the only way to open: it runs
  `verify.mjs` itself and writes the D1 `move_guard` row only when verification passes. The app
  answers 503 with `Retry-After` on `/v1/` and the sweep does nothing until opened; there is no
  force option.
- `worker/admin/apps.mjs` replaces `vupload apps list|create|update|rotate-key` from the laptop:
  `VUPLOAD_D1_ID=... node worker/admin/apps.mjs apps list` (via `cf d1 query` and your `cf auth
  login`), or `--sqlite FILE` locally. Same flags/checks/output; new keys are printed once on stdout
  and only their sha256 is stored/logged.
- `open.mjs` is the only way to open: it runs `verify.mjs` itself and writes the open marker only
  when verification passes. Until then `/v1/` answers 503 with `Retry-After` and the sweep does
  nothing.
- `close.mjs` is the first step of going back: in ONE atomic D1 batch it sets `closed_at`
  (keeping `opened_at`) and creates `BEFORE INSERT/UPDATE/DELETE` guard triggers raising
  `app is closed` on every table except `move_guard` (the list comes from `sqlite_master` at close
  time, skipping `sqlite_*`, `_cf_*` and `d1_*`). A request that passed the Worker's earlier check
  cannot write after closing; a blocked write answers 503 with `Retry-After` in the same JSON form
  as closed `/v1/`. `/v1/` answers 503 again and the sweep and nightly export jobs do nothing.
  Closing is idempotent (`CREATE TRIGGER IF NOT EXISTS && COALESCE`), also after a lost answer,
  and refuses a database that was never opened.
- `reopen.mjs` undoes that close explicitly in one atomic batch: clears `closed_at`, drops exactly
  the `_vupload_closed_*` guard triggers (existing triggers are untouched) and clears short-lived
  `file_locks` left by blocked requests. It is idempotent; initial open is still `open.mjs` with
  full verification. The guard triggers never appear in exports, a restore or the copy back;
  `back.mjs` reads only rows and ignores them while they exist. Checked against D1 limits: a batch
  counts as one query; the close batch's ~20 short statements are far below the 100 KB
  per-statement and 30 s batch limits, and local D1 runs the whole batch atomically (a failure
  rolls back the marker and triggers).
- `back.mjs` is the way back after opening. It refuses to plan or apply until `close.mjs` has run
  (dry run first, then `--apply`). It brings files added or deleted since opening to old Postgres
  and Spaces (copying new R2 objects first, updating/removing old Postgres rows, never deleting or
  overwriting an old Spaces object; deleted files' old objects stay in Spaces) and verifies rows
  and objects afterwards. It follows the database rows, never a listing of R2: an unreferenced R2
  object written after close is ignored and never copied. A pending upload that arrived between
  close and back (its row and any presigned object) is included; if D1 rows or a referenced object
  change after planning, apply stops before old Postgres is changed and asks for a rerun. Deleting
  a file removes its DB row before its R2 object, and the sweep removes pending rows before their
  objects, so a refusal after close cannot delete an object still referenced by a row.
- `restore.py` brings vUpload back from the backup alone into a new, empty D1 and bucket: rows, `apps_id_seq` and files, compared
  afterwards: `python3 move/restore.py --backup FOLDER --target d1=ID,bucket=NAME --identity KEY`. Form and runbook:
  `vSuite-blood/common/backup/README.md`, "Restoring an app to Cloudflare". Afterwards set the secrets below again. A key that was rotated after that
  night is the old one again: rotate it once more before anything can reach the new Worker.
- `cloudflare_probe.mjs` is the short test-deployment-only probe below.

## The door for `export_now.py`

`POST /_load/export_now` with the header `x-loader-token` answers at once: `{"action":"ask"}` wants an export now (409 while one runs or
vUpload isn't open), anything else says how it goes. Never what is in it. The key is compared in constant time; without it the address
doesn't exist. It takes two things, both for the evening only:

- the secret `LOADER_TOKEN`: `(umask 077; openssl rand -hex 32 > ~/.vupload-loader-token)`, then `wrangler secret put LOADER_TOKEN < ~/.vupload-loader-token`;
- an address, because vUpload has none: deploy with `VUPLOAD_WORKERS_DEV=1`, at least some minutes before (a new workers.dev name answers 404 at
  first). Everything else there needs an app's key or `INTERNAL_KEY`, as it does over the binding.

**Afterwards**: deploy without `VUPLOAD_WORKERS_DEV`, look that the address is gone, and overwrite the secret with a random value that you keep nowhere
(`openssl rand -hex 32 | wrangler secret put LOADER_TOKEN`). `python3 worker/dev/check_export_now.py` proves the door and the command.

## Addresses that upload directly from a browser today

`vTodo`'s browser code (`vTodo-blood/static/attachments.js` + `apps/attachments/services.py`) is the
only app that PUTs straight from a browser to vUpload's bucket. Its pages are served at:

- `https://todo.crowder.cloud` (new main address)
- `https://vtodo.crowdersoup.com` (old address; cached pages, old tabs and PWA shells may still
  upload from it — `vTodo-blood/port/ADDRESSES.md:248`)

No other app needs a browser CORS origin for vUpload: vHub's browser posts to vHub and the Worker/
Django server reads vUpload server-side; vJournal and vChat have their own buckets/servers; native
phones and MCP clients are not browser CORS. The live Spaces CORS rule lives in `crowder-cloud`
(Terraform/DO console, not this checkout): read it first and keep every real origin it has, plus the
two above. Before cutover replace that Spaces origin by the equivalent R2 CORS rule, e.g.:

```json
[
  {
    "AllowedOrigins": ["https://todo.crowder.cloud", "https://vtodo.crowdersoup.com"],
    "AllowedMethods": ["PUT", "GET", "HEAD"],
    "AllowedHeaders": ["Content-Type", "Range"],
    "ExposeHeaders": ["ETag", "Content-Length", "Content-Range"],
    "MaxAgeSeconds": 3600
  }
]
```

Do not use `*`; R2 is private and the signed URLs are the authorization. Browser CORS cannot be
tested against Miniflare; use the probe on a test deployment.

## Nightly export and retention

The Worker has three scheduled triggers: `*/15 * * * *` for the sweep, `0 3 * * *` (UTC) for the
nightly export, and `* * * * *` that only looks whether the operator asked for an export (`export_now.py`). Two exports never run
together, whoever began them: the row in `export_job` is the lock, and one that was cut off holds it for 16 minutes at most. Both internal routes (`/__internal/sweep` and `/__internal/export`) require
`INTERNAL_KEY`; when it is empty or wrong they answer 404 and the scheduled run fails.

The export follows `vSuite-blood/common/backup/FORMAT.md`: one SQL `INSERT ... SELECT` copies apps,
files and the `apps_id_seq` state into `export_snapshot_rows` at one consistent point, then pages
that snapshot into bounded NDJSON pieces (about 1 MiB, a single larger row gets its own piece) under
`exports/<run>/`. It writes and reads back every piece (size, SHA-256, row count), then the manifest
(`version: 2`, `row_digest`, `file_sha256`), then `exports/latest.json` (`manifest_sha256`) last. A
failure before `latest.json` removes that run's partial objects and never replaces the previous
latest; a failed job fails the scheduled invocation and posts the GlitchTip error. After a
successful publish, the export's own retention keeps verified runs created in the last 30 days and
the newest three verified runs, deleting all keys of other old runs together (pieces and manifest)
and never touching `exports/latest.json` or the app's `sweep` exports exclusion.

`python3 worker/dev/check_export.py` proves the scheduled export with
`vSuite-blood/common/backup/check_export.py`, including a write arriving between snapshot and
pieces, multiple pieces, a failed export leaving the previous latest and retention. Then it makes an encrypted backup, throws
everything else away, and compares every row, sequence and byte that `move/restore.py` brings back from it.

## R2 key's minimal rights

The Worker only signs URLs; clients use them to PUT/GET R2 objects. Create an R2 API token scoped to
the single bucket `crowdersoup-vupload` with **Object Read & Write** only (no Admin Read/Write, no
account-wide/other buckets, no Workers/D1 permissions). The Worker's `FILES` R2 binding gets the
bucket binding from the Worker config. Do not use the account's master key or a user S3 key.

For the migration only, use separate temporary credentials: Spaces read/list/head on the source
bucket; R2 read/list/head/put/delete on the destination bucket (needed by `copy.mjs --prune` and
`verify.mjs`). Revoke them after the move; do not put them in the Worker.

## Worker secrets and settings

Set with `wrangler secret put` / `bindings.secret()` (never text or committed files):

- `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` — the scoped R2 token above (presigning).
- `INTERNAL_KEY` — required secret for the cron's internal sweep call (`x-vupload-internal`);
  with it empty (or wrong) `/__internal/sweep` answers 404 and the cron fails.
- `LOADER_TOKEN` — the key of the move, only for `export_now.py`; see "The door for `export_now.py`". Empty: no door.
- `SENTRY_DSN` — optional GlitchTip project `vupload` DSN; sweep failures post one scrubbed error
  envelope with no request headers/bodies/keys/signed URLs.
- `HEARTBEAT_SWEEP_URL` — optional GlitchTip heartbeat monitor URL pinged with POST after a
  successful sweep. A failed sweep posts an error and rejects the scheduled invocation so
  Cloudflare marks it failed; a heartbeat failure is only logged (successful sweep stays successful).

Non-secret settings: `R2_ENDPOINT` (`https://<account_id>.r2.cloudflarestorage.com`),
`R2_BUCKET=crowdersoup-vupload`, `R2_REGION=auto`; bindings `DB` (D1 `vupload`) and `FILES` (R2
bucket). All D1 migrations in `worker/migrations/` (including the `move_guard`, export and close migrations) must be applied
with `wrangler d1 migrations apply vupload --remote` before the first load (or on deployment tooling).
Never set `VUP_TEST_HOOKS` in a deployed Worker; `dev/serve.mjs` sets it only for local tests. Do not
set `VUP_TEST_HOOKS` in `cloudflare.config.ts`.

Laptop/operator settings: `DATABASE_URL` (read-only role for export), `SPACES_ENDPOINT`,
`SPACES_REGION`, `SPACES_BUCKET`, `SPACES_ACCESS_KEY_ID`, `SPACES_SECRET_ACCESS_KEY` (read/list);
`R2_ENDPOINT`, `R2_REGION`, `R2_BUCKET`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` (temporary
migration token); `VUPLOAD_D1_ID` and `cf auth login` for `load.mjs --d1-id` and admin commands.
Existing app keys in vTodo/vHub secrets (`VUPLOAD_APP_KEY`) stay unchanged: only hashes move.

## One window with vTodo and vHub

The whole evening for the three is in `vSuite-blood/WINDOW-1.md`: order, checks, the point of no return, going back.

The new vUpload has no public address: only Workers with a service binding reach it. vTodo and vHub on the
old server can't, so the moment the old vUpload stops they lose attachments and photos. Therefore
**vUpload, vTodo and vHub move in one window, and go back together**. There is no moment at which one of them
runs on the old server and another one of them on Cloudflare with people using it.

| | vUpload | vTodo | vHub |
|---|---|---|---|
| Before the window | steps 1 and 2 below | its own rehearsal and first pass, deployed closed | the same |
| 1. Everybody out | | old vTodo closed, no writes | old vHub closed, no writes |
| 2. Freeze | step 3: old vUpload stops, after the other two | | |
| 3. Last pass | step 4 | its last export, load and verify | the same |
| 4. Open marker | step 5, first of the three | after vUpload: its binding points at the new vUpload | the same |
| 5. Backup proven | step 6 | its own | its own, and only with vUpload's proven |
| 6. Names | none, it has no address | together with vHub | together with vTodo |

If one of the three can't go on before row 6, none does: close those that have the marker, and start the three old
ones again. Nobody has used the new ones, so nothing is lost. After row 6 the way back is also one window, see
"Rollback".

## Order of steps

1. **Prepare** on the new side only: create the R2 bucket, apply the CORS rule above, create the D1
   database, apply migrations, configure the scoped R2 token and optional GlitchTip secrets, and
   deploy the private vUpload Worker (service binding; no public route). Do not point any app at it
   yet. Keep old Spaces and Postgres untouched; note the old Spaces bucket is versioned for 30 days,
   R2 is not versioned, so rollback depends on leaving old data in place.
2. **First bulk pass while the old vUpload is still serving:** set `VUPLOAD_D1_ID` to the new D1
   database id for the commands that read D1, then:
   - in the shell of `python3 vSuite-blood/common/backup/private.py`, whose folder is always removed (an export has everybody's
     file names in it, and `export.mjs` refuses a folder that others can open):
     `DATABASE_URL=... node worker/move/export.mjs "$PRIVATE/pass1.json"`
   - `node worker/move/load.mjs "$PRIVATE/pass1.json" --d1-id "$VUPLOAD_D1_ID"`
   - `SPACES_* R2_* node worker/move/copy.mjs --d1-id "$VUPLOAD_D1_ID"`
   The loader and copier are repeatable; an interrupted copy/load is finished by rerunning it.
   Uploads/sweeps/deletes during this pass may make this snapshot stale; pass 2 fixes that.
   Do not pass `--prune` while the old app is live. The new Worker is closed (503 on `/v1/`, sweep
   does nothing) and keeps refusing move/load tools until the explicit open in step 5.
3. **Freeze the old service**, after old vTodo and old vHub are closed: stop the old Go vUpload container (or remove its route/service so it
   cannot change rows or objects).
4. **Short second pass after the old service stops:**
   - `DATABASE_URL=... node worker/move/export.mjs "$PRIVATE/pass2.json"`
   - `node worker/move/load.mjs "$PRIVATE/pass2.json" --d1-id "$VUPLOAD_D1_ID"`
   - `SPACES_* R2_* node worker/move/copy.mjs --prune --d1-id "$VUPLOAD_D1_ID"`
   Don't run `verify.mjs` here: `open.mjs` (step 5) runs it itself and opens nothing unless it passes, so doing it before only
   keeps the apps closed longer. By itself it is for rehearsals. What it checks: every app/file row by content, the apps sequence continuing from
   `last_value/is_called`, every ready file's object existing, and every object key in both
   directions by size, content type and sha256. If the old server already misses an object for a
   ready file, verify fails and names it as a known old fault; only a reviewed id passed with
   `--confirm-old-missing <file-id>` lists it as `KNOWN OLD FAULT` instead of a pass.
   If anything is missing/extra/different, stop here: fix/rerun the passes while the old service is
   frozen and old data is intact. Do not proceed on a failed verification.
5. **Open explicitly, then switch apps:** run
   `DATABASE_URL=... SPACES_* R2_* node worker/move/open.mjs --d1-id "$VUPLOAD_D1_ID"` (it reruns
   `verify.mjs` itself and writes the open marker only on success; if verification fails the Worker
   stays 503 and the sweep still does nothing). Pass it the same `--confirm-old-missing` ids as `verify.mjs`, and
   **write those ids down in the log of the move: `back.mjs` needs them too.** Then point vTodo/vHub's `VUPLOAD` service binding at
   the new Worker and deploy them (existing `VUPLOAD_APP_KEY` values unchanged; vTodo browser
   uploads continue from the same origins). Check `/healthz`, one upload/complete/download/delete,
   owner usage/delete, and a scheduled sweep in the new Worker. Only now can new writes begin, and
   load/copy/verify refuse to run again.
6. **Backup, before the names of vTodo and vHub move.** vUpload makes no export before its open marker, so this is
   the first moment it can. Nobody waits for 03:00 UTC:
   with `R2_ENDPOINT`, `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY` set to a key that may read the new bucket,
   `python3 worker/move/export_now.py --url https://vupload.<your subdomain>.workers.dev --token-file ~/.vupload-loader-token --bucket "$R2_BUCKET"`
   asks the Worker for the nightly export. Its minute timer makes it (same program and same lock as every night), and the command waits
   until it is published and passes `check_export.py`. Go on only when it says `export ok: vupload run=...`. It needs two things that are
   there **before step 3** and gone after the evening ("The door for `export_now.py`", below). Then switch `vupload` on in the
   backup, and prove one backup: `vSuite-blood/common/backup/README.md`, "Switching an app on". vHub's photos are in this
   bucket, so vHub's own backup counts only together with this one.
7. **After cutover:** keep old Postgres/Spaces read-only for the rollback window; revoke temporary
   migration credentials; run the Cloudflare probe below on the test deployment before trusting
   production behavior. Because new writes begin in step 5, `verify.mjs` is a point-in-time check
   from step 4.

## How long it is closed

Measured on Cloudflare on 2026-12-27 (`vSuite-blood/trial/small/REPORT.md`) with 2 apps, 400 files and 396 objects of 90 MB together, before the
objects went several at a time: **173 s** (load 19, copy 51, verify 57, open 46), and the way back 280 s (dry run 95, apply 184).

Expected now, not measured: **about 45 s**, and the way back about a minute. That is the 13 and 8 `cf` starts of `load` and `open`
(`dev/check_calls.py` counts them) at the measured 1.4 s each, and two requests an object, twice, at the measured 45 to 60 ms, with
8 of 16 at a time really gained: 19 + 7 + 17 s. Four times the files is about a minute more. By hand comes on top.

## Rollback

- **Before step 5** (nothing written to the new Worker): restart the old Go vUpload service and
  point app bindings back to it. Old Postgres and Spaces were never modified, so nothing is lost.
  The R2/D1 objects can be discarded or left as a stale copy.
- **After step 5** (new Worker has accepted writes, within the two-week window): vTodo and vHub go back in the
  same window. Close those two first, so that nothing uploads any more, then vUpload; take vUpload back first,
  then vTodo and vHub, and start the old ones in that order too. Never one alone: the old vTodo and vHub can't reach the
  new vUpload. Keep the old server as it was, then close the new app first:
  `node worker/move/close.mjs --d1-id "$VUPLOAD_D1_ID"`. `/v1/` answers 503 with `Retry-After`
  again and the sweep/nightly export jobs do nothing. Run `back.mjs --dry-run` first and check its
  plan (it refuses while the app is still open), then `back.mjs --apply`, both with the same `--confirm-old-missing` ids that `open.mjs` got: a file neither
  side has doesn't stop them then. It copies objects for new
  files from R2 to Spaces first (refusing to overwrite any existing old object with different
  bytes), brings added/changed file rows, added apps and changed ones (a rotated key, a limit, a type) to old Postgres, deletes old Postgres rows
  for files deleted since opening (their old Spaces objects are never deleted), and verifies every
  row and R2 object afterwards. An upload whose presigned PUT landed between close and back is in
  D1/R2 as pending and is copied too; a change after planning stops apply before old Postgres rows
  change. Then point app bindings back to the old server. Deleted old objects remain in Spaces for
  later retention/cleanup; do not silently point apps back before back verification passes.

## What only a test on Cloudflare can show

Local Miniflare/R2 S3 does not validate real R2 signed-header enforcement or apply GET response
overrides, and it has no browser CORS. After Aaron agrees to a test deployment (test Worker/bucket/
D1, never production), run `worker/move/cloudflare_probe.mjs` with:

```sh
VUP_PROBE_ALLOW_TEST=1 \
VUP_PROBE_BASE=https://<test-vupload-worker> \
VUP_PROBE_KEY=<test-app-key> \
VUP_PROBE_D1_ID=<test-d1-id> \
VUP_PROBE_CORS_ORIGINS=https://todo.crowder.cloud,https://vtodo.crowdersoup.com \
VUP_PROBE_PLAYWRIGHT=/path/to/playwright/index.mjs \
VUP_PROBE_CHROME=/path/to/chrome \
node worker/move/cloudflare_probe.mjs
```

It checks what only Cloudflare can show: R2 answers 403 for a presigned PUT with the wrong
Content-Length or Content-Type; a presigned GET honors `response-content-type`,
`response-content-disposition` and `response-cache-control`; and a real headless browser on each
allowed web origin can PUT directly (preflight passes), while an origin not on the CORS rule is
blocked; and whether D1 allows direct `sqlite_sequence` writes (if refused, it checks the explicit
AUTOINCREMENT-id fallback load.mjs uses). For the test deployment use a test bucket and test app key; never point the probe at
production.
