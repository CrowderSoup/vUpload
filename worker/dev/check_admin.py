"""Compare laptop admin commands (worker/admin/apps.mjs) with the old Go CLI
(vupload apps list|create|update|rotate-key) against the same apps/limits/types, and prove the
raw key is shown once and only its sha256 hash is stored. Local SQLite/D1 is used for the Worker
side; the remote path uses `cf d1 query VUPLOAD_D1_ID` (same as tools/admin.mjs in antigen)."""
import hashlib, json, os, re, shutil, sqlite3, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__)); WORKER = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from go_support import Postgres, Worker, build_go, go_cli, d1_sqlite, TMP

failed = []
def ok(name, cond, more=""):
    if cond: print("PASS " + name)
    else: failed.append(name); print("FAIL " + name + ": " + str(more)[:1800])

def norm_key(s):
    return re.sub(r"vu_[a-z0-9-]+_[A-Za-z0-9_-]{43}", "vu_<app>_<key>", s)

def main():
    pg = Postgres("vupload"); work = tempfile.mkdtemp(prefix="vup-admin-", dir=TMP)
    try:
        binary = build_go(work); db_url = pg.url()
        rc, out, err = go_cli(binary, db_url, ["migrate"]); assert rc == 0, err
        state = work + "/state"; w = Worker(state, bucket="vupload-r2"); w.stop(); d1 = d1_sqlite(state)
        # Seed identical starting rows in Postgres and D1.
        def q(s): return "'" + s.replace("'", "''") + "'"
        types_vtodo = json.dumps(["image/jpeg", "image/png", "application/pdf"])
        pg.psql(f"""INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES
          (1, 'vtodo', decode('{hashlib.sha256(b'seed-vtodo').hexdigest()}', 'hex'), 1000, 1000, ARRAY['image/jpeg','image/png','application/pdf'], '2026-01-01 00:00:00+00', '2026-01-02 03:04:05.120000+00'),
          (2, 'vhub', decode('{hashlib.sha256(b'seed-vhub').hexdigest()}', 'hex'), 10485760, 104857600, ARRAY['image/webp'], '2026-01-01 00:00:00+00', '2026-01-03 04:05:06+00')""")
        pg.psql("SELECT setval('apps_id_seq', 2, true)")
        c = sqlite3.connect(d1, timeout=20)
        c.execute("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (1, 'vtodo', ?, 1000, 1000, ?, '2026-01-01T00:00:00.000000Z', '2026-01-02T03:04:05.120000Z')", (hashlib.sha256(b"seed-vtodo").hexdigest(), types_vtodo))
        c.execute("INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (2, 'vhub', ?, 10485760, 104857600, ?, '2026-01-01T00:00:00.000000Z', '2026-01-03T04:05:06.000000Z')", (hashlib.sha256(b"seed-vhub").hexdigest(), json.dumps(["image/webp"])))
        c.execute("DELETE FROM sqlite_sequence WHERE name='apps'"); c.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('apps', 2)")
        c.commit(); c.close()

        def go_args(args):
            rc, out, err = go_cli(binary, db_url, args)
            return rc, out, err
        def node_args(args):
            r = subprocess.run(["node", "admin/apps.mjs", "--sqlite", d1] + args, cwd=WORKER, capture_output=True, text=True)
            return r.returncode, r.stdout, r.stderr
        def compare(name, args, normalize=False, check_rc=True):
            grc, gout, gerr = go_args(args)
            nrc, nout, nerr = node_args(args)
            raw_go, raw_node = (grc, gout, gerr), (nrc, nout, nerr)
            if normalize:
                gout, nout = norm_key(gout), norm_key(nout)
                gerr, nerr = norm_key(gerr), norm_key(nerr)
            good = ((not check_rc and nrc == 0) or grc == nrc) and gout == nout and gerr == nerr
            ok(name, good, (("go", grc, gout, gerr), ("node", nrc, nout, nerr)))
            return (grc, gout, gerr), (nrc, nout, nerr), raw_go, raw_node

        compare("list matches Go exactly (tabwriter columns/bytes/RFC3339)", ["apps", "list"])
        compare("create refuses missing flags", ["apps", "create", "x"])
        compare("create refuses unknown preset", ["apps", "create", "x", "--max-file", "1MiB", "--max-owner", "1GiB", "--preset", "nope"])
        compare("create refuses --types with --preset", ["apps", "create", "x", "--max-file", "1MiB", "--max-owner", "1GiB", "--types", "image/png", "--preset", "vtodo"])
        compare("create refuses unknown type with known list", ["apps", "create", "x", "--max-file", "1MiB", "--max-owner", "1GiB", "--types", "image/png,application/zip"])
        compare("create refuses bad max-file", ["apps", "create", "x", "--max-file", "lots", "--max-owner", "1GiB", "--types", "image/png"])
        compare("create refuses zero max-owner", ["apps", "create", "x", "--max-file", "1MiB", "--max-owner", "0", "--types", "image/png"])
        compare("create refuses duplicate app", ["apps", "create", "vtodo", "--max-file", "1MiB", "--max-owner", "1GiB", "--preset", "vtodo"])
        compare("create refuses invalid app name", ["apps", "create", "Bad_Name", "--max-file", "1MiB", "--max-owner", "1GiB", "--types", "image/png"])

        _, _, gl, nl = compare("create docs (25MiB/1GiB/types) message matches; key on stdout once", ["apps", "create", "docs", "--max-file", "25MiB", "--max-owner", "1GiB", "--types", "image/png,text/plain"], normalize=True)
        gkey = gl[1].strip(); nkey = nl[1].strip()
        ok("create outputs a valid one-time key and stderr notice", re.fullmatch(r"vu_docs_[A-Za-z0-9_-]{43}", gkey) is not None and re.fullmatch(r"vu_docs_[A-Za-z0-9_-]{43}", nkey) is not None and nkey not in nl[2], (gkey, nkey, nl[2]))
        ok("created key stored only as sha256 in D1", c_row := sqlite3.connect(d1).execute("SELECT key_hash, allowed_types, max_file_bytes, max_owner_bytes FROM apps WHERE name='docs'").fetchone(), c_row)
        ok("D1 docs row has hash and requested limits/types", c_row[0] == hashlib.sha256(nkey.encode()).hexdigest() and nkey not in json.dumps(c_row) and c_row[1] == json.dumps(["image/png", "text/plain"], separators=(",", ":")) and c_row[2] == 25 * 1024 * 1024 and c_row[3] == 1024 ** 3, c_row)
        # Normalize both new rows' timestamps, then compare list exact.
        pg.psql("UPDATE apps SET key_rotated_at = '2026-01-04 05:06:07+00' WHERE name='docs'")
        c = sqlite3.connect(d1); c.execute("UPDATE apps SET key_rotated_at = '2026-01-04T05:06:07.000000Z' WHERE name='docs'"); c.commit(); c.close()
        compare("list after create matches Go exactly", ["apps", "list"])

        compare("create with name after flags", ["apps", "create", "--max-file", "1500", "--max-owner", "1572864", "--types", " Image/PNG , text/plain; charset=utf-8 ", "norm"], normalize=True)
        compare("create with vtodo preset", ["apps", "create", "attachments", "--max-file", "25MiB", "--max-owner", "1GiB", "--preset", "vtodo"], normalize=True)
        # Both created at now; normalize their list timestamps for an exact list comparison.
        pg.psql("UPDATE apps SET key_rotated_at = '2026-01-05 01:02:03+00' WHERE name IN ('norm','attachments')")
        c = sqlite3.connect(d1); c.execute("UPDATE apps SET key_rotated_at = '2026-01-05T01:02:03.000000Z' WHERE name IN ('norm','attachments')"); c.commit(); c.close()
        compare("list with normalized types/presets matches Go", ["apps", "list"])
        nrow = sqlite3.connect(d1).execute("SELECT allowed_types FROM apps WHERE name='norm'").fetchone()[0]
        ok("--types normalizes params/lowercase and keeps order", json.loads(nrow) == ["image/png", "text/plain"], nrow)

        compare("update refuses missing app", ["apps", "update", "nope", "--max-owner", "2GiB"])
        compare("update refuses bad size", ["apps", "update", "docs", "--max-owner", "many"])
        compare("update refuses unknown type", ["apps", "update", "docs", "--types", "image/png,text/html"])
        compare("update refuses both types/preset", ["apps", "update", "docs", "--types", "image/png", "--preset", "vtodo"])
        compare("update changes limits/types and prints Go summary", ["apps", "update", "docs", "--max-file", "1MiB", "--max-owner", "2GiB", "--types", "image/webp,text/csv"])
        compare("update with no flags prints unchanged summary", ["apps", "update", "docs"])
        compare("update with name after flags", ["apps", "update", "--max-owner", "3GiB", "docs"])
        compare("list after updates matches Go", ["apps", "list"])

        _, _, gr, nr = compare("rotate-key message matches; new key on stdout", ["apps", "rotate-key", "docs"], normalize=True)
        rkey = nr[1].strip()
        ok("rotate-key outputs new valid key", re.fullmatch(r"vu_docs_[A-Za-z0-9_-]{43}", rkey) is not None, rkey)
        rrow = sqlite3.connect(d1).execute("SELECT key_hash FROM apps WHERE name='docs'").fetchone()[0]
        ok("rotate-key stores new hash only (old key stops working)", rrow == hashlib.sha256(rkey.encode()).hexdigest() and rrow != c_row[0] and rkey not in rrow)
        compare("rotate-key refuses missing app", ["apps", "rotate-key", "nope"])
        compare("rotate-key refuses missing name", ["apps", "rotate-key"])
        compare("unknown apps command matches Go", ["apps", "dance"])

        # Never logged: run with a key and inspect all output/db for raw key leakage.
        all_out = gl[1] + gl[2] + nl[1] + nl[2] + gr[1] + gr[2] + nr[1] + nr[2]
        ok("raw keys appear only once on stdout (not stderr or db)", all_out.count(nkey) == 1 and all_out.count(rkey) == 1 and nkey not in json.dumps(sqlite3.connect(d1).execute("SELECT * FROM apps").fetchall()), (all_out.count(nkey), all_out.count(rkey)))
    finally:
        shutil.rmtree(work, ignore_errors=True)
        try: pg.stop()
        except Exception: pass
    if failed:
        print(f"\n{len(failed)} FAILED: {failed}"); sys.exit(1)
    print("\nALL ADMIN CHECKS PASSED")

if __name__ == "__main__":
    main()
