"""Explicit opening: /v1 answers 503 + Retry-After and sweep does nothing until move/open.mjs
runs verify itself and succeeds; a failed verify leaves the app closed."""
import hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile, uuid
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import Worker, S3Client, d1_sqlite, TMP

KEY = "vu_vtodo_open_key"; AUTH = {"authorization": "Bearer " + KEY}
PNG = b"\x89PNG\r\n\x1a\n" + bytes([1]) * 92
failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1600])

def main():
    work = tempfile.mkdtemp(prefix="vup-open-", dir=TMP)
    w = Worker(work, bucket="vupload-r2")
    try:
        d1 = d1_sqlite(work)
        def db(sql, params=()):
            c = sqlite3.connect(d1, timeout=30)
            try: c.execute(sql, params); c.commit()
            finally: c.close()
        def rows(sql, params=()):
            c = sqlite3.connect(d1, timeout=30)
            try: return c.execute(sql, params).fetchall()
            finally: c.close()
        db("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (1, 'vtodo', ?, 1000000, 100000000, ?, '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')",
           (hashlib.sha256(KEY.encode()).hexdigest(), json.dumps(["image/png"])))
        fid = str(uuid.uuid4())
        db("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at) VALUES (?,1,'o:1','p.png','image/png',?, 'pending', '2026-01-01T00:00:00.000000Z')", (fid, len(PNG)))
        s3 = S3Client(f"http://127.0.0.1:{w.port}/cdn-cgi/local/r2/s3", "vupload-r2")
        assert s3.put(f"vtodo/{fid}", PNG, "image/png").status in (200, 201, 204)

        r = w.request("POST", "/v1/uploads", body={"owner": "o:1", "filename": "x.png", "content_type": "image/png", "size": 1}, headers=AUTH)
        ok("unopened /v1 answers 503 with Retry-After and changes nothing",
           r.status == 503 and (r.header("retry-after") or "").isdigit() and not rows("SELECT 1 FROM move_guard")
           and len(rows("SELECT 1 FROM files")) == 1, (r.status, r.header("retry-after"), r.body[:160]))
        rs = w.request("GET", "/cdn-cgi/local/scheduled?format=json")
        ok("sweep does nothing before open", rs.status == 200 and rs.json.get("outcome") == "ok"
           and rows("SELECT 1 FROM files WHERE id=?", (fid,)) and s3.head(f"vtodo/{fid}").status == 200,
           (rs.status, rs.body[:200]))
        ropt = w.request("OPTIONS", "/v1/uploads")
        ok("unopened /v1 answers 503 for other methods too", ropt.status == 503 and (ropt.header("retry-after") or "").isdigit(), ropt.status)
        rh = w.request("GET", "/healthz")
        ok("healthz still works before open", rh.status == 200 and rh.json == {"status": "ok"}, (rh.status, rh.body[:100]))
        # open.mjs must run verify; with verify impossible (no old database configured) it refuses and stays closed.
        env = dict(os.environ); env.pop("DATABASE_URL", None)
        ro = subprocess.run(["node", "move/open.mjs", "--sqlite", d1], cwd=WORKER, env=env, capture_output=True, text=True)
        ok("open refuses when verify cannot pass and writes no marker", ro.returncode != 0 and not rows("SELECT 1 FROM move_guard") and "not open" in ro.stderr or "verification failed" in ro.stderr or "DATABASE_URL" in ro.stderr, (ro.returncode, ro.stdout[-200:], ro.stderr[-300:]))
        r2 = w.request("GET", f"/v1/files/{fid}", headers=AUTH)
        ok("after failed open /v1 still answers 503", r2.status == 503 and (r2.header("retry-after") or "").isdigit(), (r2.status, r2.header("retry-after")))
    finally:
        w.stop(); shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL OPEN CHECKS PASSED")

if __name__ == "__main__":
    main()
