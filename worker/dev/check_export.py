"""Nightly vUpload export proof: scheduled export in common/backup/FORMAT.md, a consistent
snapshot while writes happen, bounded pieces, check_export.py validation, failed export leaves the previous
latest untouched, and own retention (30 days + newest 3). Then an encrypted backup of it, everything else lost,
and move/restore.py from that backup alone into an empty database and bucket."""
import hashlib, json, os, shutil, sqlite3, subprocess, sys, tempfile, threading, time, uuid
from datetime import datetime, timezone, timedelta
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
REPO = os.path.abspath(os.path.join(HERE, "../../.."))
COMMON = os.path.join(REPO, "vSuite-blood/common/backup")
sys.path.insert(0, HERE); sys.path.insert(0, COMMON)
from go_support import Worker, S3Client, d1_sqlite, TMP
import check_export as common_check, rehearsal

KEY = "vu_vtodo_export_key"; PNG = b"\x89PNG\r\n\x1a\n" + bytes([1]) * 92
CRON = "0 3 * * *"; T = 1800000000
failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1800])
def iso(sec): return datetime.fromtimestamp(sec, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def sha(b): return hashlib.sha256(b).hexdigest()

def main():
    work = tempfile.mkdtemp(prefix="vup-export-", dir=TMP)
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
        base = f"http://127.0.0.1:{w.port}/cdn-cgi/local/r2/s3"
        s3 = S3Client(base, "vupload-r2")
        def scheduled(t=T, cron=CRON):
            import urllib.parse
            q = urllib.parse.urlencode({"cron": cron, "time": str(t * 1000), "format": "json"})
            return w.request("GET", "/cdn-cgi/local/scheduled?" + q)
        def gate(point, action): return w.request("GET", f"/__internal/test/gate?point={point}&action={action}")
        def wait_gate(point):
            for _ in range(200):
                r = w.request("GET", f"/__internal/test/gate?point={point}")
                if r.status == 200 and r.json.get("arrived", 0) >= 1: return True
                time.sleep(0.05)
            return False
        def fault(name):
            r = w.request("POST", f"/__internal/test/fault?name={name}&count=1")
            assert r.status == 200

        # Not opened yet: the nightly job does nothing and writes no export.
        r = scheduled()
        ok("nightly export does nothing before the app is opened", r.status == 200 and r.json.get("outcome") == "ok" and not s3.list(),
           (r.status, r.body[:200], s3.list()))

        # Seed apps with a sequence ahead of MAX(id), and enough files for >1 bounded piece.
        kh1 = hashlib.sha256(KEY.encode()).hexdigest(); kh5 = hashlib.sha256(b"deleted-key").hexdigest()
        db("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (1, 'vtodo', ?, 1000000, 1000000000, ?, '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')", (kh1, json.dumps(["image/png"])))
        db("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (5, 'gone', ?, 1, 1, ?, '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')", (kh5, json.dumps(["image/png"])))
        db("DELETE FROM apps WHERE id = 5")
        db("INSERT OR IGNORE INTO move_guard (id, opened_at) VALUES (1, '2026-01-01T00:00:00.000000Z')")
        N = 2900
        created = "2026-01-02T03:04:05.000000Z"
        vals = []
        pre_ids = []
        for i in range(N):
            fid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"vupload-export/{i}"))
            pre_ids.append(fid)
            fname = (f"{i:04d}-" + "x" * 235 + ".png") if i % 2 else ("résumé-%04d-é.png" % i)
            status = "pending" if i % 17 == 0 else "ready"
            done = None if status == "pending" else created
            vals.append((fid, 1, f"workspace:{i % 5}", fname, "image/png", 10 + i, status, created, done))
        c = sqlite3.connect(d1, timeout=30)
        try:
            c.executemany("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES (?,?,?,?,?,?,?,?,?)", vals)
            c.commit()
        finally:
            c.close()
        pre_rows = {r["id"]: r for r in rows("SELECT id, app_id, owner, filename, content_type, size, status, created_at, completed_at FROM files")}

        # Export while a write arrives between snapshot and pieces: export must be the snapshot.
        gate("export.snapshot", "hold")
        result = {}
        mid_id = pre_ids[1]; upd_id = pre_ids[0]; late_id = str(uuid.uuid4())
        def run_export():
            result["r"] = scheduled(T)
        th = threading.Thread(target=run_export); th.start()
        reached = wait_gate("export.snapshot")
        db("UPDATE files SET owner = 'changed-after-snapshot' WHERE id = ?", (upd_id,))
        db("DELETE FROM files WHERE id = ?", (mid_id,))
        db("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES (?, 1, 'late', 'late.png', 'image/png', 1, 'pending', ?, NULL)", (late_id, created),
        )
        gate("export.snapshot", "release")
        th.join(30)
        r = result.get("r")
        ok("scheduled nightly export reaches the snapshot pause and succeeds", reached and r is not None and r.status == 200 and r.json.get("outcome") == "ok",
           (reached, r and r.status, r and r.body[:300]))
        db("UPDATE files SET owner = 'workspace:0' WHERE id = ?", (upd_id,))
        db("DELETE FROM files WHERE id = ?", (late_id,))
        db("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES (?, 1, 'workspace:1', 'restored.png', 'image/png', 10, 'ready', ?, ?)", (mid_id, created, created))

        keys = s3.list()
        root = os.path.join(work, "export-root")
        for k in keys:
            if not k.startswith("exports/"):
                continue
            p = os.path.join(root, *k.split("/")); os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "wb").write(s3.get(k).raw)
        info = common_check.check_export_dir(root, "exports/", "vupload")
        ok("common check_export.py verifies the vUpload export", info["run"].startswith("export-") and info["rows"] == 1 + N + 1,
           info)
        cli = subprocess.run([sys.executable, os.path.join(COMMON, "check_export.py"), root, "--prefix", "exports/", "--app", "vupload"], capture_output=True, text=True)
        ok("check_export.py CLI succeeds", cli.returncode == 0 and "export ok: run=" in cli.stdout, (cli.returncode, cli.stdout, cli.stderr))
        latest = json.load(open(os.path.join(root, "exports/latest.json")))
        manifest = json.load(open(os.path.join(root, latest["manifest"])))
        ok("manifest uses distinct row_digest/file_sha256 and latest uses manifest_sha256",
           manifest["version"] == 2 and latest["manifest_sha256"] == sha(open(os.path.join(root, latest["manifest"]), "rb").read())
           and all("row_digest" in t and "sha256" not in t for t in manifest["tables"])
           and all("file_sha256" in p and "sha256" not in p for t in manifest["tables"] for p in t["pieces"]), manifest)
        files_t = next(t for t in manifest["tables"] if t["table"] == "files")
        ok("large table is split into multiple bounded pieces", len(files_t["pieces"]) >= 2 and all(p["bytes"] <= 1048576 for p in files_t["pieces"]),
           [(p["bytes"], p["rows"]) for p in files_t["pieces"]])
        exported_files = []
        for t in manifest["tables"]:
            for p in t["pieces"]:
                if t["table"] == "files":
                    exported_files += [json.loads(x) for x in open(os.path.join(root, p["key"]), encoding="utf-8").read().splitlines() if x.strip()]
        got_ids = {f["id"] for f in exported_files}
        ok("export is the consistent snapshot, not writes after the snapshot",
           got_ids == set(pre_rows) and len(got_ids) == N and late_id not in got_ids
           and next(f for f in exported_files if f["id"] == upd_id)["owner"] == "workspace:0"
           and any(f["id"] == mid_id for f in exported_files), (len(got_ids), N, late_id in got_ids))
        seq_rows = []
        for t in manifest["tables"]:
            for p in t["pieces"]:
                if t["table"] == "sequences": seq_rows += [json.loads(x) for x in open(os.path.join(root, p["key"]), encoding="utf-8").read().splitlines() if x.strip()]
        ok("export includes apps_id_seq state ahead of MAX(id)", len(seq_rows) == 1 and seq_rows[0] == {"name": "apps_id_seq", "last_value": 5, "is_called": True}, seq_rows)
        ok("snapshot rows are removed after export", rows("SELECT COUNT(*) AS n FROM export_snapshot_rows")[0]["n"] == 0, rows("SELECT COUNT(*) AS n FROM export_snapshot_rows"))

        # U3: rows left by a cut-off export are cleared when a new export starts, once they are older than a day.
        db("INSERT INTO export_snapshot_rows (run, tbl, ord, row_json, created_at) VALUES ('cutoff-old', 'apps', 1, '{}', ?)", (iso(T - 25 * 3600),))
        db("INSERT INTO export_snapshot_rows (run, tbl, ord, row_json, created_at) VALUES ('cutoff-recent', 'apps', 1, '{}', ?)", (iso(T - 3600),))
        rr = scheduled(T)
        old_left = rows("SELECT run FROM export_snapshot_rows WHERE run = 'cutoff-old'")
        recent_left = rows("SELECT run FROM export_snapshot_rows WHERE run = 'cutoff-recent'")
        ok("U3: cut-off snapshot rows older than a day are deleted when a new export starts, recent ones stay",
           rr.status == 200 and rr.json.get("outcome") == "ok" and not old_left and len(recent_left) == 1,
           (rr.status, rr.body[:200], old_left, recent_left))
        db("DELETE FROM export_snapshot_rows WHERE run = 'cutoff-recent'")

        # Retention: keep 30 days plus newest 3 verified runs; delete old runs' pieces and manifest,
        # never latest.json.
        T_RET = T + 60 * 86400
        def seed_run(run, created_sec):
            content = (json.dumps({"id": 1}) + "\n").encode()
            pkey = f"exports/{run}/apps-0.ndjson"
            assert s3.put(pkey, content, "application/x-ndjson").status in (200, 201, 204)
            m = {"version": 2, "run": run, "created_at": iso(created_sec), "rows": 1,
                 "tables": [{"table": "apps", "rows": 1, "row_digest": "a" * 64,
                             "pieces": [{"key": pkey, "rows": 1, "bytes": len(content), "file_sha256": sha(content)}]}]}
            mb = json.dumps(m).encode(); mkey = f"exports/{run}/manifest.json"
            assert s3.put(mkey, mb, "application/json").status in (200, 201, 204)
            return {pkey, mkey}
        old_keys = set()
        keep_keys = set()
        old_created = T - 1  # existing run from the first export is ~60 days old at T_RET
        old_keys |= {k for k in keys if k.startswith(f"exports/{latest['run']}/")}
        for label, off in [("a", 40), ("b", 39), ("c", 38), ("d", 37)]:
            run = f"retention-old-{label}"
            ks = seed_run(run, T_RET - off * 86400)
            if label == "d": keep_keys |= ks
            else: old_keys |= ks
        recent_run = "retention-recent"
        keep_keys |= seed_run(recent_run, T_RET - 86400)
        # For the restore below: 40 files with their bytes, one more whose bytes are lost, and one that is only half uploaded.
        pre_rows = {r["id"]: r for r in rows("SELECT * FROM files")}
        ready = [i for i in pre_ids if pre_rows[i]["status"] == "ready"][:41]; gone_id = ready.pop()
        db("UPDATE files SET status = 'pending', completed_at = NULL WHERE id NOT IN (%s)" % ",".join("?" * 41), (*ready, gone_id))
        for n, fid in enumerate(ready):
            kind = "text/plain; charset=utf-8" if n % 3 else "image/png"; data = os.urandom(pre_rows[fid]["size"])
            db("UPDATE files SET content_type = ? WHERE id = ?", (kind, fid)); assert s3.put(f"vtodo/{fid}", data, kind).status in (200, 201)
        half_id = next(i for i in pre_ids if i not in ready and i != gone_id); s3.put(f"vtodo/{half_id}", b"half", "image/png"); s3.put("vtodo/nobody-names-this", b"x", "image/png")
        before_list = set(s3.list())
        r = scheduled(T_RET)
        after_list = set(s3.list())
        ok("retention keeps 30 days plus newest 3 verified runs and deletes old pieces+manifest together",
           r.status == 200 and r.json.get("outcome") == "ok"
           and old_keys.isdisjoint(after_list)
           and keep_keys.issubset(after_list)
           and "exports/latest.json" in after_list
           and all(k in after_list for k in before_list if k.startswith("exports/latest.json")),
           (r.status, r.body[:200], sorted(old_keys & after_list)[:5], sorted(keep_keys - after_list)[:5], len(before_list), len(after_list)))
        latest_after_ret = json.loads(s3.get("exports/latest.json").raw)
        ok("retention leaves latest pointing at the new verified run",
           latest_after_ret["run"].startswith(f"export-{T_RET}-") and s3.head(latest_after_ret["manifest"]).status == 200,
           latest_after_ret)

        # Failure paths: a failed export deletes partial run objects and leaves previous latest untouched.
        latest_before = s3.get("exports/latest.json").raw
        before_keys = set(s3.list())
        fault("export-put-error")
        rf = scheduled(T_RET + 3600)
        ok("failed piece put fails the scheduled export and keeps the previous latest",
           rf.status == 500 and (rf.json.get("outcome") == "exception" if isinstance(rf.json, dict) else False)
           and s3.get("exports/latest.json").raw == latest_before and set(s3.list()) == before_keys,
           (rf.status, rf.body[:300], s3.get("exports/latest.json").raw == latest_before, set(s3.list()) ^ before_keys))
        fault("export-readback-corrupt")
        rf2 = scheduled(T_RET + 7200)
        ok("failed read-back verification fails export, cleans partial pieces and keeps previous latest",
           rf2.status == 500 and s3.get("exports/latest.json").raw == latest_before
           and set(s3.list()) == before_keys and rows("SELECT COUNT(*) AS n FROM export_snapshot_rows")[0]["n"] == 0,
           (rf2.status, rf2.body[:300], s3.get("exports/latest.json").raw == latest_before, set(s3.list()) ^ before_keys))

        # --- M14: a backup of that, everything else lost, and back from the backup alone -----------------------------------
        R = rehearsal.Rehearsal(os.path.join(work, "backup"), "vupload", "vupload-r2"); print("with the real age" if R.real_age else "with a stand-in for age")
        # B3: this export has a ready row whose bytes were never uploaded, so the nightly backup must fail and name it,
        # while still keeping the verified export and every object it could fetch for the restore proof below.
        cmd = [sys.executable, "-B", os.path.join(COMMON, "backup.py"), "run", "--config", str(R.folder / "apps.json"),
               "--state", str(R.state), "--offsite", str(R.offsite), "--recipient-file", str(R.folder / "keys/recipient.txt"),
               "--min-free-bytes", "1000", "--now", str(T_RET + 3600)]
        envb = {**R.env, "BACKUP_S3_ENDPOINT": base, "BACKUP_S3_ACCESS_KEY_ID": "test-access", "BACKUP_S3_SECRET_ACCESS_KEY": "test-secret"}
        rb = subprocess.run(cmd, env=envb, capture_output=True, text=True)
        ok("B3: nightly backup fails and names the ready row whose object bytes are missing",
           rb.returncode != 0 and "objects named by rows" in (rb.stdout + rb.stderr) and f"vtodo/{gone_id}" in (rb.stdout + rb.stderr),
           (rb.returncode, rb.stdout[-500:], rb.stderr[-300:]))
        lost = {t: rows(f"SELECT * FROM {t} ORDER BY id") for t in ("apps", "files")}; seq = rows("SELECT seq FROM sqlite_sequence WHERE name = 'apps'")
        lost_bytes = {k: (s3.get(k).raw, s3.head(k).header("content-type")) for k in s3.list() if not k.startswith("exports/")}
        ok("the encrypted backup holds the verified export and the objects it fetched", (R.state / "vupload/index.json").exists() and len(lost_bytes) == 42, (R.state, len(lost_bytes)))
        w.stop(); shutil.rmtree(work + "/r2"); shutil.rmtree(work + "/d1"); shutil.rmtree(root); shutil.rmtree(R.state)
        there = os.path.join(work, "new"); script = os.path.join(WORKER, "move/restore.py")
        Worker(there + "/v3", bucket="vupload-r2").stop()  # it applies the migrations
        target = f"d1=00000000-0000-4000-8000-000000000001,bucket=vupload-r2,local={there}"; d1 = d1_sqlite(there + "/v3")
        with rehearsal.s3(WORKER, there + "/v3", "vupload-r2") as endpoint:
            new = S3Client(endpoint, "vupload-r2"); key = f"vtodo/{gone_id}"
            db("INSERT INTO move_guard (id, opened_at) VALUES (1, 'x')"); r = R.restore(script, target, endpoint, "--missing-ok", key)
            ok("restore refuses a database that isn't empty", r.returncode == 1 and "isn't empty: move_guard has 1 rows" in r.stderr and not new.list(), (r.returncode, r.stderr))
            db("DELETE FROM move_guard"); r = R.restore(script, target, endpoint)
            ok("and a backup without the bytes of a ready file, by name", r.returncode == 1 and key in r.stderr and half_id not in r.stderr and not new.list() and not rows("SELECT id FROM files"), (r.returncode, r.stdout, r.stderr))
            t0 = time.time(); r = R.restore(script, target, endpoint, "--missing-ok", key); print(r.stdout + f"({time.time() - t0:.0f} s)")
            ok("with that one confirmed it restores from the backup alone", r.returncode == 0 and "RESTORED vupload" in r.stdout and "1 confirmed missing, 1 that no row names" in r.stdout and not R.left_behind(), (r.returncode, r.stdout, r.stderr, R.left_behind()))
            ok("every row is the same", {t: rows(f"SELECT * FROM {t} ORDER BY id") for t in lost} == lost and len(lost["files"]) == N, len(rows("SELECT id FROM files")))
            ok("the next id is the one after the highest ever given out", rows("SELECT seq FROM sqlite_sequence WHERE name = 'apps'") == seq == [{"seq": 5}], seq)
            got = {k: (new.get(k).raw, new.head(k).header("content-type")) for k in new.list()}
            ok("every byte and type of every file is the same, without what no row names", got == {k: v for k, v in lost_bytes.items() if k != "vtodo/nobody-names-this"}, (len(got), [k for k in got if got[k] != lost_bytes.get(k)][:3]))
        w = Worker(there + "/v3", bucket="vupload-r2")
        r = w.request("GET", f"/v1/files/{ready[0]}", headers={"authorization": "Bearer " + KEY})
        ok("the restored vUpload answers, to the same key", r.status == 200 and r.json["filename"] == pre_rows[ready[0]]["filename"], (r.status, r.body[:300]))
    finally:
        w.stop(); shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL EXPORT CHECKS PASSED")

if __name__ == "__main__":
    main()
