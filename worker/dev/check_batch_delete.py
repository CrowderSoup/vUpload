"""2,500-file owner delete and sweep: bulk R2 delete + one SQL row delete per batch,
object-first retry safety, and low binding-call counts (a Worker has a per-request limit)."""
import concurrent.futures, hashlib, json, os, shutil, sqlite3, sys, tempfile, time, uuid
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import Worker, S3Client, d1_sqlite, TMP

KEY = "vu_vtodo_batch_key"; AUTH = {"authorization": "Bearer " + KEY}
PNG = b"\x89PNG\r\n\x1a\n" + bytes([1]) * 92
N = 2500
failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1600])

def main():
    work = tempfile.mkdtemp(prefix="vup-batch-", dir=TMP)
    w = Worker(work, bucket="vupload-r2")
    try:
        d1 = d1_sqlite(work)
        def db(sql, params=()):
            c = sqlite3.connect(d1, timeout=30)
            try:
                c.execute(sql, params); c.commit()
            finally: c.close()
        def rows(sql, params=()):
            c = sqlite3.connect(d1, timeout=30); c.row_factory = sqlite3.Row
            try: return [dict(r) for r in c.execute(sql, params).fetchall()]
            finally: c.close()
        db("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (1, 'vtodo', ?, 1000000, 1000000000, ?, '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')",
           (hashlib.sha256(KEY.encode()).hexdigest(), json.dumps(["image/png"])))
        db("INSERT OR IGNORE INTO move_guard (id, opened_at) VALUES (1, '2026-01-01T00:00:00.000000Z')")
        base = f"http://127.0.0.1:{w.port}/cdn-cgi/local/r2/s3"
        s3 = S3Client(base, "vupload-r2")
        def counters(): return w.request("GET", "/__internal/test/counters").json
        def reset(): w.request("POST", "/__internal/test/reset")
        def seed(owner, n, status, created, make_objects=True):
            ids = []
            stamp = created
            now = stamp
            vals = []
            for i in range(n):
                fid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"vupload-batch/{owner}/{i}"))
                ids.append(fid)
                vals.append((fid, 1, owner, f"f{i}.png", "image/png", len(PNG), status, stamp, None if status == "pending" else stamp))
            c = sqlite3.connect(d1, timeout=30)
            try:
                c.executemany("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES (?,?,?,?,?,?,?,?,?)", vals)
                c.commit()
            finally: c.close()
            if make_objects:
                def put(fid):
                    r = s3.put(f"vtodo/{fid}", PNG, "image/png")
                    return r.status
                t0 = time.time()
                with concurrent.futures.ThreadPoolExecutor(max_workers=48) as ex:
                    sts = list(ex.map(put, ids))
                if any(s not in (200, 201, 204) for s in sts):
                    raise RuntimeError(f"object seeding failed: {set(sts)}")
            return ids

        # 1) DELETE owner with 2,500 ready files and objects: 3 R2 bulk deletes, <= 10 D1 calls.
        ids = seed("bulk:1", N, "ready", "2026-01-02T03:04:05.000000Z", True)
        other = seed("keep:2", 3, "ready", "2026-01-02T03:04:05.000000Z", True)
        reset()
        r = w.request("DELETE", "/v1/owners/bulk:1", headers=AUTH)
        c = counters()
        ok("owner delete of 2,500 files returns deleted=2500", r.status == 200 and r.json == {"deleted": N}, (r.status, r.body[:200]))
        ok("owner delete uses 3 R2 bulk delete calls for 2,500 keys, not 5,000 per-file calls",
           c["r2DeleteCalls"] == 3 and c["r2DeleteKeys"] == N and c["d1Statements"] <= 10, c)
        ok("owner delete removes all 2,500 rows and objects, keeps other owner",
           not rows("SELECT 1 FROM files WHERE owner='bulk:1'") and all(s3.head(f"vtodo/{i}").status == 404 for i in ids[:10])
           and all(rows("SELECT 1 FROM files WHERE id=?", (i,)) for i in other) and s3.head(f"vtodo/{other[0]}").status == 200,
           (len(rows("SELECT 1 FROM files WHERE owner='bulk:1'")), c))

        # 2) Sweep of 2,500 stale pending files and objects: same batched counts.
        old = "2026-01-01T00:00:00.000000Z"
        sweep_ids = seed("sweep:1", N, "pending", old, True)
        fresh = seed("fresh:1", 2, "pending", time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime()), True)
        reset()
        rs = w.request("GET", "/cdn-cgi/local/scheduled?format=json")
        c2 = counters()
        ok("sweep runs successfully", rs.status == 200, (rs.status, rs.body[:200]))
        ok("sweep of 2,500 stale files uses 3 R2 bulk delete calls and <= 10 D1 calls",
           c2["r2DeleteCalls"] == 3 and c2["r2DeleteKeys"] == N and c2["d1Statements"] <= 10, c2)
        ok("sweep removes only the 2,500 stale rows/objects and leaves fresh ones",
           not rows("SELECT 1 FROM files WHERE owner='sweep:1'") and len(rows("SELECT 1 FROM files WHERE owner='fresh:1'")) == 2
           and s3.head(f"vtodo/{sweep_ids[0]}").status == 404 and s3.head(f"vtodo/{fresh[0]}").status == 200,
           (len(rows("SELECT 1 FROM files WHERE owner='sweep:1'")), c2))

        # 3) Object-first retry safety: a failed bulk R2 delete leaves rows (as pending) and objects,
        #    releases locks, and a retry finishes the job without any ready row missing its object.
        retry_ids = seed("retry:1", 10, "ready", "2026-01-02T03:04:05.000000Z", True)
        w.request("POST", "/__internal/test/fault?name=delete-many&count=1")
        r1 = w.request("DELETE", "/v1/owners/retry:1", headers=AUTH)
        left = rows("SELECT status FROM files WHERE owner='retry:1'")
        locks = rows("SELECT file_id FROM file_locks")
        bad_ready = [x for x in retry_ids if x in {r["id"] for r in rows("SELECT id FROM files WHERE status='ready'")} and s3.head(f"vtodo/{x}").status != 200]
        ok("failed bulk delete returns 500, leaves objects and no ready-without-object, releases claims",
           r1.status == 500 and len(left) == 10 and all(r["status"] == "pending" for r in left)
           and all(s3.head(f"vtodo/{x}").status == 200 for x in retry_ids) and not locks and not bad_ready,
           (r1.status, left[:2], len(locks), bad_ready))
        r2 = w.request("DELETE", "/v1/owners/retry:1", headers=AUTH)
        ok("retry after failed bulk delete removes all 10 rows and objects",
           r2.status == 200 and r2.json == {"deleted": 10} and not rows("SELECT 1 FROM files WHERE owner='retry:1'")
           and all(s3.head(f"vtodo/{x}").status == 404 for x in retry_ids), (r2.status, r2.body[:100]))
    finally:
        w.stop(); shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL BATCH DELETE CHECKS PASSED")

if __name__ == "__main__":
    main()
