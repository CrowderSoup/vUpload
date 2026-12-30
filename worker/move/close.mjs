#!/usr/bin/env node
// Close vUpload before going back: /v1 answers 503 with Retry-After again and the sweep/export
// jobs do nothing. In one atomic D1 batch this also sets closed_at and creates BEFORE
// INSERT/UPDATE/DELETE guard triggers on every table except move_guard and move_back_baseline itself (the table list is
// read from sqlite_master at close time, skipping sqlite_*, _cf_* and d1_* internals). A request
// that passed the Worker's earlier check therefore cannot write after closing. The opened_at
// marker stays. Repeating close is harmless and repairs any missing trigger.
// Usage: node worker/move/close.mjs --sqlite FILE | --d1-id ID
import { die, openD1, readArgs, sqlQuote } from "./lib.mjs";

const { positional, flags } = readArgs();
if (positional.length) die("usage: close.mjs --sqlite FILE | --d1-id ID");
const d1 = await openD1(flags);

function qident(name) { return '"' + String(name).replaceAll('"', '""') + '"'; }
function guardTables() {
	const rows = d1.query("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name");
	return rows.map((r) => r.name).filter((n) => !["move_guard", "move_back_baseline", "move_back_baseline_meta"].includes(n) && !n.startsWith("sqlite_") && !n.startsWith("_cf_") && !n.startsWith("d1_"));
}
function guardTriggerSql(table) {
	const out = [];
	for (const [op, tag] of [["INSERT", "ins"], ["UPDATE", "upd"], ["DELETE", "del"]]) {
		const trg = qident(`_vupload_closed_${tag}_${table}`);
		out.push(`CREATE TRIGGER IF NOT EXISTS ${trg} BEFORE ${op} ON ${qident(table)} BEGIN SELECT RAISE(ABORT, 'app is closed'); END`);
	}
	return out;
}
try {
	let rows;
	try {
		rows = d1.query("SELECT opened_at, closed_at FROM move_guard WHERE id = 1 LIMIT 1");
	} catch (e) {
		die("cannot read move_guard (apply the Worker's migrations before closing): " + (e?.message ?? e));
	}
	if (rows.length !== 1 || !rows[0].opened_at) die("the new vUpload has not been opened yet; refusing to close");
	const was = rows[0].closed_at || "";
	const closedAt = was || new Date().toISOString();
	const tables = guardTables();
	const stmts = [
		`UPDATE move_guard SET closed_at = COALESCE(closed_at, ${sqlQuote(closedAt)}) WHERE id = 1 AND opened_at IS NOT NULL`,
		...tables.flatMap(guardTriggerSql),
	];
	try {
		d1.batch(stmts);
	} catch (e) {
		die("could not close vUpload: " + (e?.message ?? e));
	}
	const check = d1.query("SELECT opened_at, closed_at FROM move_guard WHERE id = 1");
	if (check.length !== 1 || check[0].closed_at !== closedAt) die("could not confirm the closed marker");
	const guarded = d1.query("SELECT COUNT(*) AS n FROM sqlite_master WHERE type = 'trigger' AND name LIKE '_vupload_closed_%'")[0].n;
	if (Number(guarded) !== tables.length * 3) die(`could not confirm all guard triggers (${guarded} of ${tables.length * 3})`);
	if (was) console.log(`vUpload is already closed at ${was}`);
	else console.log(`Closed vUpload at ${closedAt}`);
} finally {
	d1.close();
}
