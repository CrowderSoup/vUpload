#!/usr/bin/env node
// Restore a nightly export directory (common/backup/FORMAT.md: exports/latest.json, manifest and
// bounded NDJSON pieces) into an EMPTY vUpload D1 database. Verifies the whole export first,
// inserts apps/files/sequence, then reads everything back and compares every row.
// Usage: node worker/move/restore.mjs <export-root> --sqlite FILE | --d1-id ID
import { createHash } from "node:crypto";
import { readFileSync, readdirSync, statSync } from "node:fs";
import path from "node:path";
import { die, insertBatchSqls, openD1, readArgs, setAppsSequence } from "./lib.mjs";

const sha256 = (buf) => createHash("sha256").update(buf).digest("hex");
const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const isInt = (v) => typeof v === "number" && Number.isInteger(v);

function walk(root) {
	const out = [];
	const rec = (dir) => {
		for (const name of readdirSync(dir)) {
			const p = path.join(dir, name);
			const rel = path.relative(root, p).split(path.sep).join("/");
			if (statSync(p).isDirectory()) rec(p);
			else out.push(rel);
		}
	};
	rec(root);
	return out;
}

function readFiles(root) {
	const files = new Map();
	for (const rel of walk(root)) {
		files.set(rel, readFileSync(path.join(root, rel)));
	}
	return files;
}

function digestField(obj, primary, legacy, where) {
	const hasP = Object.prototype.hasOwnProperty.call(obj, primary);
	const hasL = Object.prototype.hasOwnProperty.call(obj, legacy);
	if (hasP && hasL && obj[primary] !== obj[legacy]) die(`${where}: ${primary} and legacy ${legacy} disagree`);
	const v = hasP ? obj[primary] : obj[legacy];
	if (typeof v !== "string" || !/^[0-9a-f]{64}$/.test(v)) die(`${where}: ${primary} is not lowercase sha256 hex`);
	return v;
}

function readExport(root) {
	const files = readFiles(root);
	const latestRaw = files.get("exports/latest.json");
	if (!latestRaw) die("export is missing exports/latest.json");
	let latest;
	try { latest = JSON.parse(latestRaw.toString("utf8")); } catch (e) { die("latest.json is not JSON: " + (e?.message ?? e)); }
	if (!isObj(latest)) die("latest.json must be an object");
	if (typeof latest.run !== "string" || !/^[A-Za-z0-9._-]{1,200}$/.test(latest.run) || latest.run === "." || latest.run === "..") die("latest.json has an invalid run");
	if (typeof latest.manifest !== "string" || !latest.manifest.startsWith(`exports/${latest.run}/`) || latest.manifest.split("/").some((s) => s === "" || s === "." || s === "..")) {
		die("latest.json manifest key must be under exports/<run>/");
	}
	const manifestRaw = files.get(latest.manifest);
	if (!manifestRaw) die(`manifest ${latest.manifest} is missing`);
	const msha = digestField(latest, "manifest_sha256", "sha256", "latest.json");
	if (sha256(manifestRaw) !== msha) die("manifest_sha256 does not match the manifest file");
	let manifest;
	try { manifest = JSON.parse(manifestRaw.toString("utf8")); } catch (e) { die("manifest is not JSON: " + (e?.message ?? e)); }
	if (!isObj(manifest) || manifest.version !== 2) die("manifest must be version 2");
	if (manifest.run !== latest.run) die("manifest run differs from latest.json");
	if (typeof manifest.created_at !== "string" || !manifest.created_at) die("manifest created_at is missing");
	if (!Array.isArray(manifest.tables)) die("manifest tables must be a list");
	const tables = new Map();
	let totalRows = 0;
	for (const t of manifest.tables) {
		if (!isObj(t) || typeof t.table !== "string" || !t.table || tables.has(t.table)) die("manifest has a bad or duplicate table entry");
		if (!isInt(t.rows) || t.rows < 0) die(`table ${t.table} rows must be a non-negative integer`);
		digestField(t, "row_digest", "sha256", `table ${t.table}`);
		if (!Array.isArray(t.pieces)) die(`table ${t.table} pieces must be a list`);
		if (t.rows > 0 && t.pieces.length === 0) die(`table ${t.table} has rows but no pieces`);
		const rows = [];
		let pieceRows = 0;
		const seenPieces = new Set();
		for (const p of t.pieces) {
			if (!isObj(p)) die(`table ${t.table} piece must be an object`);
			if (typeof p.key !== "string" || !p.key.startsWith(`exports/${latest.run}/`) || p.key.split("/").some((s) => s === "" || s === "." || s === "..") || seenPieces.has(p.key)) {
				die(`table ${t.table} has an invalid or duplicate piece key`);
			}
			seenPieces.add(p.key);
			if (!isInt(p.bytes) || p.bytes < 0 || !isInt(p.rows) || p.rows < 0) die(`piece ${p.key} bytes/rows are invalid`);
			const fsha = digestField(p, "file_sha256", "sha256", `piece ${p.key}`);
			const raw = files.get(p.key);
			if (!raw) die(`piece ${p.key} is missing`);
			if (raw.length !== p.bytes) die(`piece ${p.key} size differs`);
			if (sha256(raw) !== fsha) die(`piece ${p.key} file_sha256 differs`);
			const text = raw.toString("utf8");
			let n = 0;
			for (const line of text.split("\n")) {
				if (!line.trim()) continue;
				let row;
				try { row = JSON.parse(line); } catch (e) { die(`piece ${p.key} line ${n + 1} is not JSON: ${e?.message ?? e}`); }
				if (!isObj(row)) die(`piece ${p.key} line ${n + 1} is not a JSON object`);
				rows.push(row);
				n++;
			}
			if (n !== p.rows) die(`piece ${p.key} has ${n} rows, manifest says ${p.rows}`);
			pieceRows += n;
		}
		if (pieceRows !== t.rows) die(`table ${t.table} pieces total ${pieceRows}, manifest says ${t.rows}`);
		totalRows += t.rows;
		tables.set(t.table, rows);
	}
	if (manifest.rows !== undefined && (!isInt(manifest.rows) || manifest.rows !== totalRows)) die("manifest total rows mismatch");
	for (const required of ["apps", "files", "sequences"]) if (!tables.has(required)) die(`export is missing table ${required}`);
	for (const name of tables.keys()) if (!["apps", "files", "sequences"].includes(name)) die(`export has unknown table ${name}`);
	return { run: latest.run, tables };
}

const { positional, flags } = readArgs();
if (positional.length !== 1) die("usage: restore.mjs <export-root> --sqlite FILE | --d1-id ID");
const exported = readExport(path.resolve(positional[0]));
const appsIn = exported.tables.get("apps");
const filesIn = exported.tables.get("files");
const seqIn = exported.tables.get("sequences");

const appIds = new Set(), appNames = new Set(), keyHashes = new Set();
let maxAppId = 0;
const apps = [];
for (const a of appsIn) {
	if (!isInt(a.id) || a.id <= 0) die(`invalid app id ${JSON.stringify(a.id)}`);
	if (typeof a.name !== "string" || !a.name) die(`app ${a.id} has an invalid name`);
	if (typeof a.key_hash !== "string" || !/^[0-9a-f]{64}$/.test(a.key_hash)) die(`app ${a.name} key_hash is not lowercase sha256 hex`);
	if (!isInt(a.max_file_bytes) || a.max_file_bytes <= 0 || !isInt(a.max_owner_bytes) || a.max_owner_bytes <= 0) die(`app ${a.name} has invalid limits`);
	let types = a.allowed_types;
	if (typeof types === "string") { try { types = JSON.parse(types); } catch { die(`app ${a.name} allowed_types is not JSON`); } }
	if (!Array.isArray(types) || types.some((t) => typeof t !== "string")) die(`app ${a.name} allowed_types must be a list of strings`);
	if (typeof a.created_at !== "string" || !a.created_at || typeof a.key_rotated_at !== "string" || !a.key_rotated_at) die(`app ${a.name} has invalid timestamps`);
	if (appIds.has(a.id) || appNames.has(a.name) || keyHashes.has(a.key_hash)) die("export has duplicate app id, name or key hash");
	appIds.add(a.id); appNames.add(a.name); keyHashes.add(a.key_hash);
	maxAppId = Math.max(maxAppId, a.id);
	apps.push({ ...a, allowed_types: types });
}

const fileIds = new Set();
const files = [];
for (const f of filesIn) {
	if (typeof f.id !== "string" || !f.id) die("file id is missing");
	if (!isInt(f.app_id) || !appIds.has(f.app_id)) die(`file ${f.id} references missing app ${f.app_id}`);
	if (typeof f.owner !== "string" || !f.owner) die(`file ${f.id} has an invalid owner`);
	if (typeof f.filename !== "string" || !f.filename) die(`file ${f.id} has an invalid filename`);
	if (typeof f.content_type !== "string" || !f.content_type) die(`file ${f.id} has an invalid content type`);
	if (!isInt(f.size) || f.size < 0) die(`file ${f.id} has an invalid size`);
	if (f.status !== "pending" && f.status !== "ready") die(`file ${f.id} has an invalid status`);
	if (typeof f.created_at !== "string" || !f.created_at) die(`file ${f.id} has an invalid created_at`);
	if (f.completed_at !== null && (typeof f.completed_at !== "string" || !f.completed_at)) die(`file ${f.id} has an invalid completed_at`);
	if (fileIds.has(f.id)) die(`duplicate file id ${f.id}`);
	fileIds.add(f.id);
	files.push({ ...f });
}

if (seqIn.length !== 1) die("export must have exactly one apps_id_seq row");
const seq = seqIn[0];
if (seq.name !== "apps_id_seq" || !isInt(seq.last_value) || seq.last_value < 1) die("export has an invalid apps_id_seq row");
let isCalled = seq.is_called;
if (isCalled === 0 || isCalled === 1) isCalled = isCalled === 1;
if (typeof isCalled !== "boolean") die("apps_id_seq is_called must be a boolean");
const expectedSeq = seq.last_value - (isCalled ? 0 : 1);
if (expectedSeq < maxAppId) die(`apps_id_seq next value ${expectedSeq + 1} is lower than max app id ${maxAppId}; refusing`);

const d1 = await openD1(flags);
try {
	const counts = {
		apps: Number(d1.query("SELECT COUNT(*) AS n FROM apps")[0].n),
		files: Number(d1.query("SELECT COUNT(*) AS n FROM files")[0].n),
		guard: Number(d1.query("SELECT COUNT(*) AS n FROM move_guard")[0].n),
	};
	if (counts.apps !== 0 || counts.files !== 0 || counts.guard !== 0) die("target database is not empty (apps/files/move_guard have rows); refusing to restore over it");
	const appRows = apps.map((a) => [a.id, a.name, a.key_hash, a.max_file_bytes, a.max_owner_bytes, JSON.stringify(a.allowed_types), a.created_at, a.key_rotated_at]);
	const fileRows = files.map((f) => [f.id, f.app_id, f.owner, f.filename, f.content_type, f.size, f.status, f.created_at, f.completed_at]);
	function readD1() {
		const gotApps = d1.query("SELECT id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at FROM apps ORDER BY id").map((a) => ({
			id: Number(a.id), name: a.name, key_hash: a.key_hash, max_file_bytes: Number(a.max_file_bytes),
			max_owner_bytes: Number(a.max_owner_bytes), allowed_types: typeof a.allowed_types === "string" ? JSON.parse(a.allowed_types) : a.allowed_types,
			created_at: a.created_at, key_rotated_at: a.key_rotated_at,
		}));
		const gotFiles = d1.query("SELECT id, app_id, owner, filename, content_type, size, status, created_at, completed_at FROM files ORDER BY created_at, id").map((f) => ({
			id: f.id, app_id: Number(f.app_id), owner: f.owner, filename: f.filename, content_type: f.content_type,
			size: Number(f.size), status: f.status, created_at: f.created_at, completed_at: f.completed_at ?? null,
		}));
		const seqRows = d1.query("SELECT seq FROM sqlite_sequence WHERE name = 'apps'");
		return { apps: gotApps, files: gotFiles, seq: seqRows.length ? Number(seqRows[0].seq) : null };
	}
	function verify() {
		const got = readD1();
		const problems = [];
		const sortedApps = [...apps].sort((a, b) => a.id - b.id);
		if (JSON.stringify(got.apps) !== JSON.stringify(sortedApps)) {
			for (let i = 0; i < Math.max(got.apps.length, sortedApps.length); i++) {
				if (JSON.stringify(got.apps[i]) !== JSON.stringify(sortedApps[i])) { problems.push(`app row ${i + 1} differs: ${JSON.stringify(got.apps[i])} vs ${JSON.stringify(sortedApps[i])}`); break; }
			}
		}
		const sortedFiles = [...files].sort((a, b) => (a.created_at < b.created_at ? -1 : a.created_at > b.created_at ? 1 : a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
		if (JSON.stringify(got.files) !== JSON.stringify(sortedFiles)) {
			for (let i = 0; i < Math.max(got.files.length, sortedFiles.length); i++) {
				if (JSON.stringify(got.files[i]) !== JSON.stringify(sortedFiles[i])) { problems.push(`file row ${i + 1} differs`); break; }
			}
		}
		if (got.seq === null) { if (expectedSeq !== 0) problems.push("apps sequence is missing"); }
		else if (got.seq !== expectedSeq) problems.push(`apps sequence is ${got.seq}, expected ${expectedSeq}`);
		if (problems.length) throw new Error(problems.slice(0, 10).join("; "));
		return got;
	}
	try {
		d1.transaction(() => {
			for (const sql of insertBatchSqls("apps", ["id", "name", "key_hash", "max_file_bytes", "max_owner_bytes", "allowed_types", "created_at", "key_rotated_at"], appRows)) d1.exec(sql);
			for (const sql of insertBatchSqls("files", ["id", "app_id", "owner", "filename", "content_type", "size", "status", "created_at", "completed_at"], fileRows)) d1.exec(sql);
			setAppsSequence(d1, expectedSeq);
			verify();
		});
		const got = verify();
		console.log(`Restored and verified export ${exported.run} into empty database: ${got.apps.length} apps, ${got.files.length} files; apps_id_seq last_value=${seq.last_value} is_called=${isCalled} (D1 seq=${got.seq}, next id=${got.seq === null ? 1 : got.seq + 1})`);
	} finally {
		d1.close();
	}
} catch (e) {
	try { d1.close(); } catch {}
	die(e?.message ?? String(e));
}
