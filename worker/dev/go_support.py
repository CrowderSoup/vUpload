"""Throwaway local support for comparing/moving from the old Go vUpload server:
a temporary Postgres (trust auth, UTC), a Miniflare local S3 stand-in with one or more R2
buckets, the Go binary built from this worktree, and the built Blood Worker via dev/serve.mjs.
Never reads production settings or credentials."""
import glob, http.client, json, os, shutil, signal, socket, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.dirname(HERE)
VUP_ROOT = os.path.dirname(WORKER)
TMP = "/tmp/opencode" if os.path.isdir("/tmp/opencode") else tempfile.gettempdir()
ACCESS = "test-access"
SECRET = "test-secret"

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

def pg_bin():
    if os.environ.get("PG_BIN"): return os.environ["PG_BIN"]
    cands = sorted(glob.glob(os.path.expanduser("~/.local/share/mise/installs/postgres/*/bin")), reverse=True)
    for c in cands:
        if os.path.exists(os.path.join(c, "initdb")): return c
    p = shutil.which("initdb")
    if p: return os.path.dirname(p)
    raise RuntimeError("PostgreSQL bin not found; set PG_BIN")

class Postgres:
    def __init__(self, dbname="vupload"):
        self.bin = pg_bin()
        self.dir = tempfile.mkdtemp(prefix="vup-pg-", dir=TMP)
        self.data = os.path.join(self.dir, "data")
        self.log = os.path.join(self.dir, "pg.log")
        self.port = free_port()
        r = subprocess.run([os.path.join(self.bin, "initdb"), "-D", self.data, "-A", "trust", "-U", "postgres"],
                           capture_output=True, text=True)
        if r.returncode != 0: raise RuntimeError("initdb: " + r.stderr[-1000:])
        r = subprocess.run([os.path.join(self.bin, "pg_ctl"), "-D", self.data, "-l", self.log,
                            "-o", f"-p {self.port} -k {self.dir} -c listen_addresses=127.0.0.1 -c timezone=UTC", "start"],
                           capture_output=True, text=True)
        if r.returncode != 0: raise RuntimeError("pg_ctl start: " + r.stderr[-1000:])
        for _ in range(80):
            if subprocess.run([os.path.join(self.bin, "pg_isready"), "-h", "127.0.0.1", "-p", str(self.port), "-U", "postgres"],
                              capture_output=True).returncode == 0: break
            time.sleep(0.1)
        self.dbname = dbname
        self.create_db(dbname)
    def url(self, dbname=None):
        return f"postgres://postgres@127.0.0.1:{self.port}/{dbname or self.dbname}?sslmode=disable"
    def create_db(self, name):
        r = subprocess.run([os.path.join(self.bin, "createdb"), "-h", "127.0.0.1", "-p", str(self.port), "-U", "postgres", name], capture_output=True, text=True)
        if r.returncode != 0: raise RuntimeError("createdb: " + r.stderr[-1000:])
    def psql(self, sql, url=None):
        r = subprocess.run([os.path.join(self.bin, "psql"), url or self.url(), "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-c", sql],
                           capture_output=True, text=True)
        if r.returncode != 0: raise RuntimeError("psql: " + (r.stderr or r.stdout)[-1500:])
        return r.stdout.strip()
    def stop(self):
        subprocess.run([os.path.join(self.bin, "pg_ctl"), "-D", self.data, "stop", "-m", "fast"], capture_output=True)
        shutil.rmtree(self.dir, ignore_errors=True)

class S3Standin:
    """Miniflare exposing one or more local R2 buckets through its S3-compatible endpoint."""
    def __init__(self, buckets, state=None):
        self.state = state or tempfile.mkdtemp(prefix="vup-s3-", dir=TMP)
        self.own_state = state is None
        os.makedirs(self.state, exist_ok=True)
        try: os.unlink(os.path.join(self.state, "s3-ready"))
        except FileNotFoundError: pass
        self.port = free_port()
        cfg = {"root": WORKER, "state": self.state, "port": self.port, "buckets": buckets}
        self.cfgpath = os.path.join(self.state, f"s3-config-{self.port}.json")
        open(self.cfgpath, "w").write(json.dumps(cfg))
        script = os.path.join(self.state, "s3-standin.mjs")
        open(script, "w").write(f'''
import fs from "node:fs";
import path from "node:path";
const cfg = JSON.parse(fs.readFileSync({json.dumps(self.cfgpath)}, "utf8"));
const {{ Miniflare }} = await import("file://" + cfg.root + "/node_modules/miniflare/dist/src/index.js");
const manifest = {{ mainModule: "stub.mjs", modules: {{ "stub.mjs": {{ type: "esm", contents: "export default {{ fetch() {{ return new Response('ok') }} }}" }} }} }};
const env = {{}};
for (let i = 0; i < cfg.buckets.length; i++) env["B" + i] = {{ type: "r2", name: cfg.buckets[i], dev: {{ experimentalS3Credentials: {{ accessKeyId: "test-access", secretAccessKey: "test-secret" }} }} }};
const mf = new Miniflare({{ host: "127.0.0.1", port: cfg.port, resourcePersistencePath: cfg.state, workers: [{{ config: {{ name: `s3-${{cfg.port}}`, compatibilityDate: "2026-12-22", manifest, env }} }}] }});
fs.writeFileSync(path.join(cfg.state, "s3-ready"), String(cfg.port));
const stop = async () => {{ try {{ await mf.dispose(); }} catch {{}} process.exit(0); }};
process.on("SIGTERM", stop); process.on("SIGINT", stop);
''')
        self.logpath = os.path.join(self.state, f"s3-{self.port}.log")
        self.log = open(self.logpath, "w")
        self.proc = subprocess.Popen(["node", script], cwd=WORKER, stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True)
        self._wait_ready()
    @property
    def endpoint(self): return f"http://127.0.0.1:{self.port}/cdn-cgi/local/r2/s3"
    def _wait_ready(self):
        ready = os.path.join(self.state, "s3-ready")
        for _ in range(240):
            if os.path.exists(ready) and open(ready).read().strip() == str(self.port): return
            if self.proc.poll() is not None: break
            time.sleep(0.25)
        self.log.flush()
        raise RuntimeError("S3 stand-in didn't start:\n" + open(self.logpath, errors="replace").read()[-3000:])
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
        if self.own_state: shutil.rmtree(self.state, ignore_errors=True)

def build_go(binary_dir):
    os.makedirs(binary_dir, exist_ok=True)
    out = os.path.join(binary_dir, "vupload")
    r = subprocess.run([shutil.which("go") or "go", "build", "-o", out, "./cmd/vupload"], cwd=VUP_ROOT, capture_output=True, text=True)
    if r.returncode != 0: raise RuntimeError("go build failed:\n" + r.stderr[-3000:])
    return out

def go_cli(binary, database_url, args):
    env = dict(os.environ, DATABASE_URL=database_url, TZ="UTC")
    r = subprocess.run([binary] + list(args), cwd=VUP_ROOT, capture_output=True, text=True, env=env)
    return r.returncode, r.stdout, r.stderr

class GoServer:
    def __init__(self, binary, database_url, s3_endpoint, bucket="crowdersoup-vupload"):
        self.port = free_port()
        self.logpath = os.path.join(tempfile.mkdtemp(prefix="vup-go-", dir=TMP), "go.log")
        self.log = open(self.logpath, "w")
        env = dict(os.environ, DATABASE_URL=database_url, TZ="UTC",
                   SPACES_ENDPOINT=s3_endpoint, SPACES_REGION="auto",
                   SPACES_ACCESS_KEY_ID=ACCESS, SPACES_SECRET_ACCESS_KEY=SECRET, SPACES_BUCKET=bucket,
                   LISTEN_ADDR=f"127.0.0.1:{self.port}")
        self.proc = subprocess.Popen([binary, "serve"], cwd=VUP_ROOT, stdout=self.log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        for _ in range(240):
            try:
                if self.request("GET", "/healthz").status == 200: return
            except OSError: pass
            if self.proc.poll() is not None: break
            time.sleep(0.25)
        self.log.flush()
        raise RuntimeError("Go vUpload didn't start:\n" + open(self.logpath, errors="replace").read()[-3000:])
    def request(self, method, path, body=None, headers=None):
        h = {"host": f"127.0.0.1:{self.port}", **(headers or {})}
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode(); h.setdefault("content-type", "application/json")
        elif isinstance(body, str): body = body.encode()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request(method, path, body=body, headers=h)
        r = c.getresponse(); raw = r.read(); st = r.status; hs = r.getheaders(); c.close()
        return SimpleResp(st, hs, raw)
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

class SimpleResp:
    def __init__(self, status, headers, raw): self.status, self.headers, self.raw = status, headers, raw
    @property
    def body(self): return self.raw.decode("utf-8", "replace")
    @property
    def json(self): return json.loads(self.raw)
    def header(self, name):
        for k, v in self.headers:
            if k.lower() == name.lower(): return v
        return None

class Worker:
    """The built Blood vUpload Worker via dev/serve.mjs with D1 + an R2 bucket in state."""
    def __init__(self, state, bucket="vupload-r2", heartbeat_url=None, sentry_dsn=None, sentry_env=None, sentry_release=None, internal_key=None, loader_token=None):
        self.state = state
        os.makedirs(self.state, exist_ok=True)
        try: os.unlink(os.path.join(self.state, "ready"))
        except FileNotFoundError: pass
        self.port = free_port()
        cfg = {"root": WORKER, "state": self.state, "port": self.port, "bucket": bucket,
               "accessKey": ACCESS, "secretKey": SECRET, "d1Id": "00000000-0000-4000-8000-000000000001"}
        if heartbeat_url: cfg["heartbeatUrl"] = heartbeat_url
        if sentry_dsn: cfg["sentryDsn"] = sentry_dsn
        if sentry_env: cfg["sentryEnvironment"] = sentry_env
        if sentry_release: cfg["sentryRelease"] = sentry_release
        if internal_key is not None: cfg["internalKey"] = internal_key
        if loader_token: cfg["loaderToken"] = loader_token
        cfgpath = os.path.join(self.state, f"worker-config-{self.port}.json")
        open(cfgpath, "w").write(json.dumps(cfg))
        self.logpath = os.path.join(self.state, f"worker-{self.port}.log")
        self.log = open(self.logpath, "w")
        self.proc = subprocess.Popen(["node", os.path.join(HERE, "serve.mjs"), cfgpath], cwd=WORKER,
                                     stdout=self.log, stderr=subprocess.STDOUT, start_new_session=True)
        for _ in range(400):
            if os.path.exists(os.path.join(self.state, "ready")):
                try:
                    if self.request("GET", "/healthz").status == 200: return
                except OSError: pass
            if self.proc.poll() is not None: break
            time.sleep(0.25)
        self.log.flush()
        raise RuntimeError("Worker didn't start:\n" + open(self.logpath, errors="replace").read()[-3000:])
    def request(self, method, path, body=None, headers=None):
        h = {"host": f"127.0.0.1:{self.port}", **(headers or {})}
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode(); h.setdefault("content-type", "application/json")
        elif isinstance(body, str): body = body.encode()
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        c.request(method, path, body=body, headers=h)
        r = c.getresponse(); raw = r.read(); st = r.status; hs = r.getheaders(); c.close()
        return SimpleResp(st, hs, raw)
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

def d1_sqlite(state):
    files = [f for f in glob.glob(os.path.join(state, "d1", "**", "*.sqlite"), recursive=True) if "metadata" not in f]
    if not files: raise RuntimeError("no D1 sqlite in " + state)
    return files[0]

def put_presigned(url, data, content_type):
    import urllib.parse
    u = urllib.parse.urlsplit(url)
    c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30)
    c.request("PUT", u.path + ("?" + u.query if u.query else ""), body=data, headers={"Host": u.netloc, "Content-Type": content_type})
    r = c.getresponse(); raw = r.read(); st = r.status; hs = r.getheaders(); c.close()
    return SimpleResp(st, hs, raw)

# --- minimal S3 client for test setup (SigV4 header auth, path style) --------------------------
import hashlib, hmac, urllib.parse

class S3Client:
    def __init__(self, endpoint, bucket, access=ACCESS, secret=SECRET, region="auto"):
        self.endpoint = endpoint.rstrip("/"); self.bucket = bucket
        self.access = access; self.secret = secret; self.region = region
    def _enc(self, v): return urllib.parse.quote(str(v), safe="-_.~")
    def _request(self, method, key=None, body=b"", ctype=None, query=None):
        query = query or {}
        base = urllib.parse.urlsplit(self.endpoint)
        path = base.path.rstrip("/") + "/" + self._enc(self.bucket) + (("/" + "/".join(self._enc(s) for s in key.split("/"))) if key is not None else "")
        now = time.gmtime(); amz_date = time.strftime("%Y%m%dT%H%M%SZ", now); date = amz_date[:8]
        ph = hashlib.sha256(body).hexdigest()
        hdrs = {"host": base.netloc, "x-amz-content-sha256": ph, "x-amz-date": amz_date}
        if ctype: hdrs["content-type"] = ctype
        names = sorted(hdrs)
        canon_headers = "".join(f"{k}:{hdrs[k].strip()}\n" for k in names)
        pairs = sorted((self._enc(k), self._enc(v)) for k, v in query.items())
        canon_query = "&".join(f"{k}={v}" for k, v in pairs)
        signed = ";".join(names)
        canon = "\n".join([method, path, canon_query, canon_headers, signed, ph])
        scope = f"{date}/{self.region}/s3/aws4_request"
        sts = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canon.encode()).hexdigest()])
        k = hmac.new(("AWS4" + self.secret).encode(), date.encode(), hashlib.sha256).digest()
        for part in (self.region, "s3", "aws4_request"): k = hmac.new(k, part.encode(), hashlib.sha256).digest()
        sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
        hdrs["Authorization"] = f"AWS4-HMAC-SHA256 Credential={self.access}/{scope}, SignedHeaders={signed}, Signature={sig}"
        if method == "HEAD": hdrs["Content-Length"] = "0"
        target = path + (("?" + "&".join(f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(v, safe='-_.~')}" for k, v in pairs)) if canon_query else "")
        c = http.client.HTTPConnection(base.hostname, base.port or (443 if base.scheme == "https" else 80), timeout=30)
        c.request(method, target, body=body if method not in ("GET", "HEAD") else None, headers=hdrs)
        r = c.getresponse(); raw = r.read() if method != "HEAD" else b""; st = r.status; hs = r.getheaders(); c.close()
        return SimpleResp(st, hs, raw)
    def put(self, key, data, ctype): return self._request("PUT", key, data, ctype)
    def get(self, key): return self._request("GET", key)
    def head(self, key): return self._request("HEAD", key)
    def delete(self, key): return self._request("DELETE", key)
    def list(self):
        keys = []; token = None
        while True:
            q = {"list-type": "2"}
            if token: q["continuation-token"] = token
            r = self._request("GET", None, query=q)
            if r.status != 200: raise RuntimeError(f"list {self.bucket}: {r.status} {r.body[:200]}")
            import re
            keys += [k.replace("&amp;", "&") for k in re.findall(r"<Key>(.*?)</Key>", r.body)]
            if "<IsTruncated>true</IsTruncated>" not in r.body: break
            m = re.search(r"<NextContinuationToken>(.*?)</NextContinuationToken>", r.body)
            token = m.group(1) if m else None
            if not token: break
        return keys
