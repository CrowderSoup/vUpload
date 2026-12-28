#!/usr/bin/env python3
"""vUpload back from the backup alone, into a new, empty D1 and bucket. The form, the runbook and what it checks are in
vSuite-blood/common/backup/README.md, "Restoring an app to Cloudflare".

    python3 worker/move/restore.py --backup FOLDER --target d1=ID,bucket=NAME [--identity KEY] [--missing-ok OBJECT ...]
"""
import json, os, sys

WORKER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(WORKER)), "vSuite-blood/common/backup"))
import restore


class VUpload(restore.App):
    name, worker = "vupload", WORKER

    def rows(self, tables):
        # The export has the list itself, the table has it as text.
        apps = [{**a, "allowed_types": json.dumps(a["allowed_types"], ensure_ascii=False, separators=(",", ":"))} for a in tables["apps"]]
        return {"apps": apps, "files": tables["files"]}

    def sequences(self, tables):
        (s,) = tables["sequences"]
        return {"apps": s["last_value"] - (0 if s["is_called"] else 1)}

    def objects(self, tables):
        app = {a["id"]: a["name"] for a in tables["apps"]}
        # A pending one may not have been uploaded yet.
        return {f"{app[f['app_id']]}/{f['id']}": (f["status"] == "ready", None, f["size"] if f["status"] == "ready" else None) for f in tables["files"]}


if __name__ == "__main__": sys.exit(restore.main(VUpload()))
