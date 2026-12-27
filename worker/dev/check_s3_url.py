"""Move S3 clients must use HTTPS (fetch verifies certificates) and refuse plain http for remote hosts."""
import os, subprocess, sys
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1200])
def run(url):
    code = f'import {{ S3Store }} from "./move/lib.mjs"; new S3Store({{endpoint: {url!r}, accessKey:"a", secretAccessKey:"b", bucket:"c"}}); console.log("ok")'
    return subprocess.run(["node", "--input-type=module", "-e", code], cwd=WORKER, capture_output=True, text=True)
r = run("http://r2.example.com")
ok("remote plain http S3 endpoint is refused", r.returncode != 0 and "refusing plain http" in r.stderr, (r.returncode, r.stderr))
r = run("https://r2.example.com")
ok("https S3 endpoint is accepted", r.returncode == 0 and "ok" in r.stdout, (r.returncode, r.stderr))
r = run("http://127.0.0.1:9000")
ok("local http S3 endpoint remains allowed for tests", r.returncode == 0 and "ok" in r.stdout, (r.returncode, r.stderr))
if failed:
    print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
print("\nALL S3 URL CHECKS PASSED")
