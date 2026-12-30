#!/usr/bin/env node
// vUpload admin commands from the laptop, replacing cmd/vupload/main.go apps list|create|update|rotate-key.
// Uses Cloudflare's cf d1 query with VUPLOAD_D1_ID (your `cf auth login`), or --sqlite <file> locally.
// Keeps the same options, checks, output and exit codes as the Go command. The raw key is shown once
// on stdout and only its sha256 hash is stored; it is never logged.
import { createHash, randomBytes } from "node:crypto";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";

function parseCfD1Output(raw) {
	if (typeof raw !== "string" || raw.trim() === "") {
		throw new Error("cf d1 query returned no output (refusing to treat it as no rows)");
	}
	let out;
	try {
		out = JSON.parse(raw);
	} catch (e) {
		throw new Error("cf d1 query output is not one JSON document: " + (e?.message ?? e));
	}
	if (!Array.isArray(out) || out.length !== 1) {
		throw new Error("cf d1 query output has an unexpected shape (expected one result item)");
	}
	const item = out[0];
	if (!item || typeof item !== "object" || Array.isArray(item)) {
		throw new Error("cf d1 query output result item is not an object");
	}
	if (item.success !== true) {
		throw new Error("cf d1 query result was not successful");
	}
	if (!Array.isArray(item.results)) {
		throw new Error("cf d1 query output has no results array");
	}
	for (const row of item.results) {
		if (!row || typeof row !== "object" || Array.isArray(row)) {
			throw new Error("cf d1 query output row is not an object");
		}
	}
	return item.results;
}

const KNOWN = ["image/jpeg", "image/png", "image/webp", "image/gif", "image/heic", "image/heif", "application/pdf",
	"text/plain", "text/markdown", "text/csv",
	"application/vnd.openxmlformats-officedocument.wordprocessingml.document",
	"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
	"application/vnd.openxmlformats-officedocument.presentationml.presentation",
	"application/vnd.oasis.opendocument.text", "application/vnd.oasis.opendocument.spreadsheet",
	"application/vnd.oasis.opendocument.presentation"];
const PRESETS = { vtodo: KNOWN };

function fail(msg) { console.error("vupload: " + msg); process.exit(1); }
const sq = (v) => "'" + String(v).replaceAll("'", "''") + "'";

function normalizeType(t) {
	const semi = t.indexOf(";");
	if (semi >= 0) t = t.slice(0, semi);
	return t.trim().toLowerCase();
}

let localDb = null;
function extractSqlite(argv) {
	const idx = argv.indexOf("--sqlite");
	if (idx < 0) return process.env.VUPLOAD_D1_SQLITE || null;
	if (idx + 1 >= argv.length) fail("--sqlite needs a file");
	const file = argv[idx + 1];
	argv.splice(idx, 2);
	return file;
}
async function connect(sqlite) {
	if (sqlite) {
		// Suppress node:sqlite's experimental warning; it is not part of the command output.
		const emit = process.emitWarning;
		process.emitWarning = () => {};
		const { DatabaseSync } = await import("node:sqlite");
		process.emitWarning = emit;
		localDb = new DatabaseSync(sqlite, { timeout: 10000 });
		return {
			query(sql) { return localDb.prepare(sql).all(); },
			exec(sql) { localDb.exec(sql); },
		};
	}
	const id = process.env.VUPLOAD_D1_ID;
	if (!id) fail("set VUPLOAD_D1_ID (remote D1 id) or pass --sqlite FILE");
	const run = (sql) => {
		const r = spawnSync("npx", ["--no-install", "cf", "d1", "query", id, "--sql", sql], { encoding: "utf8", maxBuffer: 1 << 28 });
		if (r.error) fail("cf d1 query failed: " + r.error.message);
		if (r.status !== 0) fail((r.stderr || r.stdout || "").trim() || `cf d1 query exited ${r.status}`);
		try {
			return parseCfD1Output(r.stdout);
		} catch (e) {
			fail("cf d1 query failed: " + (e?.message ?? e));
		}
	};
	return { query: run, exec(sql) { run(sql); } };
}

const UNITS = [["GiB", 1n << 30n], ["MiB", 1n << 20n], ["KiB", 1n << 10n], ["GB", 1n << 30n], ["MB", 1n << 20n], ["KB", 1n << 10n], ["B", 1n]];

function parseBytes(input) {
	const s = String(input).trim();
	for (const [suffix, mult] of UNITS) {
		if (s.endsWith(suffix)) {
			const num = s.slice(0, -suffix.length).trim();
			if (!/^[+-]?\d+$/.test(num)) fail(`invalid size ${JSON.stringify(s)}`);
			const n = BigInt(num);
			if (n <= 0n) fail(`invalid size ${JSON.stringify(s)}`);
			return Number(n * mult);
		}
	}
	if (!/^[+-]?\d+$/.test(s)) fail(`invalid size ${JSON.stringify(s)}`);
	const n = BigInt(s);
	if (n <= 0n) fail(`invalid size ${JSON.stringify(s)}`);
	return Number(n);
}

function formatBytes(n) {
	for (const [suffix, unit] of UNITS.slice(0, 3)) {
		if (BigInt(n) >= unit && BigInt(n) % unit === 0n) return `${BigInt(n) / unit}${suffix}`;
	}
	return `${n}B`;
}

function parseFlags(argv) {
	const flags = { maxFile: "", maxOwner: "", types: "", preset: "" };
	let name = null;
	let args = argv.slice();
	if (args.length && !args[0].startsWith("-")) name = args.shift();
	const valFor = (i, arg, short) => {
		if (arg.startsWith(short + "=")) return arg.slice(short.length + 1);
		if (i + 1 >= args.length) fail(`flag needs an argument: ${short.slice(1)}`);
		return args[++i];
	};
	for (let i = 0; i < args.length; i++) {
		const a = args[i];
		if (!a.startsWith("-")) { if (name === null) name = a; break; }
		const eq = a.indexOf("=");
		const key = eq >= 0 ? a.slice(0, eq) : a;
		const canon = key.replace(/^-+/, "");
		if (!["max-file", "max-owner", "types", "preset"].includes(canon)) fail(`flag provided but not defined: ${key}`);
		const value = eq >= 0 ? a.slice(eq + 1) : args[++i];
		if (value === undefined) fail(`flag needs an argument: ${canon}`);
		if (canon === "max-file") flags.maxFile = value;
		else if (canon === "max-owner") flags.maxOwner = value;
		else if (canon === "types") flags.types = value;
		else flags.preset = value;
	}
	if (name === null) fail("app name is required");
	return { name, flags };
}

function typeList(flags) {
	if (flags.preset !== "" && flags.types !== "") fail("use --types or --preset, not both");
	if (flags.preset !== "") {
		if (!Object.hasOwn(PRESETS, flags.preset)) fail(`unknown preset ${JSON.stringify(flags.preset)}`);
		return PRESETS[flags.preset].slice();
	}
	if (flags.types === "") return null;
	const out = [];
	for (let t of flags.types.split(",")) {
		t = normalizeType(t);
		if (!KNOWN.includes(t)) fail(`vUpload can't verify ${JSON.stringify(t)}; known types: ${KNOWN.join(", ")}`);
		out.push(t);
	}
	return out;
}

function newKey(name) {
	return `vu_${name}_${randomBytes(32).toString("base64url")}`;
}

function hashKey(key) { return createHash("sha256").update(key).digest("hex"); }

function isoNow() {
	const ms = Date.now();
	const d = new Date(ms);
	const frac = String(ms % 1000).padStart(3, "0") + "000";
	return d.toISOString().slice(0, 19) + "." + frac + "Z";
}

function rfc3339(s) {
	// Go time.RFC3339: seconds precision, UTC timestamps stored as ...Z.
	const m = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})/.exec(String(s));
	if (m) return m[1] + "Z";
	return String(s);
}

function appFromRow(r) {
	return {
		id: Number(r.id), name: r.name, key_hash: r.key_hash,
		max_file_bytes: Number(r.max_file_bytes), max_owner_bytes: Number(r.max_owner_bytes),
		allowed_types: JSON.parse(r.allowed_types), key_rotated_at: r.key_rotated_at,
	};
}

function tabwrite(rows) {
	const widths = [];
	for (const row of rows) row.forEach((cell, i) => { widths[i] = Math.max(widths[i] ?? 0, String(cell).length); });
	return rows.map((row) => row.map((cell, i) => (i === row.length - 1 ? String(cell) : String(cell).padEnd(widths[i] + 2))).join("")).join("\n") + "\n";
}

async function main() {
	const args = process.argv.slice(2);
	const sqlite = extractSqlite(args);
	if (args[0] === "apps") args.shift();
	if (args.length === 0) fail("usage: vupload apps list|create|update|rotate-key");
	const db = await connect(sqlite);
	const cmd = args[0];
	const rest = args.slice(1);
	try {
		if (cmd === "list") {
			const apps = db.query("SELECT id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, key_rotated_at FROM apps ORDER BY name").map(appFromRow);
			const rows = [["NAME", "MAX FILE", "MAX OWNER", "TYPES", "KEY ROTATED"]];
			for (const a of apps) rows.push([a.name, formatBytes(a.max_file_bytes), formatBytes(a.max_owner_bytes), String(a.allowed_types.length), rfc3339(a.key_rotated_at)]);
			process.stdout.write(tabwrite(rows));
			return;
		}
		if (cmd === "create") {
			const { name, flags } = parseFlags(rest);
			const types = typeList(flags);
			if (!types || types.length === 0 || flags.maxFile === "" || flags.maxOwner === "") fail("create needs --max-file, --max-owner, and --types or --preset");
			const maxFile = parseBytes(flags.maxFile);
			const maxOwner = parseBytes(flags.maxOwner);
			if (!/^[a-z][a-z0-9-]{1,30}$/.test(name)) fail('ERROR: new row for relation "apps" violates check constraint "apps_name_check" (SQLSTATE 23514)');
			const key = newKey(name);
			const now = isoNow();
			if (db.query(`SELECT 1 AS x FROM apps WHERE name = ${sq(name)} OR key_hash = ${sq(hashKey(key))}`).length) fail("already exists");
			db.exec(`INSERT INTO apps (name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (${sq(name)}, ${sq(hashKey(key))}, ${maxFile}, ${maxOwner}, ${sq(JSON.stringify(types))}, ${sq(now)}, ${sq(now)})`);
			console.error(`Created app ${JSON.stringify(name)}. Its key is shown once; store it in the app's secrets now:`);
			console.log(key);
			return;
		}
		if (cmd === "update") {
			const { name, flags } = parseFlags(rest);
			const rows = db.query(`SELECT id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, key_rotated_at FROM apps WHERE name = ${sq(name)}`);
			if (!rows.length) fail("not found");
			const a = appFromRow(rows[0]);
			if (flags.maxFile !== "") a.max_file_bytes = parseBytes(flags.maxFile);
			if (flags.maxOwner !== "") a.max_owner_bytes = parseBytes(flags.maxOwner);
			const types = typeList(flags);
			if (types !== null) a.allowed_types = types;
			db.exec(`UPDATE apps SET max_file_bytes = ${a.max_file_bytes}, max_owner_bytes = ${a.max_owner_bytes}, allowed_types = ${sq(JSON.stringify(a.allowed_types))} WHERE id = ${a.id}`);
			console.log(`updated ${a.name}: max file ${formatBytes(a.max_file_bytes)}, max owner ${formatBytes(a.max_owner_bytes)}, ${a.allowed_types.length} types`);
			return;
		}
		if (cmd === "rotate-key") {
			if (rest.length !== 1) fail("usage: vupload apps rotate-key NAME");
			const name = rest[0];
			const rows = db.query(`SELECT id FROM apps WHERE name = ${sq(name)}`);
			if (!rows.length) fail("not found");
			const key = newKey(name);
			db.exec(`UPDATE apps SET key_hash = ${sq(hashKey(key))}, key_rotated_at = ${sq(isoNow())} WHERE name = ${sq(name)}`);
			console.error(`Rotated ${JSON.stringify(name)}'s key. The old key no longer works; update the app's secrets and redeploy it:`);
			console.log(key);
			return;
		}
		fail(`unknown apps command ${JSON.stringify(cmd)}`);
	} finally {
		if (localDb) try { localDb.close(); } catch {}
	}
}

main().catch((e) => fail(e?.message ?? String(e)));
