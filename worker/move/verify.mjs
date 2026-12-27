#!/usr/bin/env node
// Verify the move in both directions: every apps/files row by content (Postgres vs D1),
// the apps sequence, and every object by key, size, content type and sha256 (Spaces vs R2).
// Exits non-zero and refuses if anything is missing, extra or different.
// Usage: [DATABASE_URL SPACES_* R2_*] node worker/move/verify.mjs --sqlite FILE | --d1-id ID
// A ready file whose object the old server already misses is a known old fault only when its id
// is confirmed with --confirm-old-missing ID (may repeat or be comma-separated).
import { die, openD1, readArgs, readExport, refuseIfOpened, sha256Hex, sourceStore, targetStore } from "./lib.mjs";

const { flags } = readArgs();
const confirmedOldMissing = new Set();
{
	const raw = process.argv.slice(2);
	for (let i = 0; i < raw.length; i++) {
		let val = null;
		if (raw[i] === "--confirm-old-missing") val = raw[++i];
		else if (raw[i].startsWith("--confirm-old-missing=")) val = raw[i].slice("--confirm-old-missing=".length);
		if (val !== null && val !== undefined) for (const id of String(val).split(",")) if (id.trim()) confirmedOldMissing.add(id.trim());
	}
}
const pg = readExport();
const d1 = await openD1(flags);
refuseIfOpened(d1);
const problems = [];
const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
try {
	const d1Apps = d1.query("SELECT id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at FROM apps ORDER BY id").map((r) => ({
		id: Number(r.id), name: r.name, key_hash: r.key_hash, max_file_bytes: Number(r.max_file_bytes),
		max_owner_bytes: Number(r.max_owner_bytes), allowed_types: JSON.parse(r.allowed_types),
		created_at: r.created_at, key_rotated_at: r.key_rotated_at,
	}));
	const d1Files = d1.query("SELECT id, app_id, owner, filename, content_type, size, status, created_at, completed_at FROM files ORDER BY created_at, id").map((r) => ({
		id: r.id, app_id: Number(r.app_id), owner: r.owner, filename: r.filename, content_type: r.content_type,
		size: Number(r.size), status: r.status, created_at: r.created_at, completed_at: r.completed_at ?? null,
	}));
	// Rows: compare every field and both id directions.
	const cmp = (label, pgRows, d1Rows, fields) => {
		const a = new Map(pgRows.map((r) => [String(r.id), r]));
		const b = new Map(d1Rows.map((r) => [String(r.id), r]));
		for (const [id, row] of a) {
			const other = b.get(id);
			if (!other) { problems.push(`D1 missing ${label} ${id}`); continue; }
			for (const f of fields) {
				if (!same(row[f], other[f])) problems.push(`${label} ${id} ${f}: Postgres=${JSON.stringify(row[f])} D1=${JSON.stringify(other[f])}`);
			}
		}
		for (const id of b.keys()) if (!a.has(id)) problems.push(`D1 has extra ${label} ${id}`);
	};
	cmp("app", pg.apps, d1Apps, ["id", "name", "key_hash", "max_file_bytes", "max_owner_bytes", "allowed_types", "created_at", "key_rotated_at"]);
	cmp("file", pg.files, d1Files, ["id", "app_id", "owner", "filename", "content_type", "size", "status", "created_at", "completed_at"]);
	// Also check each D1 file's app_id and every ready file's object exists in both buckets below.
	const appIds = new Set(d1Apps.map((a) => a.id));
	for (const f of d1Files) if (!appIds.has(f.app_id)) problems.push(`file ${f.id} references missing app ${f.app_id}`);

	// Objects: compare keys both ways, then size, content type and sha256 of every object.
	const source = sourceStore();
	const target = targetStore();
	const srcList = new Map((await source.list()).map((e) => [e.key, e]));
	const dstList = new Map((await target.list()).map((e) => [e.key, e]));
	const appName = new Map(d1Apps.map((a) => [a.id, a.name]));
	const confirmedFaults = [];
	const allowedTargetOnly = new Set();
	for (const f of d1Files) {
		if (f.status !== "ready") continue;
		const name = appName.get(f.app_id);
		if (!name) continue;
		const key = `${name}/${f.id}`;
		const srcHas = srcList.has(key), dstHas = dstList.has(key);
		if (!srcHas) {
			if (confirmedOldMissing.has(f.id)) {
				confirmedFaults.push({ id: f.id, key });
				if (dstHas) allowedTargetOnly.add(key);
			} else {
				problems.push(`old server is missing object ${key} for ready file ${f.id}; this is a known old fault that must be confirmed by id with --confirm-old-missing ${f.id}`);
				if (!dstHas) problems.push(`D1 ready file ${f.id} is missing its R2 object ${key}`);
				continue;
			}
		}
		if (!dstHas && srcHas) problems.push(`D1 ready file ${f.id} is missing its R2 object ${key}`);
	}

	// Sequence: apps continues from Postgres last_value/is_called, never MAX(id).
	const pgSeq = pg.sequence;
	const expectedNext = pgSeq.last_value + (pgSeq.is_called ? 1 : 0);
	const seqRows = d1.query("SELECT seq FROM sqlite_sequence WHERE name = 'apps'");
	const seq = seqRows.length ? Number(seqRows[0].seq) : 0;
	if (!seqRows.length && expectedNext - 1 !== 0) problems.push("D1 apps sequence is missing");
	else {
		if (seq < expectedNext - 1) problems.push(`D1 apps sequence is lower than expected: seq=${seq} < ${expectedNext - 1}`);
		else if (seq !== expectedNext - 1) problems.push(`D1 apps sequence is ${seq}, expected ${expectedNext - 1}`);
		const maxId = d1Apps.reduce((m, a) => Math.max(m, a.id), 0);
		if (seq < maxId) problems.push(`D1 apps sequence ${seq} is below max app id ${maxId}`);
	}

	for (const key of srcList.keys()) if (!dstList.has(key)) problems.push(`R2 missing object ${key}`);
	for (const key of dstList.keys()) if (!srcList.has(key) && !allowedTargetOnly.has(key)) problems.push(`R2 has extra object ${key}`);
	let checkedObjects = 0;
	for (const key of srcList.keys()) {
		if (!dstList.has(key)) continue;
		const s = await source.get(key);
		const t = await target.get(key);
		if (!s || !t) { problems.push(`object disappeared while verifying ${key}`); continue; }
		if (s.bytes.length !== t.bytes.length) problems.push(`object ${key} size: Spaces=${s.bytes.length} R2=${t.bytes.length}`);
		if (s.contentType !== t.contentType) problems.push(`object ${key} content-type: Spaces=${JSON.stringify(s.contentType)} R2=${JSON.stringify(t.contentType)}`);
		const hs = sha256Hex(s.bytes), ht = sha256Hex(t.bytes);
		if (hs !== ht) problems.push(`object ${key} sha256: Spaces=${hs} R2=${ht}`);
		checkedObjects++;
	}
	if (problems.length) {
		for (const p of problems.slice(0, 30)) console.error("move: " + p);
		if (problems.length > 30) console.error(`move: and ${problems.length - 30} more`);
		process.exitCode = 1;
	} else {
		for (const f of confirmedFaults) console.log(`KNOWN OLD FAULT: old server is missing object ${f.key} for ready file ${f.id} (confirmed by id)`);
		const suffix = confirmedFaults.length ? `; confirmed old faults: ${confirmedFaults.map((f) => f.id).join(",")}` : "";
		console.log(`Verified ${pg.apps.length} apps, ${pg.files.length} files, sequence next=${expectedNext}, and ${checkedObjects} objects (keys, size, content-type, sha256) in both directions${suffix}`);
	}
} finally {
	d1.close();
}
