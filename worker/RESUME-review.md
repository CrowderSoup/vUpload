# Review of 2026-12-27: where the fixes stand

Findings are in `vSuite-blood/reviews/2026-12-27.md`.

| | State | Where |
|---|---|---|
| M8 | fixed, commit 2fe7b9a | `move/back.mjs`: the same `--confirm-old-missing` ids as `verify.mjs` and `open.mjs`; only for a file neither side has |
| M9 | fixed, 2fe7b9a, test 4fb5c65 | `move/lib.mjs` `psql`: SQL by stdin, still one `BEGIN ... COMMIT` |
| M3, M4, M12 | runbook, commit c03dda2 | `MOVE.md`: one window with vTodo and vHub; a proven backup before the names move; no app changes for two weeks |

Proofs: `dev/check_back.py` (the whole way there and back) passes on 4fb5c65. With the old code it fails for M8 (refuses the confirmed id),
and with only the old `psql` call for M9 (`E2BIG`; this laptop has 16 KB pages, so its limit is 512 KB instead of 128 KB).
`check_move.py`, `check_open.py`, `check_close.py`, `check_close_lock.py` and `check_safety.py` pass on 2fe7b9a.

Open:

- M12 is a rule, not code: `back.mjs` still refuses when an app was changed or its key rotated. The runbook has the SQL for a key that has to be rotated anyway; nobody has run that SQL.
- vTodo's and vHub's own runbooks don't mention the shared window yet (their folders weren't part of this work).
- The nightly export only runs once the open marker is there, so "one backup before opening" is done between the marker and the names.
