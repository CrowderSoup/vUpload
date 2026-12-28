// Local vUpload Worker for checks: Miniflare with D1, R2 (with local S3 endpoint), and the
// scheduled trigger. Config comes from argv[2] JSON written by dev/check_vupload.py.
import fs from "node:fs";
import path from "node:path";

const cfg = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const ROOT = cfg.root;
const state = cfg.state;
const port = cfg.port;
const bucket = cfg.bucket;
const { Miniflare } = await import("file://" + ROOT + "/node_modules/miniflare/dist/src/index.js");
const read = (f) => fs.readFileSync(path.join(ROOT, f), "utf8");
const sharedLimits = fs.readFileSync(path.join(ROOT, "../../vSuite-blood/common/dev/d1_limits.mjs"), "utf8");
const strict = `import app from "./worker.js";
import { wrapD1Env } from "./d1_limits.js";
export default {
  fetch: (request, env, ctx) => app.fetch(request, wrapD1Env(env), ctx),
  scheduled: (event, env, ctx) => app.scheduled(event, wrapD1Env(env), ctx),
};`;

const manifest = {
	mainModule: "strict.js",
	modules: {
		"strict.js": { type: "esm", contents: strict },
		"d1_limits.js": { type: "esm", contents: sharedLimits },
		"worker.js": { type: "esm", contents: read("worker.js") },
		"build/worker.js": { type: "esm", contents: read("build/worker.js") },
		"build/shim.mjs": { type: "esm", contents: read("build/shim.mjs") },
		"build/app.wasm": { type: "wasm", contents: fs.readFileSync(path.join(ROOT, "build/app.wasm")) },
		"vendor/vsuite/js/fetch.mjs": { type: "esm", contents: read("vendor/vsuite/js/fetch.mjs") },
	},
};
const env = {
	DB: { type: "d1", id: cfg.d1Id },
	FILES: {
		type: "r2",
		name: bucket,
		dev: { experimentalS3Credentials: { accessKeyId: cfg.accessKey, secretAccessKey: cfg.secretKey } },
	},
	R2_ENDPOINT: { type: "text", value: `http://127.0.0.1:${port}/cdn-cgi/local/r2/s3` },
	R2_BUCKET: { type: "text", value: bucket },
	R2_REGION: { type: "text", value: "auto" },
	R2_ACCESS_KEY_ID: { type: "text", value: cfg.accessKey },
	R2_SECRET_ACCESS_KEY: { type: "text", value: cfg.secretKey },
	VUP_TEST_HOOKS: { type: "text", value: cfg.testHooks === false ? "0" : "1" },
	INTERNAL_KEY: { type: "text", value: cfg.internalKey ?? "test-internal" },
	...(cfg.loaderToken ? { LOADER_TOKEN: { type: "text", value: cfg.loaderToken } } : {}),
	...(cfg.heartbeatUrl ? { HEARTBEAT_SWEEP_URL: { type: "text", value: cfg.heartbeatUrl } } : {}),
	...(cfg.sentryDsn ? { SENTRY_DSN: { type: "text", value: cfg.sentryDsn } } : {}),
	...(cfg.sentryEnvironment ? { SENTRY_ENVIRONMENT: { type: "text", value: cfg.sentryEnvironment } } : {}),
	...(cfg.sentryRelease ? { SENTRY_RELEASE: { type: "text", value: cfg.sentryRelease } } : {}),
};
const mf = new Miniflare({
	host: "127.0.0.1",
	port,
	workers: [{
		config: {
			name: "vupload",
			compatibilityDate: "2026-12-22",
			manifest,
			env,
			triggers: [{ type: "scheduled", schedule: "*/15 * * * *" }, { type: "scheduled", schedule: "0 3 * * *" }, { type: "scheduled", schedule: "* * * * *" }],
		},
	}],
	resourcePersistencePath: state,
	unsafeTriggerHandlers: true,
});
const db = await mf.getD1Database("DB");
function splitSql(sql) {
	const clean = sql.split("\n").filter((line) => !line.trim().startsWith("--")).join("\n");
	const out = []; let buf = "", quote = null;
	for (let i = 0; i < clean.length; i++) {
		const c = clean[i];
		if (quote) { buf += c; if (c === quote) { if (clean[i + 1] === quote) { buf += c; i++; } else quote = null; } continue; }
		if (c === "'" || c === '"') { quote = c; buf += c; continue; }
		if (c === ";") {
			const t = buf.trim();
			if (/^CREATE\s+TRIGGER\b/i.test(t) && !/\bEND\s*$/i.test(t)) { buf += c; continue; }
			if (t.length) out.push(t);
			buf = "";
		} else buf += c;
	}
	if (buf.trim().length) out.push(buf.trim());
	return out;
}
await db.prepare("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY)").run();
for (const f of fs.readdirSync(path.join(ROOT, "migrations")).sort()) {
	if (!f.endsWith(".sql")) continue;
	const done = await db.prepare("SELECT 1 AS x FROM schema_migrations WHERE name = ?").bind(f).first();
	if (done) continue;
	const sql = fs.readFileSync(path.join(ROOT, "migrations", f), "utf8");
	for (const stmt of splitSql(sql)) await db.prepare(stmt).run();
	await db.prepare("INSERT INTO schema_migrations (name) VALUES (?)").bind(f).run();
}
fs.writeFileSync(path.join(state, "ready"), "1");
let stopping = false;
const stop = async () => {
	if (stopping) return;
	stopping = true;
	try { await mf.dispose(); } catch {}
	process.exit(0);
};
process.on("SIGTERM", stop);
process.on("SIGINT", stop);
console.log("vupload worker on", port);
