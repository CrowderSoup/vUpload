"""Remote D1 path (lib.mjs openD1): strict cf d1 query output shape.
Uses a stand-in npx/cf command backed by sqlite. Installed cf 1.4.0 prints a structured
result as a top-level JSON array of one result item ({success:true, results:[...], meta:{...}})."""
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
if (log) appendFileSync(log, JSON.stringify(sql) + "\n");
const mode = process.env.FAKE_CF_MODE || "valid";
const emit = (text) => { process.stdout.write(text); process.exit(0); };
if (mode === "empty") process.exit(0);
if (mode === "warning") emit("Warning: deprecated flag used\n" + JSON.stringify([{ success: true, results: [], meta: {} }]) + "\n");
if (mode === "error0") emit("Error: not authenticated\n");
if (mode === "shape") emit(JSON.stringify([{ success: true, meta: {} }]) + "\n");
if (mode === "shape_false") emit(JSON.stringify([{ success: false, results: [] }]) + "\n");
if (mode === "shape_object") emit(JSON.stringify({ result: [{ success: true, results: [] }] }) + "\n");
if (mode === "shape_rows") emit(JSON.stringify([{ success: true, results: [1, 2] }]) + "\n");
const emitWarn = process.emitWarning;
process.emitWarning = () => {};
const { DatabaseSync } = await import("node:sqlite");
process.emitWarning = emitWarn;
const db = new DatabaseSync(process.env.FAKE_CF_DB);
try {
	const clean = sql.replace(/^\s*(\/\*[\s\S]*?\*\/\s*)*/, "").trim();
	if (/^(SELECT|WITH|PRAGMA)\b/i.test(clean)) {
		const rows = db.prepare(sql).all();
		emit(JSON.stringify([{ success: true, results: rows, meta: { served_by: "standin" } }]) + "\n");
	} else {
		db.exec(sql);
		emit(JSON.stringify([{ success: true, results: [], meta: { changes: 0, last_row_id: 0 } }]) + "\n");
	}
} catch (e) {
	process.stderr.write("D1_ERROR: " + (e?.message ?? e) + "\n");
	process.exit(1);
} finally { db.close(); }
'''

def main():
    work = tempfile.mkdtemp(prefix="vup-remote-d1-", dir=TMP)
    try:
        fakebin = os.path.join(work, "fakebin"); os.makedirs(fakebin)
        npx = os.path.join(fakebin, "npx")
        open(npx, "w").write(FAKE_NPX); os.chmod(npx, 0o755)
        d1 = os.path.join(work, "d1.sqlite")
        c = sqlite3.connect(d1)
        for f in sorted(os.listdir(os.path.join(WORKER, "migrations"))):
            if f.endswith(".sql"):
                c.executescript(open(os.path.join(WORKER, "migrations", f)).read())
        c.commit(); c.close()
        fid = str(uuid.uuid4())
        export = {
            "version": 1,
            "apps": [{"id": 1, "name": "vtodo", "key_hash": "a" * 64, "max_file_bytes": 1000, "max_owner_bytes": 2000,
                      "allowed_types": ["image/png"], "created_at": "2026-01-01T00:00:00.000000Z", "key_rotated_at": "2026-01-01T00:00:00.000000Z"}],
            "files": [{"id": fid, "app_id": 1, "app_name": "vtodo", "owner": "o:1", "filename": "a.png", "content_type": "image/png",
                       "size": 100, "status": "ready", "created_at": "2026-01-01T00:00:00.000000Z", "completed_at": "2026-01-01T00:00:01.000000Z"}],
            "sequence": {"name": "apps_id_seq", "last_value": 1, "is_called": True},
        }
        exp = os.path.join(work, "export.json"); open(exp, "w").write(json.dumps(export))
        log = os.path.join(work, "cf.log")
        base_env = dict(os.environ, PATH=fakebin + ":" + os.environ.get("PATH", ""), FAKE_CF_DB=d1, FAKE_CF_LOG=log)
        def run(mode):
            open(log, "w").close()
            env = dict(base_env, FAKE_CF_MODE=mode)
            r = subprocess.run(["node", "move/load.mjs", exp, "--d1-id", "standin-id"], cwd=WORKER, env=env, capture_output=True, text=True)
            logged = [json.loads(line) for line in open(log).read().splitlines() if line.strip()]
            return r, logged
        # Valid real cf shape array works and loads rows.
        r, logged = run("valid")
        ok("valid cf 1.4 array shape loads remote D1", r.returncode == 0 and "Loaded and verified 1 apps and 1 files" in r.stdout, (r.returncode, r.stdout, r.stderr))
        c = sqlite3.connect(d1)
        ok("valid remote load wrote the app/file rows", c.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1 and c.execute("SELECT COUNT(*) FROM apps").fetchone()[0] == 1)
        c.execute("INSERT INTO move_guard (id, opened_at) VALUES (1, '2026-12-26T00:00:00.000000Z')"); c.commit(); c.close()
        r, logged = run("valid")
        ok("opened remote D1 still refuses load before deleting rows", r.returncode != 0 and "opened for use" in r.stderr and not any(s.strip().upper().startswith(("DELETE", "INSERT")) for s in logged), (r.returncode, r.stderr[:300], logged[:3]))
        # Every malformed answer must stop at the first read and never reach DELETE FROM files.
        for mode, label in [("empty", "empty output"), ("warning", "warning before JSON"), ("error0", "error text with exit code 0"),
                            ("shape", "missing results array"), ("shape_false", "success false"), ("shape_object", "object wrapper instead of array"),
                            ("shape_rows", "non-object row")]:
            # Reset DB to unopened so the old buggy parser would continue into DELETE.
            c = sqlite3.connect(d1); c.execute("DELETE FROM move_guard"); c.commit(); c.close()
            r, logged = run(mode)
            writes = [s for s in logged if s.strip().upper().startswith(("DELETE", "INSERT", "UPDATE"))]
            ok(f"remote D1 stops on {label} without deleting", r.returncode != 0 and "cf d1 query" in r.stderr and not writes, (r.returncode, r.stderr[:240], logged[:4]))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL REMOTE D1 CHECKS PASSED")

if __name__ == "__main__":
    main()
