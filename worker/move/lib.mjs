// Shared helpers for vUpload's move tools (export/load/copy/verify).
// No production credentials are read or written here; configuration is environment only.
import { spawnSync } from "node:child_process";
import { createHash, createHmac } from "node:crypto";
import { checkD1Sql, checkD1Rows } from "../../../vSuite-blood/common/dev/d1_limits.mjs";

export function die(msg) {
	console.error("move: " + msg);
	process.exit(1);
}

export function sqlQuote(v) {
	if (v === null || v === undefined) return "NULL";
	if (typeof v === "number") {
		if (!Number.isFinite(v)) die("cannot write a non-finite number to SQL");
		return String(v);
	}
	if (typeof v === "boolean") return v ? "1" : "0";
	return "'" + String(v).replaceAll("'", "''") + "'";
}

export function readArgs(argv = process.argv.slice(2)) {
	const positional = [];
	const flags = {};
	for (let i = 0; i < argv.length; i++) {
		const a = argv[i];
		if (a.startsWith("--")) {
			const eq = a.indexOf("=");
			if (eq >= 0) flags[a.slice(2, eq)] = a.slice(eq + 1);
			else if (i + 1 < argv.length && !argv[i + 1].startsWith("--")) flags[a.slice(2)] = argv[++i];
			else flags[a.slice(2)] = true;
		} else positional.push(a);
	}
	return { positional, flags };
}

// The file ids given with --confirm-old-missing (repeated or comma-separated): ready files whose object the
// old server had already lost before the move. verify, open and back take the same ones.
export function confirmedOldMissing(argv = process.argv.slice(2)) {
	const ids = new Set();
	for (let i = 0; i < argv.length; i++) {
		let val = null;
		if (argv[i] === "--confirm-old-missing") val = argv[++i];
		else if (argv[i].startsWith("--confirm-old-missing=")) val = argv[i].slice("--confirm-old-missing=".length);
		if (val !== null && val !== undefined) for (const id of String(val).split(",")) if (id.trim()) ids.add(id.trim());
	}
	return ids;
}

export function psql(sql) {
	const url = process.env.DATABASE_URL;
	if (!url) die("DATABASE_URL is not set");
	const r = spawnSync("psql", [url, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-f", "-"], {
		// By stdin: Linux takes at most 32 pages (128 KB with 4 KB ones) in one argument.
		input: sql + "\n",
		encoding: "utf8",
		maxBuffer: 512 * 1024 * 1024,
	});
	if (r.error) die("psql failed: " + r.error.message);
	if (r.status !== 0) die("psql failed: " + ((r.stderr || r.stdout || "").trim() || `exit ${r.status}`));
	return (r.stdout || "").trim();
}

export function psqlJson(sql) {
	const out = psql(sql);
	return out ? JSON.parse(out) : null;
}

const ts = (c) => `to_char(${c} AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')`;

export function exportSql() {
	return `SELECT json_build_object(
  'version', 1,
  'apps', COALESCE((SELECT json_agg(json_build_object(
    'id', a.id, 'name', a.name, 'key_hash', encode(a.key_hash, 'hex'),
    'max_file_bytes', a.max_file_bytes, 'max_owner_bytes', a.max_owner_bytes,
    'allowed_types', to_json(a.allowed_types),
    'created_at', ${ts("a.created_at")}, 'key_rotated_at', ${ts("a.key_rotated_at")}
  ) ORDER BY a.id) FROM apps a), '[]'::json),
  'files', COALESCE((SELECT json_agg(json_build_object(
    'id', f.id::text, 'app_id', f.app_id, 'app_name', a.name, 'owner', f.owner,
    'filename', f.filename, 'content_type', f.content_type, 'size', f.size, 'status', f.status,
    'created_at', ${ts("f.created_at")},
    'completed_at', CASE WHEN f.completed_at IS NULL THEN NULL ELSE ${ts("f.completed_at")} END
  ) ORDER BY f.created_at, f.id) FROM files f JOIN apps a ON a.id = f.app_id), '[]'::json),
  'sequence', (SELECT json_build_object('name', 'apps_id_seq', 'last_value', last_value, 'is_called', is_called) FROM apps_id_seq)
)`;
}

export function readExport() {
	return psqlJson(exportSql());
}

export function batchInsertSql(table, columns, rows) {
	const select = columns.map((_, i) => `json_extract(value, '$[${i}]')`).join(", ");
	return `INSERT INTO ${table} (${columns.join(", ")}) SELECT ${select} FROM json_each(${sqlQuote(JSON.stringify(rows))})`;
}

export function batches(items, size) {
	const out = [];
	for (let i = 0; i < items.length; i += size) out.push(items.slice(i, i + size));
	return out;
}

export const MAX_SQL_BYTES = 50_000;

const BASELINE_APP_FIELDS = ["id", "name", "key_hash", "max_file_bytes", "max_owner_bytes", "allowed_types", "created_at", "key_rotated_at"];
const BASELINE_FILE_FIELDS = ["id", "app_id", "owner", "filename", "content_type", "size", "status", "created_at", "completed_at"];
export function baselineDigest(kind, row) {
	const fields = kind === "apps" ? BASELINE_APP_FIELDS : BASELINE_FILE_FIELDS;
	return createHash("sha256").update(JSON.stringify(fields.map((f) => row[f] === undefined ? null : row[f]))).digest("hex");
}
export function baselineEntries(apps, files) {
	const a = [...apps].sort((x, y) => Number(x.id) - Number(y.id));
	const f = [...files].sort((x, y) => {
		if (x.created_at !== y.created_at) return x.created_at < y.created_at ? -1 : 1;
		return String(x.id) < String(y.id) ? -1 : String(x.id) > String(y.id) ? 1 : 0;
	});
	const rows = [];
	a.forEach((row, i) => rows.push(["apps", String(row.id), i + 1, baselineDigest("apps", row)]));
	f.forEach((row, i) => rows.push(["files", String(row.id), i + 1, baselineDigest("files", row)]));
	const checksum = createHash("sha256").update(JSON.stringify(rows)).digest("hex");
	return { rows, checksum };
}
export function writeBaseline(d1, state, apps, files) {
	const { rows, checksum } = baselineEntries(apps, files);
	d1.exec(`DELETE FROM move_back_baseline WHERE state = ${sqlQuote(state)}`);
	d1.exec(`DELETE FROM move_back_baseline_meta WHERE state = ${sqlQuote(state)}`);
	const all = rows.map((r) => [state, ...r]);
	for (const sql of insertBatchSqls("move_back_baseline", ["state", "kind", "pk", "row_no", "digest"], all)) d1.exec(sql);
	d1.exec(`INSERT INTO move_back_baseline_meta (state, rows, checksum) VALUES (${sqlQuote(state)}, ${rows.length}, ${sqlQuote(checksum)})`);
	return { rows: rows.length, checksum };
}

// Cut rows into INSERT statements of at most maxBytes UTF-8 bytes (and maxRows rows).
export function insertBatchSqls(table, columns, rows, maxBytes = MAX_SQL_BYTES, maxRows = 200) {
	const make = (part) => batchInsertSql(table, columns, part);
	const fixed = Buffer.byteLength(make([]), "utf8");
	const out = [];
	let cur = [];
	let jsonBytes = 2; // "[]"
	let quotes = 0;
	const append = () => { if (cur.length) { out.push(make(cur)); cur = []; jsonBytes = 2; quotes = 0; } };
	for (const row of rows) {
		const rj = JSON.stringify(row);
		const rb = Buffer.byteLength(rj, "utf8");
		const rq = (rj.match(/'/g) || []).length;
		const comma = cur.length ? 1 : 0;
		const newJson = jsonBytes + comma + rb;
		const newQuotes = quotes + rq;
		const newBytes = fixed - 2 + newJson + newQuotes;
		if (cur.length >= maxRows || newBytes > maxBytes) {
			append();
			const alone = fixed - 2 + 2 + rb + rq;
			if (alone > maxBytes || maxRows < 1) die(`one row is too large for a D1 statement (${alone} bytes > ${maxBytes} bytes)`);
			cur = [row]; jsonBytes = 2 + rb; quotes = rq;
		} else {
			cur.push(row); jsonBytes = newJson; quotes = newQuotes;
		}
	}
	append();
	return out;
}

// cf 1.4 prints a structured API result as a top-level JSON array of query result items
// ({success:true, results:[...], meta:{...}}). Anything else is refused, never treated as no rows.
export function parseCfD1Output(raw) {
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

export function parseCfD1BatchOutput(raw, expected) {
	if (typeof raw !== "string" || raw.trim() === "") {
		throw new Error("cf d1 raw --batch returned no output (refusing to treat it as no rows)");
	}
	let out;
	try {
		out = JSON.parse(raw);
	} catch (e) {
		throw new Error("cf d1 raw --batch output is not one JSON document: " + (e?.message ?? e));
	}
	if (!Array.isArray(out) || out.length !== expected) {
		throw new Error(`cf d1 raw --batch output has an unexpected shape (expected ${expected} result items)`);
	}
	for (const item of out) {
		if (!item || typeof item !== "object" || Array.isArray(item)) {
			throw new Error("cf d1 raw --batch result item is not an object");
		}
		if (item.success !== true) {
			throw new Error("cf d1 raw --batch result was not successful");
		}
		if (!item.results || typeof item.results !== "object" || !Array.isArray(item.results.rows)) {
			throw new Error("cf d1 raw --batch result has no rows array");
		}
	}
	return out;
}

export function openD1(flags) {
	const sqlite = flags.sqlite || process.env.VUPLOAD_D1_SQLITE;
	const d1Id = flags["d1-id"] || process.env.VUPLOAD_D1_ID;
	if (sqlite) {
		return import("node:sqlite").then(({ DatabaseSync }) => {
			const db = new DatabaseSync(sqlite, { timeout: 10000 });
			return {
				kind: "local",
				query(sql) { checkD1Sql(sql); const out = db.prepare(sql).all(); checkD1Rows(out); return out; },
				exec(sql) { checkD1Sql(sql); db.exec(sql); },
				tryExec(sql) { checkD1Sql(sql); try { db.exec(sql); return null; } catch (e) { return String(e?.message ?? e); } },
				transaction(fn) {
					db.exec("BEGIN IMMEDIATE");
					try {
						const value = fn();
						db.exec("COMMIT");
						return value;
					} catch (e) {
						try { db.exec("ROLLBACK"); } catch {}
						throw e;
					}
				},
				batch(statements) {
					if (!Array.isArray(statements) || statements.length === 0) throw new Error("empty D1 batch");
					for (const sql of statements) checkD1Sql(String(sql));
					db.exec("BEGIN IMMEDIATE");
					try {
						for (const sql of statements) db.exec(String(sql));
						db.exec("COMMIT");
					} catch (e) {
						try { db.exec("ROLLBACK"); } catch {}
						throw e;
					}
				},
				close() { db.close(); },
			};
		});
	}
	if (d1Id) {
		const run = (sql) => {
			const clean = String(sql);
			checkD1Sql(clean);
			const r = spawnSync("npx", ["--no-install", "cf", "d1", "query", d1Id, "--sql", clean], {
				encoding: "utf8",
				maxBuffer: 512 * 1024 * 1024,
			});
			if (r.error) throw new Error("cf d1 query failed: " + r.error.message);
			if (r.status !== 0) throw new Error("cf d1 query failed: " + ((r.stderr || r.stdout || "").trim() || `exit ${r.status ?? r.signal}`));
			const rows = parseCfD1Output(r.stdout);
			checkD1Rows(rows);
			return rows;
		};
		const runBatch = (statements) => {
			if (!Array.isArray(statements) || statements.length === 0) throw new Error("empty D1 batch");
			const clean = statements.map((sql) => String(sql));
			for (const sql of clean) checkD1Sql(sql);
			const batch = clean.map((sql) => ({ sql }));
			const r = spawnSync("npx", ["--no-install", "cf", "d1", "raw", d1Id, "--batch", JSON.stringify(batch)], {
				encoding: "utf8",
				maxBuffer: 512 * 1024 * 1024,
			});
			if (r.error) throw new Error("cf d1 raw --batch failed: " + r.error.message);
			if (r.status !== 0) throw new Error("cf d1 raw --batch failed: " + ((r.stderr || r.stdout || "").trim() || `exit ${r.status ?? r.signal}`));
			const out = parseCfD1BatchOutput(r.stdout, clean.length);
			for (const item of out) checkD1Rows(item.results.rows);
			return out;
		};
		return Promise.resolve({
			kind: "remote",
			query: run,
			exec(sql) { run(sql); },
			tryExec(sql) { try { run(sql); return null; } catch (e) { return String(e?.message ?? e); } },
			transaction(fn) { return fn(); },
			batch: runBatch,
			close() {},
		});
	}
	die("set VUPLOAD_D1_SQLITE (local D1 sqlite file) or VUPLOAD_D1_ID (remote D1 id)");
}

// Set apps_id_seq using sqlite_sequence when D1 allows it; otherwise let AUTOINCREMENT explicit ids drive it.
// Returns "sqlite_sequence" or "fallback".
export function setAppsSequence(d1, expectedSeq) {
	let directErr = d1.tryExec(`UPDATE sqlite_sequence SET seq = ${Number(expectedSeq)} WHERE name = 'apps'`);
	let seqRows = null;
	if (directErr === null) {
		seqRows = d1.query("SELECT seq FROM sqlite_sequence WHERE name = 'apps'");
		if (seqRows.length === 1 && Number(seqRows[0].seq) === expectedSeq) return "sqlite_sequence";
		if (seqRows.length === 0) {
			directErr = d1.tryExec(`INSERT INTO sqlite_sequence (name, seq) VALUES ('apps', ${Number(expectedSeq)})`);
			if (directErr === null) {
				seqRows = d1.query("SELECT seq FROM sqlite_sequence WHERE name = 'apps'");
				if (seqRows.length === 1 && Number(seqRows[0].seq) === expectedSeq) return "sqlite_sequence";
			}
		}
	}
	try {
		seqRows = d1.query("SELECT seq FROM sqlite_sequence WHERE name = 'apps'");
	} catch (e) {
		throw new Error("D1 refused sqlite_sequence writes and reading it failed: " + (e?.message ?? e));
	}
	if (seqRows.length > 1) throw new Error("sqlite_sequence has more than one row for apps");
	let current = seqRows.length ? Number(seqRows[0].seq) : null;
	if (current !== null && (!Number.isFinite(current) || current > expectedSeq)) {
		throw new Error(`D1 refused sqlite_sequence writes and current apps sequence ${current} is above expected ${expectedSeq}; refusing`);
	}
	if (current === expectedSeq) return "fallback";
	if (expectedSeq === 0) return "fallback";
	// A placeholder row with the explicit id makes SQLite's AUTOINCREMENT update sqlite_sequence for us.
	const placeholderName = "__move_sequence_placeholder__";
	const placeholderHash = "f".repeat(64);
	d1.exec(`DELETE FROM apps WHERE name = '${placeholderName}'`);
	d1.exec(`INSERT INTO apps (id, name, key_hash, max_file_bytes, max_owner_bytes, allowed_types, created_at, key_rotated_at) VALUES (${Number(expectedSeq)}, '${placeholderName}', '${placeholderHash}', 1, 1, '[]', '1970-01-01T00:00:00.000000Z', '1970-01-01T00:00:00.000000Z')`);
	d1.exec(`DELETE FROM apps WHERE id = ${Number(expectedSeq)} AND name = '${placeholderName}'`);
	const after = d1.query("SELECT seq FROM sqlite_sequence WHERE name = 'apps'");
	if (after.length !== 1 || Number(after[0].seq) !== expectedSeq) {
		throw new Error(`AUTOINCREMENT fallback could not set apps sequence to ${expectedSeq} (got ${JSON.stringify(after)})`);
	}
	return "fallback";
}

export function refuseIfOpened(d1) {
	let rows;
	try {
		rows = d1.query("SELECT opened_at FROM move_guard WHERE id = 1 LIMIT 1");
	} catch (e) {
		die("cannot read move_guard (apply the Worker's migrations before moving): " + (e?.message ?? e));
	}
	if (rows.length > 0) die(`the new vUpload has been opened for use at ${rows[0].opened_at}; refusing to move or load again`);
}

export function requireClosed(d1) {
	let rows;
	try {
		rows = d1.query("SELECT opened_at, closed_at FROM move_guard WHERE id = 1 LIMIT 1");
	} catch (e) {
		die("cannot read move_guard (apply the Worker's migrations before moving): " + (e?.message ?? e));
	}
	if (rows.length !== 1 || !rows[0].opened_at) die("the new app has not been opened yet; nothing to go back to");
	if (!rows[0].closed_at) die("the new vUpload is still open; run node worker/move/close.mjs before back (503 and jobs off first)");
	return rows[0];
}

// Several at a time: one object after another is mostly waiting, and the app is closed meanwhile. The first error stops it.
export async function together(items, work, n = Math.max(1, Number(process.env.MOVE_AT_ONCE || 8))) {
	const queue = [...items];
	let failed = false;
	await Promise.all(Array.from({ length: Math.min(n, queue.length) }, async () => {
		while (queue.length && !failed) {
			try { await work(queue.shift()); } catch (e) { failed = true; throw e; }
		}
	}));
}

export function sha256Hex(data) {
	return createHash("sha256").update(data).digest("hex");
}

const awsEnc = (v) => encodeURIComponent(String(v)).replace(/[!'()*]/g, (c) => "%" + c.charCodeAt(0).toString(16).toUpperCase());

function decodeXml(s) {
	return s.replaceAll("&amp;", "&").replaceAll("&lt;", "<").replaceAll("&gt;", ">").replaceAll("&quot;", '"').replaceAll("&apos;", "'");
}

export class S3Store {
	constructor({ endpoint, region, accessKey, secretAccessKey, bucket }) {
		if (!endpoint || !accessKey || !secretAccessKey || !bucket) {
			die("S3 configuration is incomplete (endpoint, access key, secret key, bucket are required)");
		}
		const u = new URL(endpoint);
		if (u.protocol !== "https:" && u.protocol !== "http:") die("S3 endpoint must be https:// (or http:// only for localhost/127.0.0.1)");
		if (u.protocol === "http:" && !["127.0.0.1", "localhost", "::1"].includes(u.hostname)) {
			die("refusing plain http:// S3 endpoint for a remote host; use https://");
		}
		this.origin = u.origin;
		this.basePath = u.pathname.replace(/\/+$/, "");
		this.host = u.host;
		this.region = region || "auto";
		this.accessKey = accessKey;
		this.secretKey = secretAccessKey;
		this.bucket = bucket;
	}
	pathFor(key) {
		const base = `${this.basePath}/${awsEnc(this.bucket)}`;
		return key === null || key === undefined ? base : `${base}/${String(key).split("/").map(awsEnc).join("/")}`;
	}
	async request(method, key, { query = {}, body = Buffer.alloc(0), contentType = null } = {}) {
		const path = this.pathFor(key);
		const now = new Date();
		const amzDate = now.toISOString().replace(/[-:]/g, "").replace(/\.\d{3}Z$/, "Z");
		const date = amzDate.slice(0, 8);
		const payloadHash = sha256Hex(body);
		const headers = { host: this.host, "x-amz-content-sha256": payloadHash, "x-amz-date": amzDate };
		if (contentType) headers["content-type"] = contentType;
		const names = Object.keys(headers).sort();
		const canonicalHeaders = names.map((n) => `${n}:${String(headers[n]).trim().replace(/ +/g, " ")}\n`).join("");
		const pairs = Object.entries(query)
			.filter(([, v]) => v !== undefined && v !== null)
			.map(([k, v]) => [awsEnc(k), awsEnc(v)])
			.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));
		const canonicalQuery = pairs.map(([k, v]) => `${k}=${v}`).join("&");
		const signed = names.join(";");
		const canonicalRequest = [method, path, canonicalQuery, canonicalHeaders, signed, payloadHash].join("\n");
		const scope = `${date}/${this.region}/s3/aws4_request`;
		const stringToSign = ["AWS4-HMAC-SHA256", amzDate, scope, sha256Hex(canonicalRequest)].join("\n");
		let k = createHmac("sha256", "AWS4" + this.secretKey).update(date).digest();
		for (const part of [this.region, "s3", "aws4_request"]) k = createHmac("sha256", k).update(part).digest();
		const signature = createHmac("sha256", k).update(stringToSign).digest("hex");
		headers.authorization = `AWS4-HMAC-SHA256 Credential=${this.accessKey}/${scope}, SignedHeaders=${signed}, Signature=${signature}`;
		// As it is stored: compressed on the way, a text has another length, or none in the answer to HEAD.
		headers["accept-encoding"] = "identity";
		const url = this.origin + path + (canonicalQuery ? "?" + canonicalQuery : "");
		const res = await fetch(url, {
			method,
			headers,
			body: method === "GET" || method === "HEAD" ? undefined : body,
		});
		return res;
	}
	async list() {
		const entries = [];
		let token = null;
		while (true) {
			const query = { "list-type": "2" };
			if (token) query["continuation-token"] = token;
			const res = await this.request("GET", null, { query });
			if (!res.ok) throw new Error(`list ${this.bucket} answered ${res.status}: ${(await res.text()).slice(0, 200)}`);
			const xml = await res.text();
			for (const m of xml.matchAll(/<Contents>([\s\S]*?)<\/Contents>/g)) {
				const body = m[1];
				const pick = (tag) => {
					const mm = body.match(new RegExp(`<${tag}>([\\s\\S]*?)</${tag}>`));
					return mm ? decodeXml(mm[1]) : "";
				};
				entries.push({
					key: pick("Key"),
					size: Number(pick("Size")),
					etag: pick("ETag").replace(/^"|"$/g, ""),
				});
			}
			const truncated = /<IsTruncated>true<\/IsTruncated>/.test(xml);
			if (!truncated) break;
			const next = xml.match(/<NextContinuationToken>([\s\S]*?)<\/NextContinuationToken>/);
			if (!next) throw new Error("truncated listing with no NextContinuationToken");
			token = decodeXml(next[1]);
		}
		return entries;
	}
	async head(key) {
		const res = await this.request("HEAD", key);
		if (res.status === 404) return null;
		if (!res.ok) throw new Error(`HEAD ${key} answered ${res.status}`);
		return {
			size: res.headers.has("content-length") ? Number(res.headers.get("content-length")) : null,
			contentType: res.headers.get("content-type") || "",
			etag: (res.headers.get("etag") || "").replace(/^"|"$/g, ""),
		};
	}
	async get(key) {
		const res = await this.request("GET", key);
		if (res.status === 404) return null;
		if (!res.ok) throw new Error(`GET ${key} answered ${res.status}: ${(await res.text()).slice(0, 200)}`);
		const bytes = Buffer.from(await res.arrayBuffer());
		return {
			bytes,
			size: bytes.length,
			contentType: res.headers.get("content-type") || "",
			etag: (res.headers.get("etag") || "").replace(/^"|"$/g, ""),
		};
	}
	async put(key, bytes, contentType) {
		const res = await this.request("PUT", key, { body: bytes, contentType });
		if (!res.ok) throw new Error(`PUT ${key} answered ${res.status}: ${(await res.text()).slice(0, 200)}`);
		return { etag: (res.headers.get("etag") || "").replace(/^"|"$/g, "") };
	}
	async delete(key) {
		const res = await this.request("DELETE", key);
		if (!res.ok && res.status !== 404) throw new Error(`DELETE ${key} answered ${res.status}`);
	}
}

export function sourceStore() {
	return new S3Store({
		endpoint: process.env.SPACES_ENDPOINT || "https://sfo3.digitaloceanspaces.com",
		region: process.env.SPACES_REGION || "sfo3",
		accessKey: process.env.SPACES_ACCESS_KEY_ID,
		secretAccessKey: process.env.SPACES_SECRET_ACCESS_KEY,
		bucket: process.env.SPACES_BUCKET || "crowdersoup-vupload",
	});
}

export function targetStore() {
	return new S3Store({
		endpoint: process.env.R2_ENDPOINT,
		region: process.env.R2_REGION || "auto",
		accessKey: process.env.R2_ACCESS_KEY_ID,
		secretAccessKey: process.env.R2_SECRET_ACCESS_KEY,
		bucket: process.env.R2_BUCKET || "crowdersoup-vupload",
	});
}
