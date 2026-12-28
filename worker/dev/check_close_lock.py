"""The closed check is inside every D1 write: hold real requests between the Worker's open-state
check and their write, close, let them go; 503 with Retry-After and no table changes. Close under
20 concurrent writers, then reopen and retry without duplicates. Also guard triggers, idempotent
close/reopen, and R2 safety for held delete and sweep requests."""
import hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile, threading, time, urllib.parse, uuid
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import Worker, S3Client, d1_sqlite, put_presigned, TMP

KEY = "vu_close_lock_key"; AUTH = {"authorization": "Bearer " + KEY}
PNG = b"\x89PNG\r\n\x1a\n" + bytes([7]) * 92
failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1800])

def main():
    work = tempfile.mkdtemp(prefix="vup-lock-", dir=TMP)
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
        def snapshot():
            c = sqlite3.connect(d1, timeout=30); c.row_factory = sqlite3.Row
            try:
                tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '_cf_%' AND name NOT LIKE 'd1_%' ORDER BY name")]
                out = {}
                for t in tables:
                    rs = c.execute('SELECT * FROM "' + t + '"').fetchall()
                    out[t] = sorted(json.dumps({k: r[k] for k in r.keys()}, sort_keys=True, default=str) for r in rs)
                trigs = sorted(r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' ORDER BY name"))
                return json.dumps({"tables": out, "triggers": trigs}, sort_keys=True)
            finally: c.close()
        def triggers(): return [r["name"] for r in rows("SELECT name FROM sqlite_master WHERE type = 'trigger' ORDER BY name")]
        def guard_triggers(): return [r["name"] for r in rows("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE '_vupload_closed_%' ORDER BY name")]
        def close():
            return subprocess.run(["node", "move/close.mjs", "--sqlite", d1], cwd=WORKER, capture_output=True, text=True)
        def reopen():
            return subprocess.run(["node", "move/reopen.mjs", "--sqlite", d1], cwd=WORKER, capture_output=True, text=True)
        def gate(point, action):
            r = w.request("POST", "/__internal/test/gate?point=" + urllib.parse.quote(point) + "&action=" + action)
            if r.status != 200: raise AssertionError(("gate", point, action, r.status, r.body))
        def gate_status(point):
            return w.request("GET", "/__internal/test/gate?point=" + urllib.parse.quote(point) + "&action=status").json
        def wait_arrived(point, n=1, timeout=15):
            end = time.time() + timeout
            while time.time() < end:
                if gate_status(point).get("arrived", 0) >= n: return True
                time.sleep(0.02)
            return False
        def thread(fn):
            box = {}
            def run():
                try: box["r"] = fn()
                except Exception as e: box["err"] = repr(e)
            t = threading.Thread(target=run, daemon=True); t.start(); return t, box
        def declared(owner="o:1", name="p.png"):
            r = w.request("POST", "/v1/uploads", body={"owner": owner, "filename": name, "content_type": "image/png", "size": len(PNG)}, headers=AUTH)
            assert r.status == 201, (r.status, r.body)
            return r.json["file"]["id"], r.json["upload_url"]
        def is_closed_503(r):
            return r is not None and r.status == 503 and (r.header("retry-after") or "").isdigit() and r.json.get("error", {}).get("code") == "unavailable" and "closed" in r.json.get("error", {}).get("message", "")
        def scheduled(): return w.request("GET", "/cdn-cgi/local/scheduled?format=json")

        db("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (1, 'vtodo', ?, 1000000, 100000000, ?, '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')",
           (hashlib.sha256(KEY.encode()).hexdigest(), json.dumps(["image/png"])))
        db("INSERT INTO move_guard (id, opened_at) VALUES (1, '2026-01-01T00:00:00.000000Z')")
        s3 = S3Client(f"http://127.0.0.1:{w.port}/cdn-cgi/local/r2/s3", "vupload-r2")
        base_path = os.path.join(work, "base.json")
        open(base_path, "w").write(json.dumps({"reset": True}))

        # Atomic close, trigger list from sqlite_master, existing triggers kept, idempotent close/reopen.
        before_triggers = triggers()
        db("CREATE TABLE later_added (id INTEGER PRIMARY KEY, note TEXT)")
        rc = close()
        closed_at = rows("SELECT closed_at FROM move_guard WHERE id=1")[0]["closed_at"]
        tables = [r["name"] for r in rows("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '_cf_%' AND name NOT LIKE 'd1_%' AND name NOT IN ('move_guard', 'move_back_baseline', 'move_back_baseline_meta')")]
        ours = guard_triggers()
        ok("close succeeds and guards every app table in one batch", rc.returncode == 0 and "Closed vUpload" in rc.stdout and closed_at and len(ours) == 3 * len(tables) and any(t.endswith("_later_added") for t in ours), (rc.returncode, rc.stdout, rc.stderr, len(ours), len(tables)))
        ok("existing triggers remain after close", set(before_triggers).issubset(set(triggers())), (before_triggers, triggers()))
        blocked = []
        for stmt in ["INSERT INTO later_added (note) VALUES ('x')", "UPDATE apps SET name=name", "DELETE FROM apps"]:
            try: db(stmt); blocked.append(False)
            except sqlite3.IntegrityError as e: blocked.append("app is closed" in str(e))
            except Exception: blocked.append(False)
        ok("BEFORE INSERT/UPDATE/DELETE triggers abort with 'app is closed'", blocked == [True, True, True], blocked)
        rc2 = close()
        ok("repeating close after a lost answer is harmless", rc2.returncode == 0 and "already closed" in rc2.stdout and rows("SELECT closed_at FROM move_guard")[0]["closed_at"] == closed_at and len(guard_triggers()) == 3 * len(tables), (rc2.stdout, rc2.stderr))
        ro = reopen()
        ok("reopen drops exactly guard triggers and keeps existing triggers", ro.returncode == 0 and triggers() == before_triggers and rows("SELECT closed_at FROM move_guard")[0]["closed_at"] is None, (ro.stdout, ro.stderr, triggers(), before_triggers))
        ro2 = reopen()
        ok("repeating reopen after a lost answer is harmless", ro2.returncode == 0 and "already open" in ro2.stdout and triggers() == before_triggers, (ro2.stdout, ro2.stderr))
        db("DROP TABLE later_added")

        # 1. Normal save (create upload): hold after Worker check, close, release -> 503, nothing written.
        gate("create.before_insert", "hold")
        t, box = thread(lambda: w.request("POST", "/v1/uploads", body={"owner": "save:1", "filename": "save.png", "content_type": "image/png", "size": len(PNG)}, headers=AUTH))
        ok("save request paused after Worker check before its insert", wait_arrived("create.before_insert"), gate_status("create.before_insert"))
        c = close()
        ok("close while save held succeeds", c.returncode == 0 and "Closed vUpload" in c.stdout, c.stdout + c.stderr)
        frozen = snapshot()
        gate("create.before_insert", "release")
        t.join(10)
        r = box.get("r")
        ok("held save answers 503 closed with Retry-After", is_closed_503(r), (r and r.status, r and r.header("retry-after"), r and r.body[:160]))
        ok("held save changed no table or trigger after close", snapshot() == frozen)
        ok("held save wrote no files row", rows("SELECT 1 FROM files WHERE owner='save:1'") == [])
        ro = reopen()
        ok("reopen after held save succeeds", ro.returncode == 0 and "Reopened vUpload" in ro.stdout and not guard_triggers(), ro.stdout + ro.stderr)
        r2 = w.request("POST", "/v1/uploads", body={"owner": "save:1", "filename": "save.png", "content_type": "image/png", "size": len(PNG)}, headers=AUTH)
        ok("retry after reopen succeeds, without duplicate rows", r2.status == 201 and len(rows("SELECT 1 FROM files WHERE owner='save:1'")) == 1, (r2.status, r2.body[:160], rows("SELECT 1 FROM files WHERE owner='save:1'")))

        # 2. Upload finish (complete): hold before mark, close, release -> 503, row still pending, object kept.
        fid, upload_url = declared("finish:1", "finish.png")
        assert put_presigned(upload_url, PNG, "image/png").status == 200
        gate("complete.before_mark", "hold")
        t, box = thread(lambda: w.request("POST", f"/v1/files/{fid}/complete", headers=AUTH))
        ok("upload finish paused before marking ready", wait_arrived("complete.before_mark"), gate_status("complete.before_mark"))
        c = close(); ok("close while upload finish held succeeds", c.returncode == 0 and "Closed vUpload" in c.stdout, c.stdout + c.stderr)
        frozen = snapshot()
        gate("complete.before_mark", "release")
        t.join(10)
        r = box.get("r")
        ok("held upload finish answers 503 closed with Retry-After", is_closed_503(r), (r and r.status, r and r.header("retry-after"), r and r.body[:160]))
        ok("held upload finish changed no table or trigger after close", snapshot() == frozen)
        ok("held upload finish left row pending and object present", rows("SELECT status FROM files WHERE id=?", (fid,)) == [{"status": "pending"}] and s3.head(f"vtodo/{fid}").status == 200)
        ro = reopen(); ok("reopen after held upload finish succeeds", ro.returncode == 0 and not guard_triggers(), ro.stdout + ro.stderr)
        r2 = w.request("POST", f"/v1/files/{fid}/complete", headers=AUTH)
        ok("upload finish retry after reopen succeeds once, row ready and lock cleared", r2.status == 200 and rows("SELECT status FROM files WHERE id=?", (fid,)) == [{"status": "ready"}] and not rows("SELECT 1 FROM file_locks") and len(rows("SELECT 1 FROM files WHERE id=?", (fid,))) == 1, (r2.status, r2.body[:160], rows("SELECT * FROM files WHERE id=?", (fid,)), rows("SELECT * FROM file_locks")))

        # 3. Scheduled sweep: hold after claim, close, release -> failed job, no rows/objects deleted.
        stale = str(uuid.uuid4()); stale_key = f"vtodo/{stale}"
        db("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES (?, 1, 'sweep:1', 'old.png', 'image/png', ?, 'pending', '2026-01-01T00:00:00.000000Z', NULL)", (stale, len(PNG)))
        assert s3.put(stale_key, PNG, "image/png").status in (200, 201, 204)
        gate("sweep.locked", "hold")
        t, box = thread(scheduled)
        ok("sweep paused after claiming stale file", wait_arrived("sweep.locked"), gate_status("sweep.locked"))
        c = close(); ok("close while sweep held succeeds", c.returncode == 0 and "Closed vUpload" in c.stdout, c.stdout + c.stderr)
        frozen = snapshot()
        gate("sweep.locked", "release")
        t.join(15)
        r = box.get("r")
        ok("held sweep fails rather than reporting success", r is not None and (r.status != 200 or r.json.get("ok") is False or r.json.get("failed")), (r and r.status, r and r.body[:200]))
        ok("held sweep changed no table or trigger after close", snapshot() == frozen)
        ok("held sweep did not delete the pending row or its R2 object", rows("SELECT status FROM files WHERE id=?", (stale,)) == [{"status": "pending"}] and s3.head(stale_key).status == 200)
        ro = reopen(); ok("reopen after held sweep succeeds", ro.returncode == 0 and not guard_triggers(), ro.stdout + ro.stderr)
        r2 = scheduled()
        ok("sweep after reopen removes the stale pending row and object", r2.status == 200 and not rows("SELECT 1 FROM files WHERE id=?", (stale,)) and s3.head(stale_key).status == 404, (r2.status, r2.body[:160], s3.head(stale_key).status))

        # 4. Ready file delete under way: hold after lock, close, release -> row and object kept, 503.
        ready = str(uuid.uuid4()); ready_key = f"vtodo/{ready}"
        db("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES (?, 1, 'keep:1', 'keep.png', 'image/png', ?, 'ready', '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')", (ready, len(PNG)))
        assert s3.put(ready_key, PNG, "image/png").status in (200, 201, 204)
        gate("delete.locked", "hold")
        t, box = thread(lambda: w.request("DELETE", f"/v1/files/{ready}", headers=AUTH))
        ok("delete ready file paused holding lock", wait_arrived("delete.locked"), gate_status("delete.locked"))
        c = close(); ok("close while delete held succeeds", c.returncode == 0 and "Closed vUpload" in c.stdout, c.stdout + c.stderr)
        frozen = snapshot()
        gate("delete.locked", "release")
        t.join(10)
        r = box.get("r")
        ok("held delete answers 503 closed with Retry-After", is_closed_503(r), (r and r.status, r and r.header("retry-after"), r and r.body[:160]))
        ok("held delete changed no table or trigger after close", snapshot() == frozen)
        ok("held delete did not delete the ready row or its referenced R2 object", rows("SELECT status FROM files WHERE id=?", (ready,)) == [{"status": "ready"}] and s3.head(ready_key).status == 200)
        ro = reopen(); ok("reopen after held delete succeeds", ro.returncode == 0 and not guard_triggers(), ro.stdout + ro.stderr)
        r2 = w.request("DELETE", f"/v1/files/{ready}", headers=AUTH)
        ok("delete after reopen removes the row and object", r2.status == 204 and not rows("SELECT 1 FROM files WHERE id=?", (ready,)) and s3.head(ready_key).status == 404, (r2.status, r2.body[:120], s3.head(ready_key).status))

        # 5. Close under load: 20 writers completed a first wave; a second wave of 20 is in flight
        #    (held after their check before insert), close, snapshot, release, wait, compare.
        N = 20
        def create(n):
            return w.request("POST", "/v1/uploads", body={"owner": f"load:{n}", "filename": f"load-{n}.png", "content_type": "image/png", "size": len(PNG)}, headers=AUTH)
        first_threads = [thread(lambda n=n: create(n)) for n in range(N)]
        for t, b in first_threads: t.join(10)
        first_res = [b.get("r") for t, b in first_threads]
        ok("first wave of 20 writers all succeeded", all(r and r.status == 201 for r in first_res) and len(rows("SELECT 1 FROM files WHERE owner LIKE 'load:%'")) == N, ([r and r.status for r in first_res], len(rows("SELECT 1 FROM files WHERE owner LIKE 'load:%'"))))
        gate("create.before_insert", "hold")
        second_threads = [(lambda n: (lambda: create(n)))(n) for n in range(100, 100 + N)]
        boxes = [thread(fn) for fn in second_threads]
        ok("second wave of 20 writers all paused after check before write", wait_arrived("create.before_insert", N, 20), gate_status("create.before_insert"))
        c = close(); ok("close during 20-writer load succeeds", c.returncode == 0 and "Closed vUpload" in c.stdout, c.stdout + c.stderr)
        frozen = snapshot()
        gate("create.before_insert", "release")
        for t, b in boxes: t.join(15)
        statuses = sorted(set(b.get("r").status for t, b in boxes if b.get("r")))
        ok("close under load: all 20 blocked writers answer 503 closed with Retry-After", all(is_closed_503(b.get("r")) for t, b in boxes) and statuses == [503] and all(not t.is_alive() for t, b in boxes), ([b.get("r") and b.get("r").status for t, b in boxes], [b.get("err") for t, b in boxes if b.get("err")]))
        ok("close under load: state after all writers finished is byte for byte the same", snapshot() == frozen)
        ok("every success before close is in the closed state and no blocked write is", len(rows("SELECT 1 FROM files WHERE owner LIKE 'load:%' AND CAST(SUBSTR(owner, 6) AS INTEGER) < 100")) == N and all(not rows("SELECT 1 FROM files WHERE owner=?", (f"load:{n}",)) for n in range(100, 100 + N)))
        ro = reopen(); ok("reopen after load succeeds", ro.returncode == 0 and not guard_triggers(), ro.stdout + ro.stderr)
        retries = [create(n) for n in range(100, 100 + N)]
        ok("all 20 blocked writes retried cleanly once after reopen", all(r.status == 201 for r in retries) and all(len(rows("SELECT 1 FROM files WHERE owner=?", (f"load:{n}",))) == 1 for n in range(N)) and all(len(rows("SELECT 1 FROM files WHERE owner=?", (f"load:{n}",))) == 1 for n in range(100, 100 + N)), ([r.status for r in retries], len(rows("SELECT 1 FROM files"))))
    finally:
        w.stop(); shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL CLOSE LOCK CHECKS PASSED")

if __name__ == "__main__":
    main()
