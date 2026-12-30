"""Sweep telemetry: GlitchTip heartbeat after a successful sweep, an error report when it fails,
and a failed sweep keeps the Cloudflare scheduled invocation failed (never swallowed)."""
import hashlib, json, os, shutil, sqlite3, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import Worker, S3Client, d1_sqlite, put_presigned, TMP, free_port

KEY = "vu_vtodo_telemetry_key"; AUTH = {"authorization": "Bearer " + KEY}
PNG = b"\x89PNG\r\n\x1a\n" + bytes([1]) * 92
failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1800])

class FakeGlitchTip:
    def __init__(self):
        self.port = free_port(); self.heartbeats = []; self.envelopes = []; self.fail_heartbeat = False
        me = self
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                n = int(self.headers.get("content-length") or 0); body = self.rfile.read(n)
                if self.path == "/heartbeat":
                    me.heartbeats.append({"method": "POST", "body": body, "headers": dict(self.headers)})
                    code = 500 if me.fail_heartbeat else 200
                    self.send_response(code); self.send_header("content-length", "0"); self.end_headers(); return
                if self.path == "/api/1/envelope/":
                    me.envelopes.append({"headers": dict(self.headers), "body": body})
                    self.send_response(200); self.send_header("content-type", "application/json"); self.send_header("content-length", "2"); self.end_headers(); self.wfile.write(b"{}"); return
                self.send_response(404); self.send_header("content-length", "0"); self.end_headers()
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
    def close(self):
        try: self.server.shutdown()
        except Exception: pass

def main():
    fake = FakeGlitchTip(); work = tempfile.mkdtemp(prefix="vup-telemetry-", dir=TMP)
    w = None
    try:
        w = Worker(work, bucket="vupload-r2",
                   heartbeat_url=f"http://127.0.0.1:{fake.port}/heartbeat",
                   sentry_dsn=f"http://testkey@127.0.0.1:{fake.port}/1",
                   sentry_env="test", sentry_release="vupload@test")
        d1 = d1_sqlite(work)
        def db(sql, params=()):
            c = sqlite3.connect(d1, timeout=20)
            try: c.execute(sql, params); c.commit()
            finally: c.close()
        def rows(sql, params=()):
            c = sqlite3.connect(d1, timeout=20)
            try: return c.execute(sql, params).fetchall()
            finally: c.close()
        db("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (1, 'vtodo', ?, 1000000, 100000000, ?, '2026-01-01T00:00:00.000000Z', '2026-01-01T00:00:00.000000Z')",
           (hashlib.sha256(KEY.encode()).hexdigest(), json.dumps(["image/png"])))
        db("INSERT OR IGNORE INTO move_guard (id, opened_at) VALUES (1, '2026-01-01T00:00:00.000000Z')")
        s3 = S3Client(f"http://127.0.0.1:{w.port}/cdn-cgi/local/r2/s3", "vupload-r2")
        def seed_stale():
            r = w.request("POST", "/v1/uploads", body={"owner": "o:1", "filename": "p.png", "content_type": "image/png", "size": len(PNG)}, headers=AUTH)
            assert r.status == 201, (r.status, r.body)
            fid = r.json["file"]["id"]
            assert put_presigned(r.json["upload_url"], PNG, "image/png").status == 200
            db("UPDATE files SET created_at='2026-01-01T00:00:00.000000Z' WHERE id=?", (fid,))
            return fid

        # 1) Success: sweep deletes stale row/object and pings the heartbeat; no error report.
        fid1 = seed_stale()
        rs = w.request("GET", "/cdn-cgi/local/scheduled?format=json")
        ok("successful scheduled sweep returns ok", rs.status == 200 and rs.json.get("outcome") == "ok", (rs.status, rs.body[:200]))
        ok("sweep completed its work", not rows("SELECT 1 FROM files WHERE id=?", (fid1,)) and s3.head(f"vtodo/{fid1}").status == 404)
        ok("heartbeat POST sent once after successful sweep", len(fake.heartbeats) == 1 and fake.heartbeats[0]["method"] == "POST" and fake.heartbeats[0]["body"] == b"", fake.heartbeats)
        ok("successful sweep sends no GlitchTip error envelope", len(fake.envelopes) == 0, fake.envelopes)

        # 2) Failure: force R2 bulk delete failure; scheduled must fail and report one error.
        fid2 = seed_stale()
        w.request("POST", "/__internal/test/fault?name=delete-many&count=1")
        rf = w.request("GET", "/cdn-cgi/local/scheduled?format=json")
        ok("failed sweep returns a failed scheduled result to Cloudflare",
           rf.status == 500 and (rf.json.get("outcome") == "exception" if isinstance(rf.json, dict) else False), (rf.status, rf.body[:300]))
        ok("failed sweep does not ping success heartbeat", len(fake.heartbeats) == 1, fake.heartbeats)
        ok("failed sweep keeps its row/object for a retry and releases claims", rows("SELECT status FROM files WHERE id=?", (fid2,)) == [("pending",)]
           and s3.head(f"vtodo/{fid2}").status == 200 and not rows("SELECT 1 FROM file_locks"), (rows("SELECT * FROM files"), rows("SELECT * FROM file_locks")))
        ok("failed sweep reported exactly one GlitchTip envelope", len(fake.envelopes) == 1, len(fake.envelopes))
        envp = fake.envelopes[0] if fake.envelopes else {"headers": {}, "body": b""}
        lines = [x for x in envp["body"].decode("utf-8", "replace").split("\n") if x.strip()]
        parsed = None; item = None; event = None
        if len(lines) >= 3:
            try: parsed, item, event = json.loads(lines[0]), json.loads(lines[1]), json.loads(lines[2])
            except Exception: pass
        ok("GlitchTip envelope has event header, event item and error event",
           parsed and item and event and item.get("type") == "event" and event.get("level") == "error"
           and (event.get("exception", {}).get("values") or [{}])[0].get("value", "").startswith("sweep failed with HTTP 500")
           and event.get("tags", {}).get("service") == "vupload" and event.get("tags", {}).get("job") == "sweep"
           and event.get("environment") == "test" and event.get("release") == "vupload@test", (lines[:3], envp["headers"]))
        ok("GlitchTip auth header carries DSN key and envelope content type",
           {k.lower(): v for k, v in envp["headers"].items()}.get("content-type") == "application/x-sentry-envelope" and "sentry_key=testkey" in {k.lower(): v for k, v in envp["headers"].items()}.get("x-sentry-auth", ""), envp["headers"])
        ok("error report has no request data and never contains the app key", "request" not in (event or {}) and KEY not in envp["body"].decode("utf-8", "replace"), lines[:3])

        # 3) Retry succeeds: row/object deleted, heartbeat now sent, no new error envelope.
        rs2 = w.request("GET", "/cdn-cgi/local/scheduled?format=json")
        ok("retry after failed sweep succeeds, sends heartbeat and removes row/object",
           rs2.status == 200 and rs2.json.get("outcome") == "ok" and not rows("SELECT 1 FROM files WHERE id=?", (fid2,))
           and s3.head(f"vtodo/{fid2}").status == 404 and len(fake.heartbeats) == 2 and len(fake.envelopes) == 1,
           (rs2.status, rs2.body[:200], len(fake.heartbeats), len(fake.envelopes)))

        # 4) The internal sweep route is gated by the INTERNAL_KEY secret, never a fixed header.
        rbad = w.request("POST", "/__internal/sweep", headers={"x-vupload-internal": "1"})
        ok("internal sweep rejects the old fixed header with 404", rbad.status == 404, (rbad.status, rbad.body[:200]))

        # 4b) With INTERNAL_KEY empty, the internal route answers 404 (and the header cannot open it).
        work_nokey = tempfile.mkdtemp(prefix="vup-telemetry-nokey-", dir=TMP)
        wn = Worker(work_nokey, bucket="vupload-r2", internal_key="")
        try:
            rn1 = wn.request("POST", "/__internal/sweep", headers={"x-vupload-internal": "1"})
            rn2 = wn.request("POST", "/__internal/sweep", headers={"x-vupload-internal": "test-internal"})
            rn3 = wn.request("POST", "/__internal/sweep")
            ok("internal sweep answers 404 when its key is empty", rn1.status == 404 and rn2.status == 404 and rn3.status == 404,
               (rn1.status, rn2.status, rn3.status))
        finally:
            wn.stop(); shutil.rmtree(work_nokey, ignore_errors=True)

        # 5) Heartbeat failure after a successful sweep is logged, not a failed job and not an error report.
        fake.fail_heartbeat = True
        rs3 = w.request("GET", "/cdn-cgi/local/scheduled?format=json")
        ok("heartbeat failure does not fail a successful sweep or send an error report",
           rs3.status == 200 and rs3.json.get("outcome") == "ok" and len(fake.heartbeats) == 3 and len(fake.envelopes) == 1,
           (rs3.status, rs3.body[:200], len(fake.heartbeats), len(fake.envelopes)))
    finally:
        if w: w.stop()
        fake.close(); shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL SWEEP TELEMETRY CHECKS PASSED")

if __name__ == "__main__":
    main()
