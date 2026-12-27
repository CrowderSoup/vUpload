#!/usr/bin/env node
// Export apps, files and the apps id sequence from vUpload's Postgres.
// Usage: DATABASE_URL=... node worker/move/export.mjs <out.json>
import { readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs";
import { die, readArgs, readExport } from "./lib.mjs";

const { positional } = readArgs();
if (positional.length !== 1) die("usage: export.mjs <out.json>");
const data = readExport();
if (!data || data.version !== 1 || !Array.isArray(data.apps) || !Array.isArray(data.files) || !data.sequence) {
	die("Postgres did not return a complete export");
}
if (data.sequence.name !== "apps_id_seq" || !Number.isInteger(data.sequence.last_value) || typeof data.sequence.is_called !== "boolean") {
	die("export has no valid apps_id_seq state");
}
const target = positional[0];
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
