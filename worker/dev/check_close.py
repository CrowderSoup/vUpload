"""Closing before going back: close.mjs refuses before open, makes /v1 answer 503 again,
stops the sweep and nightly export, keeps rows/objects, and is repeatable."""
import hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile, uuid
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import Worker, S3Client, d1_sqlite, TMP

KEY = "vu_vtodo_close_key"; AUTH = {"authorization": "Bearer " + KEY}
PNG = b"\x89PNG\r\n\x1a\n" + bytes([1]) * 92
failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1800])

def main():
    work = tempfile.mkdtemp(prefix="vup-close-", dir=TMP)
    w = Worker(work, bucket="vupload-r2")
    try:
        d1 = d1_sqlite(work)
        def db(sql, params=()):
            c = sqlite3.connect(d1, timeout=30)
            try: c.execute(sql, params); c.commit()
            finally: c.close()
        def rows(sql, params=()):
            c = sqlite3.connect(d1, timeout=30); c.row_factory = sqlite3.Row
            try: return [dict(r) for r in c.execute(sql, params).fetchall()]
            finally: c.close()
        def close():
            return subprocess.run(["node", "move/close.mjs", "--sqlite", d1], cwd=WORKER, capture_output=True, text=True)
        def scheduled(t=None, cron=None):
            import urllib.parse
            q = {}
            if t is not None: q["time"] = str(t * 1000)
            if cron is not None: q["cron"] = cron
            q["format"] = "json"
            return w.request("GET", "/cdn-cgi/local/scheduled?" + urllib.parse.urlencode(q))

        # Refuses before the app has been opened.
        r = close()
        ok("close refuses when the new vUpload was never opened", r.returncode != 0 and "not been opened" in r.stderr and not rows("SELECT 1 FROM move_guard"),
           (r.returncode, r.stdout, r.stderr))

        db("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (1, 'vtodo', ?, 1000000, 100000000, ?, '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')",
           (hashlib.sha256(KEY.encode()).hexdigest(), json.dumps(["image/png"])))
        db("INSERT OR IGNORE INTO move_guard (id, opened_at) VALUES (1, '2026-01-01T00:00:00.000000Z')")
        s3 = S3Client(f"http://127.0.0.1:{w.port}/cdn-cgi/local/r2/s3", "vupload-r2")
        ready = str(uuid.uuid4()); stale = str(uuid.uuid4()); old = "2026-01-01T00:00:00.000000Z"
        db("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES (?, 1, 'o:1', 'ready.png', 'image/png', ?, 'ready', ?, ?)", (ready, len(PNG), old, old))
        db("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES (?, 1, 'o:1', 'stale.png', 'image/png', ?, 'pending', ?, NULL)", (stale, len(PNG), old))
        assert s3.put(f"vtodo/{ready}", PNG, "image/png").status in (200, 201, 204)
        assert s3.put(f"vtodo/{stale}", PNG, "image/png").status in (200, 201, 204)
        rget = w.request("GET", f"/v1/files/{ready}", headers=AUTH)
        ok("opened /v1 serves before close", rget.status == 200, (rget.status, rget.body[:200]))

        rc = close()
        guard = rows("SELECT opened_at, closed_at FROM move_guard WHERE id = 1")
        ok("close marks the opened app closed without erasing opened_at",
           rc.returncode == 0 and "Closed vUpload at" in rc.stdout and len(guard) == 1
           and guard[0]["opened_at"] == "2026-01-01T00:00:00.000000Z" and guard[0]["closed_at"],
           (rc.returncode, rc.stdout, rc.stderr, guard))
        closed_at = guard[0]["closed_at"]

        g = w.request("GET", f"/v1/files/{ready}", headers=AUTH)
        p = w.request("POST", "/v1/uploads", body={"owner": "o:1", "filename": "x.png", "content_type": "image/png", "size": 1}, headers=AUTH)
        d = w.request("DELETE", f"/v1/files/{ready}", headers=AUTH)
        ok("closed /v1 answers 503 + Retry-After for GET, POST and DELETE and changes nothing",
           g.status == 503 and p.status == 503 and d.status == 503
           and all((x.header("retry-after") or "").isdigit() for x in (g, p, d))
           and g.json.get("error", {}).get("code") == "unavailable" and "closed" in g.json.get("error", {}).get("message", "")
           and len(rows("SELECT 1 FROM files")) == 2 and s3.head(f"vtodo/{ready}").status == 200,
           (g.status, p.status, d.status, g.header("retry-after"), g.body[:160], len(rows("SELECT 1 FROM files"))))
        whichever = w.request("GET", "/v1/not-a-known-route", headers=AUTH)
        ok("closed /v1 gates even unknown methods/paths with 503", whichever.status == 503 and (whichever.header("retry-after") or "").isdigit(), (whichever.status, whichever.body[:120]))
        h = w.request("GET", "/healthz")
        ok("healthz still answers while closed", h.status == 200 and h.json == {"status": "ok"}, (h.status, h.body[:100]))

        rs = scheduled()
        ok("sweep job does nothing while closed and keeps the stale pending row/object",
           rs.status == 200 and rs.json.get("outcome") == "ok"
           and rows("SELECT status FROM files WHERE id = ?", (stale,)) == [{"status": "pending"}]
           and s3.head(f"vtodo/{stale}").status == 200,
           (rs.status, rs.body[:200], rows("SELECT status FROM files"), s3.head(f"vtodo/{stale}").status))
        re = scheduled(t=1800000000, cron="0 3 * * *")
        exports = [k for k in s3.list() if k.startswith("exports/")]
        ok("nightly export job does nothing while closed and writes no exports",
           re.status == 200 and re.json.get("outcome") == "ok" and not exports, (re.status, re.body[:200], exports))

        rc2 = close()
        guard2 = rows("SELECT closed_at FROM move_guard WHERE id = 1")[0]["closed_at"]
        ok("closing an already closed app is harmless and keeps the original time",
           rc2.returncode == 0 and "already closed" in rc2.stdout and guard2 == closed_at, (rc2.returncode, rc2.stdout, rc2.stderr))
    finally:
        w.stop(); shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL CLOSE CHECKS PASSED")

if __name__ == "__main__":
    main()
