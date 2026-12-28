# Review of 2026-12-27: where the fixes stand

Findings are in `vSuite-blood/reviews/2026-12-27.md`.

| | State | Where |
|---|---|---|
| M8 | fixed, commit 2fe7b9a | `move/back.mjs`: the same `--confirm-old-missing` ids as `verify.mjs` and `open.mjs`; only for a file neither side has |
| M9 | fixed, 2fe7b9a, test 4fb5c65 | `move/lib.mjs` `psql`: SQL by stdin, still one `BEGIN ... COMMIT` |
| M3, M4 | runbook, commit c03dda2 | `MOVE.md`; the whole evening with vTodo and vHub is in `vSuite-blood/WINDOW-1.md` |
| M12 | fixed, commit 6f519d7 | `move/back.mjs` brings a changed key, limit or type of an app back too; it still refuses another name |
| M14 | commit 07490f6 | `move/restore.py`, shared part in `common/backup/restore.py`; rehearsed from the encrypted backup alone |
| M19 | commit 119b06c | `move/export.mjs` refuses a folder others can open; the rest is done in the shell of `common/backup/private.py` |
| Trial B, C, E | the commits "Closed time" and "Runbook" after it | eight objects at a time, uncompressed; one verify, in `open`; schedules 20 minutes ahead; times in `MOVE.md`; `dev/check_calls.py` counts requests and `cf` starts |
| Export right after opening | commit f10f18e | `move/export_now.py`, `POST /_load/export_now`, one lock (`export_job`), a minute timer, `dev/check_export_now.py` |

Proofs: `dev/check_back.py` (the whole way there and back) passes on 4fb5c65. With the old code it fails for M8 (refuses the confirmed id),
and with only the old `psql` call for M9 (`E2BIG`; this laptop has 16 KB pages, so its limit is 512 KB instead of 128 KB).
`check_move.py`, `check_open.py`, `check_close.py`, `check_close_lock.py` and `check_safety.py` pass on 2fe7b9a.

## Review 2026-12-28 (small review) and follow-ups

| Finding | State | Where |
|---|---|---|
| U1, delete order | fixed, commit f0b8438 | `app/vup_routes.blood`: single delete and owner delete delete the R2 object before the row; `dev/check_orders.py` |
| U2, cut-off export rows | fixed, commit 1ff7ae1 | migration `0008_export_snapshot_created.sql`; a new export deletes other-run `export_snapshot_rows` older than a day; `dev/check_export.py` |
| `If-None-Match: *` on PUT | not built, written down | R2 supports conditional writes, but clients cannot all send the signed header without change: vTodo's MCP tool builds a `curl` with only `Content-Type` and existing API parity tests expect `upload_headers` to be exactly `{"Content-Type": ...}`; see `port/IDEAS.md` |

Proofs for the commits above: `dev/check_orders.py`, `dev/check_close_lock.py`, `dev/check_batch_delete.py` and `dev/check_export.py` pass.

Open:

- vTodo's and vHub's own runbooks don't mention the shared window yet (their folders weren't part of this work).
- The nightly export only runs once the open marker is there, so "one backup before opening" is done between the marker and the names.
