"""move/export_now.py and the door it asks at: the nightly export right after opening, asked for by the operator and made by the
minute timer. The checks themselves are in vSuite-blood/common/backup/rehearsal.py, the same for vUpload and vPages."""
import os, shutil, sqlite3, sys, tempfile, time, urllib.parse
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path[:0] = [HERE, os.path.join(HERE, "../../../vSuite-blood/common/backup")]
from go_support import Worker, d1_sqlite, TMP
import rehearsal

KEY = "k" * 20 + "0123456789abcdef"
failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name, flush=True)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1800], flush=True)

def main():
    work = tempfile.mkdtemp(prefix="vup-now-", dir=TMP); w = Worker(work, bucket="vupload-r2", loader_token=KEY)
    try:
        def db(q):
            c = sqlite3.connect(d1_sqlite(work), timeout=30, isolation_level=None); c.row_factory = sqlite3.Row
            try: return [dict(r) for r in c.execute(q).fetchall()]
            finally: c.close()
        def timer(cron):
            r = w.request("GET", "/cdn-cgi/local/scheduled?" + urllib.parse.urlencode({"cron": cron, "time": str(int(time.time() * 1000)), "format": "json"}))
            return r.status == 200 and r.json.get("outcome") == "ok"
        gate = lambda action: w.request("GET", f"/__internal/test/gate?point=export.snapshot&action={action}")
        db("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (1, 'vtodo', 'x', 1, 1, '[]', '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')")
        base = f"http://127.0.0.1:{w.port}"
        rehearsal.export_now(ok, "vupload", f"{WORKER}/move/export_now.py", base, base + "/cdn-cgi/local/r2/s3", "vupload-r2", KEY, db, timer, lambda: gate("hold"), lambda: gate("release"))
        for key in (None, "short"):
            w.stop(); w = Worker(work, bucket="vupload-r2", loader_token=key); r = w.request("POST", "/_load/export_now", {"action": "ask"}, {"x-loader-token": key or ""})
            ok(f"with {'a key that is too short' if key else 'no key'} set in the Worker there is no door", r.status == 404, (r.status, r.body))
    finally: w.stop(); shutil.rmtree(work, ignore_errors=True)
    if failed: print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL EXPORT NOW CHECKS PASSED")

if __name__ == "__main__": main()
