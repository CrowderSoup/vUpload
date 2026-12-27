#!/usr/bin/env node
// Open vUpload explicitly: run verify.mjs itself; only when it passes write the move_guard row.
// Usage: [DATABASE_URL SPACES_* R2_*] node worker/move/open.mjs --sqlite FILE | --d1-id ID [verify flags]
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import { die, openD1, readArgs, refuseIfOpened, sqlQuote } from "./lib.mjs";

const args = process.argv.slice(2);
const { flags } = readArgs(args);
const d1 = await openD1(flags);
refuseIfOpened(d1);
d1.close();
const verifyPath = fileURLToPath(new URL("./verify.mjs", import.meta.url));
const verify = spawnSync(process.execPath, [verifyPath, ...args], { stdio: "inherit", env: process.env });
if (verify.error) die("could not run verify.mjs: " + verify.error.message);
if (verify.status !== 0) die("verification failed; refusing to open");
const openedAt = new Date().toISOString();
const d2 = await openD1(flags);
try {
	refuseIfOpened(d2);
	try {
		d2.exec(`INSERT INTO move_guard (id, opened_at) VALUES (1, ${sqlQuote(openedAt)})`);
	} catch (e) {
		die("could not open: " + (e?.message ?? e));
	}
	const rows = d2.query("SELECT opened_at FROM move_guard WHERE id = 1");
	if (rows.length !== 1 || rows[0].opened_at !== openedAt) die("could not confirm the open marker");
	console.log(`Opened vUpload at ${openedAt}`);
} finally {
	d2.close();
}
