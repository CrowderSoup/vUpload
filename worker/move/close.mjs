#!/usr/bin/env node
// Close vUpload before going back: /v1 answers 503 with Retry-After again and the sweep/export
// jobs do nothing. The opened_at marker stays, so load/copy/verify/open still see that it was opened.
// Usage: node worker/move/close.mjs --sqlite FILE | --d1-id ID
import { die, openD1, readArgs, sqlQuote } from "./lib.mjs";

const { positional, flags } = readArgs();
if (positional.length) die("usage: close.mjs --sqlite FILE | --d1-id ID");
const d1 = await openD1(flags);
try {
	let rows;
	try {
		rows = d1.query("SELECT opened_at, closed_at FROM move_guard WHERE id = 1 LIMIT 1");
	} catch (e) {
		die("cannot read move_guard (apply the Worker's migrations before closing): " + (e?.message ?? e));
	}
	if (rows.length !== 1 || !rows[0].opened_at) die("the new vUpload has not been opened yet; refusing to close");
	if (rows[0].closed_at) {
		console.log(`vUpload is already closed at ${rows[0].closed_at}`);
	} else {
		const closedAt = new Date().toISOString();
		d1.exec(`UPDATE move_guard SET closed_at = ${sqlQuote(closedAt)} WHERE id = 1 AND opened_at IS NOT NULL AND closed_at IS NULL`);
		const check = d1.query("SELECT opened_at, closed_at FROM move_guard WHERE id = 1");
		if (check.length !== 1 || check[0].closed_at !== closedAt) die("could not confirm the closed marker");
		console.log(`Closed vUpload at ${closedAt}`);
	}
} finally {
	d1.close();
}
