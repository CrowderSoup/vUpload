"""Proof for worker/move: old Go vUpload on throwaway Postgres + a local S3 stand-in, exported,
loaded into D1, copied Spaces->R2 with interrupted/restarted passes, verified both directions,
old keys still working, and sequence continuation from last_value/is_called (never MAX(id)).
No production settings or credentials are read."""
import hashlib, json, os, shutil, signal, sqlite3, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import (Postgres, S3Standin, Worker, build_go, go_cli, GoServer, put_presigned,
                        d1_sqlite, ACCESS, SECRET, TMP)

failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1500])

def node(args, env_extra=None, cwd=WORKER, check=True):
    env = dict(os.environ)
    if env_extra: env.update(env_extra)
    r = subprocess.run(["node"] + args, cwd=cwd, capture_output=True, text=True, env=env)
    if check and r.returncode != 0: raise RuntimeError(f"node {args[:2]} failed:\n{r.stdout}\n{r.stderr}")
    return r

def sqlite_rows(path, sql, params=()):
    c = sqlite3.connect(path, timeout=20); c.row_factory = sqlite3.Row
    try: return [dict(r) for r in c.execute(sql, params).fetchall()]
    finally: c.close()

def sqlite_exec(path, sql, params=()):
    c = sqlite3.connect(path, timeout=20)
    try: c.execute(sql, params); c.commit()
    finally: c.close()

def write_export(pg, url, path):
    r = node(["move/export.mjs", path], {"DATABASE_URL": url})
    return json.load(open(path))

def run_tool(script, args, db_url, s3, target_bucket, extra=None):
    env = {"DATABASE_URL": db_url, "SPACES_ENDPOINT": s3.endpoint, "SPACES_REGION": "auto",
           "SPACES_ACCESS_KEY_ID": ACCESS, "SPACES_SECRET_ACCESS_KEY": SECRET, "SPACES_BUCKET": "crowdersoup-vupload",
           "R2_ENDPOINT": s3.endpoint, "R2_REGION": "auto", "R2_ACCESS_KEY_ID": ACCESS,
           "R2_SECRET_ACCESS_KEY": SECRET, "R2_BUCKET": target_bucket, "TZ": "UTC"}
    if extra: env.update(extra)
    r = subprocess.run(["node", "move/" + script] + args, cwd=WORKER, capture_output=True, text=True, env=env)
    return r

def s3_node(code, s3, target_bucket):
    env = {"SPACES_ENDPOINT": s3.endpoint, "SPACES_REGION": "auto", "SPACES_ACCESS_KEY_ID": ACCESS,
           "SPACES_SECRET_ACCESS_KEY": SECRET, "SPACES_BUCKET": "crowdersoup-vupload",
           "R2_ENDPOINT": s3.endpoint, "R2_REGION": "auto", "R2_ACCESS_KEY_ID": ACCESS,
           "R2_SECRET_ACCESS_KEY": SECRET, "R2_BUCKET": target_bucket}
    r = node(["--input-type=module", "-e", code], env, check=True)
    return r.stdout.strip()

def main():
    pg = Postgres("vupload")
    s3 = None; worker = None; go = None
    work = tempfile.mkdtemp(prefix="vup-move-", dir=TMP)
    try:
        binary = build_go(work)
        db_url = pg.url()
        rc, out, err = go_cli(binary, db_url, ["migrate"])
        assert rc == 0, err
        keys = {}
        for name, args in [("vtodo", ["--max-file", "25MiB", "--max-owner", "1GiB", "--preset", "vtodo"]),
                           ("vhub", ["--max-file", "10MiB", "--max-owner", "100MiB", "--types", "image/webp,application/pdf"])]:
            rc, out, err = go_cli(binary, db_url, ["apps", "create", name] + args)
            assert rc == 0, (out, err)
            keys[name] = out.strip().splitlines()[-1]
            ok(f"Go CLI created {name} and showed key once", keys[name].startswith(f"vu_{name}_"), keys[name])
        for name in ("tmpa", "tmpb"):
            rc, out, err = go_cli(binary, db_url, ["apps", "create", name, "--max-file", "1MiB", "--max-owner", "2MiB", "--types", "image/png"])
            assert rc == 0, err
        pg.psql("DELETE FROM apps WHERE name IN ('tmpa', 'tmpb')")
        seq0 = pg.psql("SELECT last_value || ':' || is_called FROM apps_id_seq")
        max0 = int(pg.psql("SELECT MAX(id) FROM apps"))
        ok("newest apps deleted: sequence is ahead of MAX(id)", seq0 == "4:true" and max0 == 2, (seq0, max0))
        stored = pg.psql("SELECT string_agg(encode(key_hash,'hex'), ',' ORDER BY id) FROM apps")
        ok("Postgres apps carry only sha256 key hashes",
           hashlib.sha256(keys["vtodo"].encode()).hexdigest() in stored and hashlib.sha256(keys["vhub"].encode()).hexdigest() in stored
           and keys["vtodo"] not in stored and keys["vhub"] not in stored, stored[:100])

        # Initialize D1 schema in the Worker state, then stop it so the S3 stand-in and loader
        # can use the same persisted state without two Miniflares writing at once.
        state = work + "/state"
        w0 = Worker(state, bucket="vupload-r2"); w0.stop()
        d1_state = d1_sqlite(state)
        s3 = S3Standin(["crowdersoup-vupload", "vupload-r2"], state=state)
        go = GoServer(binary, db_url, s3.endpoint, "crowdersoup-vupload")

        def declare(key, owner, filename, ctype, size):
            r = go.request("POST", "/v1/uploads", body={"owner": owner, "filename": filename, "content_type": ctype, "size": size},
                           headers={"authorization": "Bearer " + key})
            assert r.status == 201, (r.status, r.body)
            return r.json["file"]["id"], r.json
        def upload(key, owner, filename, ctype, data, complete=True):
            fid, body = declare(key, owner, filename, ctype, len(data))
            pr = put_presigned(body["upload_url"], data, ctype)
            assert pr.status == 200, (pr.status, pr.body)
            if complete:
                r = go.request("POST", f"/v1/files/{fid}/complete", headers={"authorization": "Bearer " + key})
                assert r.status == 200, (r.status, r.body)
            return fid

        png = lambda i: b"\x89PNG\r\n\x1a\n" + bytes([i % 256]) * 92
        files = []
        for i in range(24):
            files.append(upload(keys["vtodo"], "workspace:1", f"pic-{i}.png", "image/png", png(i)))
        pdf = upload(keys["vtodo"], "workspace:1", "résumé.pdf", "application/pdf", b"%PDF-1.7 sample\n")
        txt = upload(keys["vtodo"], "workspace:1", "note.txt", "text/plain", b"hello file\n")
        pending_up = upload(keys["vtodo"], "workspace:2", "pending-up.png", "image/png", png(31), complete=False)
        pending_id, pending_body = declare(keys["vtodo"], "workspace:2", "never-uploaded.png", "image/png", 100)
        webp = upload(keys["vhub"], "household:1", "photo.webp", "image/webp", b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 8)
        # Explicit trailing-zero microseconds on one row to prove they are exported/stored exactly.
        pg.psql(f"UPDATE files SET created_at = '2026-01-02 03:04:05.120000+00', completed_at = '2026-01-02 03:04:05.000001+00' WHERE id = '{pdf}'")
        sd = s3_node('import {sourceStore} from "./move/lib.mjs"; console.log((await sourceStore().list()).length)', s3, "vupload-r2")
        total_objects = int(sd)
        ok("old Go server wrote objects to local S3 stand-in", total_objects == 28, total_objects)

        exp1_path = work + "/export1.json"
        exp1 = write_export(pg, db_url, exp1_path)
        ok("export includes apps, files, hashes, limits, types, dates and sequence",
           exp1["version"] == 1 and len(exp1["apps"]) == 2 and len(exp1["files"]) == 29
           and exp1["sequence"] == {"name": "apps_id_seq", "last_value": 4, "is_called": True}
           and all(len(a["key_hash"]) == 64 for a in exp1["apps"])
           and any(f["id"] == pdf and f["created_at"] == "2026-01-02T03:04:05.120000Z" and f["completed_at"] == "2026-01-02T03:04:05.000001Z" for f in exp1["files"])
           and any(f["id"] == pending_id and f["status"] == "pending" and f["completed_at"] is None for f in exp1["files"]),
           (len(exp1["apps"]), len(exp1["files"]), exp1["sequence"]))
        ok("every exported timestamp has six microsecond digits", all(
            len(f["created_at"]) == 27 and f["created_at"].endswith("Z") and (f["completed_at"] is None or len(f["completed_at"]) == 27)
            for f in exp1["files"]), [f["created_at"] for f in exp1["files"][:3]])

        copy_env = {"SPACES_ENDPOINT": s3.endpoint, "SPACES_REGION": "auto", "SPACES_ACCESS_KEY_ID": ACCESS,
                    "SPACES_SECRET_ACCESS_KEY": SECRET, "SPACES_BUCKET": "crowdersoup-vupload",
                    "R2_ENDPOINT": s3.endpoint, "R2_REGION": "auto", "R2_ACCESS_KEY_ID": ACCESS,
                    "R2_SECRET_ACCESS_KEY": SECRET, "R2_BUCKET": "vupload-r2", "TZ": "UTC",
                    "VUPLOAD_D1_SQLITE": d1_state}
        # Interrupted first bulk copy while the old app runs.
        env1 = dict(os.environ, **copy_env)
        p = subprocess.Popen(["node", "move/copy.mjs"], cwd=WORKER, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env=dict(env1, MOVE_COPY_PAUSE_MS="25"), start_new_session=True)
        got = 0
        for _ in range(200):
            got = int(s3_node('import {targetStore} from "./move/lib.mjs"; console.log((await targetStore().list()).length)', s3, "vupload-r2"))
            if got >= 8: break
            if p.poll() is not None: break
            time.sleep(0.02)
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL); p.wait()
        ok("first copy can be interrupted mid-run", 0 < got < total_objects and p.returncode != 0, (got, total_objects, p.poll()))
        r = run_tool("copy.mjs", [], db_url, s3, "vupload-r2", {"VUPLOAD_D1_SQLITE": d1_state})
        ok("restarted copy skips already-copied objects and fills the rest", r.returncode == 0 and "Copied " in r.stdout and f"source objects={total_objects}" in r.stdout and "Copied 0" not in r.stdout, (r.stdout, r.stderr))
        copied_now = int(s3_node('import {targetStore} from "./move/lib.mjs"; console.log((await targetStore().list()).length)', s3, "vupload-r2"))
        ok("all source objects reached target after restart", copied_now == total_objects, (copied_now, total_objects))
        r = run_tool("copy.mjs", [], db_url, s3, "vupload-r2", {"VUPLOAD_D1_SQLITE": d1_state})
        ok("copy rerun is a no-op (only copies what's missing)", r.returncode == 0 and r.stdout.startswith(f"Copied 0, skipped {total_objects}, pruned 0"), r.stdout)
        r = run_tool("load.mjs", [exp1_path, "--sqlite", d1_sqlite(state)], db_url, s3, "vupload-r2")
        ok("first loader pass loads and verifies all rows/sequence in D1", r.returncode == 0 and "Loaded and verified 2 apps and 29 files" in r.stdout, (r.stdout, r.stderr))

        # Old app keeps running: add a file, delete another, finish the pending upload.
        late = upload(keys["vtodo"], "workspace:1", "late.png", "image/png", png(77))
        r = go.request("DELETE", f"/v1/files/{files[0]}", headers={"authorization": "Bearer " + keys["vtodo"]})
        assert r.status == 204, (r.status, r.body)
        r = go.request("POST", f"/v1/files/{pending_up}/complete", headers={"authorization": "Bearer " + keys["vtodo"]})
        assert r.status == 200, (r.status, r.body)
        go.stop(); go = None
        exp2_path = work + "/export2.json"
        exp2 = write_export(pg, db_url, exp2_path)
        ok("second export after old app stopped reflects late add/delete/complete",
           any(f["id"] == late for f in exp2["files"]) and all(f["id"] != files[0] for f in exp2["files"])
           and any(f["id"] == pending_up and f["status"] == "ready" for f in exp2["files"]), len(exp2["files"]))
        r = run_tool("copy.mjs", ["--prune"], db_url, s3, "vupload-r2", {"VUPLOAD_D1_SQLITE": d1_state})
        ok("second copy pass copies late object and prunes deleted object",
           r.returncode == 0 and r.stdout.startswith(f"Copied 1, skipped {total_objects - 1}, pruned 1"), (r.stdout, r.stderr))
        r = run_tool("copy.mjs", [], db_url, s3, "vupload-r2", {"VUPLOAD_D1_SQLITE": d1_state})
        ok("second pass leaves nothing missing and no-op", r.returncode == 0 and r.stdout.startswith(f"Copied 0, skipped {total_objects}, pruned 0"), r.stdout)
        r = run_tool("load.mjs", [exp2_path, "--sqlite", d1_sqlite(state)], db_url, s3, "vupload-r2")
        ok("second loader pass updates D1 rows and sequence repeatably", r.returncode == 0 and "Loaded and verified 2 apps and 29 files" in r.stdout, (r.stdout, r.stderr))

        def verify(extra=None):
            return run_tool("verify.mjs", ["--sqlite", d1_sqlite(state)] + (extra or []), db_url, s3, "vupload-r2")
        rv = verify()
        ok("verify passes rows, sequence and objects (size, type, sha256) both directions",
           rv.returncode == 0 and "Verified 2 apps, 29 files, sequence next=5" in rv.stdout and "and 28 objects" in rv.stdout, (rv.stdout, rv.stderr))

        # Negative verification checks: each must refuse (non-zero, message) and restore.
        d1p = d1_sqlite(state)
        target_edit = lambda cmd: s3_node(f'import {{targetStore}} from "./move/lib.mjs"; {cmd}', s3, "vupload-r2")
        source_edit = lambda cmd: s3_node(f'import {{sourceStore}} from "./move/lib.mjs"; {cmd}', s3, "vupload-r2")
        keys["vtodo_id"] = exp2["files"][0]["id"]
        sample_key = f"vtodo/{exp2['files'][0]['id']}"
        # extra D1 row
        sqlite_exec(d1p, "INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES ('00000000-0000-4000-8000-000000000000', 1, 'x', 'x', 'image/png', 1, 'pending', '2026-01-01T00:00:00.000000Z', NULL)")
        rn = verify()
        ok("verify refuses extra D1 row", rn.returncode != 0 and "extra file" in rn.stderr, (rn.returncode, rn.stderr[:200]))
        # missing D1 row
        sqlite_exec(d1p, "DELETE FROM files WHERE id = ?", (exp2["files"][0]["id"],))
        rn = verify(); ok("verify refuses missing D1 row", rn.returncode != 0 and "missing file" in rn.stderr, rn.stderr[:200])
        # changed D1 row content
        sqlite_exec(d1p, "DELETE FROM files WHERE id = '00000000-0000-4000-8000-000000000000'")
        r = run_tool("load.mjs", [exp2_path, "--sqlite", d1p], db_url, s3, "vupload-r2"); assert r.returncode == 0, r.stderr
        sqlite_exec(d1p, "UPDATE files SET owner = 'tampered' WHERE id = ?", (exp2["files"][0]["id"],))
        rn = verify(); ok("verify refuses changed D1 row by content", rn.returncode != 0 and "owner" in rn.stderr, rn.stderr[:200])
        # sequence missing/lower
        sqlite_exec(d1p, "UPDATE sqlite_sequence SET seq = seq - 1 WHERE name = 'apps'")
        rn = verify(); ok("verify refuses apps sequence lower", rn.returncode != 0 and "lower" in rn.stderr, rn.stderr[:200])
        sqlite_exec(d1p, "DELETE FROM sqlite_sequence WHERE name = 'apps'")
        rn = verify(); ok("verify refuses apps sequence missing", rn.returncode != 0 and "missing" in rn.stderr, rn.stderr[:200])
        r = run_tool("load.mjs", [exp2_path, "--sqlite", d1p], db_url, s3, "vupload-r2"); assert r.returncode == 0, r.stderr
        # extra target object, missing target object, wrong target content-type, changed target bytes
        target_edit('await targetStore().put("vtodo/extra-object", Buffer.from("extra"), "text/plain")')
        rn = verify(); ok("verify refuses extra target object", rn.returncode != 0 and "extra object" in rn.stderr, rn.stderr[:200])
        target_edit('await targetStore().delete("vtodo/extra-object")')
        src_obj = s3_node(f'import {{sourceStore}} from "./move/lib.mjs"; const o=await sourceStore().get({json.dumps(sample_key)}); console.log(o.bytes.toString("base64"));', s3, "vupload-r2")
        # missing target object
        target_edit(f'await targetStore().delete({json.dumps(sample_key)})')
        rn = verify(); ok("verify refuses missing target object", rn.returncode != 0 and "missing object" in rn.stderr, rn.stderr[:200])
        r = run_tool("copy.mjs", [], db_url, s3, "vupload-r2", {"VUPLOAD_D1_SQLITE": d1_state}); assert r.returncode == 0 and r.stdout.startswith("Copied 1,"), r.stdout
        # wrong content-type
        data = __import__("base64").b64decode(src_obj)
        target_edit(f'await targetStore().put({json.dumps(sample_key)}, Buffer.from({json.dumps(src_obj)}, "base64"), "application/octet-stream")')
        rn = verify(); ok("verify refuses target object with wrong content type", rn.returncode != 0 and "content-type" in rn.stderr, rn.stderr[:200])
        # changed bytes same size
        bad = bytearray(data); bad[0] ^= 1
        target_edit(f'await targetStore().put({json.dumps(sample_key)}, Buffer.from({json.dumps(__import__("base64").b64encode(bytes(bad)).decode())}, "base64"), "image/png")')
        rn = verify(); ok("verify refuses target object with different sha256", rn.returncode != 0 and "sha256" in rn.stderr, rn.stderr[:200])
        # restore via copy (ETag differs, recopy), then verify passes
        r = run_tool("copy.mjs", [], db_url, s3, "vupload-r2", {"VUPLOAD_D1_SQLITE": d1_state}); assert r.returncode == 0 and r.stdout.startswith("Copied 1,"), r.stdout
        # extra source object -> missing target
        source_edit('await sourceStore().put("vtodo/source-only", Buffer.from("src"), "text/plain")')
        rn = verify(); ok("verify refuses missing target object for extra source (both directions)", rn.returncode != 0 and "missing object vtodo/source-only" in rn.stderr, rn.stderr[:200])
        source_edit('await sourceStore().delete("vtodo/source-only")')
        rv = verify(); ok("verify passes again after all restorations", rv.returncode == 0, (rv.stdout, rv.stderr))

        # Every ready file's object must exist. If the old server already misses one, it is a known
        # old fault that has to be confirmed by id (not a silent pass).
        ready = next(f for f in exp2["files"] if f["status"] == "ready")
        rkey = f"vtodo/{ready['id']}"
        saved = s3_node(f'import {{sourceStore}} from "./move/lib.mjs"; const o=await sourceStore().get({json.dumps(rkey)}); console.log(JSON.stringify({{data:o.bytes.toString("base64"), type:o.contentType}}));', s3, "vupload-r2")
        saved_obj = json.loads(saved)
        source_edit(f'await sourceStore().delete({json.dumps(rkey)})')
        target_edit(f'await targetStore().delete({json.dumps(rkey)})')
        rn = verify()
        ok("verify refuses ready file whose object is missing, naming it as an old fault to confirm by id",
           rn.returncode != 0 and "known old fault" in rn.stderr and ready["id"] in rn.stderr and "confirm-old-missing" in rn.stderr, (rn.returncode, rn.stderr[:400]))
        rn = verify(["--confirm-old-missing", "00000000-0000-4000-8000-000000000000"])
        ok("verify refuses old fault confirmed with a different id", rn.returncode != 0 and "known old fault" in rn.stderr and ready["id"] in rn.stderr, (rn.returncode, rn.stderr[:300]))
        rc_ok = run_tool("verify.mjs", ["--sqlite", d1_sqlite(state), "--confirm-old-missing", ready["id"]], db_url, s3, "vupload-r2")
        ok("verified old fault by id is listed as KNOWN OLD FAULT, not a pass",
           rc_ok.returncode == 0 and "KNOWN OLD FAULT" in rc_ok.stdout and ready["id"] in rc_ok.stdout and "confirmed old faults" in rc_ok.stdout and "in both directions;" in rc_ok.stdout,
           (rc_ok.returncode, rc_ok.stdout, rc_ok.stderr))
        source_edit(f'await sourceStore().put({json.dumps(rkey)}, Buffer.from({json.dumps(saved_obj["data"])}, "base64"), {json.dumps(saved_obj["type"])})')
        target_edit(f'await targetStore().put({json.dumps(rkey)}, Buffer.from({json.dumps(saved_obj["data"])}, "base64"), {json.dumps(saved_obj["type"])})')
        rv = verify(); ok("verify passes again after restoring the ready object", rv.returncode == 0, (rv.stdout, rv.stderr))

        # Existing app keys keep working because only hashes moved: start Blood Worker on the moved D1/R2.
        w = Worker(state, bucket="vupload-r2")
        try:
            chosen = next(f for f in exp2["files"] if f["status"] == "ready")
            chosen_key = f"vtodo/{chosen['id']}"
            r = w.request("GET", f"/v1/files/{chosen['id']}", headers={"authorization": "Bearer " + keys["vtodo"]})
            ok("before open /v1 answers 503 with Retry-After", r.status == 503 and (r.header("retry-after") or "").isdigit() and r.header("content-type") == "application/json", (r.status, r.header("retry-after"), r.body[:120]))
            # open.mjs must run verify itself and refuse when verification fails.
            target_edit(f'await targetStore().delete({json.dumps(chosen_key)})')
            ro = run_tool("open.mjs", ["--sqlite", d1p], db_url, s3, "vupload-r2")
            ok("open refuses when verification fails and leaves the app closed",
               ro.returncode != 0 and "verification failed" in ro.stderr and not sqlite_rows(d1p, "SELECT 1 FROM move_guard")
               and w.request("GET", f"/v1/files/{chosen['id']}", headers={"authorization": "Bearer " + keys["vtodo"]}).status == 503,
               (ro.returncode, ro.stderr[:240], sqlite_rows(d1p, "SELECT * FROM move_guard")))
            r = run_tool("copy.mjs", [], db_url, s3, "vupload-r2", {"VUPLOAD_D1_SQLITE": d1_state}); assert r.returncode == 0 and r.stdout.startswith("Copied 1,"), r.stdout
            ro = run_tool("open.mjs", ["--sqlite", d1p], db_url, s3, "vupload-r2")
            ok("open runs verify and opens only after it passes", ro.returncode == 0 and "Opened vUpload" in ro.stdout and len(sqlite_rows(d1p, "SELECT 1 FROM move_guard")) == 1, (ro.returncode, ro.stdout[-300:], ro.stderr[-300:]))
            r = w.request("GET", f"/v1/files/{chosen['id']}", headers={"authorization": "Bearer " + keys["vtodo"]})
            ok("old Go app key works on the Blood Worker after the move", r.status == 200 and r.json["filename"] == chosen["filename"], (r.status, r.body[:200]))
            # Once opened, load/copy/verify refuse with no force option.
            r = run_tool("load.mjs", [exp2_path, "--sqlite", d1p], db_url, s3, "vupload-r2")
            ok("loader refuses once the new app has been opened for use", r.returncode != 0 and "opened for use" in r.stderr, (r.returncode, r.stderr[:240]))
            r = run_tool("copy.mjs", ["--sqlite", d1p], db_url, s3, "vupload-r2")
            ok("copy refuses once the new app has been opened for use", r.returncode != 0 and "opened for use" in r.stderr, (r.returncode, r.stderr[:240]))
            r = run_tool("verify.mjs", ["--sqlite", d1p], db_url, s3, "vupload-r2")
            ok("verify refuses once the new app has been opened for use", r.returncode != 0 and "opened for use" in r.stderr, (r.returncode, r.stderr[:240]))
        finally:
            w.stop()
        # The apps sequence continues at 5 (last_value 4), not at MAX(id)+1 = 3.
        c = sqlite3.connect(d1p, timeout=20)
        c.execute("INSERT INTO apps (name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES ('nextapp', ?, 1, 2, '[\"image/png\"]', '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')", (hashlib.sha256(b"k").hexdigest(),))
        new_id = c.execute("SELECT id FROM apps WHERE name = 'nextapp'").fetchone()[0]; c.commit(); c.close()
        ok("new app id continues from sequence last_value (next=5, not MAX(id)+1)", new_id == 5, new_id)

        # Empty table with sequence already advanced (rows deleted): next id is 2, not 1.
        pg.create_db("vupload_empty")
        empty_url = pg.url("vupload_empty")
        rc, out, err = go_cli(binary, empty_url, ["migrate"]); assert rc == 0, err
        rc, out, err = go_cli(binary, empty_url, ["apps", "create", "gone", "--max-file", "1MiB", "--max-owner", "2MiB", "--types", "image/png"]); assert rc == 0, err
        pg.psql("DELETE FROM apps", empty_url)
        exp_empty_path = work + "/export-empty.json"
        exp_empty = write_export(pg, empty_url, exp_empty_path)
        ok("empty export keeps is_called=true sequence ahead of MAX(id)", exp_empty["apps"] == [] and exp_empty["sequence"] == {"name": "apps_id_seq", "last_value": 1, "is_called": True}, exp_empty["sequence"])
        state2 = work + "/state2"; w2 = Worker(state2, bucket="vupload-r2"); w2.stop()
        r = run_tool("load.mjs", [exp_empty_path, "--sqlite", d1_sqlite(state2)], empty_url, s3, "vupload-r2")
        assert r.returncode == 0, (r.stdout, r.stderr)
        rv2 = run_tool("verify.mjs", ["--sqlite", d1_sqlite(state2)], empty_url, s3, "vupload-r2")
        ok("empty table load/verify passes and reports sequence next=2", rv2.returncode == 0 and "Verified 0 apps, 0 files, sequence next=2" in rv2.stdout, (rv2.stdout, rv2.stderr))
        d1e = d1_sqlite(state2); c = sqlite3.connect(d1e, timeout=20)
        c.execute("INSERT INTO apps (name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES ('first', ?, 1, 2, '[\"image/png\"]', '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')", (hashlib.sha256(b"k1").hexdigest(),))
        eid = c.execute("SELECT id FROM apps WHERE name='first'").fetchone()[0]; c.commit(); c.close()
        ok("deleted-newest empty table allocates next id from is_called sequence (2)", eid == 2, eid)

        # Never-used sequence (empty table, is_called=false): next id is 1.
        pg.create_db("vupload_fresh")
        fresh_url = pg.url("vupload_fresh")
        rc, out, err = go_cli(binary, fresh_url, ["migrate"]); assert rc == 0, err
        exp_fresh_path = work + "/export-fresh.json"
        exp_fresh = write_export(pg, fresh_url, exp_fresh_path)
        ok("never-used sequence exports is_called=false last_value=1", exp_fresh["sequence"] == {"name": "apps_id_seq", "last_value": 1, "is_called": False}, exp_fresh["sequence"])
        state3 = work + "/state3"; w3 = Worker(state3, bucket="vupload-r2"); w3.stop()
        r = run_tool("load.mjs", [exp_fresh_path, "--sqlite", d1_sqlite(state3)], fresh_url, s3, "vupload-r2")
        assert r.returncode == 0, (r.stdout, r.stderr)
        rv3 = run_tool("verify.mjs", ["--sqlite", d1_sqlite(state3)], fresh_url, s3, "vupload-r2")
        ok("never-used empty table verify passes and reports sequence next=1", rv3.returncode == 0 and "sequence next=1" in rv3.stdout, (rv3.stdout, rv3.stderr))
        d1f = d1_sqlite(state3); c = sqlite3.connect(d1f, timeout=20)
        c.execute("INSERT INTO apps (name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES ('first', ?, 1, 2, '[\"image/png\"]', '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')", (hashlib.sha256(b"k2").hexdigest(),))
        fid1 = c.execute("SELECT id FROM apps WHERE name='first'").fetchone()[0]; c.commit(); c.close()
        ok("fresh sequence allocates first id 1", fid1 == 1, fid1)

        # Loader refuses an export whose sequence is missing or lower than MAX(id).
        bad = json.load(open(exp2_path)); bad.pop("sequence")
        bad_path = work + "/bad-missing-seq.json"; open(bad_path, "w").write(json.dumps(bad))
        r = run_tool("load.mjs", [bad_path, "--sqlite", d1p], db_url, s3, "vupload-r2")
        ok("loader refuses export without sequence", r.returncode != 0 and "sequence" in r.stderr, r.stderr[:200])
        bad2 = json.load(open(exp2_path)); bad2["sequence"]["last_value"] = 1; bad2["sequence"]["is_called"] = False
        bad2_path = work + "/bad-low-seq.json"; open(bad2_path, "w").write(json.dumps(bad2))
        r = run_tool("load.mjs", [bad2_path, "--sqlite", d1p], db_url, s3, "vupload-r2")
        ok("loader refuses sequence lower than max app id", r.returncode != 0 and "lower than max app id" in r.stderr, r.stderr[:200])
    finally:
        for obj in (go, worker, s3):
            try:
                if obj: obj.stop()
            except Exception: pass
        pg.stop()
        shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}")
        sys.exit(1)
    print("\nALL MOVE CHECKS PASSED")

if __name__ == "__main__":
    main()
