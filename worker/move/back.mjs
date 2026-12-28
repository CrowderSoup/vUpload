#!/usr/bin/env node
// The way back after opening: bring files added or deleted since opening to the old Postgres
// and Spaces. Dry run by default; --apply copies new objects first, then changes old Postgres rows.
// Never deletes or overwrites an old Spaces object. Verifies rows and objects afterwards.
// Usage: [DATABASE_URL SPACES_* R2_*] node worker/move/back.mjs --sqlite FILE | --d1-id ID [--dry-run | --apply]
// Give the same --confirm-old-missing ids as open.mjs got: files the old server had lost before the move.
import { confirmedOldMissing, die, openD1, psql, readArgs, readExport, requireClosed, sha256Hex, sourceStore, targetStore, together, sqlQuote } from "./lib.mjs";

const { positional, flags } = readArgs();
if (positional.length) die("usage: back.mjs --sqlite FILE | --d1-id ID [--dry-run | --apply]");
if (flags.apply && flags["dry-run"]) die("use --apply or --dry-run, not both");
const apply = flags.apply === true;
const oldMissing = confirmedOldMissing();
const d1 = await openD1(flags);
requireClosed(d1);
const oldStore = sourceStore();
const newStore = targetStore();

function rowsOf(d1AppList, d1FileList) {
	return { apps: new Map(d1AppList.map((a) => [a.id, a])), files: new Map(d1FileList.map((f) => [f.id, f])) };
}
function d1State() {
	const apps = d1.query("SELECT id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at FROM apps ORDER BY id").map((r) => ({
		id: Number(r.id), name: r.name, key_hash: r.key_hash, max_file_bytes: Number(r.max_file_bytes),
		max_owner_bytes: Number(r.max_owner_bytes), allowed_types: JSON.parse(r.allowed_types),
		created_at: r.created_at, key_rotated_at: r.key_rotated_at,
	}));
	const files = d1.query("SELECT f.id, f.app_id, a.name AS app_name, f.owner, f.filename, f.content_type, f.size, f.status, f.created_at, f.completed_at FROM files f JOIN apps a ON a.id = f.app_id ORDER BY f.created_at, f.id").map((r) => ({
		id: r.id, app_id: Number(r.app_id), app_name: r.app_name, owner: r.owner, filename: r.filename,
		content_type: r.content_type, size: Number(r.size), status: r.status, created_at: r.created_at,
		completed_at: r.completed_at ?? null,
	}));
	return { apps: new Map(apps.map((a) => [a.id, a])), files: new Map(files.map((f) => [f.id, f])) };
}
function validatePg(pg) {
	if (!pg || pg.version !== 1 || !Array.isArray(pg.apps) || !Array.isArray(pg.files)) die("old Postgres export has an unexpected shape; refusing to go back");
}
const FILE_FIELDS = ["id", "app_id", "owner", "filename", "content_type", "size", "status", "created_at", "completed_at"];
const sameFile = (a, b) => FILE_FIELDS.every((k) => a[k] === b[k]);
const APP_FIELDS = ["id", "name", "key_hash", "max_file_bytes", "max_owner_bytes", "allowed_types", "created_at", "key_rotated_at"];
const sameApp = (a, b) => sameAppJson(a, b);
function sameAppJson(a, b) { return APP_FIELDS.every((k) => JSON.stringify(a[k]) === JSON.stringify(b[k])); }

function readBaseline() {
	let rows;
	try {
		rows = d1.query("SELECT snapshot FROM move_back_baseline WHERE id = 1 LIMIT 1");
	} catch (e) {
		die("cannot read move_back_baseline (apply the Worker's migrations before going back): " + (e?.message ?? e));
	}
	if (rows.length !== 1) die("no move snapshot baseline in D1; refusing to go back without one");
	let snap;
	try { snap = JSON.parse(rows[0].snapshot); } catch (e) { die("move snapshot baseline is not JSON; refusing"); }
	if (!snap || !Array.isArray(snap.apps) || !Array.isArray(snap.files)) die("move snapshot baseline has an unexpected shape; refusing");
	return snap;
}

function baselineRecord(state) {
	const pick = (row, fields) => {
		const out = {};
		for (const k of fields) out[k] = row[k];
		return out;
	};
	const apps = [...state.apps.values()].sort((a, b) => a.id - b.id).map((a) => pick(a, APP_FIELDS));
	const files = [...state.files.values()].sort((x, y) => {
		if (x.created_at !== y.created_at) return x.created_at < y.created_at ? -1 : 1;
		return x.id < y.id ? -1 : x.id > y.id ? 1 : 0;
	}).map((f) => ({ ...pick(f, FILE_FIELDS), app_name: f.app_name }));
	return { apps, files };
}

function oldSideConflicts(pg, pgApps, pgFiles) {
	const base = readBaseline();
	const baseApps = new Map(base.apps.map((a) => [a.id, a]));
	const baseFiles = new Map(base.files.map((f) => [f.id, f]));
	const conflicts = [];
	pg.apps.forEach((a, idx) => {
		const b = baseApps.get(a.id);
		if (!b || !sameApp(b, a)) conflicts.push(["apps", idx + 1]);
	});
	base.apps.forEach((b, idx) => {
		if (!pgApps.has(b.id)) conflicts.push(["apps", idx + 1]);
	});
	pg.files.forEach((f, idx) => {
		const b = baseFiles.get(f.id);
		if (!b || !sameFile(b, f)) conflicts.push(["files", idx + 1]);
	});
	base.files.forEach((b, idx) => {
		if (!pgFiles.has(b.id)) conflicts.push(["files", idx + 1]);
	});
	return conflicts;
}

function stateSignature(apps, files, refs) {
	const a = [...apps.values()].sort((x, y) => x.id - y.id);
	const f = [...files.values()].sort((x, y) => (x.id < y.id ? -1 : x.id > y.id ? 1 : 0));
	const e = Object.keys(refs).sort().map((key) => {
		const o = refs[key];
		return { key, size: o ? Number(o.size) : null, etag: o ? String(o.etag ?? "") : "" };
	});
	return JSON.stringify({ apps: a, files: f, objects: e });
}

// Objects the database names, not an R2 bucket listing: an object written after closing that no
// apps/files row names (or a leftover upload object) never matters to the copy back.
async function referencedObjectState(cur) {
	const refs = {};
	await together(cur.files.values(), async (f) => {
		const name = cur.apps.get(f.app_id)?.name;
		if (!name) return;
		const key = `${name}/${f.id}`;
		const h = await newStore.head(key);
		refs[key] = h ? { size: Number(h.size), etag: String(h.etag ?? "") } : null;
	});
	return refs;
}

async function plan() {
	const pg = readExport(); validatePg(pg);
	const pgApps = new Map(pg.apps.map((a) => [a.id, a]));
	const pgFiles = new Map(pg.files.map((f) => [f.id, f]));
	const oldConflicts = oldSideConflicts(pg, pgApps, pgFiles);
	if (oldConflicts.length) {
		for (const [table, row] of oldConflicts) console.error(`CONFLICT ${table} row ${row}`);
		die("old vUpload database changed since the move snapshot or last way back; nothing written");
	}
	const cur = d1State();
	const appsAdded = [], appsChanged = [];
	for (const a of cur.apps.values()) {
		const old = pgApps.get(a.id);
		if (old) {
			// A new key, limit or type since opening goes back too. The name is in every object's key, and no command changes it.
			if (old.name !== a.name) die(`app ${a.id} is ${old.name} in old Postgres and ${a.name} in new D1; refusing`);
			if (!sameApp(old, a)) appsChanged.push(a);
		} else {
			if ([...pgApps.values()].some((x) => x.name === a.name)) die(`app name ${a.name} already exists in old Postgres with another id; refusing`);
			appsAdded.push(a);
		}
	}
	const knownAppIds = new Set([...pgApps.keys(), ...appsAdded.map((a) => a.id)]);
	const appName = new Map(cur.apps.values().map((a) => [a.id, a.name]));
	const added = [], changed = [], deleted = [];
	for (const f of cur.files.values()) {
		if (!knownAppIds.has(f.app_id)) die(`file ${f.id} is for app ${f.app_id}, which is missing from old Postgres; refusing`);
		const old = pgFiles.get(f.id);
		if (!old) added.push(f);
		else if (!sameFile(old, f)) changed.push({ old, cur: f });
	}
	for (const old of pgFiles.values()) if (!cur.files.has(old.id)) deleted.push(old);

	const oldEntries = await oldStore.list();
	const oldKeys = new Set(oldEntries.map((e) => e.key));
	const refs = await referencedObjectState(cur);
	const planSignature = stateSignature(cur.apps, cur.files, refs);
	const objectsToCopy = [];
	await together(cur.files.values(), async (f) => {
		const name = appName.get(f.app_id);
		const key = `${name}/${f.id}`;
		const inNew = Boolean(refs[key]), inOld = oldKeys.has(key);
		if (f.status === "ready" && !inNew) {
			// Only a file that neither side has, and that a person confirmed by id.
			if (inOld || !oldMissing.has(f.id)) die(`ready file ${f.id} has no object ${key} in R2; refusing to go back${inOld ? "" : ` (if the old server had lost it before the move: --confirm-old-missing ${f.id})`}`);
			console.log(`KNOWN OLD FAULT: neither side has object ${key} for ready file ${f.id} (confirmed by id)`);
		}
		if (!inNew) return;
		const [n, o] = await Promise.all([newStore.get(key), inOld ? oldStore.get(key) : null]);
		if (!n) die(`object ${key} disappeared from R2 while planning`);
		if (inOld) {
			if (!o || o.bytes.length !== n.bytes.length || o.contentType !== n.contentType || sha256Hex(o.bytes) !== sha256Hex(n.bytes)) {
				die(`old Spaces object ${key} already exists with different bytes/type; refusing to overwrite it`);
			}
		} else {
			objectsToCopy.push({ key, id: f.id, size: n.bytes.length });
		}
	});
	return { pg, pgApps, pgFiles, cur, appsAdded, appsChanged, added, changed, deleted, oldKeys, objectsToCopy, planSignature };
}

const p = await plan();
const summary = `add ${p.added.length} files, update ${p.changed.length}, delete ${p.deleted.length} old Postgres rows, copy ${p.objectsToCopy.length} objects to Spaces${p.appsAdded.length ? `, add ${p.appsAdded.length} apps` : ""}${p.appsChanged.length ? `, update ${p.appsChanged.length} apps` : ""}`;
if (!apply) {
	console.log(`Back dry run: would ${summary}; old Spaces objects are never deleted or overwritten; no changes made.`);
	for (const a of p.appsAdded) console.log(`PLAN add app ${a.id} ${a.name}`);
	for (const a of p.appsChanged) console.log(`PLAN update app ${a.id} ${a.name}: ${APP_FIELDS.filter((k) => JSON.stringify(p.pgApps.get(a.id)[k]) !== JSON.stringify(a[k])).join(", ")}`);
	for (const f of p.added) console.log(`PLAN add file ${f.id} ${f.app_name}/${f.id}`);
	for (const c of p.changed) console.log(`PLAN update file ${c.cur.id}`);
	for (const d of p.deleted) console.log(`PLAN delete old Postgres row ${d.id} (old Spaces object kept)`);
	for (const o of p.objectsToCopy) console.log(`PLAN copy object ${o.key}`);
	d1.close();
	process.exit(0);
}

// Apply objects first: never overwrite/delete an old Spaces object.
await together(p.objectsToCopy, async (o) => {
	const n = await newStore.get(o.key);
	if (!n) die(`object ${o.key} disappeared from R2 during apply`);
	const existing = await oldStore.head(o.key);
	if (existing) {
		const oldObj = await oldStore.get(o.key);
		if (!oldObj || sha256Hex(oldObj.bytes) !== sha256Hex(n.bytes) || oldObj.contentType !== n.contentType) {
			die(`old Spaces object ${o.key} appeared with different bytes/type; refusing to overwrite it`);
		}
		return;
	}
	await oldStore.put(o.key, n.bytes, n.contentType);
});

// An upload or row change that arrived after planning (an old presigned PUT can still land even
// while the API is closed) must not be missed: recheck before changing old Postgres.
{
	const curNow = d1State();
	const refsNow = await referencedObjectState(curNow);
	if (stateSignature(curNow.apps, curNow.files, refsNow) !== p.planSignature) {
		d1.close();
		die("new vUpload state changed after planning (a late upload arrived); no old Postgres rows were changed; run back again");
	}
}

// Apply old Postgres changes in one transaction (old objects are untouched).
const stmts = [];
for (const a of p.appsAdded) {
	stmts.push(`INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (${a.id}, ${sqlQuote(a.name)}, decode(${sqlQuote(a.key_hash)}, 'hex'), ${a.max_file_bytes}, ${a.max_owner_bytes}, ARRAY[${a.allowed_types.map(sqlQuote).join(",")}]::text[], ${sqlQuote(a.created_at)}, ${sqlQuote(a.key_rotated_at)}) ON CONFLICT (id) DO NOTHING`);
}
for (const a of p.appsChanged) {
	stmts.push(`UPDATE apps SET key_hash = decode(${sqlQuote(a.key_hash)}, 'hex'), max_file_bytes = ${a.max_file_bytes}, max_owner_bytes = ${a.max_owner_bytes}, allowed_types = ARRAY[${a.allowed_types.map(sqlQuote).join(",")}]::text[], created_at = ${sqlQuote(a.created_at)}, key_rotated_at = ${sqlQuote(a.key_rotated_at)} WHERE id = ${a.id}`);
}
for (const f of p.added) {
	stmts.push(`INSERT INTO files (id, app_id, owner, filename, content_type, size, status, created_at, completed_at) VALUES (${sqlQuote(f.id)}::uuid, ${f.app_id}, ${sqlQuote(f.owner)}, ${sqlQuote(f.filename)}, ${sqlQuote(f.content_type)}, ${f.size}, ${sqlQuote(f.status)}, ${sqlQuote(f.created_at)}, ${f.completed_at === null ? "NULL" : sqlQuote(f.completed_at)}) ON CONFLICT (id) DO NOTHING`);
}
for (const c of p.changed) {
	const f = c.cur;
	stmts.push(`UPDATE files SET app_id = ${f.app_id}, owner = ${sqlQuote(f.owner)}, filename = ${sqlQuote(f.filename)}, content_type = ${sqlQuote(f.content_type)}, size = ${f.size}, status = ${sqlQuote(f.status)}, created_at = ${sqlQuote(f.created_at)}, completed_at = ${f.completed_at === null ? "NULL" : sqlQuote(f.completed_at)} WHERE id = ${sqlQuote(f.id)}::uuid`);
}
for (const d of p.deleted) stmts.push(`DELETE FROM files WHERE id = ${sqlQuote(d.id)}::uuid`);
if (p.appsAdded.length) stmts.push(`SELECT setval('apps_id_seq', GREATEST((SELECT last_value FROM apps_id_seq), (SELECT COALESCE(MAX(id), 0) FROM apps)), true)`);
if (stmts.length) psql(`BEGIN;\n${stmts.join(";\n")};\nCOMMIT;`);

// Verify afterwards: old Postgres rows match new D1; every R2 object is in Spaces identically;
// every old Spaces object that existed before apply is still there.
const pg2 = readExport(); validatePg(pg2);
const pgApps2 = new Map(pg2.apps.map((a) => [a.id, a]));
const pgFiles2 = new Map(pg2.files.map((f) => [f.id, f]));
const cur2 = d1State();
const problems = [];
for (const a of cur2.apps.values()) {
	const old = pgApps2.get(a.id);
	if (!old || !sameApp(old, a)) problems.push(`old Postgres app ${a.id} does not match new D1`);
}
if (pgFiles2.size !== cur2.files.size) problems.push(`old Postgres has ${pgFiles2.size} files, new D1 has ${cur2.files.size}`);
for (const f of cur2.files.values()) {
	const old = pgFiles2.get(f.id);
	if (!old) { problems.push(`old Postgres missing file ${f.id}`); continue; }
	if (!sameFile(old, f)) problems.push(`old Postgres file ${f.id} differs from new D1`);
}
for (const id of pgFiles2.keys()) if (!cur2.files.has(id)) problems.push(`old Postgres has extra file ${id}`);
const oldAfter = new Set((await oldStore.list()).map((e) => e.key));
for (const k of p.oldKeys) if (!oldAfter.has(k)) problems.push(`old Spaces object ${k} disappeared`);
let checked = 0;
const checkedKeys = new Set();
await together(cur2.files.values(), async (f) => {
	const key = `${f.app_name}/${f.id}`;
	if (checkedKeys.has(key)) return;
	checkedKeys.add(key);
	const [n, o] = await Promise.all([newStore.get(key), oldAfter.has(key) ? oldStore.get(key) : null]);
	if (!n) {
		if (f.status === "ready" && !oldMissing.has(f.id)) problems.push(`ready file ${f.id} has no object ${key} in R2 during verification`);
		return;
	}
	if (!oldAfter.has(key)) { problems.push(`old Spaces missing object ${key}`); return; }
	if (!o) { problems.push(`object ${key} disappeared during verification`); return; }
	if (o.bytes.length !== n.bytes.length) problems.push(`object ${key} size differs`);
	if (o.contentType !== n.contentType) problems.push(`object ${key} type differs`);
	if (sha256Hex(o.bytes) !== sha256Hex(n.bytes)) problems.push(`object ${key} sha256 differs`);
	checked++;
});
await together([...cur2.files.values()].filter((f) => f.status === "ready"), async (f) => {
	const key = `${f.app_name}/${f.id}`;
	const h = await oldStore.head(key);
	if (!h && !oldMissing.has(f.id)) problems.push(`old Spaces missing ready file object ${key}`);
});
if (problems.length) {
	for (const x of problems.slice(0, 30)) console.error("move: " + x);
	if (problems.length > 30) console.error(`move: and ${problems.length - 30} more`);
	d1.close();
	process.exit(1);
}
const baselineNow = baselineRecord(cur2);
try {
	d1.transaction(() => {
		d1.exec("DELETE FROM move_back_baseline");
		d1.exec(`INSERT INTO move_back_baseline (id, snapshot) VALUES (1, ${sqlQuote(JSON.stringify(baselineNow))})`);
	});
} catch (e) {
	d1.close();
	die("old vUpload rows were updated, but the D1 move snapshot baseline could not be renewed: " + (e?.message ?? e));
}
console.log(`Back applied: ${summary}; verified ${pg2.files.length} files in old Postgres, ${checked} R2 objects in Spaces, ${p.oldKeys.size} old Spaces objects kept.`);
d1.close();
