"""D1 statement byte limits: 200 files with 255 four-byte characters load in <=50 KB statements;
and sqlite_sequence write refusal falls back to explicit AUTOINCREMENT ids. Uses stand-in cf."""
import json, os, shutil, sqlite3, subprocess, sys, tempfile, uuid
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import TMP

failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1800])

FAKE_NPX = r'''#!/usr/bin/env node
import { appendFileSync } from "node:fs";
const args = process.argv.slice(2);
const si = args.indexOf("--sql");
const sql = si >= 0 ? (args[si + 1] ?? "") : "";
const log = process.env.FAKE_CF_LOG;
if (log) appendFileSync(log, JSON.stringify({ bytes: Buffer.byteLength(sql, "utf8"), sql }) + "\n");
if (Buffer.byteLength(sql, "utf8") > 100000) { process.stderr.write("D1_ERROR: SQL statement too long (over 100,000 bytes)\n"); process.exit(1); }
const emitWarn = process.emitWarning;
process.emitWarning = () => {};
const { DatabaseSync } = await import("node:sqlite");
process.emitWarning = emitWarn;
const db = new DatabaseSync(process.env.FAKE_CF_DB);
try {
	const clean = sql.replace(/^\s*(\/\*[\s\S]*?\*\/\s*)*/, "").trim();
	const upper = clean.toUpperCase();
	if ((upper.startsWith("INSERT") || upper.startsWith("UPDATE") || upper.startsWith("DELETE")) && upper.includes("SQLITE_SEQUENCE") && process.env.FAKE_CF_DENY_SEQUENCE === "1") {
		process.stderr.write("D1_ERROR: not authorized to write sqlite_sequence\n");
		process.exit(1);
	}
	if (/^(SELECT|WITH|PRAGMA)\b/i.test(clean)) {
		const rows = db.prepare(sql).all();
		process.stdout.write(JSON.stringify([{ success: true, results: rows, meta: {} }]) + "\n");
	} else {
		db.exec(sql);
		process.stdout.write(JSON.stringify([{ success: true, results: [], meta: {} }]) + "\n");
	}
} catch (e) {
	process.stderr.write("D1_ERROR: " + (e?.message ?? e) + "\n");
	process.exit(1);
} finally { db.close(); }
'''

def make_db(path):
    c = sqlite3.connect(path)
    for f in sorted(os.listdir(os.path.join(WORKER, "migrations"))):
        if f.endswith(".sql"):
            c.executescript(open(os.path.join(WORKER, "migrations", f)).read())
    c.commit(); c.close()

def main():
    work = tempfile.mkdtemp(prefix="vup-batch-bytes-", dir=TMP)
    try:
        fakebin = os.path.join(work, "fakebin"); os.makedirs(fakebin)
        npx = os.path.join(fakebin, "npx"); open(npx, "w").write(FAKE_NPX); os.chmod(npx, 0o755)
        d1 = os.path.join(work, "d1.sqlite"); make_db(d1)
        name = "😀" * 255
        assert len(name) == 255 and len(name.encode("utf-8")) == 1020
        files = []
        for i in range(200):
            files.append({"id": str(uuid.uuid4()), "app_id": 1, "app_name": "vtodo", "owner": f"owner:{i % 5}",
                          "filename": name, "content_type": "image/png", "size": 100, "status": "ready",
                          "created_at": "2026-01-01T00:00:00.000000Z", "completed_at": "2026-01-01T00:00:01.000000Z"})
        export = {
            "version": 1,
            "apps": [{"id": 1, "name": "vtodo", "key_hash": "a" * 64, "max_file_bytes": 1000, "max_owner_bytes": 2000,
                      "allowed_types": ["image/png"], "created_at": "2026-01-01T00:00:00.000000Z", "key_rotated_at": "2026-01-01T00:00:00.000000Z"}],
            "files": files,
            "sequence": {"name": "apps_id_seq", "last_value": 4, "is_called": True},
        }
        exp = os.path.join(work, "export.json"); open(exp, "w", encoding="utf-8").write(json.dumps(export, ensure_ascii=False))
        log = os.path.join(work, "cf.log"); open(log, "w").close()
        env = dict(os.environ, PATH=fakebin + ":" + os.environ.get("PATH", ""), FAKE_CF_DB=d1, FAKE_CF_LOG=log)
        r = subprocess.run(["node", "move/load.mjs", exp, "--d1-id", "standin-id"], cwd=WORKER, env=env, capture_output=True, text=True)
        entries = [json.loads(x) for x in open(log, encoding="utf-8").read().splitlines() if x.strip()]
        inserts = [e for e in entries if e["sql"].startswith("INSERT INTO files")]
        ok("200 files with 255 four-byte names load in <=50 KB SQL statements",
           r.returncode == 0 and "Loaded and verified 1 apps and 200 files" in r.stdout
           and len(inserts) >= 2 and all(e["bytes"] <= 50000 for e in entries),
           (r.returncode, r.stdout[:300], r.stderr[:1200], len(inserts), max([e["bytes"] for e in entries] or [0])))
        c = sqlite3.connect(d1)
        rows = c.execute("SELECT filename, COUNT(*) FROM files GROUP BY filename").fetchall()
        seq = c.execute("SELECT seq FROM sqlite_sequence WHERE name='apps'").fetchone()
        c.close()
        ok("all 200 names stored intact and apps sequence is 4", rows == [(name, 200)] and seq is not None and seq[0] == 4, (rows[:1], seq))

        # 5,000 files: baseline digest pieces and file inserts each stay within 50 KB, count/checksum last.
        d1m = os.path.join(work, "d1m.sqlite"); make_db(d1m)
        logm = os.path.join(work, "cfm.log"); open(logm, "w").close()
        filesm = [{"id": str(uuid.uuid4()), "app_id": 1, "app_name": "vtodo", "owner": f"owner:{i % 5}",
                   "filename": f"it's \\ :name {i} " + "x" * 200 + ".png", "content_type": "image/png", "size": 100, "status": "ready",
                   "created_at": "2026-01-01T00:00:00.000000Z", "completed_at": "2026-01-01T00:00:01.000000Z"} for i in range(5000)]
        expm = {"version": 1, "apps": export["apps"], "files": filesm, "sequence": export["sequence"]}
        expmp = os.path.join(work, "export5000.json"); open(expmp, "w", encoding="utf-8").write(json.dumps(expm, ensure_ascii=False))
        envm = dict(env, FAKE_CF_DB=d1m, FAKE_CF_LOG=logm)
        r = subprocess.run(["node", "move/load.mjs", expmp, "--d1-id", "standin-id"], cwd=WORKER, env=envm, capture_output=True, text=True)
        entriesm = [json.loads(x) for x in open(logm, encoding="utf-8").read().splitlines() if x.strip()]
        base_idx = [i for i, e in enumerate(entriesm) if e["sql"].startswith("INSERT INTO move_back_baseline ")]
        meta_idx = [i for i, e in enumerate(entriesm) if e["sql"].startswith("INSERT INTO move_back_baseline_meta ")]
        ok("5,000-file baseline is written in multiple pieces of at most 50 KB",
           r.returncode == 0 and len(base_idx) >= 2 and all(e["bytes"] <= 50000 for e in entriesm),
           (r.returncode, r.stderr[:800], len(base_idx), max([e["bytes"] for e in entriesm] or [0])))
        ok("baseline count/checksum row is written after all its pieces",
           len(meta_idx) == 1 and bool(base_idx) and meta_idx[0] > max(base_idx),
           (base_idx[-5:], meta_idx))
        c = sqlite3.connect(d1m)
        meta = c.execute("SELECT state, rows FROM move_back_baseline_meta").fetchall()
        cnt = c.execute("SELECT COUNT(*) FROM move_back_baseline WHERE state='complete'").fetchone()[0]
        c.close()
        ok("5,000-file baseline has 5,001 digests and matching meta", meta == [("complete", 5001)] and cnt == 5001, (meta, cnt))

        # Fallback path: D1 refuses direct sqlite_sequence writes; explicit AUTOINCREMENT ids must set seq.
        d1b = os.path.join(work, "d1b.sqlite"); make_db(d1b)
        logb = os.path.join(work, "cfb.log"); open(logb, "w").close()
        envb = dict(env, FAKE_CF_DB=d1b, FAKE_CF_LOG=logb, FAKE_CF_DENY_SEQUENCE="1")
        r = subprocess.run(["node", "move/load.mjs", exp, "--d1-id", "standin-id"], cwd=WORKER, env=envb, capture_output=True, text=True)
        c = sqlite3.connect(d1b)
        seqb = c.execute("SELECT seq FROM sqlite_sequence WHERE name='apps'").fetchone()
        c.execute("INSERT INTO apps (name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES ('next', ?, 1, 2, '[]', '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')", ("b" * 64,))
        next_id = c.execute("SELECT id FROM apps WHERE name='next'").fetchone()[0]
        c.commit(); c.close()
        ok("sqlite_sequence write refusal falls back to explicit ids and next app id continues at 5",
           r.returncode == 0 and seqb is not None and seqb[0] == 4 and next_id == 5, (r.returncode, r.stderr[:400], seqb, next_id))
        # Fresh sequence (expectedSeq 0): with direct sqlite_sequence writes refused, no row is needed and next id is 1.
        d1c = os.path.join(work, "d1c.sqlite"); make_db(d1c)
        exp0 = {"version": 1, "apps": [], "files": [], "sequence": {"name": "apps_id_seq", "last_value": 1, "is_called": False}}
        exp0p = os.path.join(work, "export0.json"); open(exp0p, "w").write(json.dumps(exp0))
        envc = dict(env, FAKE_CF_DB=d1c, FAKE_CF_LOG=os.path.join(work, "cfc.log"), FAKE_CF_DENY_SEQUENCE="1")
        r = subprocess.run(["node", "move/load.mjs", exp0p, "--d1-id", "standin-id"], cwd=WORKER, env=envc, capture_output=True, text=True)
        c = sqlite3.connect(d1c)
        c.execute("INSERT INTO apps (name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES ('first', ?, 1, 2, '[]', '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')", ("c" * 64,))
        first_id = c.execute("SELECT id FROM apps WHERE name='first'").fetchone()[0]; c.commit(); c.close()
        ok("empty fresh sequence fallback passes and next app id is 1 without sqlite_sequence row", r.returncode == 0 and first_id == 1, (r.returncode, r.stderr[:400], first_id))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL BATCH BYTE CHECKS PASSED")

if __name__ == "__main__":
    main()
