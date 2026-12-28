#!/usr/bin/env node
// Export apps, files and the apps id sequence from vUpload's Postgres.
// Usage: DATABASE_URL=... node worker/move/export.mjs <out.json>
// The file has everybody's file names in it, so its folder has to be one that nobody else can open. Run all of the move in the
// shell of vSuite-blood/common/backup/private.py: what is in its folder is always removed afterwards.
import { mkdirSync, readFileSync, renameSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import path from "node:path";
import { die, readArgs, readExport } from "./lib.mjs";

const { positional } = readArgs();
if (positional.length !== 1) die("usage: export.mjs <out.json>");
const target = positional[0];
const folder = path.dirname(path.resolve(target));
mkdirSync(folder, { recursive: true, mode: 0o700 });
if (statSync(folder).mode & 0o077) die(`${folder} can be opened by others, and this export is about people; use a private folder (vSuite-blood/common/backup/private.py)`);
// Told to stop while it writes: it finishes, or cleans up after itself, which takes no time.
for (const s of ["SIGINT", "SIGTERM", "SIGHUP"]) process.on(s, () => {});
const data = readExport();
if (!data || data.version !== 1 || !Array.isArray(data.apps) || !Array.isArray(data.files) || !data.sequence) {
	die("Postgres did not return a complete export");
}
if (data.sequence.name !== "apps_id_seq" || !Number.isInteger(data.sequence.last_value) || typeof data.sequence.is_called !== "boolean") {
	die("export has no valid apps_id_seq state");
}
const text = JSON.stringify(data, null, 2) + "\n";
const temp = `${target}.tmp-${process.pid}-${Date.now()}`;
try {
	writeFileSync(temp, text, { mode: 0o600 });
	// Read it back and verify every value before the verified file becomes the latest export.
	const back = readFileSync(temp, "utf8");
	const parsed = JSON.parse(back);
	if (back !== text || JSON.stringify(parsed) !== JSON.stringify(data)) {
		throw new Error("read-back verification did not match the exported data");
	}
	renameSync(temp, target);
} catch (e) {
	try { unlinkSync(temp); } catch {}
	die("export not written: " + (e?.message ?? e));
}
console.log(`Exported ${data.apps.length} apps and ${data.files.length} files; apps_id_seq last_value=${data.sequence.last_value} is_called=${data.sequence.is_called}`);
