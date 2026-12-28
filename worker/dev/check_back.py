"""Rehearse the way back after opening: move old Go/Postgres/Spaces -> D1/R2, open, upload 5,
delete 2, dry-run back, apply back, verify old Postgres and Spaces; deleted old objects stay."""
import hashlib, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, uuid
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import (Postgres, S3Standin, Worker, S3Client, build_go, go_cli, GoServer, put_presigned,
                        d1_sqlite, ACCESS, SECRET, TMP)

failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1800])

def node(args, env, check=True):
    r = subprocess.run(["node"] + args, cwd=WORKER, capture_output=True, text=True, env=env)
    if check and r.returncode != 0: raise RuntimeError(f"node {args[:2]} failed:\n{r.stdout}\n{r.stderr}")
    return r

def main():
    pg = Postgres("vupload"); s3 = None; go = None; w = None
    work = tempfile.mkdtemp(prefix="vup-back-", dir=TMP)
    try:
        binary = build_go(work); db_url = pg.url()
        rc, out, err = go_cli(binary, db_url, ["migrate"]); assert rc == 0, err
        rc, out, err = go_cli(binary, db_url, ["apps", "create", "vtodo", "--max-file", "10MiB", "--max-owner", "100MiB", "--types", "image/png"]); assert rc == 0, err
        key = out.strip().splitlines()[-1]
        s3 = S3Standin(["crowdersoup-vupload"])
        go = GoServer(binary, db_url, s3.endpoint, "crowdersoup-vupload")
        auth = {"authorization": "Bearer " + key}
        def png(i): return b"\x89PNG\r\n\x1a\n" + bytes([i % 256]) * 92
        def upload_via_go(owner, name, data):
            r = go.request("POST", "/v1/uploads", body={"owner": owner, "filename": name, "content_type": "image/png", "size": len(data)}, headers=auth)
            assert r.status == 201, (r.status, r.body)
            body = r.json
            assert put_presigned(body["upload_url"], data, "image/png").status == 200
            r = go.request("POST", f"/v1/files/{body['file']['id']}/complete", headers=auth)
            assert r.status == 200, (r.status, r.body)
            return body["file"]["id"]
        old_ids = {}
        for i in range(4):
            d = png(i + 10)
            old_ids[upload_via_go("workspace:1", f"old-{i}.png", d)] = d
        # M8: a file the old server says is ready, whose object it has lost.
        lost_id = upload_via_go("workspace:1", "lost.png", png(9))
        S3Client(s3.endpoint, "crowdersoup-vupload").delete(f"vtodo/{lost_id}"); confirm = ["--confirm-old-missing", lost_id]
        go.stop(); go = None

        state = os.path.join(work, "state")
        w0 = Worker(state, bucket="vupload-r2"); w0.stop()
        d1 = d1_sqlite(state)
        base_env = dict(os.environ, DATABASE_URL=db_url, TZ="UTC",
                        SPACES_ENDPOINT=s3.endpoint, SPACES_REGION="auto", SPACES_ACCESS_KEY_ID=ACCESS,
                        SPACES_SECRET_ACCESS_KEY=SECRET, SPACES_BUCKET="crowdersoup-vupload",
                        VUPLOAD_D1_SQLITE=d1)
        exp_path = os.path.join(work, "exp.json")
        r = node(["move/export.mjs", exp_path], base_env); assert r.returncode == 0, r.stderr
        r = node(["move/load.mjs", exp_path, "--sqlite", d1], base_env); assert r.returncode == 0, r.stderr

        w = Worker(state, bucket="vupload-r2")
        r2_env = dict(base_env,
                      R2_ENDPOINT=f"http://127.0.0.1:{w.port}/cdn-cgi/local/r2/s3", R2_REGION="auto",
                      R2_ACCESS_KEY_ID=ACCESS, R2_SECRET_ACCESS_KEY=SECRET, R2_BUCKET="vupload-r2")
        r = node(["move/copy.mjs", "--sqlite", d1], r2_env); assert r.returncode == 0, (r.stdout, r.stderr)
        r = node(["move/verify.mjs", "--sqlite", d1, *confirm], r2_env); assert r.returncode == 0, (r.stdout, r.stderr)
        r = node(["move/open.mjs", "--sqlite", d1, *confirm], r2_env); assert r.returncode == 0, (r.stdout, r.stderr)
        ok("move opened after verify", "Opened vUpload" in r.stdout, r.stdout + r.stderr)

        # Upload 5 new files through the opened Worker.
        def upload_worker(i):
            data = png(i + 40)
            r = w.request("POST", "/v1/uploads", body={"owner": "workspace:1", "filename": f"new-{i}.png", "content_type": "image/png", "size": len(data)}, headers=auth)
            assert r.status == 201, (r.status, r.body)
            body = r.json
            pr = put_presigned(body["upload_url"], data, "image/png")
            assert pr.status == 200, (pr.status, pr.body)
            r = w.request("POST", f"/v1/files/{body['file']['id']}/complete", headers=auth)
            assert r.status == 200, (r.status, r.body)
            return body["file"]["id"], data
        new_ids = {}
        for i in range(5):
            fid, data = upload_worker(i); new_ids[fid] = data
        # Delete 2 of the old files on the new side.
        deleted = list(old_ids)[:2]
        for fid in deleted:
            r = w.request("DELETE", f"/v1/files/{fid}", headers=auth); assert r.status == 204, (r.status, r.body)

        old_spaces = S3Client(s3.endpoint, "crowdersoup-vupload")
        new_r2 = S3Client(f"http://127.0.0.1:{w.port}/cdn-cgi/local/r2/s3", "vupload-r2")
        def pg_ids():
            return set(pg.psql("SELECT id::text FROM files").splitlines())
        def old_keys(): return set(old_spaces.list())
        def r2_keys(): return set(new_r2.list())
        def d1_rows():
            c = sqlite3.connect(d1, timeout=20); c.row_factory = sqlite3.Row
            try: return [dict(r) for r in c.execute("SELECT id, app_id, owner, filename, content_type, size, status, created_at, completed_at FROM files ORDER BY created_at, id")]
            finally: c.close()

        # Back must refuse while the new app is still open.
        r = node(["move/back.mjs", "--sqlite", d1, "--dry-run"], r2_env, check=False)
        ok("back dry run refuses while the new app is still open",
           r.returncode != 0 and "still open" in r.stderr and "close" in r.stderr, (r.returncode, r.stderr[:400]))

        # Declare an upload before close; its presigned PUT lands between close and back.
        late_data = png(99)
        r = w.request("POST", "/v1/uploads", body={"owner": "workspace:1", "filename": "late-between.png", "content_type": "image/png", "size": len(late_data)}, headers=auth)
        assert r.status == 201, (r.status, r.body)
        late_body = r.json; late_id = late_body["file"]["id"]; late_key = f"vtodo/{late_id}"
        c = sqlite3.connect(d1, timeout=20)
        try:
            c.execute("UPDATE files SET created_at = '2026-01-01T00:00:00.000000Z' WHERE id = ?", (late_id,)); c.commit()
        finally:
            c.close()

        # M9: so many new rows that their SQL is over what Linux takes in one argument: 128 KB, or 512 KB with 16 KB pages.
        BULK = 5000
        c = sqlite3.connect(d1, timeout=20)
        try:
            app_id = c.execute("SELECT id FROM apps").fetchone()[0]
            c.executemany("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at) VALUES (?, ?, 'workspace:1', ?, 'image/png', 1, 'pending', '2026-01-01T00:00:00.000000Z')",
                          [(str(uuid.uuid4()), app_id, f"it's \\ :name {i} " + "x" * 200 + ".png") for i in range(BULK)]); c.commit()
        finally: c.close()

        # M12: since opening, the key was rotated and a limit and a type changed.
        r = node(["admin/apps.mjs", "apps", "rotate-key", "vtodo", "--sqlite", d1], r2_env); new_key = r.stdout.strip().splitlines()[-1]
        node(["admin/apps.mjs", "apps", "update", "vtodo", "--max-file", "20MiB", "--types", "image/png,application/pdf", "--sqlite", d1], r2_env)
        auth = {"authorization": "Bearer " + new_key}

        r = node(["move/close.mjs", "--sqlite", d1], r2_env)
        ok("close command marks the new app closed", r.returncode == 0 and "Closed vUpload" in r.stdout, (r.returncode, r.stdout, r.stderr))
        w.request("POST", "/__internal/test/reset")
        # A new API request is refused while closed, but the already-signed PUT still arrives.
        ra = w.request("POST", "/v1/uploads", body={"owner": "workspace:1", "filename": "refused.png", "content_type": "image/png", "size": 1}, headers=auth)
        pr = put_presigned(late_body["upload_url"], late_data, "image/png")
        rcpl = w.request("POST", f"/v1/files/{late_id}/complete", headers=auth)
        rs = w.request("GET", "/cdn-cgi/local/scheduled?format=json")
        c = sqlite3.connect(d1, timeout=20); c.row_factory = sqlite3.Row
        try: late_row = dict(c.execute("SELECT status FROM files WHERE id = ?", (late_id,)).fetchone())
        finally: c.close()
        ok("upload arriving between close and back: new API upload 503, pre-signed PUT lands, complete 503, sweep off",
           ra.status == 503 and (ra.header("retry-after") or "").isdigit() and pr.status == 200
           and rcpl.status == 503 and rs.status == 200 and late_row["status"] == "pending"
           and new_r2.head(late_key).status == 200 and w.request("GET", "/__internal/test/counters").json.get("r2DeleteKeys", 0) == 0,
           (ra.status, pr.status, rcpl.status, rs.status, late_row, new_r2.head(late_key).status, w.request("GET", "/__internal/test/counters").json))

        orphan_key = "vtodo/orphan-after-close"
        ok("an unreferenced R2 object written after close is in the bucket",
           new_r2.put(orphan_key, b"orphan bytes after close", "image/png").status in (200, 201, 204) and new_r2.head(orphan_key).status == 200,
           new_r2.head(orphan_key).status)
        def guard_trigger_count():
            c = sqlite3.connect(d1, timeout=20)
            try: return c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='trigger' AND name LIKE '_vupload_closed_%'").fetchone()[0]
            finally: c.close()
        ok("close created guard triggers on the tables", guard_trigger_count() >= 9, guard_trigger_count())
        before_pg = pg_ids(); before_old = old_keys(); before_r2 = r2_keys()
        ok("rehearsal state: 5 ready added, 1 pending upload arrived after close, 2 deleted, R2/Spaces differ",
           len(new_ids) == 5 and {f"vtodo/{i}" for i in new_ids}.issubset(before_r2) and late_key in before_r2 and orphan_key in before_r2 and late_key not in before_old and orphan_key not in before_old
           and set(deleted).issubset(before_pg) and late_id not in before_pg
           and not ({f"vtodo/{i}" for i in deleted} & before_r2)
           and before_old == {f"vtodo/{i}" for i in old_ids}, (len(new_ids), len(before_pg), len(before_r2), len(before_old), late_key in before_r2))

        # Old-side additions, changes and deletions since the move snapshot stop back before any write.
        pg.psql("CREATE TABLE proof_old_files AS SELECT * FROM files")
        changed_id = next(iter(old_ids))
        deleted_id = list(old_ids)[1]
        old_added_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        app_id = int(pg.psql("SELECT id FROM apps ORDER BY id LIMIT 1"))
        pg.psql(f"UPDATE files SET filename = 'SECRET-OLD-FILENAME.png' WHERE id = '{changed_id}'")
        pg.psql(f"DELETE FROM files WHERE id = '{deleted_id}'")
        pg.psql(f"INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES ('{old_added_id}', {app_id}, 'workspace:1', 'old-added.png', 'image/png', 10, 'ready', '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')")
        r = node(["move/back.mjs", "--sqlite", d1, "--apply", *confirm], r2_env, check=False)
        old_conflicts = [ln for ln in r.stderr.splitlines() if ln.startswith("CONFLICT ")]
        ok("back refuses old-side added, changed and deleted rows since the move snapshot, naming only table and row",
           r.returncode != 0 and len(old_conflicts) == 3 and all(re.fullmatch(r"CONFLICT files row \d+", ln) for ln in old_conflicts)
           and "SECRET-OLD-FILENAME" not in (r.stdout + r.stderr)
           and old_added_id not in (r.stdout + r.stderr) and changed_id not in (r.stdout + r.stderr)
           and pg.psql(f"SELECT filename FROM files WHERE id = '{changed_id}'") == "SECRET-OLD-FILENAME.png"
           and pg.psql(f"SELECT COUNT(*) FROM files WHERE id = '{old_added_id}'") == "1"
           and pg.psql(f"SELECT COUNT(*) FROM files WHERE id = '{deleted_id}'") == "0"
           and old_keys() == before_old and r2_keys() == before_r2,
           (r.returncode, r.stderr[:700], old_conflicts))
        pg.psql("DELETE FROM files")
        pg.psql("INSERT INTO files SELECT * FROM proof_old_files")
        pg.psql("DROP TABLE proof_old_files")
        ok("test restored old files before the back rehearsal", pg_ids() == before_pg, (len(pg_ids()), len(before_pg)))

        # Dry run first: no writes anywhere.
        r = node(["move/back.mjs", "--sqlite", d1, "--dry-run"], r2_env, check=False)
        ok("M8 back names a missing file nobody confirmed", r.returncode != 0 and f"--confirm-old-missing {lost_id}" in r.stderr, (r.returncode, r.stderr[:400]))
        r = node(["move/back.mjs", "--sqlite", d1, "--dry-run", *confirm], r2_env, check=False)
        ok("back dry run after close plans 6 additions, 2 old row deletions, 6 object copies, no changes",
           r.returncode == 0 and f"add {6 + BULK} files" in r.stdout and "KNOWN OLD FAULT" in r.stdout and "delete 2 old Postgres rows" in r.stdout and "copy 6 objects" in r.stdout and "PLAN update app 1 vtodo: key_hash, max_file_bytes, allowed_types, key_rotated_at" in r.stdout
           and "no changes made" in r.stdout and pg_ids() == before_pg and old_keys() == before_old and r2_keys() == before_r2,
           (r.returncode, r.stdout[:700], r.stderr[:400]))

        # Never overwrite an old object: plant different bytes at one new key in old Spaces; dry-run/apply must refuse.
        conflict_key = f"vtodo/{next(iter(new_ids))}"
        old_spaces.put(conflict_key, b"an old object with other bytes", "image/png")
        r = node(["move/back.mjs", "--sqlite", d1, "--apply", *confirm], r2_env, check=False)
        ok("back refuses to overwrite an old Spaces object with different bytes", r.returncode != 0 and "different bytes" in r.stderr
           and old_spaces.get(conflict_key).raw == b"an old object with other bytes" and pg_ids() == before_pg,
           (r.returncode, r.stderr[:400]))
        old_spaces.delete(conflict_key)
        ok("test cleanup restored old Spaces before apply", old_keys() == before_old)

        r = node(["move/back.mjs", "--sqlite", d1, "--apply", *confirm], {**r2_env, "VUPLOAD_TEST_CUT_AFTER_PG": "1"}, check=False)
        ok("cut after Postgres commit before baseline promotion leaves a pending baseline",
           r.returncode != 0 and "before the pending baseline" in r.stderr and pg_ids() == {f["id"] for f in d1_rows()},
           (r.returncode, r.stderr[:500]))
        c = sqlite3.connect(d1, timeout=20)
        try: pending_meta = c.execute("SELECT rows, checksum FROM move_back_baseline_meta WHERE state = 'pending'").fetchone()
        finally: c.close()
        c = sqlite3.connect(d1, timeout=20)
        try: c.execute("DELETE FROM move_back_baseline_meta WHERE state = 'pending'"); c.commit()
        finally: c.close()
        r = node(["move/back.mjs", "--sqlite", d1, "--apply", *confirm], r2_env, check=False)
        ok("partial pending baseline without count/checksum is refused when complete conflicts",
           r.returncode != 0 and "CONFLICT files" in r.stderr and "nothing written" in r.stderr
           and pg_ids() == {f["id"] for f in d1_rows()}, (r.returncode, r.stderr[:500]))
        c = sqlite3.connect(d1, timeout=20)
        try: c.execute("INSERT INTO move_back_baseline_meta (state, rows, checksum) VALUES ('pending', ?, ?)", pending_meta); c.commit()
        finally: c.close()
        r = node(["move/back.mjs", "--sqlite", d1, "--apply", *confirm], r2_env, check=False)
        ok("back after that cut accepts the pending baseline, changes nothing and promotes it",
           r.returncode == 0 and "Back applied" in r.stdout and "add 0 files" in r.stdout and "update 0" in r.stdout
           and "delete 0 old Postgres rows" in r.stdout and "copy 0 objects" in r.stdout, (r.returncode, r.stdout, r.stderr))
        r = node(["move/back.mjs", "--sqlite", d1, "--apply", *confirm], r2_env, check=False)
        ok("back apply succeeds and verifies", r.returncode == 0 and "Back applied" in r.stdout and "verified" in r.stdout, (r.returncode, r.stdout, r.stderr))
        after_pg = pg_ids(); after_old = old_keys(); after_r2 = r2_keys(); d1_files = d1_rows()
        ok("old Postgres files now match new D1 exactly (4 + 1 lost - 2 + 5 + 1 pending, and the bulk rows)",
           after_pg == {f["id"] for f in d1_files} and len(after_pg) == 9 + BULK and after_r2 == {f"vtodo/{i}" for i in [*old_ids, *new_ids, late_id] if i not in deleted} | {orphan_key},
           (len(after_pg), len(d1_files), len(after_r2)))
        ok("back followed the database, not an R2 listing: unreferenced R2 object was not copied to old Spaces",
           old_spaces.head(orphan_key).status == 404 and guard_trigger_count() >= 9, (old_spaces.head(orphan_key).status, guard_trigger_count()))
        ok("upload that arrived between close and back is in old Postgres (pending) and old Spaces",
           next(f for f in d1_files if f["id"] == late_id)["status"] == "pending"
           and old_spaces.head(late_key).status == 200 and old_spaces.get(late_key).raw == late_data
           and pg.psql(f"SELECT status FROM files WHERE id = '{late_id}'") == "pending",
           (next(f for f in d1_files if f["id"] == late_id), old_spaces.head(late_key).status))
        # Going back again with the old app untouched stays possible; old-side change since then stops it.
        r = node(["move/back.mjs", "--sqlite", d1, "--apply", *confirm], r2_env, check=False)
        ok("second way back with old app untouched succeeds and changes nothing",
           r.returncode == 0 and "Back applied" in r.stdout and "add 0 files" in r.stdout and "update 0" in r.stdout
           and "delete 0 old Postgres rows" in r.stdout and "copy 0 objects" in r.stdout, (r.returncode, r.stdout, r.stderr))
        mut_id = next(iter(new_ids))
        orig_name = pg.psql(f"SELECT filename FROM files WHERE id = '{mut_id}'")
        pg.psql(f"UPDATE files SET filename = 'SECRET-OLD-AFTER-BACK.png' WHERE id = '{mut_id}'")
        r = node(["move/back.mjs", "--sqlite", d1, "--apply", *confirm], r2_env, check=False)
        last_conflicts = [ln for ln in r.stderr.splitlines() if ln.startswith("CONFLICT ")]
        ok("second way back refuses an old-side change since the last way back, naming only table and row",
           r.returncode != 0 and len(last_conflicts) == 1 and re.fullmatch(r"CONFLICT files row \d+", last_conflicts[0])
           and "SECRET-OLD-AFTER-BACK" not in (r.stdout + r.stderr) and mut_id not in (r.stdout + r.stderr)
           and pg.psql(f"SELECT filename FROM files WHERE id = '{mut_id}'") == "SECRET-OLD-AFTER-BACK.png",
           (r.returncode, r.stderr[:500], last_conflicts))
        pg.psql(f"UPDATE files SET filename = '{orig_name}' WHERE id = '{mut_id}'")
        loose = os.path.join(work, "loose"); os.mkdir(loose); os.chmod(loose, 0o755)
        r = node(["move/export.mjs", os.path.join(loose, "x.json")], r2_env, check=False); made = node(["move/export.mjs", os.path.join(work, "own", "x.json")], r2_env, check=False)
        ok("M19 an export only goes into a folder that nobody else can open", r.returncode == 1 and "opened by others" in r.stderr and not os.listdir(loose) and made.returncode == 0 and os.stat(os.path.join(work, "own")).st_mode & 0o777 == 0o700, (r.returncode, r.stderr, made.stderr))
        exp2_path = os.path.join(work, "exp2.json")
        r = node(["move/export.mjs", exp2_path], r2_env); assert r.returncode == 0, r.stderr
        exp2 = json.load(open(exp2_path))
        pg_files = {f["id"]: f for f in exp2["files"]}
        fields = ["id", "app_id", "owner", "filename", "content_type", "size", "status", "created_at", "completed_at"]
        ok("every old Postgres row matches D1 by content after back",
           all(all(pg_files[f["id"]][k] == f[k] for k in fields) for f in d1_files), [(f["id"], pg_files.get(f["id"]), f) for f in d1_files if pg_files.get(f["id"]) != f][:1])
        # Old Spaces never loses or overwrites old objects: 4 old (including 2 deleted) + 6 new = 10.
        ok("old Spaces kept all 4 old objects (deleted 2 included) and received 6 new objects",
           after_old == before_old | {f"vtodo/{i}" for i in new_ids} | {late_key} and len(after_old) == 10, (len(after_old), sorted(after_old - before_old)))
        ok("deleted old Spaces objects still hold their original bytes",
           all(old_spaces.get(f"vtodo/{i}").raw == old_ids[i] for i in deleted))
        ok("new objects in old Spaces match R2 bytes and type (including the late upload)",
           all(old_spaces.get(f"vtodo/{i}").raw == data and old_spaces.get(f"vtodo/{i}").header("content-type") == "image/png"
               for i, data in new_ids.items())
           and old_spaces.get(late_key).raw == late_data and old_spaces.get(late_key).header("content-type") == "image/png")
        referenced_keys = {f"vtodo/{i}" for i in [*old_ids, *new_ids, late_id] if i not in deleted}
        ok("every database-referenced R2 object exists identically in old Spaces",
           all(old_spaces.get(k).raw == new_r2.get(k).raw for k in referenced_keys))
        r = node(["move/reopen.mjs", "--sqlite", d1], r2_env)
        ok("reopen after the full way back succeeds and drops guard triggers",
           r.returncode == 0 and "Reopened vUpload" in r.stdout and guard_trigger_count() == 0, (r.returncode, r.stdout, r.stderr, guard_trigger_count()))
        sample = next(iter(new_ids))
        r = w.request("GET", f"/v1/files/{sample}", headers=auth)
        ok("reopened new app still serves its state after the full way back",
           r.status == 200 and r.json.get("status") == "ready", (r.status, r.body[:200]))
        # Last: the old server sweeps uploads that were never finished as soon as it starts.
        go = GoServer(binary, db_url, s3.endpoint, "crowdersoup-vupload"); one = f"/v1/files/{next(iter(new_ids))}"
        by_old, by_new = (go.request("GET", one, headers={"authorization": "Bearer " + k}).status for k in (key, new_key))
        pdf = go.request("POST", "/v1/uploads", body={"owner": "workspace:1", "filename": "limits-m12.pdf", "content_type": "application/pdf", "size": 15 << 20}, headers=auth).status
        go.stop(); go = None; pg.psql("DELETE FROM files WHERE filename = 'limits-m12.pdf'")
        ok("M12 the old server takes the rotated key and the new limits, and not the old key", (by_old, by_new, pdf) == (401, 200, 201), (by_old, by_new, pdf))
    finally:
        for obj in (go, w, s3):
            try:
                if obj: obj.stop()
            except Exception: pass
        pg.stop(); shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL BACK CHECKS PASSED")

if __name__ == "__main__":
    main()
