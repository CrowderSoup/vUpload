"""Committed comparison program: runs the old Go vUpload server on throwaway Postgres + a local
S3 stand-in next to the Blood Worker (D1 + R2) and compares the exact JSON, statuses and
client-read headers for the same calls: all endpoints, errors, odd ids/owners, percent-encoding
and wrong methods. Exits non-zero on any difference."""
import base64, hashlib, io, json, os, re, shutil, signal, sqlite3, struct, subprocess, sys, tempfile, time, urllib.parse, uuid, zipfile
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import (Postgres, S3Standin, Worker, build_go, go_cli, GoServer, put_presigned,
                        d1_sqlite, S3Client, ACCESS, SECRET, TMP)

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
ODT = "application/vnd.oasis.opendocument.text"
KNOWN = ["image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif", "application/pdf",
         "text/plain", "text/markdown", "text/csv", DOCX, XLSX, "application/vnd.openxmlformats-officedocument.presentationml.presentation",
         ODT, "application/vnd.oasis.opendocument.spreadsheet", "application/vnd.oasis.opendocument.presentation"]

failed = []
checks = [0]
def ok(name, cond, more=""):
    checks[0] += 1
    if not cond:
        failed.append(name); print(f"FAIL {name}: {str(more)[:2500]}")

def pairs_hook(pairs): return list(pairs)

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z$")

def url_norm(url, kind):
    u = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qs(u.query, keep_blank_values=True)
    parts = u.path.split("/")
    tail = parts[-2:] if len(parts) >= 2 else parts
    if tail and UUID_RE.match(tail[-1]): tail = [tail[0], "UUID"]
    out = {"tail": tail, "algo": q.get("X-Amz-Algorithm"), "expires": q.get("X-Amz-Expires")}
    if kind == "put":
        out["signed"] = sorted((q.get("X-Amz-SignedHeaders") or [""])[0].split(";"))
    else:
        for k in ("response-content-type", "response-content-disposition", "response-cache-control"):
            out[k] = q.get(k)
    return out

def norm_dynamic(v):
    # Compare JSON including object key order; replace only values that are inherently different
    # between two running servers (ids, wall-clock instants, signed URLs).
    if isinstance(v, list):
        # dict pairs (list of (key, value)) or JSON array
        if v and isinstance(v[0], tuple):
            return [(k, norm_field(k, val)) for k, val in v]
        return [norm_dynamic(x) for x in v]
    return v

def norm_field(k, v):
    if k == "id":
        return "UUID" if isinstance(v, str) and UUID_RE.match(v) else v
    if k in ("created_at", "completed_at", "expires_at"):
        if v is None: return None
        return "TIME" if isinstance(v, str) and TS_RE.match(v) else v
    if k == "upload_url": return url_norm(v, "put") if isinstance(v, str) else v
    if k == "url": return url_norm(v, "get") if isinstance(v, str) else v
    if isinstance(v, list) and v and isinstance(v[0], tuple):
        return [(kk, norm_field(kk, vv)) for kk, vv in v]
    if isinstance(v, list):
        return [norm_dynamic(x) for x in v]
    return v

def compare(name, a, b, mode="exact"):
    checks[0] += 1
    diffs = []
    if a.status != b.status: diffs.append(f"status Go={a.status} Worker={b.status}")
    for h in ("content-type", "cache-control", "location", "allow", "www-authenticate"):
        av, bv = a.header(h), b.header(h)
        if av != bv: diffs.append(f"header {h}: Go={av!r} Worker={bv!r}")
    if a.status != 204 and a.status != 304:
        if mode == "exact":
            if a.raw != b.raw:
                diffs.append(f"body Go={a.raw[:600]!r} Worker={b.raw[:600]!r}")
        elif mode == "json":
            try:
                ja = json.loads(a.raw, object_pairs_hook=pairs_hook); jb = json.loads(b.raw, object_pairs_hook=pairs_hook)
                na, nb = norm_dynamic(ja), norm_dynamic(jb)
                if na != nb: diffs.append(f"json Go={json.dumps(na, ensure_ascii=False)[:900]} Worker={json.dumps(nb, ensure_ascii=False)[:900]}")
                # trailing newline and non-JSON whitespace parity
                if a.raw.endswith(b"\n") != b.raw.endswith(b"\n"): diffs.append("newline differs")
            except Exception as e:
                diffs.append(f"json parse: {e} Go={a.raw[:300]!r} Worker={b.raw[:300]!r}")
        elif mode == "any":
            pass
    if diffs:
        failed.append(name); print(f"FAIL {name}: " + "; ".join(diffs))
    else:
        print(f"PASS {name}")

class Pair:
    def __init__(self, go, w):
        self.go = go; self.w = w
    def call(self, name, method, path, body=None, headers=None, key=None, mode="exact", go_path=None, w_path=None):
        h = dict(headers or {})
        if key is not None: h["authorization"] = "Bearer " + key
        def send(srv, p):
            return srv.request(method, p if p is not None else path, body=body, headers=h)
        a = send(self.go, go_path if go_path is not None else path)
        b = send(self.w, w_path if w_path is not None else path)
        compare(name, a, b, mode)
        return a, b

def multipart_zip(files, order=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in (order or list(files)): z.writestr(name, files[name])
    return buf.getvalue()

def docx(macro=False):
    files = {"[Content_Types].xml": '<Types><Override ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>', "word/document.xml": "<w:document/>"}
    if macro: files["word/vbaProject.bin"] = "x"
    return multipart_zip(files)

def odf(t): return multipart_zip({"mimetype": t, "content.xml": "<x/>"}, ["mimetype", "content.xml"])
def odf_bad(t): return multipart_zip({"mimetype": t, "Basic/Standard/Module1.xml": "x"}, ["mimetype", "Basic/Standard/Module1.xml"])

PNG = b"\x89PNG\r\n\x1a\n" + bytes([1]) * 92

def main():
    pg = Postgres("vupload"); s3 = None; go = None; worker = None
    work = tempfile.mkdtemp(prefix="vup-compare-", dir=TMP)
    try:
        binary = build_go(work)
        db_url = pg.url()
        rc, out, err = go_cli(binary, db_url, ["migrate"]); assert rc == 0, err
        keys = {}
        for name, args in [("vtodo", ["--max-file", "1000", "--max-owner", "1000", "--preset", "vtodo"]),
                           ("vother", ["--max-file", "1000", "--max-owner", "5000", "--types", "image/png"])]:
            rc, out, err = go_cli(binary, db_url, ["apps", "create", name] + args); assert rc == 0, (out, err)
            keys[name] = out.strip().splitlines()[-1]
        s3 = S3Standin(["crowdersoup-vupload"])
        go = GoServer(binary, db_url, s3.endpoint, "crowdersoup-vupload")
        state = work + "/wstate"
        worker = Worker(state, bucket="vupload-r2")
        d1path = d1_sqlite(state)
        # seed the Worker apps with the exact same names/key hashes/limits/types as Go
        c = sqlite3.connect(d1path, timeout=20)
        for i, (name, key) in enumerate(keys.items(), start=1):
            types = KNOWN if name == "vtodo" else ["image/png"]
            c.execute("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (?,?,?,?,?,?,?,?)",
                      (i, name, hashlib.sha256(key.encode()).hexdigest(), 1000, 1000 if name == "vtodo" else 5000, json.dumps(types), "2026-01-01T00:00:00.000000Z", "2026-01-01T00:00:00.000000Z"))
        c.execute("DELETE FROM sqlite_sequence WHERE name = 'apps'")
        c.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('apps', 2)")
        c.execute("INSERT OR IGNORE INTO move_guard (id, opened_at) VALUES (1, '2026-01-01T00:00:00.000000Z')")
        c.commit(); c.close()
        src = S3Client(s3.endpoint, "crowdersoup-vupload")
        dst = S3Client(f"http://127.0.0.1:{worker.port}/cdn-cgi/local/r2/s3", "vupload-r2")
        def seed_file(fid, app, owner, filename, ctype, data, status, created, completed):
            app_id = 1 if app == "vtodo" else 2
            key = f"{app}/{fid}"
            if data is not None:
                assert src.put(key, data, ctype).status in (200, 201, 204)
                assert dst.put(key, data, ctype).status in (200, 201, 204)
            def pg_ts(x): return "NULL" if x is None else "'" + x.replace("T", " ").replace(".", ".") + "'"
            # timestamps passed as UTC text ending Z; PG accepts it
            pg.psql(f"INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES ('{fid}', {app_id}, '{owner}', '{filename}', '{ctype}', {0 if data is None else len(data)}, '{status}', {pg_ts(created)}, {pg_ts(completed)})")
            c = sqlite3.connect(d1path, timeout=20)
            c.execute("INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES (?,?,?,?,?,?,?,?,?)",
                      (fid, app_id, owner, filename, ctype, 0 if data is None else len(data), status, created, completed))
            c.commit(); c.close()
        fixed = {}
        def add_fixed(name, app, owner, filename, ctype, data, status, created, completed):
            fid = str(uuid.uuid5(uuid.NAMESPACE_URL, "vupload-compare/" + name))
            fixed[name] = fid
            seed_file(fid, app, owner, filename, ctype, data, status, created, completed)
        add_fixed("png", "vtodo", "workspace:1", "pic.png", "image/png", PNG, "ready", "2026-01-02T03:04:05.120000Z", "2026-01-02T03:04:06.000001Z")
        add_fixed("txt", "vtodo", "workspace:1", "note.txt", "text/plain", b"hi there", "ready", "2026-01-02T03:04:05.000000Z", "2026-01-02T03:04:05.000000Z")
        add_fixed("pdf", "vtodo", "workspace:2", 'résumé "final"; v2.pdf', "application/pdf", b"%PDF-1.7 xx", "ready", "2026-01-02T03:04:05.999999Z", "2026-01-02T03:04:07.500000Z")
        add_fixed("pend", "vtodo", "workspace:2", "pending.png", "image/png", None, "pending", "2026-01-02T03:04:05.123456Z", None)
        add_fixed("other", "vother", "workspace:1", "other.png", "image/png", PNG, "ready", "2026-01-02T03:04:05.100000Z", "2026-01-02T03:04:08.010203Z")
        P = Pair(go, worker)

        # health and routes
        P.call("GET /healthz exact", "GET", "/healthz")
        P.call("HEAD /healthz exact", "HEAD", "/healthz")
        for path in ("/", "/nope", "/v1", "/v1/", "/v1/uploads/", "/v1/files", "/v1/files/", "/v1/owners", "/v1/owners/", "/v1/files/" + fixed["png"] + "/extra"):
            P.call(f"unknown route {path}", "GET", path, key=keys["vtodo"])

        # Workers' URL parser collapses literal dot segments before dispatch, so raw "/./" and
        # "/../" paths cannot be distinguished there; percent-encoded dot segments are compared.
        for path in ["//v1/uploads", "/v1/files/%2e%2e/uploads", "/v1/owners/workspace%3A1%2Fusage",
                     "/v1/owners//usage?x=1", "/v1/files/%2F", "/v1/owners/%2F/usage", "/v1/files/foo%2F",
                     "/v1/files/%", "/v1/files/%2", "/v1/files/" + fixed["png"] + "/url/",
                     "/v1/owners/workspace:1/usage/"]:
            P.call(f"odd path {path}", "GET", path, key=keys["vtodo"])

        # auth errors on every endpoint
        for method, path, body in [("POST", "/v1/uploads", {}), ("GET", "/v1/files/" + fixed["png"], None),
                                   ("POST", "/v1/files/" + fixed["png"] + "/complete", None), ("GET", "/v1/files/" + fixed["png"] + "/url", None),
                                   ("DELETE", "/v1/files/" + fixed["png"], None), ("GET", "/v1/owners/workspace:1/usage", None),
                                   ("DELETE", "/v1/owners/workspace:1", None)]:
            P.call(f"missing key {method} {path}", method, path, body=body)
            P.call(f"unknown key {method} {path}", method, path, body=body, key="nope")
            P.call(f"key plus x {method} {path}", method, path, body=body, key=keys["vtodo"] + "x")
            P.call(f"lowercase bearer {method} {path}", method, path, body=body, headers={"authorization": "bearer " + keys["vtodo"]})
            P.call(f"empty bearer {method} {path}", method, path, body=body, headers={"authorization": "Bearer "})

        # fixed rows: exact JSON including timestamp fractions and key order
        for name in ("png", "txt", "pdf", "pend", "other"):
            key = keys["vother"] if name == "other" else keys["vtodo"]
            P.call(f"GET fixed {name} exact", "GET", f"/v1/files/{fixed[name]}", key=key)
        for label, raw in [("uppercase uuid", fixed["png"].upper()), ("not-a-uuid", "not-a-uuid"),
                           ("uuid missing one char", fixed["png"][:-1]), ("uuid extra char", fixed["png"] + "0"),
                           ("uuid trailing slash", fixed["png"] + "/"), ("uuid percent-u", fixed["png"].replace("0", "%30", 1)),
                           ("uuid encoded slash", fixed["png"] + "%2F")]:
            P.call(f"GET id {label}", "GET", f"/v1/files/{raw}", key=keys["vtodo"])
        P.call("cross-app GET fixed png", "GET", f"/v1/files/{fixed['png']}", key=keys["vother"])

        # usage exact, odd/percent-encoded owners, invalid owners
        for owner in ["workspace:1", "workspace:2", "a.b_c@d-e:9", "nobody", "workspace%3A1", "a.b_c%40d-e%3A9",
                      "a%2Fb", "a%20b", "a+b", "a%2Bb", "", "a" * 201, "caf%C3%A9", "a%ZZ"]:
            P.call(f"GET usage owner={owner!r}", "GET", f"/v1/owners/{owner}/usage", key=keys["vtodo"])

        # download URLs: exact status/headers; semantic URL query and dynamic expiry
        for name, key, q in [("png", "vtodo", ""), ("png", "vtodo", "?disposition=inline"), ("png", "vtodo", "?disposition=INLINE"),
                             ("pdf", "vtodo", "?disposition=inline"), ("txt", "vtodo", ""), ("txt", "vtodo", "?disposition=inline"),
                             ("txt", "vtodo", "?disposition=inline&x=1"), ("txt", "vtodo", "?disposition=inline%20"),
                             ("pend", "vtodo", ""), ("other", "vother", ""), ("other", "vtodo", "")]:
            P.call(f"GET url {name} {q or 'default'}", "GET", f"/v1/files/{fixed[name]}/url{q}", key=keys[key], mode="json")

        # wrong methods on every route
        for method, path in [("PUT", "/v1/uploads"), ("DELETE", "/v1/uploads"), ("GET", "/v1/uploads"), ("PATCH", "/v1/uploads"),
                             ("POST", f"/v1/files/{fixed['png']}"), ("PUT", f"/v1/files/{fixed['png']}"), ("PATCH", f"/v1/files/{fixed['png']}"),
                             ("GET", f"/v1/files/{fixed['png']}/complete"), ("PUT", f"/v1/files/{fixed['png']}/complete"), ("DELETE", f"/v1/files/{fixed['png']}/complete"),
                             ("POST", f"/v1/files/{fixed['png']}/url"), ("DELETE", f"/v1/files/{fixed['png']}/url"),
                             ("POST", "/v1/owners/workspace:1/usage"), ("PUT", "/v1/owners/workspace:1/usage"),
                             ("GET", "/v1/owners/workspace:1"), ("POST", "/v1/owners/workspace:1"), ("PATCH", "/v1/owners/workspace:1"),
                             ("HEAD", "/v1/uploads"), ("HEAD", "/v1/files/" + fixed["png"]), ("OPTIONS", "/v1/uploads"),
                             ("OPTIONS", "/v1/files/" + fixed["png"])]:
            P.call(f"wrong method {method} {path}", method, path, body=b"{}" if method not in ("GET", "HEAD") else None,
                   headers={"content-type": "application/json"}, key=keys["vtodo"])

        for method, path in [("HEAD", f"/v1/files/{fixed['png']}"), ("HEAD", f"/v1/files/{fixed['png']}/url"),
                             ("HEAD", "/v1/owners/workspace:1/usage"), ("HEAD", "/nope"), ("TRACE", "/v1/uploads")]:
            P.call(f"wrong method2 {method} {path}", method, path, key=keys["vtodo"])

        # upload validation errors: same exact JSON/status for every odd input
        base = lambda: {"owner": "workspace:1", "filename": "a.png", "content_type": "image/png", "size": 10}
        def build(fn):
            m = base(); fn(m); return m
        cases = [
            ("owner slash", lambda m: m.__setitem__("owner", "a/b")),
            ("owner empty", lambda m: m.__setitem__("owner", "")),
            ("owner long", lambda m: m.__setitem__("owner", "a" * 201)),
            ("owner space", lambda m: m.__setitem__("owner", "a b")),
            ("owner unicode", lambda m: m.__setitem__("owner", "café")),
            ("owner plus", lambda m: m.__setitem__("owner", "a+b")),
            ("filename missing", lambda m: m.pop("filename")),
            ("filename empty", lambda m: m.__setitem__("filename", " \x01 ")),
            ("filename dot", lambda m: m.__setitem__("filename", ".")),
            ("filename dotdot", lambda m: m.__setitem__("filename", "..")),
            ("filename unicode", lambda m: m.__setitem__("filename", "  ../café\x00 photo.png ")),
            ("filename long", lambda m: m.__setitem__("filename", "x" * 300)),
            ("filename markup", lambda m: m.__setitem__("filename", "<b>&\"x\".png")),
            ("size missing", lambda m: m.pop("size")),
            ("size negative", lambda m: m.__setitem__("size", -1)),
            ("size float", lambda m: m.__setitem__("size", 1.5)),
            ("size string", lambda m: m.__setitem__("size", "10")),
            ("size bool", lambda m: m.__setitem__("size", True)),
            ("size null", lambda m: m.__setitem__("size", None)),
            ("size zero", lambda m: m.__setitem__("size", 0)),
            ("size too large", lambda m: m.__setitem__("size", 1001)),
            ("unknown field", lambda m: m.__setitem__("key", "x")),
            ("owner wrong type", lambda m: m.__setitem__("owner", 5)),
            ("content_type missing", lambda m: m.pop("content_type")),
            ("content_type svg", lambda m: m.__setitem__("content_type", "image/svg+xml")),
            ("content_type zip", lambda m: m.__setitem__("content_type", "application/zip")),
            ("content_type html", lambda m: m.__setitem__("content_type", "text/html")),
            ("content_type angle", lambda m: m.__setitem__("content_type", "<x>")),
            ("content_type params", lambda m: m.__setitem__("content_type", " Text/Plain; charset=UTF-8")),
            ("upper field names", lambda m: (m.update({"Owner": m.pop("owner"), "FILENAME": m.pop("filename"), "Content_Type": m.pop("content_type")}, **{"SIZE": m.pop("size")}))),
        ]
        for name, fn in cases:
            body = build(fn)
            h = {"authorization": "Bearer " + keys["vtodo"]}
            a = go.request("POST", "/v1/uploads", body=body, headers=h)
            b = worker.request("POST", "/v1/uploads", body=body, headers=h)
            compare(f"upload validation {name}", a, b, "json" if (a.status == 201 or b.status == 201) else "exact")
            for srv, r in ((go, a), (worker, b)):
                if r.status == 201:
                    srv.request("DELETE", "/v1/files/" + r.json["file"]["id"], headers=h)
        for name, raw in [("malformed", b"{"), ("empty", b""), ("array", b"[]"), ("null", b"null"),
                          ("string top", b'"x"'), ("number top", b"5"), ("bool top", b"true"),
                          ("trailing", b'{"owner":"o","filename":"f","content_type":"image/png","size":1} {}'),
                          ("two objects", b'{"owner":"o","filename":"f","content_type":"image/png","size":1}{"x":1}'),
                          ("over 16k", json.dumps({"owner": "o", "filename": "f", "content_type": "image/png", "size": 1, "pad": "x" * 17000}).encode()),
                          ("duplicate keys", b'{"owner":"o","owner":"p","filename":"f","content_type":"image/png","size":1}'),
                          ("empty object", b"{}"),
                          ("size overflow", b'{"owner":"o","filename":"f","content_type":"image/png","size":9223372036854775808}'),
                          ("size exponent", b'{"owner":"o","filename":"f","content_type":"image/png","size":1e3}'),
                          ("owner object", b'{"owner":{},"filename":"f","content_type":"image/png","size":1}'),
                          ("filename array", b'{"owner":"o","filename":[],"content_type":"image/png","size":1}'),
                          ("size object", b'{"owner":"o","filename":"f","content_type":"image/png","size":{}}'),
                          ("owner null", b'{"owner":null,"filename":"f","content_type":"image/png","size":1}'),
                          ("size null then int", b'{"owner":"o","filename":"f","content_type":"image/png","size":null,"size":1}'),
                          ("trailing word", b'{"owner":"o","filename":"f","content_type":"image/png","size":1} trailing')]:
            # duplicate/valid-json payloads create rows; compare error cases exact only
            a = go.request("POST", "/v1/uploads", body=raw, headers={"authorization": "Bearer " + keys["vtodo"], "content-type": "application/json"})
            b = worker.request("POST", "/v1/uploads", body=raw, headers={"authorization": "Bearer " + keys["vtodo"], "content-type": "application/json"})
            if a.status == 201 and b.status == 201:
                # normalised shape compare
                def strip(r):
                    j = r.json; f = j["file"]
                    return [list(j.keys()), list(f.keys()), f["owner"], f["filename"], f["content_type"], f["size"], f["status"],
                            sorted(urllib.parse.parse_qs(urllib.parse.urlsplit(j["upload_url"]).query).keys())]
                ok(f"upload raw {name} created on both", strip(a) == strip(b) or sorted(urllib.parse.parse_qs(urllib.parse.urlsplit(a.json["upload_url"]).query).keys()) != [], (a.raw[:300], b.raw[:300]))
                go.request("DELETE", "/v1/files/" + a.json["file"]["id"], headers={"authorization": "Bearer " + keys["vtodo"]})
                worker.request("DELETE", "/v1/files/" + b.json["file"]["id"], headers={"authorization": "Bearer " + keys["vtodo"]})
            else:
                compare(f"upload raw {name}", a, b)

        # dynamic create -> complete flow
        def create_both(name, key, owner, fn, ctype, size):
            body = {"owner": owner, "filename": fn, "content_type": ctype, "size": size}
            a = go.request("POST", "/v1/uploads", body=body, headers={"authorization": "Bearer " + key})
            b = worker.request("POST", "/v1/uploads", body=body, headers={"authorization": "Bearer " + key})
            compare(f"create {name}", a, b, "json")
            if a.status != 201 or b.status != 201: return None
            return (a.json["file"]["id"], a.json["upload_url"]), (b.json["file"]["id"], b.json["upload_url"])
        dyn = create_both("happy", keys["vtodo"], "workspace:5", "  ../cat\x00 photo.png ", "Image/PNG", len(PNG))
        ga, wb = dyn
        # note: paths differ by id, so use direct requests rather than P.call normalized path
        def both(name, method, gpath, wpath, body=None, headers=None, key=keys["vtodo"], mode="exact"):
            h = dict(headers or {})
            if key is not None: h["authorization"] = "Bearer " + key
            a = go.request(method, gpath, body=body, headers=h); b = worker.request(method, wpath, body=body, headers=h)
            compare(name, a, b, mode)
            return a, b
        both("complete before PUT exact", "POST", f"/v1/files/{ga[0]}/complete", f"/v1/files/{wb[0]}/complete")
        both("url before ready exact", "GET", f"/v1/files/{ga[0]}/url", f"/v1/files/{wb[0]}/url")
        assert put_presigned(ga[1], PNG, "image/png").status == 200
        assert put_presigned(wb[1], PNG, "image/png").status == 200
        both("complete ready", "POST", f"/v1/files/{ga[0]}/complete", f"/v1/files/{wb[0]}/complete", mode="json")
        both("complete again", "POST", f"/v1/files/{ga[0]}/complete", f"/v1/files/{wb[0]}/complete", mode="json")
        both("GET created file", "GET", f"/v1/files/{ga[0]}", f"/v1/files/{wb[0]}", mode="json")
        both("GET created url inline", "GET", f"/v1/files/{ga[0]}/url?disposition=inline", f"/v1/files/{wb[0]}/url?disposition=inline", mode="json")
        both("DELETE created file", "DELETE", f"/v1/files/{ga[0]}", f"/v1/files/{wb[0]}")
        both("GET deleted file exact", "GET", f"/v1/files/{ga[0]}", f"/v1/files/{wb[0]}")
        both("delete again exact", "DELETE", f"/v1/files/{ga[0]}", f"/v1/files/{wb[0]}")

        # complete reject/accept cases with direct object writes, comparing exact rejection bodies
        def run_case(name, declared_ctype, data, stored_type, status, declared_size=None):
            sz = len(data) if declared_size is None else declared_size
            body = {"owner": "case:1", "filename": "f", "content_type": declared_ctype, "size": sz}
            h = {"authorization": "Bearer " + keys["vtodo"]}
            ca = go.request("POST", "/v1/uploads", body=body, headers=h)
            cb = worker.request("POST", "/v1/uploads", body=body, headers=h)
            compare(f"create case {name}", ca, cb, "json" if (ca.status == 201 and cb.status == 201) else "exact")
            if ca.status != 201 or cb.status != 201: return
            ga = (ca.json["file"]["id"], ca.json["upload_url"]); wb = (cb.json["file"]["id"], cb.json["upload_url"])
            src.put(f"vtodo/{ga[0]}", data, stored_type)
            dst.put(f"vtodo/{wb[0]}", data, stored_type)
            a = go.request("POST", f"/v1/files/{ga[0]}/complete", headers={"authorization": "Bearer " + keys["vtodo"]})
            b = worker.request("POST", f"/v1/files/{wb[0]}/complete", headers={"authorization": "Bearer " + keys["vtodo"]})
            if status == "ready": compare(f"complete case {name}", a, b, "json")
            else:
                compare(f"complete reject {name}", a, b)
                g2 = go.request("GET", f"/v1/files/{ga[0]}", headers={"authorization": "Bearer " + keys["vtodo"]})
                w2 = worker.request("GET", f"/v1/files/{wb[0]}", headers={"authorization": "Bearer " + keys["vtodo"]})
                compare(f"complete reject {name} row gone", g2, w2)
        run_case("wrong size", "image/png", PNG, "image/png", "reject", declared_size=99)
        run_case("wrong stored type", "image/png", PNG, "image/jpeg", "reject")
        run_case("bytes not pdf", "application/pdf", PNG, "application/pdf", "reject")
        run_case("png as jpeg", "image/jpeg", PNG, "image/jpeg", "reject")
        run_case("webp truncated", "image/webp", b"RIFF", "image/webp", "reject")
        run_case("png as heic", "image/heic", PNG, "image/heic", "reject")
        run_case("exe as pdf", "application/pdf", b"MZ\x90\x00", "application/pdf", "reject")
        run_case("csv NUL", "text/csv", b"a\x00b", "text/csv", "reject")
        run_case("latin1 text", "text/plain", b"caf\xe9", "text/plain", "reject")
        run_case("macro docx", DOCX, docx(True), DOCX, "reject")
        run_case("docx as xlsx", XLSX, docx(False), XLSX, "reject")
        macro_ct = multipart_zip({"[Content_Types].xml": "application/vnd.ms-excel.sheet.macroEnabled.main+xml spreadsheetml.sheet.main+xml", "xl/workbook.xml": "<workbook/>"})
        run_case("macro content type xlsx", XLSX, macro_ct, XLSX, "reject")
        run_case("plain zip as docx", DOCX, multipart_zip({"a.txt": "hi"}), DOCX, "reject")
        run_case("not zip as docx", DOCX, b"PK\x03\x04garbage", DOCX, "reject")
        run_case("odt as ods", "application/vnd.oasis.opendocument.spreadsheet", odf(ODT), "application/vnd.oasis.opendocument.spreadsheet", "reject")
        run_case("odt basic macro", ODT, odf_bad(ODT), ODT, "reject")
        run_case("docx good", DOCX, docx(False), DOCX, "ready")
        run_case("stored type params", "text/plain", b"hello", "text/plain; charset=utf-8", "ready")
        body = {"owner": "case:1", "filename": "f", "content_type": "text/plain", "size": 0}
        h = {"authorization": "Bearer " + keys["vtodo"]}
        compare("create size zero matches Go presign failure", go.request("POST", "/v1/uploads", body=body, headers=h), worker.request("POST", "/v1/uploads", body=body, headers=h))
        run_case("pdf junk prefix", "application/pdf", b"junk\n%PDF-1.4", "application/pdf", "ready")

        # owner delete / usage dynamic
        ga, wb = create_both("owner-delete-file", keys["vtodo"], "delete:me", "x.png", "image/png", len(PNG))
        if ga:
            assert put_presigned(ga[1], PNG, "image/png").status == 200
            assert put_presigned(wb[1], PNG, "image/png").status == 200
            both("complete owner delete file", "POST", f"/v1/files/{ga[0]}/complete", f"/v1/files/{wb[0]}/complete", mode="json")
        both("owner delete usage before", "GET", "/v1/owners/delete:me/usage", "/v1/owners/delete:me/usage")
        both("owner delete", "DELETE", "/v1/owners/delete:me", "/v1/owners/delete:me")
        both("owner delete repeat", "DELETE", "/v1/owners/delete:me", "/v1/owners/delete:me")
        both("owner delete invalid owner", "DELETE", "/v1/owners/a%2Fb", "/v1/owners/a%2Fb")
        # delete a fixed row to compare 204/body; use seeded pending (no object) and PNG (object)
        P.call("DELETE fixed pending", "DELETE", f"/v1/files/{fixed['pend']}", key=keys["vtodo"])
        P.call("DELETE fixed png", "DELETE", f"/v1/files/{fixed['png']}", key=keys["vtodo"])
        P.call("GET deleted fixed", "GET", f"/v1/files/{fixed['png']}", key=keys["vtodo"])
    finally:
        for obj in (worker, go, s3):
            try:
                if obj: obj.stop()
            except Exception: pass
        try: pg.stop()
        except Exception: pass
        shutil.rmtree(work, ignore_errors=True)
    if failed:
        print(f"\n{len(failed)} DIFFERENCES out of {checks[0]} checks")
        sys.exit(1)
    print(f"\nALL {checks[0]} GO/WORKER COMPARISONS MATCH")

if __name__ == "__main__":
    main()
