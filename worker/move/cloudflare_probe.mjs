#!/usr/bin/env node
import { spawnSync } from "node:child_process";
import { parseCfD1Output } from "./lib.mjs";
// Quick production-only probe for a TEST deployment (never the real bucket/service).
// Run only after Aaron agrees to a test deployment:
//   VUP_PROBE_ALLOW_TEST=1 VUP_PROBE_BASE=https://<test-worker> VUP_PROBE_KEY=<test-app-key> \
//   VUP_PROBE_D1_ID=<test-d1-id> VUP_PROBE_PLAYWRIGHT=/path/to/playwright/index.mjs VUP_PROBE_CHROME=/path/to/chrome \
//   node worker/move/cloudflare_probe.mjs
// Shows what local Miniflare cannot: R2 enforcing signed Content-Length and Content-Type on PUT,
// response-content-* headers on GET, and real browser CORS from each allowed web origin.
const base = (process.env.VUP_PROBE_BASE || "").replace(/\/+$/, "");
const key = process.env.VUP_PROBE_KEY || "";
const allowTest = process.env.VUP_PROBE_ALLOW_TEST === "1";
const origins = (process.env.VUP_PROBE_CORS_ORIGINS || "https://todo.crowder.cloud,https://vtodo.crowdersoup.com").split(",").map((s) => s.trim()).filter(Boolean);
if (!base || !key) { console.error("Set VUP_PROBE_BASE and VUP_PROBE_KEY for the test deployment."); process.exit(2); }
if (!allowTest) { console.error("Refusing to probe without VUP_PROBE_ALLOW_TEST=1 (test deployment only)."); process.exit(2); }
if (/crowdersoup-vupload\.sfo3\.digitaloceanspaces\.com|https:\/\/(vupload|vtodo|vjournal|chat|hub)\.crowdersoup\.com/.test(base)) {
	console.error("That looks like the old production service; refusing."); process.exit(2);
}
const PNG = Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), Buffer.alloc(92, 1)]);
let failures = 0;
const ok = (name, cond, more = "") => { if (cond) console.log("PASS " + name); else { failures++; console.log("FAIL " + name + ": " + String(more).slice(0, 600)); } };
async function api(method, path, body) {
	const res = await fetch(base + path, {
		method,
		headers: { authorization: "Bearer " + key, ...(body ? { "content-type": "application/json" } : {}) },
		body: body ? JSON.stringify(body) : undefined,
	});
	const text = await res.text();
	let json = null; try { json = JSON.parse(text); } catch {}
	return { status: res.status, text, json };
}
async function create(data, ctype) {
	const r = await api("POST", "/v1/uploads", { owner: "probe:1", filename: "probe" + (ctype === "image/png" ? ".png" : ".txt"), content_type: ctype, size: data.length });
	if (r.status !== 201) throw new Error("create upload: " + r.status + " " + r.text);
	return r.json;
}
try {
	// 1) Signed Content-Type and Content-Length are enforced by R2 on the presigned PUT.
	let up = await create(PNG, "image/png");
	let r = await fetch(up.upload_url, { method: "PUT", headers: { "Content-Type": "image/jpeg" }, body: PNG });
	ok("presigned PUT rejects wrong Content-Type (403)", r.status === 403, r.status);
	r = await fetch(up.upload_url, { method: "PUT", headers: { "Content-Type": "image/png" }, body: Buffer.concat([PNG, Buffer.from("x")]) });
	ok("presigned PUT rejects wrong Content-Length (403)", r.status === 403, r.status);
	r = await fetch(up.upload_url, { method: "PUT", headers: { "Content-Type": "image/png" }, body: PNG });
	ok("presigned PUT accepts exact length/type", r.ok, r.status);
	r = await api("POST", `/v1/files/${up.file.id}/complete`);
	ok("complete accepts the uploaded PNG", r.status === 200 && r.json?.status === "ready", (r.status, r.text));

	// 2) Presigned GET honors response-content-type/disposition/cache-control.
	let dl = await api("GET", `/v1/files/${up.file.id}/url?disposition=inline`);
	let g = await fetch(dl.json.url);
	const body = Buffer.from(await g.arrayBuffer());
	ok("presigned GET returns response-content-type image/png", g.status === 200 && g.headers.get("content-type") === "image/png", (g.status, g.headers.get("content-type")));
	ok("presigned GET returns response-content-disposition inline + filename", (g.headers.get("content-disposition") || "").startsWith('inline; filename="probe.png"'), g.headers.get("content-disposition"));
	ok("presigned GET returns response-cache-control private, no-store", g.headers.get("cache-control") === "private, no-store", g.headers.get("cache-control"));
	ok("presigned GET returns the exact bytes", body.equals(PNG), body.length);

	// 3) Text attachment: charset and attachment disposition through the signed headers.
	const TEXT = Buffer.from("hello probe\n");
	up = await create(TEXT, "text/plain");
	r = await fetch(up.upload_url, { method: "PUT", headers: { "Content-Type": "text/plain" }, body: TEXT });
	ok("text presigned PUT accepts exact length/type", r.ok, r.status);
	r = await api("POST", `/v1/files/${up.file.id}/complete`);
	ok("text complete succeeds", r.status === 200, (r.status, r.text));
	dl = await api("GET", `/v1/files/${up.file.id}/url`);
	g = await fetch(dl.json.url);
	ok("text GET returns charset=utf-8 and attachment", g.headers.get("content-type") === "text/plain; charset=utf-8" && (g.headers.get("content-disposition") || "").startsWith("attachment; filename="), (g.headers.get("content-type"), g.headers.get("content-disposition")));

	// 4) Browser CORS preflight + PUT from the web origins that upload directly today.
	let chromium = null;
	if (process.env.VUP_PROBE_PLAYWRIGHT) {
		const mod = await import(process.env.VUP_PROBE_PLAYWRIGHT);
		chromium = mod.chromium || mod.default?.chromium;
	}
	if (!chromium) {
		console.log("SKIP browser CORS: set VUP_PROBE_PLAYWRIGHT (and VUP_PROBE_CHROME if needed) to a Playwright module");
		failures++;
	} else {
		const browser = await chromium.launch({ headless: true, executablePath: process.env.VUP_PROBE_CHROME || undefined, args: ["--no-sandbox"] });
		try {
			for (const origin of origins) {
				const context = await browser.newContext({ ignoreHTTPSErrors: true });
				const pageUrl = origin + "/__vupload_probe.html";
				await context.route(pageUrl, (route) => route.fulfill({ status: 200, contentType: "text/html", body: "<!doctype html><title>vupload probe</title>" }));
				const page = await context.newPage();
				await page.goto(pageUrl);
				const up2 = await create(PNG, "image/png");
				const putStatus = await page.evaluate(async ({ url, b64 }) => {
					const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
					try {
						const res = await fetch(url, { method: "PUT", headers: { "Content-Type": "image/png" }, body: bytes });
						return res.status;
					} catch (e) { return "blocked: " + (e && e.message); }
				}, { url: up2.upload_url, b64: PNG.toString("base64") });
				const done = await api("POST", `/v1/files/${up2.file.id}/complete`);
				ok(`browser CORS from ${origin}: PUT allowed and completes`, putStatus === 200 && done.status === 200, (putStatus, done.status));
				await context.close();
			}
			const badOrigin = "https://not-allowed.invalid";
			const context = await browser.newContext({ ignoreHTTPSErrors: true });
			const pageUrl = badOrigin + "/__vupload_probe.html";
			await context.route(pageUrl, (route) => route.fulfill({ status: 200, contentType: "text/html", body: "<!doctype html><title>probe</title>" }));
			const page = await context.newPage();
			await page.goto(pageUrl).catch(() => {});
			if (page.url().startsWith(badOrigin)) {
				const up3 = await create(PNG, "image/png");
				const putStatus = await page.evaluate(async ({ url, b64 }) => {
					const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
					try { const res = await fetch(url, { method: "PUT", headers: { "Content-Type": "image/png" }, body: bytes }); return res.status; }
					catch (e) { return "blocked"; }
				}, { url: up3.upload_url, b64: PNG.toString("base64") });
				ok("browser CORS blocks an origin not on the bucket rule", typeof putStatus === "string" || putStatus === 0, putStatus);
			}
			await context.close();
		} finally {
			await browser.close();
		}
	}
	// 5) D1 sqlite_sequence write permission (docs do not say): probe directly and verify the
	// explicit AUTOINCREMENT id fallback that load.mjs uses when the direct write is refused.
	const d1id = process.env.VUP_PROBE_D1_ID || "";
	if (!d1id) {
		ok("sqlite_sequence probe has VUP_PROBE_D1_ID for the test D1 deployment", false, "set VUP_PROBE_D1_ID");
	} else {
		const q = (sql) => {
			const r = spawnSync("npx", ["--no-install", "cf", "d1", "query", d1id, "--sql", sql], { encoding: "utf8", maxBuffer: 64 * 1024 * 1024 });
			if (r.error) throw new Error("cf d1 query failed: " + r.error.message);
			if (r.status !== 0) throw new Error("cf d1 query failed: " + ((r.stderr || r.stdout || "").trim() || `exit ${r.status}`));
			return parseCfD1Output(r.stdout);
		};
		const tbl = `vupload_probe_seq_${Date.now()}`;
		try {
			q(`CREATE TABLE ${tbl} (id INTEGER PRIMARY KEY AUTOINCREMENT, v TEXT)`);
			q(`INSERT INTO ${tbl} (v) VALUES ('one')`);
			let direct = true;
			try { q(`UPDATE sqlite_sequence SET seq = 41 WHERE name = '${tbl}'`); } catch (e) { direct = false; console.log("INFO sqlite_sequence write refused: " + String(e.message).slice(0, 120)); }
			if (direct) {
				const r = q(`SELECT seq FROM sqlite_sequence WHERE name = '${tbl}'`);
				ok("D1 allows direct sqlite_sequence writes", Number(r[0]?.seq) === 41, r);
			} else {
				console.log("INFO loader uses explicit-id AUTOINCREMENT fallback; checking it now");
			}
			q(`INSERT INTO ${tbl} (id, v) VALUES (51, 'seed')`);
			q(`DELETE FROM ${tbl} WHERE id = 51`);
			const s51 = q(`SELECT seq FROM sqlite_sequence WHERE name = '${tbl}'`);
			ok("explicit AUTOINCREMENT id advances the sequence without direct sqlite_sequence writes", Number(s51[0]?.seq) >= 51, s51);
			q(`INSERT INTO ${tbl} (v) VALUES ('next')`);
			const mx = q(`SELECT MAX(id) AS id FROM ${tbl}`);
			ok("next AUTOINCREMENT id continues above the explicit id", Number(mx[0]?.id) >= 52, mx);
		} finally {
			try { q(`DROP TABLE ${tbl}`); } catch {}
		}
	}
} catch (e) {
	failures++; console.error("FAIL probe: " + (e?.stack ?? e));
}
if (failures) { console.log(`${failures} probe checks failed`); process.exit(1); }
console.log("ALL CLOUDFLARE PROBE CHECKS PASSED");
