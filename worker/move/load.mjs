#!/usr/bin/env node
// Load a Postgres export into D1 in repeatable batches, then verify every row and the apps sequence.
// Usage: node worker/move/load.mjs <export.json> --sqlite <file> | --d1-id <id>
import { readFileSync } from "node:fs";
import { die, insertBatchSqls, openD1, readArgs, refuseIfOpened, setAppsSequence, sqlQuote } from "./lib.mjs";

const { positional, flags } = readArgs();
if (positional.length !== 1) die("usage: load.mjs <export.json> [--sqlite FILE | --d1-id ID]");
const data = JSON.parse(readFileSync(positional[0], "utf8"));
const tsRe = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$/;
function bad(msg) { die(msg); }
if (data.version !== 1 || !Array.isArray(data.apps) || !Array.isArray(data.files)) bad("export must be version 1 with apps and files arrays");
const seq = data.sequence;
if (!seq || seq.name !== "apps_id_seq" || !Number.isInteger(seq.last_value) || typeof seq.is_called !== "boolean") bad("export is missing the apps_id_seq sequence state");
const expectedSeq = seq.last_value - (seq.is_called ? 0 : 1);
if (expectedSeq < 0) bad("apps_id_seq state is invalid");
const appIds = new Set(), appNames = new Set(), keyHashes = new Set(), appNameById = new Map();
let maxAppId = 0;
for (const a of data.apps) {
	if (!Number.isInteger(a.id) || a.id <= 0 || !a.name || !/^[a-z][a-z0-9-]{1,30}$/.test(a.name)) bad(`invalid app row ${JSON.stringify(a)}`);
	if (!/^[0-9a-f]{64}$/.test(a.key_hash || "")) bad(`app ${a.name} key_hash is not lowercase sha256 hex`);
	if (!Number.isInteger(a.max_file_bytes) || a.max_file_bytes <= 0 || !Number.isInteger(a.max_owner_bytes) || a.max_owner_bytes <= 0) bad(`app ${a.name} has invalid limits`);
	if (!Array.isArray(a.allowed_types) || a.allowed_types.length === 0) bad(`app ${a.name} has no allowed types`);
	if (!tsRe.test(a.created_at) || !tsRe.test(a.key_rotated_at)) bad(`app ${a.name} timestamps must include microseconds UTC`);
	if (appIds.has(a.id) || appNames.has(a.name) || keyHashes.has(a.key_hash)) bad("export has duplicate app id, name or key hash");
	appIds.add(a.id); appNames.add(a.name); keyHashes.add(a.key_hash); appNameById.set(a.id, a.name);
	maxAppId = Math.max(maxAppId, a.id);
}
const fileIds = new Set();
for (const f of data.files) {
	if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(f.id || "")) bad(`file ${f.id} is not a lowercase uuid`);
	if (!appIds.has(f.app_id)) bad(`file ${f.id} references missing app ${f.app_id}`);
	if (appNameById.get(f.app_id) !== f.app_name) bad(`file ${f.id} app_name does not match app ${f.app_id}`)
	if (!Number.isInteger(f.size) || f.size < 0) bad(`file ${f.id} has invalid size`);
	if (f.status !== "pending" && f.status !== "ready") bad(`file ${f.id} has invalid status`);
	if (!tsRe.test(f.created_at) || (f.completed_at !== null && !tsRe.test(f.completed_at))) bad(`file ${f.id} timestamps must include microseconds UTC`);
	if (f.status === "ready" && f.completed_at === null) bad(`ready file ${f.id} has no completed_at`);
	if (fileIds.has(f.id)) bad(`duplicate file id ${f.id}`);
	fileIds.add(f.id);
}
if (expectedSeq < maxAppId) bad(`apps sequence next value ${expectedSeq + 1} is lower than max app id ${maxAppId}; refusing`);

const d1 = await openD1(flags);
refuseIfOpened(d1);
const normalize = (v) => (typeof v === "string" ? JSON.parse(v) : v);
function readD1() {
	const apps = d1.query("SELECT id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at FROM apps ORDER BY id").map((r) => ({
		id: Number(r.id), name: r.name, key_hash: r.key_hash, max_file_bytes: Number(r.max_file_bytes),
		max_owner_bytes: Number(r.max_owner_bytes), allowed_types: normalize(r.allowed_types),
		created_at: r.created_at, key_rotated_at: r.key_rotated_at,
	}));
	const files = d1.query("SELECT id, app_id, app_name, owner, filename, content_type, size, status, created_at, completed_at FROM (SELECT f.id, f.app_id, a.name AS app_name, f.owner, f.filename, f.content_type, f.size, f.status, f.created_at, f.completed_at FROM files f JOIN apps a ON a.id = f.app_id) ORDER BY created_at, id").map((r) => ({
		id: r.id, app_id: Number(r.app_id), app_name: r.app_name, owner: r.owner, filename: r.filename,
		content_type: r.content_type, size: Number(r.size), status: r.status, created_at: r.created_at,
		completed_at: r.completed_at ?? null,
	}));
	const seqRows = d1.query("SELECT seq FROM sqlite_sequence WHERE name = 'apps'");
	return { apps, files, seq: seqRows.length ? Number(seqRows[0].seq) : null };
}
function verify(expected) {
	const got = readD1();
	const problems = [];
	const byId = (arr) => new Map(arr.map((r) => [String(r.id), r]));
	const ag = byId(got.apps), ae = byId(expected.apps);
	for (const [id, row] of ae) {
		const g = ag.get(id);
		if (!g) { problems.push(`D1 missing app ${id}`); continue; }
		for (const k of Object.keys(row)) {
			if (k === "allowed_types") {
				if (JSON.stringify(g[k]) !== JSON.stringify(row[k])) problems.push(`app ${id} ${k} differs`);
			} else if (g[k] !== row[k]) problems.push(`app ${id} ${k} is ${JSON.stringify(g[k])}, expected ${JSON.stringify(row[k])}`);
		}
	}
	for (const id of ag.keys()) if (!ae.has(id)) problems.push(`D1 has extra app ${id}`);
	const fg = byId(got.files), fe = byId(expected.files);
	for (const [id, row] of fe) {
		const g = fg.get(id);
		if (!g) { problems.push(`D1 missing file ${id}`); continue; }
		for (const k of Object.keys(row)) {
			const a = g[k], b = row[k];
			if (a !== b) problems.push(`file ${id} ${k} is ${JSON.stringify(a)}, expected ${JSON.stringify(b)}`);
		}
	}
	for (const id of fg.keys()) if (!fe.has(id)) problems.push(`D1 has extra file ${id}`);
	if (got.seq === null) { if (expectedSeq !== 0) problems.push("apps sequence is missing from D1"); }
	else if (got.seq < expectedSeq) problems.push(`apps sequence is lower than expected: ${got.seq} < ${expectedSeq}`);
	else if (got.seq !== expectedSeq) problems.push(`apps sequence is ${got.seq}, expected ${expectedSeq}`);
	if (problems.length) throw new Error(problems.slice(0, 20).join("; ") + (problems.length > 20 ? `; and ${problems.length - 20} more` : ""));
	return got;
}
const appRows = data.apps.map((a) => [a.id, a.name, a.key_hash, a.max_file_bytes, a.max_owner_bytes, JSON.stringify(a.allowed_types), a.created_at, a.key_rotated_at]);
const fileRows = data.files.map((f) => [f.id, f.app_id, f.owner, f.filename, f.content_type, f.size, f.status, f.created_at, f.completed_at]);
const baseline = {
	apps: data.apps.map((a) => ({
		id: a.id, name: a.name, key_hash: a.key_hash, max_file_bytes: a.max_file_bytes,
		max_owner_bytes: a.max_owner_bytes, allowed_types: a.allowed_types,
		created_at: a.created_at, key_rotated_at: a.key_rotated_at,
	})),
	files: data.files.map((f) => ({
		id: f.id, app_id: f.app_id, app_name: f.app_name, owner: f.owner, filename: f.filename,
		content_type: f.content_type, size: f.size, status: f.status,
		created_at: f.created_at, completed_at: f.completed_at,
	})),
};
try {
	d1.transaction(() => {
		d1.exec("DELETE FROM files");
		d1.exec("DELETE FROM apps");
		for (const sql of insertBatchSqls("apps", ["id", "name", "key_hash", "max_file_bytes", "max_owner_bytes", "allowed_types", "created_at", "key_rotated_at"], appRows)) d1.exec(sql);
		for (const sql of insertBatchSqls("files", ["id", "app_id", "owner", "filename", "content_type", "size", "status", "created_at", "completed_at"], fileRows)) d1.exec(sql);
		setAppsSequence(d1, expectedSeq);
		verify(data);
		d1.exec("DELETE FROM move_back_baseline");
		d1.exec(`INSERT INTO move_back_baseline (id, snapshot) VALUES (1, ${sqlQuote(JSON.stringify(baseline))})`);
	});
	const got = verify(data);
	console.log(`Loaded and verified ${got.apps.length} apps and ${got.files.length} files; apps_id_seq last_value=${seq.last_value} is_called=${seq.is_called} (D1 seq=${got.seq}, next id=${got.seq + 1})`);
} finally {
	d1.close();
}
