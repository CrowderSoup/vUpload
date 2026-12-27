#!/usr/bin/env node
// Export apps, files and the apps id sequence from vUpload's Postgres.
// Usage: DATABASE_URL=... node worker/move/export.mjs <out.json>
import { writeFileSync } from "node:fs";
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
writeFileSync(target, JSON.stringify(data, null, 2) + "\n", { mode: 0o600 });
console.log(`Exported ${data.apps.length} apps and ${data.files.length} files; apps_id_seq last_value=${data.sequence.last_value} is_called=${data.sequence.is_called}`);
