"""Sweep safety (new RULES Clean-up/Export lines):
- no sweep before load finalized, no delete on error/empty read
- ask again right before deleting; no mass delete compared to what is due
- exports are outside its reach; export writes only after read-back verification
"""
import hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile, uuid
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import Worker, S3Client, d1_sqlite, Postgres, build_go, go_cli, TMP

KEY = "vu_vtodo_safety_key"; AUTH = {"authorization": "Bearer " + KEY}
PNG = b"\x89PNG\r\n\x1a\n" + bytes([1]) * 92
failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1800])

def main():
    work = tempfile.mkdtemp(prefix="vup-safety-", dir=TMP)
    w = Worker(work, bucket="vupload-r2")
    pg = None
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
        db("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (1, 'vtodo', ?, 1000000, 1000000000, ?, '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')",
           (hashlib.sha256(KEY.encode()).hexdigest(), json.dumps(["image/png"])))
        s3 = S3Client(f"http://127.0.0.1:{w.port}/cdn-cgi/local/r2/s3", "vupload-r2")
        old = "2026-01-01T00:00:00.000000Z"
        fresh = "2099-01-01T00:00:00.000000Z"
        seeded = []
        def seed(owner, status="pending", created=old, count=1, make_object=True):
            out = []
            for i in range(count):
                fid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"safety/{owner}/{i}"))
                out.append(fid)
                db("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES (?,1,?,?,?,?,?,?,?)",
                   (fid, owner, "p.png", "image/png", len(PNG), status, created, None if status == "pending" else created))
                if make_object:
                    r = s3.put(f"vtodo/{fid}", PNG, "image/png")
                    assert r.status in (200, 201, 204), (r.status, r.body[:100])
                    seeded.append(f"vtodo/{fid}")
            return out
        def sched():
            return w.request("GET", "/cdn-cgi/local/scheduled?format=json")
        def fault(name):
            r = w.request("POST", f"/__internal/test/fault?name={name}&count=1")
            assert r.status == 200
        def survived(fids):
            return all(s3.head(f"vtodo/{f}").status == 200 and rows("SELECT 1 AS x FROM files WHERE id=?", (f,)) for f in fids)
        def locks():
            return rows("SELECT file_id FROM file_locks")

        # 1) No sweep before load finalized: no move_guard row -> nothing deleted.
        g = seed("gate:1")
        r = sched()
        ok("sweep does nothing before load is finalized", r.status == 200 and survived(g) and not locks(), (r.status, r.body[:200], survived(g)))
        db("INSERT OR IGNORE INTO move_guard (id, opened_at) VALUES (1, '2026-12-26T00:00:00.000000Z')")

        # 2) Error or empty answer while reading due rows deletes nothing.
        d = seed("due:1")
        fault("sweep-due-empty")
        r = sched()
        ok("empty due count answer deletes nothing and reports failure", r.status == 500 and survived(d) and not locks(), (r.status, r.body[:200], locks()))
        fault("sweep-due-error")
        r = sched()
        ok("error reading due count deletes nothing and reports failure", r.status == 500 and survived(d) and not locks(), (r.status, r.body[:200]))

        # 3) Error or empty answer reading the claimed rows deletes nothing.
        c = seed("claim:1")
        fault("sweep-claim-empty")
        r = sched()
        ok("empty claimed-row answer deletes nothing", r.status == 200 and survived(c) and not locks(), (r.status, r.body[:200]))
        fault("sweep-claim-error")
        r = sched()
        ok("error reading claimed rows deletes nothing", r.status == 500 and survived(c) and not locks(), (r.status, r.body[:200]))

        # 4) Ask again right before deleting: failed/empty recheck deletes nothing and releases locks.
        r1 = seed("recheck:1")
        fault("sweep-recheck-empty")
        r = sched()
        ok("empty recheck before delete deletes nothing and releases claims", r.status == 500 and survived(r1) and not locks(), (r.status, r.body[:200], locks()))
        fault("sweep-recheck-error")
        r = sched()
        ok("error during recheck before delete deletes nothing and releases claims", r.status == 500 and survived(r1) and not locks(), (r.status, r.body[:200], locks()))

        # 5) Unusually much compared with what is due: 5 due but read returns every file (125 keys) -> refuse all.
        due = seed("due-many:1", count=5)
        non_due = seed("not-due:1", status="ready", created=old, count=120)
        all_before = [f"vtodo/{f}" for f in due + non_due]
        fault("sweep-claim-all")
        r = sched()
        ok("sweep stops before deleting unusually many compared to due", r.status == 500
           and all(s3.head(k).status == 200 for k in all_before) and len(rows("SELECT id FROM files")) >= len(due) + len(non_due) + 1
           and not locks(), (r.status, r.body[:300], locks()[:3]))

        # 6) Exports are outside its reach; a normal sweep still removes only due pending row/object.
        assert s3.put("exports/latest.json", b'{"run":"x"}', "application/json").status in (200, 201, 204)
        assert s3.put("_exports/keep.bin", b"keep", "application/octet-stream").status in (200, 201, 204)
        r = sched()
        ok("normal sweep succeeds after injected faults are consumed", r.status == 200 and r.json.get("outcome") == "ok", (r.status, r.body[:200]))
        ok("normal sweep deletes due pending rows and objects", all(not rows("SELECT 1 FROM files WHERE id=?", (f,)) and s3.head(f"vtodo/{f}").status == 404 for f in due + c + r1 + d + g),
           ([f for f in due + c + r1 + d + g if rows("SELECT 1 FROM files WHERE id=?", (f,))][:3],))
        ok("normal sweep leaves ready/non-due files and export objects alone",
           all(rows("SELECT 1 FROM files WHERE id=?", (f,)) and s3.head(f"vtodo/{f}").status == 200 for f in non_due)
           and s3.head("exports/latest.json").status == 200 and s3.head("_exports/keep.bin").status == 200)

        # 7) Export writes a verified file; a failing psql leaves the previous latest untouched and no temp file.
        pg = Postgres("vupload"); db_url = pg.url(); binary = build_go(work)
        rc, out, err = go_cli(binary, db_url, ["migrate"]); assert rc == 0, err
        rc, out, err = go_cli(binary, db_url, ["apps", "create", "vtodo", "--max-file", "1MiB", "--max-owner", "2MiB", "--types", "image/png"]); assert rc == 0, err
        pg.psql(f"INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES ('{uuid.uuid4()}', 1, 'o:1', 'a.png', 'image/png', 1, 'pending', '2026-01-01T00:00:00.000000Z', NULL)")
        target = os.path.join(work, "export.json")
        env = dict(os.environ, DATABASE_URL=db_url, TZ="UTC")
        r = subprocess.run(["node", "move/export.mjs", target], cwd=WORKER, env=env, capture_output=True, text=True)
        old_text = open(target).read() if os.path.exists(target) else ""
        ok("export writes complete verified JSON", r.returncode == 0 and json.load(open(target))["version"] == 1 and len(json.load(open(target))["files"]) == 1, (r.returncode, r.stdout, r.stderr))
        fakebin = os.path.join(work, "fakebin"); os.makedirs(fakebin, exist_ok=True)
        open(os.path.join(fakebin, "psql"), "w").write("#!/bin/sh\necho '{\"version\":1,\"apps\":[],\"files\":[],' \nexit 0\n")
        os.chmod(os.path.join(fakebin, "psql"), 0o755)
        r = subprocess.run(["node", "move/export.mjs", target], cwd=WORKER, env=dict(env, PATH=fakebin + ":" + env.get("PATH", "")), capture_output=True, text=True)
        leftovers = [f for f in os.listdir(work) if ".tmp-" in f]
        ok("failed export does not replace the previous export and leaves no temp file", r.returncode != 0 and open(target).read() == old_text and not leftovers, (r.returncode, r.stderr[:200], leftovers))
    finally:
        w.stop(); pg and pg.stop(); shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL SAFETY CHECKS PASSED")

if __name__ == "__main__":
    main()
