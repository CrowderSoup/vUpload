"""What the move costs where every call takes a while: how many requests and how many `cf` processes, with 60 and with 120 files.
The simulator answers at once and so hides it. Behind an address that acts as Cloudflare's edge (common/backup/rehearsal.py)."""
import hashlib, json, os, shutil, subprocess, sys, tempfile, time, uuid
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path[:0] = [HERE, os.path.join(os.path.dirname(os.path.dirname(WORKER)), "vSuite-blood/common/backup")]
import rehearsal
from go_support import d1_sqlite, Postgres, S3Standin, S3Client, Worker, build_go, go_cli, ACCESS, SECRET, TMP

# `cf d1 query` has no local form, so this answers in its form from the D1 file, and notes each start.
CF = """#!/usr/bin/env python3
import json, os, sqlite3, sys
open(os.environ["CF_STARTS"], "a").write("x"); c = sqlite3.connect(os.environ["CF_D1"], timeout=30, isolation_level=None); c.row_factory = sqlite3.Row
do, args = sys.argv[4], sys.argv[6:]; assert sys.argv[1:4] == ["--no-install", "cf", "d1"], sys.argv
if do == "query": print(json.dumps([{"success": True, "results": [dict(x) for x in c.execute(args[1])]}]))
else:
    c.execute("BEGIN"); out = [{"success": True, "results": {"rows": [list(x) for x in c.execute(q["sql"])]}} for q in json.loads(args[1])]; c.execute("COMMIT"); print(json.dumps(out))
"""
D1 = "00000000-0000-4000-8000-000000000001"
failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1500])

def main():
    pg = Postgres("vupload"); s3 = edge = None; work = tempfile.mkdtemp(prefix="vup-calls-", dir=TMP)
    try:
        db_url = pg.url(); binary = build_go(work)
        assert go_cli(binary, db_url, ["migrate"])[0] == 0 and go_cli(binary, db_url, ["apps", "create", "vtodo", "--max-file", "1MiB", "--max-owner", "1GiB", "--types", "image/png,text/plain"])[0] == 0
        s3 = S3Standin(["old", "new"]); old, new = S3Client(s3.endpoint, "old"), S3Client(s3.endpoint, "new"); edge = rehearsal.Edge(s3.endpoint)
        state = os.path.join(work, "state"); Worker(state).stop(); os.mkdir(f"{work}/bin"); log = f"{work}/starts"
        with open(f"{work}/bin/npx", "w") as f: f.write(CF)
        os.chmod(f"{work}/bin/npx", 0o755)
        def starts():
            n = os.path.getsize(log) if os.path.exists(log) else 0; open(log, "w").close(); return n
        env = {**os.environ, "PATH": f"{work}/bin:{os.environ['PATH']}", "CF_STARTS": log, "CF_D1": d1_sqlite(state), "DATABASE_URL": db_url, "VUPLOAD_D1_ID": D1, "SPACES_ENDPOINT": edge.endpoint, "R2_ENDPOINT": edge.endpoint, "SPACES_BUCKET": "old", "R2_BUCKET": "new",
               "SPACES_REGION": "auto", **{f"{x}_ACCESS_KEY_ID": ACCESS for x in ("SPACES", "R2")}, **{f"{x}_SECRET_ACCESS_KEY": SECRET for x in ("SPACES", "R2")}}
        def tool(name, *args):
            """(what it said, seconds, requests, most at once, cf processes)"""
            edge.reset(); starts(); t0 = time.time(); r = subprocess.run(["node", f"move/{name}.mjs", *args], cwd=WORKER, env=env, capture_output=True, text=True)
            if r.returncode: raise RuntimeError(f"{name}: {r.stdout}{r.stderr}")
            out = (r.stdout, time.time() - t0, sum(edge.calls.values()), edge.most, starts()); print(f"  {name:<7}{out[1]:5.1f} s {out[2]:4} requests, {out[3]:2} at once, {out[4]:2} cf processes"); return out
        def files(n):
            for i in range(n):
                fid, kind = str(uuid.uuid4()), ("text/plain", "image/png")[i % 2]; data = (f"file {i}\n" * 40).encode()
                pg.psql(f"INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES ('{fid}', 1, 'o', 'f{i}', '{kind}', {len(data)}, 'ready', now() - interval '1 hour', now())")
                assert old.put(f"vtodo/{fid}", data, kind).status in (200, 201)
        cost = {}
        for n in (60, 120):
            files(60); tool("export", f"{work}/x{n}.json"); cost[n] = {"load": tool("load", f"{work}/x{n}.json"), "copy": tool("copy"), "again": tool("copy", "--prune")}
        ok("a second pass copies nothing again, also not the texts that are compressed on the way", "Copied 0, skipped 120, pruned 0" in cost[120]["again"][0], cost[120]["again"][0])
        ok("the first pass went on after the 60 that were there", "Copied 60, skipped 60" in cost[120]["copy"][0], cost[120]["copy"][0])
        cost["open"] = tool("open")
        ok("open compares every object by itself: nothing else has to be verified while closed", "120 objects" in cost["open"][0] and "Opened vUpload" in cost["open"][0], cost["open"][0])
        ok("two requests an object, and a few listings", cost[120]["again"][2] <= 250 and cost["open"][2] <= 250, (cost[120]["again"][2], cost["open"][2]))
        ok("eight objects at a time, so 16 requests at once and no more", all(8 < x[3] <= 16 for x in (cost[120]["again"], cost["open"])), (cost[120]["again"][3], cost["open"][3]))
        ok("no cf process an object: as many for 120 files as for 60", all(cost[60][k][4] == cost[120][k][4] <= 16 for k in ("load", "copy", "again")) and cost["open"][4] <= 16, {n: {k: v[4] for k, v in cost[n].items()} for n in (60, 120)})
        tool("close"); pg.psql("DELETE FROM files")
        for e in old.list():
            old.delete(e if isinstance(e, str) else e["key"])
        back = tool("back", "--apply"); ok("the way back: every object to the old bucket, several at a time", "Back applied" in back[0] and len(old.list()) == 120 and 8 <= back[3] <= 16 and back[2] <= 120 * 9 + 10 and back[4] <= 12, back)
    finally:
        for x in (edge, ): x and x.close()
        if s3: s3.stop()
        pg.stop(); shutil.rmtree(work, ignore_errors=True)
    if failed: print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL CALL CHECKS PASSED")

if __name__ == "__main__": main()
