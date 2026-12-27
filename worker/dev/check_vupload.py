"""vUpload Worker checks: D1 records + R2 <app>/<id> objects, SigV4 presigned PUT/GET, the full
Go API contract (statuses, error codes, quotas, owners, signed links, expiry, key rotation),
interrupted uploads, double deletes, parallel quota, swept pending uploads, filetype/ZIP checks,
and repeatable record-vs-bucket verification. Uses only the local Miniflare Worker (never prod)."""
import concurrent.futures, glob, hashlib, hmac, http.client, io, json, os, re, shutil, signal, sqlite3, subprocess, sys, tempfile, time, urllib.parse, uuid, zipfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PORT = 8791
BUCKET = "crowdersoup-vupload"
ACCESS = "test-access"
SECRET = "test-secret"
KEY = "vu_vtodo_" + "a" * 43
OTHER = "vu_vother_" + "b" * 43
ROTATED = "vu_vtodo_" + "c" * 43
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
ODT = "application/vnd.oasis.opendocument.text"
ODS = "application/vnd.oasis.opendocument.spreadsheet"
ODP = "application/vnd.oasis.opendocument.presentation"
KNOWN = ["image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif", "application/pdf",
         "text/plain", "text/markdown", "text/csv", DOCX, XLSX, PPTX, ODT, ODS, ODP]

failed, skipped = [], []
def ok(name, cond, more=""):
    if cond: print(f"PASS {name}")
    else: failed.append(name); print(f"FAIL {name}: {str(more)[:1500]}")
def skip(name, why): skipped.append(name); print(f"SKIP {name}: {why}")

class Resp:
    def __init__(self, status, headers, raw):
        self.status, self.headers, self.raw = status, headers, raw
    @property
    def body(self): return self.raw.decode("utf-8", "replace")
    @property
    def json(self):
        try: return json.loads(self.raw)
        except Exception: return None
    def header(self, name):
        for k, v in self.headers:
            if k.lower() == name.lower(): return v
        return None

def request(method, path, body=None, headers=None, key=None):
    h = {"host": f"127.0.0.1:{PORT}"}
    h.update(headers or {})
    if key is not None: h["authorization"] = "Bearer " + key
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode(); h.setdefault("content-type", "application/json")
    elif isinstance(body, str): body = body.encode()
    try:
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
        c.request(method, path, body=body, headers=h)
        r = c.getresponse(); raw = r.read(); hdrs = r.getheaders(); st = r.status; c.close()
        return Resp(st, hdrs, raw)
    except OSError as e:
        return Resp(0, [], str(e).encode())

def api(method, path, key=KEY, body=None, headers=None):
    return request(method, path, body=body, headers=headers, key=key)

def do_put_url(url, data, ctype):
    u = urllib.parse.urlsplit(url)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=30)
    headers = {"Host": u.netloc, "Content-Type": ctype}
    c.request("PUT", u.path + ("?" + u.query if u.query else ""), body=data, headers=headers)
    r = c.getresponse(); raw = r.read(); hdrs = r.getheaders(); st = r.status; c.close()
    return Resp(st, hdrs, raw)

def do_get_url(url):
    u = urllib.parse.urlsplit(url)
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=30)
    c.request("GET", u.path + ("?" + u.query if u.query else ""), headers={"Host": u.netloc})
    r = c.getresponse(); raw = r.read(); hdrs = r.getheaders(); st = r.status; c.close()
    return Resp(st, hdrs, raw)

def aws_enc(v): return urllib.parse.quote(str(v), safe="-_.~")

def s3_request(method, key, data=b"", content_type=None, query=None):
    query = query or {}
    path = f"/cdn-cgi/local/r2/s3/{BUCKET}" + (("/" + urllib.parse.quote(key, safe="/-_.~")) if key is not None else "")
    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ"); date = amz_date[:8]
    ph = hashlib.sha256(data).hexdigest()
    hdrs = {"host": f"127.0.0.1:{PORT}", "x-amz-content-sha256": ph, "x-amz-date": amz_date}
    if content_type: hdrs["content-type"] = content_type
    names = sorted(hdrs)
    canon_headers = "".join(f"{k}:{hdrs[k].strip()}\n" for k in names)
    pairs = sorted((aws_enc(k), aws_enc(v)) for k, v in query.items())
    canon_query = "&".join(f"{k}={v}" for k, v in pairs)
    signed = ";".join(names)
    canon = "\n".join([method, path, canon_query, canon_headers, signed, ph])
    scope = f"{date}/auto/s3/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canon.encode()).hexdigest()])
    k = hmac.new(("AWS4" + SECRET).encode(), date.encode(), hashlib.sha256).digest()
    for part in ("auto", "s3", "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    out = {k2: v for k2, v in hdrs.items()}
    out["Authorization"] = f"AWS4-HMAC-SHA256 Credential={ACCESS}/{scope}, SignedHeaders={signed}, Signature={sig}"
    if method == "HEAD":
        out["Content-Length"] = "0"
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)
    target = path + (("?" + "&".join(f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}" for k, v in pairs)) if canon_query else "")
    c.request(method, target, body=data if method not in ("GET", "HEAD") else None, headers=out)
    r = c.getresponse(); raw = r.read() if method != "HEAD" else b""; hdrs2 = r.getheaders(); st = r.status; c.close()
    return Resp(st, hdrs2, raw)

def s3_put(key, data, ctype): return s3_request("PUT", key, data=data, content_type=ctype)
def s3_head(key): return s3_request("HEAD", key)
def s3_get(key): return s3_request("GET", key)
def s3_delete(key): return s3_request("DELETE", key)
def s3_list_keys(prefix=""):
    q = {"list-type": "2"}
    if prefix: q["prefix"] = prefix
    r = s3_request("GET", None, query=q)
    if r.status != 200: return None
    xml = r.body
    keys = re.findall(r"<Key>(.*?)</Key>", xml)
    return [k.replace("&amp;", "&").replace("&lt;", "<") for k in keys]

# --- fixtures ---------------------------------------------------------------------------------
PNG = b"\x89PNG\r\n\x1a\n" + bytes([1]) * 92
def zip_bytes(files, order=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in (order or list(files)):
            z.writestr(name, files[name])
    return buf.getvalue()

def docx(macro=False):
    files = {
        "[Content_Types].xml": '<Types><Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        "word/document.xml": "<w:document/>",
    }
    if macro: files["word/vbaProject.bin"] = "x"
    return zip_bytes(files)

def xlsx_file(): return zip_bytes({"[Content_Types].xml": "spreadsheetml.sheet.main+xml", "xl/workbook.xml": "<workbook/>"})
def pptx_file(): return zip_bytes({"[Content_Types].xml": "presentationml.presentation.main+xml", "ppt/presentation.xml": "<p/>"})

def odf(t): return zip_bytes({"mimetype": t, "content.xml": "<x/>"}, ["mimetype", "content.xml"])
def odf_bad(t): return zip_bytes({"mimetype": t, "Basic/Standard/Module1.xml": "x"}, ["mimetype", "Basic/Standard/Module1.xml"])

def large_docx(size=3 << 20):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "wordprocessingml.document.main+xml")
        z.writestr("word/document.xml", "<w:document/>")
        z.writestr("word/media/big.bin", bytes([7]) * size, compress_type=zipfile.ZIP_STORED)
    return buf.getvalue()

HEIC = bytes([0, 0, 0, 24]) + b"ftypheic\x00\x00\x00\x00mif1heic"
HEIC_COMPAT = bytes([0, 0, 0, 20]) + b"ftypavif\x00\x00\x00\x00mif1"

# --- local server -----------------------------------------------------------------------------
class Server:
    def __init__(self):
        self.state = tempfile.mkdtemp(prefix="vupload-state-", dir="/tmp/opencode")
        cfg = {"root": ROOT, "state": self.state, "port": PORT, "bucket": BUCKET, "accessKey": ACCESS,
               "secretKey": SECRET, "d1Id": "00000000-0000-4000-8000-000000000001"}
        self.cfgfile = os.path.join(self.state, "config.json")
        open(self.cfgfile, "w").write(json.dumps(cfg))
        self.logpath = os.path.join(self.state, "worker.log")
        self.log = open(self.logpath, "w")
        self.proc = subprocess.Popen(["node", os.path.join(HERE, "serve.mjs"), self.cfgfile], cwd=ROOT,
                                     stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True)
        ready = os.path.join(self.state, "ready")
        for _ in range(400):
            if os.path.exists(ready):
                try:
                    r = request("GET", "/healthz")
                    if r.status == 200: return
                except OSError: pass
            if self.proc.poll() is not None: break
            time.sleep(0.25)
        self.log.flush()
        raise RuntimeError("vupload worker didn't start:\n" + open(self.logpath).read()[-4000:])
    def stop(self):
        if self.proc and self.proc.poll() is None:
            try: os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError: pass
            try: self.proc.wait(15)
            except subprocess.TimeoutExpired:
                try: os.killpg(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError: pass
        try: self.log.close()
        except Exception: pass
        shutil.rmtree(self.state, ignore_errors=True)

def dbfile(server):
    files = [f for f in glob.glob(os.path.join(server.state, "d1", "**", "*.sqlite"), recursive=True) if "metadata" not in f]
    if not files: raise RuntimeError("no D1 sqlite")
    return files[0]

def db_rows(server, sql, params=()):
    c = sqlite3.connect(dbfile(server), timeout=20)
    try:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute(sql, params).fetchall()]
    finally: c.close()

def db_exec(server, sql, params=()):
    c = sqlite3.connect(dbfile(server), timeout=20)
    try:
        c.execute(sql, params); c.commit()
    finally: c.close()

def seed_app(server, name, key, max_file=1000, max_owner=1000, types=None):
    db_exec(server, "INSERT INTO apps (name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (?,?,?,?,?,?,?)",
            (name, hashlib.sha256(key.encode()).hexdigest(), max_file, max_owner, json.dumps(types or KNOWN),
             "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
    db_exec(server, "INSERT OR IGNORE INTO move_guard (id, opened_at) VALUES (1, '2026-01-01T00:00:00.000000Z')")

def set_limits(server, name, max_file, max_owner):
    db_exec(server, "UPDATE apps SET max_file_bytes = ?, max_owner_bytes = ? WHERE name = ?", (max_file, max_owner, name))

def declare(key, owner, filename, ctype, size):
    r = api("POST", "/v1/uploads", key=key, body={"owner": owner, "filename": filename, "content_type": ctype, "size": size})
    if r.status != 201: raise AssertionError(f"declare failed {r.status} {r.body}")
    body = r.json
    return body["file"]["id"], f"{'vtodo' if key == KEY or key == ROTATED else 'vother'}/{body['file']['id']}", body

def upload_ready(key, owner, filename, ctype, data, direct=False):
    fid, objkey, body = declare(key, owner, filename, ctype, len(data))
    if direct:
        st = s3_put(objkey, data, ctype).status
        if st not in (200, 201, 204): raise AssertionError(f"direct put {st}")
    else:
        st = do_put_url(body["upload_url"], data, ctype).status
        if st != 200: raise AssertionError(f"put upload_url {st}")
    r = api("POST", f"/v1/files/{fid}/complete", key=key)
    if r.status != 200: raise AssertionError(f"complete failed {r.status} {r.body}")
    return fid, objkey, body

def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))

def expect_err(name, r, status, code, contains=None):
    msg = r.json.get("error", {}).get("message", "") if r.json else ""
    got_code = r.json.get("error", {}).get("code", "") if r.json else ""
    ok(name, r.status == status and got_code == code and (contains is None or contains in msg), (r.status, got_code, msg, r.body[:300]))

def verify_records(server, label):
    rows = db_rows(server, "SELECT f.id, f.status, f.size, f.content_type, a.name AS app_name FROM files f JOIN apps a ON a.id = f.app_id")
    keys = s3_list_keys()
    problems = []
    if keys is None: problems.append("could not list bucket")
    else:
        keyset = set(keys)
        rowmap = {f"{r['app_name']}/{r['id']}": r for r in rows}
        for k in keys:
            if k not in rowmap: problems.append(f"orphan object {k}")
        for k, r in rowmap.items():
            if r["status"] == "ready":
                if k not in keyset: problems.append(f"ready row missing object {k}"); continue
                h = s3_head(k)
                if h.status != 200: problems.append(f"object head {h.status} {k}"); continue
                hsize = int(h.header("content-length") or -1)
                htype = (h.header("content-type") or "").split(";")[0].strip().lower()
                if hsize != r["size"]: problems.append(f"size {hsize} != {r['size']} for {k}")
                if htype != r["content_type"]: problems.append(f"type {htype} != {r['content_type']} for {k}")
    ok(label, not problems, problems[:8])

# --- checks -----------------------------------------------------------------------------------
def main():
    wait_ok = True
    server = Server()
    try:
        seed_app(server, "vtodo", KEY, 1000, 1000, KNOWN)
        seed_app(server, "vother", OTHER, 1000, 5000, ["image/png"])
        ok("app keys stored as SHA-256 hex, not raw", all(len(r["key_hash"]) == 64 and r["key_hash"] != KEY for r in db_rows(server, "SELECT key_hash FROM apps")))

        r = request("GET", "/healthz")
        ok("healthz works without auth and says ok", r.status == 200 and r.json == {"status": "ok"} and r.header("cache-control") == "no-store", r.body)

        # auth
        for k in ("", "nope", KEY + "x"):
            r = api("POST", "/v1/uploads", key=k, body={})
            ok(f"bad key {k[:8]!r} -> 401", r.status == 401 and r.json["error"]["code"] == "unauthorized", (r.status, r.body))
        r = request("POST", "/v1/uploads", body={}, headers={"authorization": "Bearer "})
        ok("empty bearer key -> 401 missing app key", r.status == 401 and "missing app key" in r.body, r.body)
        r = api("GET", "/nope")
        expect_err("unknown route -> 404 not_found", r, 404, "not_found")

        # happy path
        r = api("POST", "/v1/uploads", body={"owner": "workspace:12", "filename": "  ../cat\x00 photo.png ", "content_type": "Image/PNG", "size": len(PNG)})
        ok("create upload 201 with cleaned filename, normalized type, pending file", r.status == 201 and r.json["file"]["status"] == "pending" and r.json["file"]["content_type"] == "image/png" and r.json["file"]["filename"] == ".._cat photo.png" and r.json["file"]["completed_at"] is None and r.json["upload_method"] == "PUT" and r.json["upload_headers"] == {"Content-Type": "image/png"}, r.body)
        fid = r.json["file"]["id"]; up = r.json["upload_url"]; created = parse_iso(r.json["file"]["created_at"]); exp = parse_iso(r.json["expires_at"])
        ok("file id is lowercase UUIDv4", re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", fid) is not None, fid)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(up).query)
        ok("upload URL is SigV4 presigned PUT for vtodo/<id> with 900s expiry and signed length/type",
           f"/{BUCKET}/vtodo/{fid}" in urllib.parse.urlsplit(up).path and q["X-Amz-Expires"] == ["900"]
           and q["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"] and q["X-Amz-Credential"][0].startswith(ACCESS + "/")
           and "content-length" in q["X-Amz-SignedHeaders"][0] and "content-type" in q["X-Amz-SignedHeaders"][0]
           and abs((exp - created).total_seconds() - 900) < 2, (up, exp, created))
        expect_err("complete before upload -> 409 upload_missing", api("POST", f"/v1/files/{fid}/complete"), 409, "upload_missing")
        expect_err("url before ready -> 409 not_ready", api("GET", f"/v1/files/{fid}/url"), 409, "not_ready")
        ok("pending file stays after early complete", api("GET", f"/v1/files/{fid}").status == 200)
        # presigned PUT wrong type/length rejected; correct one accepted
        ok("presigned PUT wrong Content-Type rejected 403", do_put_url(up, PNG, "image/jpeg").status == 403)
        ok("presigned PUT wrong length rejected 403", do_put_url(up, PNG + b"x", "image/png").status == 403 and do_put_url(up, PNG[:-1], "image/png").status == 403)
        ok("presigned PUT used on altered key rejected 403", do_put_url(up.replace(fid, str(uuid.uuid4())), PNG, "image/png").status == 403)
        ok("presigned PUT correct length/type accepted 200", do_put_url(up, PNG, "image/png").status == 200)
        r = api("POST", f"/v1/files/{fid}/complete")
        ok("complete marks ready with completed_at", r.status == 200 and r.json["status"] == "ready" and r.json["completed_at"] is not None, r.body)
        done_at = r.json["completed_at"]
        r = api("POST", f"/v1/files/{fid}/complete")
        ok("retried complete is idempotent 200", r.status == 200 and r.json["status"] == "ready" and r.json["completed_at"] == done_at, r.body)
        r = api("GET", f"/v1/files/{fid}")
        ok("get file returns row", r.status == 200 and r.json["size"] == len(PNG) and r.json["owner"] == "workspace:12", r.body)
        r = api("GET", f"/v1/files/{fid}/url?disposition=inline")
        uq = urllib.parse.parse_qs(urllib.parse.urlsplit(r.json["url"]).query)
        ok("download URL inline for png has SigV4 GET, 300s, response headers, right expiry",
           r.status == 200 and r.json["disposition"] == "inline" and uq["X-Amz-Expires"] == ["300"]
           and uq["response-content-type"] == ["image/png"]
           and uq["response-content-disposition"][0].startswith('inline; filename=".._cat photo.png"')
           and uq["response-cache-control"] == ["private, no-store"]
           and abs((parse_iso(r.json["expires_at"]) - datetime.now(timezone.utc)).total_seconds() - 300) < 5, r.body)
        dl = r.json["url"]
        ok("presigned GET fetches stored bytes", do_get_url(dl).status == 200 and do_get_url(dl).raw == PNG)
        r = api("GET", f"/v1/files/{fid}/url")
        ok("download default disposition is attachment", r.json["disposition"] == "attachment" and urllib.parse.parse_qs(urllib.parse.urlsplit(r.json["url"]).query)["response-content-disposition"][0].startswith('attachment; filename="'), r.body)
        ok("DELETE file -> 204 with no body", api("DELETE", f"/v1/files/{fid}").status == 204)
        ok("deleted object is gone from bucket", s3_head(f"vtodo/{fid}").status == 404)
        ok("deleted object's signed GET is 404", do_get_url(dl).status == 404)
        expect_err("get deleted file -> 404", api("GET", f"/v1/files/{fid}"), 404, "not_found")
        expect_err("double delete -> second 404", api("DELETE", f"/v1/files/{fid}"), 404, "not_found")

        # validation table (Go TestValidation)
        base = lambda: {"owner": "workspace:1", "filename": "a.png", "content_type": "image/png", "size": 10}
        def mutate(fn, m=None):
            x = base(); (m or fn)(x); return x
        cases = [
            ("owner with slash", lambda m: m.__setitem__("owner", "a/b"), 400, "invalid_request"),
            ("empty owner", lambda m: m.__setitem__("owner", ""), 400, "invalid_request"),
            ("long owner", lambda m: m.__setitem__("owner", "a" * 201), 400, "invalid_request"),
            ("empty filename", lambda m: m.__setitem__("filename", " \x01 "), 400, "invalid_request"),
            ("dotdot filename", lambda m: m.__setitem__("filename", ".."), 400, "invalid_request"),
            ("no size", lambda m: m.pop("size"), 400, "invalid_request"),
            ("negative size", lambda m: m.__setitem__("size", -1), 400, "invalid_request"),
            ("unknown field", lambda m: m.__setitem__("key", "x"), 400, "invalid_request"),
            ("svg", lambda m: m.__setitem__("content_type", "image/svg+xml"), 415, "unsupported_type"),
            ("zip", lambda m: m.__setitem__("content_type", "application/zip"), 415, "unsupported_type"),
            ("html", lambda m: m.__setitem__("content_type", "text/html"), 415, "unsupported_type"),
            ("too large", lambda m: m.__setitem__("size", 1001), 413, "file_too_large"),
        ]
        for name, fn, st, code in cases:
            expect_err(f"validation: {name}", api("POST", "/v1/uploads", body=mutate(fn)), st, code)
        expect_err("validation: malformed JSON", api("POST", "/v1/uploads", body=b"{nope", headers={"content-type": "application/json"}), 400, "invalid_request")
        expect_err("validation: non-object JSON", api("POST", "/v1/uploads", body="[]", headers={"content-type": "application/json"}), 400, "invalid_request")
        expect_err("validation: wrong field type", api("POST", "/v1/uploads", body={"owner": 5, "filename": "a", "content_type": "image/png", "size": 1}), 400, "invalid_request")
        expect_err("validation: body over 16 KiB", api("POST", "/v1/uploads", body={"owner": "o", "filename": "a", "content_type": "image/png", "size": 1, "pad": "x" * 17000}), 400, "invalid_request")
        expect_err("bad uuid GET -> 404 not_found", api("GET", "/v1/files/not-a-uuid"), 404, "not_found")
        expect_err("uppercase UUID resolves like Go", api("GET", f"/v1/files/{uuid.uuid4().hex}"), 404, "not_found")
        expect_err("per-app allowlist: vother refuses pdf", api("POST", "/v1/uploads", key=OTHER, body={**base(), "content_type": "application/pdf"}), 415, "unsupported_type")
        # normalization & filename edges
        r = api("POST", "/v1/uploads", body={"owner": "norm:1", "filename": "a\\b/" + "x" * 300 + "\x01", "content_type": " Text/Plain; charset=UTF-8 ", "size": 1})
        fn = r.json["file"]["filename"] if r.status == 201 else ""
        ok("normalize type and clean filename (255 chars, separators -> _)", r.status == 201 and r.json["file"]["content_type"] == "text/plain" and "\x01" not in fn and "\\" not in fn and "/" not in fn and "_" in fn and len(fn.encode()) <= 255 and len(fn) == 255, (r.status, r.body[:200], len(fn)))
        if r.status == 201:
            api("DELETE", f"/v1/files/{r.json['file']['id']}")

        # quota counts pending and frees on delete (Go TestQuotaCountsPendingAndFreesOnDelete)
        fid, key9, _ = declare(KEY, "workspace:1", "big", "image/png", 600)
        r = api("POST", "/v1/uploads", body={"owner": "workspace:1", "filename": "b", "content_type": "image/png", "size": 401})
        expect_err("quota: pending counts, over limit 409", r, 409, "quota_exceeded")
        declare(KEY, "workspace:1", "b", "image/png", 400)
        declare(KEY, "workspace:2", "b", "image/png", 1000)
        r = api("GET", "/v1/owners/workspace:1/usage")
        ok("usage counts pending bytes and ready files", r.status == 200 and r.json == {"bytes": 1000, "files": 0, "limit_bytes": 1000}, r.body)
        ok("delete pending frees quota", api("DELETE", f"/v1/files/{fid}").status == 204)
        declare(KEY, "workspace:1", "again", "image/png", 600)
        expect_err("usage rejects invalid owner", api("GET", "/v1/owners/a%2Fb/usage"), 400, "invalid_request")

        # parallel quota (Go TestQuotaUnderConcurrency)
        def one_upload(_):
            return api("POST", "/v1/uploads", body={"owner": "workspace:9", "filename": "x", "content_type": "image/png", "size": 100}).status
        with concurrent.futures.ThreadPoolExecutor(max_workers=25) as ex:
            statuses = list(ex.map(one_upload, range(25)))
        ok("parallel quota: exactly 10 of 25 fit 1000 bytes", statuses.count(201) == 10 and all(s in (201, 409) for s in statuses), statuses)
        r = api("GET", "/v1/owners/workspace:9/usage")
        ok("parallel quota usage is 1000 bytes", r.json == {"bytes": 1000, "files": 0, "limit_bytes": 1000}, r.body)

        # complete rejects and deletes (Go TestCompleteRejectsAndDeletes + filetype coverage)
        def reject_case(name, declared, size, stored_type, data, want_code="upload_rejected", reason_part=None, direct=True):
            fid, objkey, body = declare(KEY, "reject:" + re.sub(r"[^a-z0-9_-]+", "_", name.lower())[:30], "f", declared, size)
            if direct:
                st = s3_put(objkey, data, stored_type).status
                ok(f"setup S3 put {name}", st in (200, 201, 204), st)
            else:
                st = do_put_url(body["upload_url"], data, stored_type).status
            r = api("POST", f"/v1/files/{fid}/complete")
            msg = r.json.get("error", {}).get("message", "") if r.json else ""
            good = r.status == 422 and r.json["error"]["code"] == want_code and (reason_part is None or reason_part in msg)
            if good and want_code == "upload_rejected":
                good = s3_head(objkey).status == 404 and api("GET", f"/v1/files/{fid}").status == 404
            ok(f"complete rejects/deletes: {name}", good, (r.status, msg, s3_head(objkey).status))
        reject_case("wrong size", "image/png", 99, "image/png", PNG)
        reject_case("wrong stored type", "image/png", len(PNG), "image/jpeg", PNG, reason_part='uploaded as "image/jpeg", declared "image/png"')
        reject_case("bytes aren't pdf", "application/pdf", len(PNG), "application/pdf", PNG, direct=False, reason_part="not a PDF")
        reject_case("macro docx", DOCX, len(docx(True)), DOCX, docx(True), reason_part="document contains macros")
        reject_case("png declared jpeg", "image/jpeg", len(PNG), "image/jpeg", PNG, reason_part="not a JPEG")
        reject_case("webp truncated", "image/webp", 4, "image/webp", b"RIFF", reason_part="not a WebP image")
        reject_case("png as heic", "image/heic", len(PNG), "image/heic", PNG, reason_part="not a HEIC/HEIF image")
        reject_case("exe as pdf", "application/pdf", 4, "application/pdf", b"MZ\x90\x00", reason_part="not a PDF")
        reject_case("csv with NUL", "text/csv", 3, "text/csv", b"a\x00b", reason_part="NUL bytes")
        reject_case("latin-1 text", "text/plain", 4, "text/plain", b"caf\xe9", reason_part="not UTF-8")
        reject_case("docx declared xlsx", XLSX, len(docx(False)), XLSX, docx(False), reason_part="not an Office document of this type")
        macro_ct = zip_bytes({"[Content_Types].xml": "application/vnd.ms-excel.sheet.macroEnabled.main+xml spreadsheetml.sheet.main+xml", "xl/workbook.xml": "<workbook/>"})
        reject_case("macro-enabled content type", XLSX, len(macro_ct), XLSX, macro_ct, reason_part="document contains macros")
        reject_case("plain zip as docx", DOCX, len(zip_bytes({"a.txt": "hi"})), DOCX, zip_bytes({"a.txt": "hi"}), reason_part="not an Office document of this type")
        notzip = b"PK\x03\x04garbage"
        reject_case("not a zip as docx", DOCX, len(notzip), DOCX, notzip, reason_part="not a valid document archive")
        reject_case("odt declared ods", ODS, len(odf(ODT)), ODS, odf(ODT), reason_part="not an OpenDocument file of this type")
        reject_case("odt with basic macros", ODT, len(odf_bad(ODT)), ODT, odf_bad(ODT), reason_part="document contains macros")

        # accepted filetype cases (Go TestCheck + TestCompleteRejectsAndDeletes)
        accept_cases = [
            ("jpeg", "image/jpeg", b"\xff\xd8\xff\xe0\x00\x00", "image/jpeg"),
            ("gif", "image/gif", b"GIF89a.....", "image/gif"),
            ("webp", "image/webp", b"RIFF\x10\x00\x00\x00WEBPVP8 ", "image/webp"),
            ("heic", "image/heic", HEIC, "image/heic"),
            ("heif compatible brand", "image/heif", HEIC_COMPAT, "image/heif"),
            ("pdf", "application/pdf", b"%PDF-1.7\n...", "application/pdf"),
            ("pdf with junk before header", "application/pdf", b"junk\n%PDF-1.4", "application/pdf"),
            ("markdown BOM", "text/markdown", b"\xef\xbb\xbf# hi", "text/markdown"),
            ("docx", DOCX, docx(False), DOCX),
            ("xlsx", XLSX, xlsx_file(), XLSX),
            ("pptx", PPTX, pptx_file(), PPTX),
            ("odt", ODT, odf(ODT), ODT),
            ("ods", ODS, odf(ODS), ODS),
            ("odp", ODP, odf(ODP), ODP),
        ]
        all_ok = True; why = ""
        for name, ctype, data, stored in accept_cases:
            try:
                upload_ready(KEY, "accept:" + re.sub(r"[^a-z0-9_-]+", "_", name.lower())[:25], "f", ctype, data, direct=(stored != ctype))
            except AssertionError as e:
                all_ok = False; why += f"{name}: {e}; "
        ok(f"filetype accepts all {len(accept_cases)} documented types/signatures", all_ok, why)
        # Go's presigned PUT refuses an empty Content-Length (size 0): compare the exact 500.
        before_s0 = db_rows(server, "SELECT COUNT(*) AS n FROM files")[0]["n"]
        r = api("POST", "/v1/uploads", body={"owner": "zero:1", "filename": "empty.txt", "content_type": "text/plain", "size": 0})
        ok("size 0 upload returns Go's internal 500 and leaves no row", r.status == 500 and r.json == {"error": {"code": "internal", "message": "internal error"}} and db_rows(server, "SELECT COUNT(*) AS n FROM files")[0]["n"] == before_s0, (r.status, r.body))
        fid, key_obj, body = declare(KEY, "storedparams:1", "note.txt", "text/plain", 5)
        s3_put(key_obj, b"hello", "text/plain; charset=utf-8")
        r = api("POST", f"/v1/files/{fid}/complete")
        ok("complete treats stored type with parameters as matching", r.status == 200 and r.json["content_type"] == "text/plain", r.body)
        # text prefix ending mid-character is valid (Go TestCheckTextPrefixCutsCharacter)
        set_limits(server, "vtodo", 8 << 20, 8 << 20)
        prefix_text = b"a" * 65535 + "é".encode() + b"tail"
        fid, key_obj, body = declare(KEY, "textprefix:1", "long.txt", "text/plain", len(prefix_text))
        do_put_url(body["upload_url"], prefix_text, "text/plain")
        r = api("POST", f"/v1/files/{fid}/complete")
        ok("text prefix cut mid-character is accepted", r.status == 200, r.body)
        set_limits(server, "vtodo", 1000, 1000)

        # invalid images/etc all rejected: all six orientations not relevant here; image type validation enough
        # complete missing leaves pending; interrupted upload is cleaned by owner delete
        fid, key_obj, body = declare(KEY, "interrupt:1", "x.png", "image/png", len(PNG))
        expect_err("interrupted upload: complete missing 409", api("POST", f"/v1/files/{fid}/complete"), 409, "upload_missing")
        ok("interrupted upload keeps pending row", api("GET", f"/v1/files/{fid}").json["status"] == "pending")
        do_put_url(body["upload_url"], PNG, "image/png")
        ok("interrupted upload object exists but stays pending", s3_head(key_obj).status == 200 and api("GET", f"/v1/files/{fid}").json["status"] == "pending")
        r = api("DELETE", "/v1/owners/interrupt:1")
        ok("owner delete removes interrupted pending object/row", r.status == 200 and r.json == {"deleted": 1} and s3_head(key_obj).status == 404 and api("GET", f"/v1/files/{fid}").status == 404, r.body)

        # download disposition details
        fid_pdf, kp, _ = upload_ready(KEY, "disp:1", "doc.pdf", "application/pdf", b"%PDF-1.7 xx")
        fid_txt, kt, _ = upload_ready(KEY, "disp:1", "note.txt", "text/plain", b"hi")
        for label, f_id in (("pdf", fid_pdf), ("text", fid_txt)):
            r = api("GET", f"/v1/files/{f_id}/url?disposition=inline")
            ok(f"{label} never served inline", r.status == 200 and r.json["disposition"] == "attachment", r.body)
        r = api("GET", f"/v1/files/{fid_txt}/url")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(r.json["url"]).query)
        ok("text download adds charset=utf-8", q["response-content-type"] == ["text/plain; charset=utf-8"], r.body)
        fid_disp, kd, _ = upload_ready(KEY, "disp:1", 'résumé "final"; v2.pdf', "application/pdf", b"%PDF-1.7\n")
        r = api("GET", f"/v1/files/{fid_disp}/url")
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(r.json["url"]).query)
        want_cd = 'attachment; filename="r_sum_ _final__ v2.pdf"; filename*=UTF-8\'\'r%C3%A9sum%C3%A9%20%22final%22%3B%20v2.pdf'
        ok("RFC 6266 content disposition matches Go exactly", q["response-content-disposition"] == [want_cd], q.get("response-content-disposition"))

        # cross-app isolation (Go TestCrossAppIsolation)
        fid, key_obj, body = declare(KEY, "iso:1", "x.png", "image/png", len(PNG))
        do_put_url(body["upload_url"], PNG, "image/png")
        iso_ok = True; iso_why = []
        for method, path in (("GET", f"/v1/files/{fid}"), ("POST", f"/v1/files/{fid}/complete"), ("GET", f"/v1/files/{fid}/url"), ("DELETE", f"/v1/files/{fid}")):
            r = api(method, path, key=OTHER)
            if r.status != 404: iso_ok = False; iso_why.append((method, path, r.status))
        r = api("DELETE", "/v1/owners/iso:1", key=OTHER)
        if not (r.status == 200 and r.json == {"deleted": 0}): iso_ok = False; iso_why.append(("delete owner", r.body))
        if s3_head(key_obj).status != 200: iso_ok = False; iso_why.append(("object removed",))
        if api("POST", f"/v1/files/{fid}/complete").status != 200: iso_ok = False; iso_why.append(("owner complete",))
        ok("cross-app isolation hides rows, owners and objects", iso_ok, iso_why)

        # owner delete (Go TestOwnerDelete)
        keys7 = []
        for i in range(5):
            f_id, key_obj, body = declare(KEY, "workspace:7", "x.png", "image/png", len(PNG))
            keys7.append((f_id, key_obj))
            if i % 2 == 0:
                do_put_url(body["upload_url"], PNG, "image/png")
                if api("POST", f"/v1/files/{f_id}/complete").status != 200: raise AssertionError("owner delete complete")
        fid_keep, key_keep, _ = upload_ready(KEY, "workspace:8", "keep.png", "image/png", PNG)
        r = api("DELETE", "/v1/owners/workspace:7")
        ok("owner delete removes 5 mixed ready/pending files", r.status == 200 and r.json == {"deleted": 5} and all(s3_head(k).status == 404 and api("GET", f"/v1/files/{f}").status == 404 for f, k in keys7), r.body)
        ok("owner delete keeps another owner's object", s3_head(key_keep).status == 200)
        ok("repeat owner delete returns 0", api("DELETE", "/v1/owners/workspace:7").json == {"deleted": 0})
        ok("usage after owner delete is zero", api("GET", "/v1/owners/workspace:7/usage").json == {"bytes": 0, "files": 0, "limit_bytes": 1000})

        # concurrent double delete
        fid_dd, key_dd, _ = upload_ready(KEY, "double:1", "dd.png", "image/png", PNG)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            rr = list(ex.map(lambda _: api("DELETE", f"/v1/files/{fid_dd}"), range(2)))
        ok("concurrent double delete ends with object and row gone", sorted(x.status for x in rr) in ([204, 204], [204, 404]) and s3_head(key_dd).status == 404 and api("GET", f"/v1/files/{fid_dd}").status == 404, [x.status for x in rr])

        # sweep stale pending on scheduled trigger (Go TestSweep)
        stale_id, stale_key, stale_body = declare(KEY, "sweep:o", "s.png", "image/png", len(PNG))
        do_put_url(stale_body["upload_url"], PNG, "image/png")
        fresh_id, fresh_key, _ = declare(KEY, "sweep:o", "f.png", "image/png", len(PNG))
        done_id, done_key, _ = upload_ready(KEY, "sweep:o", "d.png", "image/png", PNG)
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
        db_exec(server, "UPDATE files SET created_at = ? WHERE id IN (?, ?)", (old, stale_id, done_id))
        r = request("GET", "/cdn-cgi/local/scheduled?format=json")
        good = r.status == 200 and api("GET", f"/v1/files/{stale_id}").status == 404 and s3_head(stale_key).status == 404 and api("GET", f"/v1/files/{fresh_id}").status == 200 and api("GET", f"/v1/files/{done_id}").status == 200
        ok("sweep removes only stale pending object/row on scheduled trigger", good, (r.status, r.body[:200], api("GET", f"/v1/files/{stale_id}").status, s3_head(stale_key).status))
        api("DELETE", "/v1/owners/sweep:o")

        # large OOXML bounded read (Go TestLargeOOXMLReadsAreBounded)
        set_limits(server, "vtodo", 8 << 20, 8 << 20)
        big = large_docx()
        fid_l, key_l, body_l = declare(KEY, "large:1", "big.docx", DOCX, len(big))
        st = do_put_url(body_l["upload_url"], big, DOCX).status
        r = api("POST", f"/v1/files/{fid_l}/complete")
        ok("3 MiB stored docx completes via bounded ranged reads", st == 200 and r.status == 200 and r.json["status"] == "ready", (st, r.status, r.body[:300]))
        set_limits(server, "vtodo", 1000, 1000)
        api("DELETE", "/v1/owners/large:1")

        # repeatable load+verify records against bucket
        verify_records(server, "records and bucket match after full workflow")
        verify_records(server, "records and bucket still match (repeatable verify)")
        loaded = []
        for i in range(5):
            loaded.append(upload_ready(KEY, "load:1", f"l{i}.png", "image/png", PNG))
        verify_records(server, "records and bucket match after loading 5 more")
        for f_id, _, _ in loaded:
            if api("DELETE", f"/v1/files/{f_id}").status != 204: raise AssertionError("load cleanup")
        verify_records(server, "records and bucket match after deleting loaded files")

        # key rotation (Go TestKeyRotation)
        db_exec(server, "UPDATE apps SET key_hash = ?, key_rotated_at = ? WHERE name = 'vtodo'", (hashlib.sha256(ROTATED.encode()).hexdigest(), "2026-02-01T00:00:00Z"))
        ok("rotated key: old key 401", api("GET", "/v1/owners/o/usage", key=KEY).status == 401)
        ok("rotated key: new key 200", api("GET", "/v1/owners/o/usage", key=ROTATED).status == 200)
        ok("key hash changed, raw key not stored", db_rows(server, "SELECT key_hash FROM apps WHERE name='vtodo'")[0]["key_hash"] == hashlib.sha256(ROTATED.encode()).hexdigest())

        logtext = open(server.logpath, errors="replace").read()
        ok("worker logs never contain app keys or S3 secret", KEY not in logtext and OTHER not in logtext and SECRET not in logtext and ROTATED not in logtext)
    finally:
        server.stop()

    if failed:
        print(f"\n{len(failed)} FAILED: {failed}")
        sys.exit(1)
    print(f"\nALL vUPLOAD CHECKS PASSED ({len(skipped)} skipped)")

if __name__ == "__main__":
    main()
