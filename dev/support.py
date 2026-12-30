"""Local support for vUpload Worker checks: runs the built Blood Worker via dev/serve.mjs
against throwaway local D1 + R2 state. Never reads production settings or credentials."""
import glob, hashlib, hmac, http.client, json, os, re, signal, socket, subprocess, tempfile, time, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TMP = "/tmp/opencode" if os.path.isdir("/tmp/opencode") else tempfile.gettempdir()
ACCESS = "test-access"
SECRET = "test-secret"

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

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
        cfg = {"root": ROOT, "state": self.state, "port": self.port, "bucket": bucket,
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
        self.proc = subprocess.Popen(["node", os.path.join(HERE, "serve.mjs"), cfgpath], cwd=ROOT,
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
    u = urllib.parse.urlsplit(url)
    c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=30)
    c.request("PUT", u.path + ("?" + u.query if u.query else ""), body=data, headers={"Host": u.netloc, "Content-Type": content_type})
    r = c.getresponse(); raw = r.read(); st = r.status; hs = r.getheaders(); c.close()
    return SimpleResp(st, hs, raw)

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
            keys += [k.replace("&amp;", "&") for k in re.findall(r"<Key>(.*?)</Key>", r.body)]
            if "<IsTruncated>true</IsTruncated>" not in r.body: break
            m = re.search(r"<NextContinuationToken>(.*?)</NextContinuationToken>", r.body)
            token = m.group(1) if m else None
            if not token: break
        return keys
