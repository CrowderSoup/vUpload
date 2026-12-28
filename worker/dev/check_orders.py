"""Injected-pause order tests for upload completion/deletion/sweeping: two completes, a reject,
a delete or a sweep at the same time never leave a ready row without its object."""
import hashlib, json, os, shutil, sqlite3, sys, tempfile, threading, time, urllib.parse
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import Worker, S3Client, d1_sqlite, put_presigned, TMP

KEY = "vu_vtodo_orders_key"
AUTH = {"authorization": "Bearer " + KEY}
PNG = b"\x89PNG\r\n\x1a\n" + bytes([1]) * 92
failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1600])

def gate(w, point, action):
    r = w.request("POST", f"/__internal/test/gate?point={urllib.parse.quote(point)}&action={action}")
    assert r.status == 200, (r.status, r.body)
    return r

def gate_status(w, point):
    r = w.request("GET", f"/__internal/test/gate?point={urllib.parse.quote(point)}&action=status")
    return r.json

def wait_arrived(w, point, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        if gate_status(w, point).get("arrived", 0) >= 1: return True
        time.sleep(0.02)
    return False

def thread(fn):
    box = {}
    def run():
        try: box["r"] = fn()
        except Exception as e: box["err"] = repr(e)
    t = threading.Thread(target=run, daemon=True); t.start(); return t, box

def main():
    work = tempfile.mkdtemp(prefix="vup-orders-", dir=TMP)
    w = Worker(work, bucket="vupload-r2")
    try:
        d1 = d1_sqlite(work)
        c = sqlite3.connect(d1, timeout=20)
        c.execute("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (1, 'vtodo', ?, 10000000, 100000000, ?, '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')",
                  (hashlib.sha256(KEY.encode()).hexdigest(), json.dumps(["image/png"])))
        c.execute("INSERT OR IGNORE INTO move_guard (id, opened_at) VALUES (1, '2026-01-01T00:00:00.000000Z')")
        c.commit(); c.close()
        base = f"http://127.0.0.1:{w.port}/cdn-cgi/local/r2/s3"
        s3 = S3Client(base, "vupload-r2")
        def rows(sql, params=()):
            c = sqlite3.connect(d1, timeout=20); c.row_factory = sqlite3.Row
            try: return [dict(r) for r in c.execute(sql, params).fetchall()]
            finally: c.close()
        def sql(sql, params=()):
            c = sqlite3.connect(d1, timeout=20)
            try: c.execute(sql, params); c.commit()
            finally: c.close()
        def ready_without_object():
            bad = []
            for r in rows("SELECT f.id, a.name AS app_name FROM files f JOIN apps a ON a.id=f.app_id WHERE f.status='ready'"):
                key = f"{r['app_name']}/{r['id']}"
                h = s3.head(key)
                if h.status != 200: bad.append(key)
            return bad
        def declare_file(owner="o:1"):
            r = w.request("POST", "/v1/uploads", body={"owner": owner, "filename": "p.png", "content_type": "image/png", "size": len(PNG)}, headers=AUTH)
            assert r.status == 201, (r.status, r.body)
            fid = r.json["file"]["id"]
            assert put_presigned(r.json["upload_url"], PNG, "image/png").status == 200
            return fid, f"vtodo/{fid}"
        def complete(fid): return w.request("POST", f"/v1/files/{fid}/complete", headers=AUTH)

        # A: two completes; first holds lock before marking ready; second must wait, then both see ready+object
        fid, key = declare_file()
        gate(w, "complete.before_mark", "hold")
        t1, b1 = thread(lambda: complete(fid))
        ok("A: first complete reaches pause before mark", wait_arrived(w, "complete.before_mark"), gate_status(w, "complete.before_mark"))
        t2, b2 = thread(lambda: complete(fid))
        time.sleep(0.25)
        r1 = rows("SELECT status FROM files WHERE id=?", (fid,))
        ok("A: second complete waits on the lock while first is paused; row still pending",
           t1.is_alive() and t2.is_alive() and r1 and r1[0]["status"] == "pending" and not ready_without_object(), (t1.is_alive(), t2.is_alive(), r1))
        gate(w, "complete.before_mark", "release")
        t1.join(8); t2.join(8)
        ok("A: after release both completes return 200 idempotently and ready row has its object",
           b1.get("r") and b2.get("r") and b1["r"].status == 200 and b2["r"].status == 200 and rows("SELECT status FROM files WHERE id=?", (fid,))[0]["status"] == "ready" and s3.head(key).status == 200 and not ready_without_object(),
           (b1, b2, ready_without_object()))

        # B: rejecting complete deletes object then pauses before row delete; concurrent complete waits; row is removed
        fid, key = declare_file()
        assert s3.put(key, PNG, "image/jpeg").status in (200, 201, 204)  # wrong stored type => reject
        gate(w, "complete.after_reject_delete", "hold")
        tr, br = thread(lambda: complete(fid))
        ok("B: rejecting complete reaches pause after object delete", wait_arrived(w, "complete.after_reject_delete"), gate_status(w, "complete.after_reject_delete"))
        rmid = rows("SELECT status FROM files WHERE id=?", (fid,))
        ok("B: at paused reject the object is gone, only the pending row remains (no ready row)",
           s3.head(key).status == 404 and rmid and rmid[0]["status"] == "pending" and not ready_without_object(), (s3.head(key).status, rmid))
        t2, b2 = thread(lambda: complete(fid))
        time.sleep(0.25)
        ok("B: concurrent complete waits for reject's row lock", t2.is_alive() and tr.is_alive(), (tr.is_alive(), t2.is_alive()))
        gate(w, "complete.after_reject_delete", "release")
        tr.join(8); t2.join(8)
        rej = br.get("r"); other = b2.get("r")
        ok("B: reject answers 422, waiting complete answers 404, row/object gone, no ready-orphan",
           rej and other and rej.status == 422 and rej.json["error"]["code"] == "upload_rejected" and other.status == 404 and not rows("SELECT 1 FROM files WHERE id=?", (fid,)) and s3.head(key).status == 404 and not ready_without_object(),
           (rej and (rej.status, rej.body), other and other.status, ready_without_object()))

        # C1: delete holds lock before object delete; complete waits; delete wins
        fid, key = declare_file()
        gate(w, "delete.locked", "hold")
        td, bd = thread(lambda: w.request("DELETE", f"/v1/files/{fid}", headers=AUTH))
        ok("C1: delete reaches pause holding lock", wait_arrived(w, "delete.locked"), gate_status(w, "delete.locked"))
        tc, bc = thread(lambda: complete(fid))
        time.sleep(0.25)
        ok("C1: concurrent complete waits while delete holds lock", tc.is_alive() and td.is_alive() and rows("SELECT status FROM files WHERE id=?", (fid,))[0]["status"] == "pending", (tc.is_alive(), td.is_alive()))
        gate(w, "delete.locked", "release")
        td.join(8); tc.join(8)
        ok("C1: delete 204, waiting complete 404, no row/object, invariant holds",
           bd.get("r") and bd["r"].status == 204 and bc.get("r") and bc["r"].status == 404 and not rows("SELECT 1 FROM files WHERE id=?", (fid,)) and s3.head(key).status == 404 and not ready_without_object(),
           (bd.get("r") and bd["r"].status, bc.get("r") and bc["r"].status, ready_without_object()))

        # C2: complete holds lock before mark; delete waits; complete marks ready, then delete removes row+object
        fid, key = declare_file()
        gate(w, "complete.before_mark", "hold")
        tc, bc = thread(lambda: complete(fid))
        assert wait_arrived(w, "complete.before_mark")
        td, bd = thread(lambda: w.request("DELETE", f"/v1/files/{fid}", headers=AUTH))
        time.sleep(0.25)
        ok("C2: delete waits while complete holds lock", td.is_alive() and tc.is_alive(), (td.is_alive(), tc.is_alive()))
        gate(w, "complete.before_mark", "release")
        tc.join(8); td.join(8)
        ok("C2: complete 200 then delete 204, final row/object gone, never ready-without-object",
           bc.get("r") and bc["r"].status == 200 and bd.get("r") and bd["r"].status == 204 and not rows("SELECT 1 FROM files WHERE id=?", (fid,)) and s3.head(key).status == 404 and not ready_without_object(),
           (bc.get("r") and bc["r"].status, bd.get("r") and bd["r"].status, ready_without_object()))

        # D1: sweep holds a batch lock before R2 delete; complete waits; sweep wins
        old = time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime(time.time() - 25 * 3600))
        fid, key = declare_file()
        sql("UPDATE files SET created_at=? WHERE id=?", (old, fid))
        gate(w, "sweep.locked", "hold")
        ts, bs = thread(lambda: w.request("GET", "/cdn-cgi/local/scheduled?format=json"))
        ok("D1: sweep reaches pause after locking stale pending batch", wait_arrived(w, "sweep.locked"), gate_status(w, "sweep.locked"))
        tc, bc = thread(lambda: complete(fid))
        time.sleep(0.25)
        rmid = rows("SELECT status FROM files WHERE id=?", (fid,))
        ok("D1: complete waits on sweep lock; row still pending and object still exists",
           tc.is_alive() and ts.is_alive() and rmid and rmid[0]["status"] == "pending" and s3.head(key).status == 200 and not ready_without_object(), (tc.is_alive(), ts.is_alive(), rmid))
        gate(w, "sweep.locked", "release")
        ts.join(8); tc.join(8)
        ok("D1: sweep 200 deletes row/object, waiting complete 404, no ready-orphan",
           bs.get("r") and bs["r"].status == 200 and bc.get("r") and bc["r"].status == 404 and not rows("SELECT 1 FROM files WHERE id=?", (fid,)) and s3.head(key).status == 404 and not ready_without_object(),
           (bs.get("r") and bs["r"].status, bc.get("r") and bc["r"].status, ready_without_object()))

        # D2: complete holds lock on a stale pending file; sweep must skip the locked row, not delete its object
        fid, key = declare_file()
        sql("UPDATE files SET created_at=? WHERE id=?", (old, fid))
        gate(w, "complete.before_mark", "hold")
        tc, bc = thread(lambda: complete(fid))
        assert wait_arrived(w, "complete.before_mark")
        rs = w.request("GET", "/cdn-cgi/local/scheduled?format=json")
        ok("D2: sweep skips a row locked by an in-flight complete", rs.status == 200 and s3.head(key).status == 200 and rows("SELECT status FROM files WHERE id=?", (fid,))[0]["status"] == "pending", (rs.status, rs.body[:100]))
        gate(w, "complete.before_mark", "release")
        tc.join(8)
        ok("D2: complete then marks ready and its object is still there",
           bc.get("r") and bc["r"].status == 200 and rows("SELECT status FROM files WHERE id=?", (fid,))[0]["status"] == "ready" and s3.head(key).status == 200 and not ready_without_object(),
           (bc.get("r") and bc["r"].status, ready_without_object()))

        # U1: delete removes the R2 object first and the row after it. Stopped between the two, the
        # object is gone and the row still exists (pending), so a retry finishes and nothing is orphaned.
        fid, key = declare_file("order:1")
        assert complete(fid).status == 200
        gate(w, "delete.after_object", "hold")
        td, bd = thread(lambda: w.request("DELETE", f"/v1/files/{fid}", headers=AUTH))
        ok("U1: single delete pauses after the object is deleted, before the row", wait_arrived(w, "delete.after_object"), gate_status(w, "delete.after_object"))
        mid = rows("SELECT status FROM files WHERE id=?", (fid,))
        ok("U1: at the pause the object is gone and the row still exists (not dropped first)",
           s3.head(key).status == 404 and mid and mid[0]["status"] == "pending" and not ready_without_object(),
           (s3.head(key).status, mid, ready_without_object()))
        gate(w, "delete.after_object", "release")
        td.join(8)
        ok("U1: after release the row is gone and delete answered 204",
           bd.get("r") and bd["r"].status == 204 and not rows("SELECT 1 FROM files WHERE id=?", (fid,)),
           (bd.get("r") and bd["r"].status, rows("SELECT 1 FROM files WHERE id=?", (fid,))))

        # U1 owner delete: objects first, rows after.
        o1, k1 = declare_file("order:2"); assert complete(o1).status == 200
        o2, k2 = declare_file("order:2"); assert complete(o2).status == 200
        gate(w, "owner.after_object", "hold")
        tdo, bdo = thread(lambda: w.request("DELETE", "/v1/owners/order:2", headers=AUTH))
        ok("U1 owner delete pauses after objects are deleted, before rows", wait_arrived(w, "owner.after_object"), gate_status(w, "owner.after_object"))
        left = rows("SELECT id FROM files WHERE owner='order:2' ORDER BY id")
        ok("U1 owner delete: objects gone and rows still there at the pause",
           s3.head(k1).status == 404 and s3.head(k2).status == 404 and len(left) == 2 and not ready_without_object(),
           (s3.head(k1).status, s3.head(k2).status, left))
        gate(w, "owner.after_object", "release")
        tdo.join(8)
        ok("U1 owner delete finishes with 204? 200 deleted=2 and no rows",
           bdo.get("r") and bdo.get("r").status == 200 and bdo.get("r").json == {"deleted": 2} and not rows("SELECT 1 FROM files WHERE owner='order:2'"),
           (bdo.get("r") and (bdo.get("r").status, bdo.get("r").body), rows("SELECT 1 FROM files WHERE owner='order:2'")))
    finally:
        w.stop(); shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL ORDER CHECKS PASSED")

if __name__ == "__main__":
    main()
