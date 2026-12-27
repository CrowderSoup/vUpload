#!/usr/bin/env node
// Reopen vUpload after an explicit close, in one atomic D1 batch: clear closed_at, drop exactly
// the _vupload_closed_* guard triggers, and clear the short-lived file_locks left behind by
// requests that were blocked while closed. Existing triggers and tables are untouched. Initial
// open is still move/open.mjs (which verifies); this only undoes a close without going back.
// Repeating reopen after a lost answer is harmless.
// Usage: node worker/move/reopen.mjs --sqlite FILE | --d1-id ID
import { die, openD1, readArgs } from "./lib.mjs";

const { positional, flags } = readArgs();
if (positional.length) die("usage: reopen.mjs --sqlite FILE | --d1-id ID");
const d1 = await openD1(flags);

function qident(name) { return '"' + String(name).replaceAll('"', '""') + '"'; }
try {
	let rows;
	try {
		rows = d1.query("SELECT opened_at, closed_at FROM move_guard WHERE id = 1 LIMIT 1");
	} catch (e) {
		die("cannot read move_guard (apply the Worker's migrations first): " + (e?.message ?? e));
	}
	if (rows.length !== 1 || !rows[0].opened_at) die("the new vUpload has not been opened yet; refusing to reopen");
	const wasClosed = Boolean(rows[0].closed_at);
	const triggers = d1.query("SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE '_vupload_closed_%' ORDER BY name").map((r) => r.name);
	const stmts = [
		"UPDATE move_guard SET closed_at = NULL WHERE id = 1 AND opened_at IS NOT NULL",
		...triggers.map((name) => `DROP TRIGGER IF EXISTS ${qident(name)}`),
	];
	if (wasClosed) stmts.push("DELETE FROM file_locks");
	try {
		d1.batch(stmts);
	} catch (e) {
		die("could not reopen vUpload: " + (e?.message ?? e));
	}
	const check = d1.query("SELECT opened_at, closed_at FROM move_guard WHERE id = 1");
	if (check.length !== 1 || !check[0].opened_at || check[0].closed_at) die("could not confirm the open marker after reopen");
	const left = d1.query("SELECT COUNT(*) AS n FROM sqlite_master WHERE type = 'trigger' AND name LIKE '_vupload_closed_%'")[0].n;
	if (Number(left) !== 0) die(`reopen left ${left} guard triggers behind`);
	if (wasClosed) console.log("Reopened vUpload; the Worker serves it again.");
	else console.log("vUpload is already open.");
} finally {
	d1.close();
}
