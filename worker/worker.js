// vUpload's Worker entry: Artery's app plus local internal bridges for R2 range reads and
// AWS SigV4 presigned URLs (clients PUT/GET R2 directly; the Worker never sends those URLs
// itself). No public route or hostname is configured.
import app from "./build/worker.js";
import { installOutboundFetch } from "./vendor/vsuite/js/fetch.mjs";

let envSingleton = null;
const counters = { r2Read: 0, r2Head: 0, r2DeleteCalls: 0, r2DeleteKeys: 0, d1Statements: 0 };
const gates = new Map();
const faults = new Map();

function sweepSqlKind(sql) {
	if (sql.includes("/* sweep-due */")) return "sweep-due";
	if (sql.includes("/* sweep-claim */")) return "sweep-claim";
	if (sql.includes("/* sweep-recheck */")) return "sweep-recheck";
	return "";
}
function takeFault(name) {
	const n = faults.get(name) ?? 0;
	if (n <= 0) return false;
	if (n === 1) faults.delete(name); else faults.set(name, n - 1);
	return true;
}
function wrapStatement(stmt, sql = "", rawDB = null) {
	const kind = sweepSqlKind(sql);
	async function exec(target, prop, args) {
		if (kind) {
			if (takeFault(kind + "-empty")) return { success: true, results: [], meta: {} };
			if (takeFault(kind + "-error")) throw new Error("forced " + kind + " error");
			if (takeFault(kind + "-all")) {
				const res = await target[prop](...args);
				const all = await rawDB.prepare("SELECT a.name || '/' || f.id AS file_key FROM files f JOIN apps a ON a.id = f.app_id").all();
				const have = new Set((res.results || []).map((r) => r.file_key));
				const extra = (all.results || []).filter((r) => !have.has(r.file_key));
				return { ...res, results: [...(res.results || []), ...extra] };
			}
		}
		return target[prop](...args);
	}
	return new Proxy(stmt, {
		get(target, prop) {
			if (prop === "bind") return (...args) => wrapStatement(target.bind(...args), sql, rawDB);
			if (prop === "run" || prop === "all") {
				return (...args) => { counters.d1Statements += 1; return exec(target, prop, args); };
			}
			if (prop === "raw") {
				return async (...args) => {
					counters.d1Statements += 1;
					if (kind) {
						if (takeFault(kind + "-empty")) return [];
						if (takeFault(kind + "-error")) throw new Error("forced " + kind + " error");
						if (takeFault(kind + "-all")) {
							const res = await target.raw(...args);
							const header = res[0] || [];
							const all = await rawDB.prepare("SELECT a.name || '/' || f.id AS file_key FROM files f JOIN apps a ON a.id = f.app_id").raw({ columnNames: true });
							const ah = all[0] || [];
							const ai = ah.indexOf("file_key");
							const hi = header.indexOf("file_key");
							const have = new Set(res.slice(1).map((r) => r[hi]));
							const extra = all.slice(1).filter((r) => !have.has(r[ai])).map((r) => header.map((h) => r[ah.indexOf(h)]));
							return [header, ...res.slice(1), ...extra];
						}
					}
					return target.raw(...args);
				};
			}
			if (prop === "first" || prop === "exec") {
				return (...args) => { counters.d1Statements += 1; return target[prop](...args); };
			}
			const v = Reflect.get(target, prop, target);
			return typeof v === "function" ? v.bind(target) : v;
		},
	});
}
function targetFiles(files) {
	if (!files) return files;
	return new Proxy(files, {
		get(target, prop) {
			if (prop === "put") return async (key, value, opts) => {
				if (String(key).startsWith("exports/") && takeFault("export-put-error")) throw new Error("forced export put failure");
				return target.put(key, value, opts);
			};
			if (prop === "get") return async (key, opts) => {
				if (String(key).startsWith("exports/") && takeFault("export-get-error")) throw new Error("forced export get failure");
				const obj = await target.get(key, opts);
				if (!obj) return obj;
				if (String(key).startsWith("exports/") && takeFault("export-readback-corrupt")) {
					const bytes = new Uint8Array(await obj.arrayBuffer());
					if (bytes.length) bytes[0] ^= 1;
					return { key: obj.key, etag: obj.etag, httpMetadata: obj.httpMetadata, size: obj.size, uploaded: obj.uploaded, arrayBuffer: async () => bytes.buffer };
				}
				if (String(key).startsWith("exports/") && takeFault("export-readback-missing")) return null;
				return obj;
			};
			if (prop === "delete") return async (key) => {
				if (String(key).startsWith("exports/") && takeFault("export-delete-error")) throw new Error("forced export delete failure");
				return target.delete(key);
			};
			const v = Reflect.get(target, prop, target);
			return typeof v === "function" ? v.bind(target) : v;
		},
	});
}
function instrumentEnv(env) {
	if (!env.DB) return env;
	const db = new Proxy(env.DB, {
		get(target, prop) {
			if (prop === "prepare") return (sql) => wrapStatement(target.prepare(sql), sql, target);
			if (prop === "batch") return (stmts) => { counters.d1Statements += 1; return target.batch(stmts); };
			const v = Reflect.get(target, prop, target);
			return typeof v === "function" ? v.bind(target) : v;
		},
	});
	const files = targetFiles(env.FILES);
	return new Proxy(env, {
		get(target, prop) {
			if (prop === "DB") return db;
			if (prop === "FILES") return files;
			const v = Reflect.get(target, prop, target);
			return typeof v === "function" ? v.bind(target) : v;
		},
	});
}
function testControl(request, url) {
	const p = url.pathname;
	if (p === "/__internal/test/counters") {
		return new Response(JSON.stringify(counters), { headers: { "content-type": "application/json" } });
	}
	if (p === "/__internal/test/reset") {
		for (const k of Object.keys(counters)) counters[k] = 0;
		return new Response("ok");
	}
	if (p === "/__internal/test/fault") {
		const name = url.searchParams.get("name") ?? "";
		const count = Number(url.searchParams.get("count") ?? 1);
		if (count > 0) faults.set(name, count); else faults.delete(name);
		return new Response("ok");
	}
	if (p === "/__internal/test/gate") {
		const point = url.searchParams.get("point") ?? "";
		const action = url.searchParams.get("action") ?? "status";
		const gate = gates.get(point);
		if (action === "hold") {
			gates.set(point, { mode: "hold", arrived: 0, waiters: [] });
			return new Response(JSON.stringify({ point, mode: "hold" }), { headers: { "content-type": "application/json" } });
		}
		if (action === "pass") {
			gates.delete(point);
			if (gate) { gate.mode = "pass"; for (const r of gate.waiters) r(); gate.waiters = []; }
			return new Response("ok");
		}
		if (action === "release") {
			if (gate) { gate.mode = "pass"; for (const r of gate.waiters) r(); gate.waiters = []; }
			return new Response("ok");
		}
		return new Response(JSON.stringify({ point, arrived: gate?.arrived ?? 0, held: gate?.mode === "hold" }), { headers: { "content-type": "application/json" } });
	}
	return new Response("not found", { status: 404 });
}

const enc = new TextEncoder();
const encAws = (v) =>
	encodeURIComponent(String(v)).replace(/[!'()*]/g, (c) => "%" + c.charCodeAt(0).toString(16).toUpperCase());
const hex = (buf) => Array.from(new Uint8Array(buf), (b) => b.toString(16).padStart(2, "0")).join("");

async function hmac(key, text) {
	const k = await crypto.subtle.importKey("raw", key, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
	return new Uint8Array(await crypto.subtle.sign("HMAC", k, typeof text === "string" ? enc.encode(text) : text));
}
async function sha256hex(text) {
	const d = await crypto.subtle.digest("SHA-256", enc.encode(text));
	return hex(d);
}

async function presign(payload) {
	const endpoint = String(envSingleton.R2_ENDPOINT || "").replace(/\/+$/, "");
	const bucket = String(envSingleton.R2_BUCKET || "");
	if (!endpoint || !bucket) throw new Error("R2_ENDPOINT/R2_BUCKET not configured");
	const key = String(payload.key || "");
	const method = String(payload.method || "GET").toUpperCase();
	const ttl = Math.max(1, Math.trunc(Number(payload.ttl) || 300));
	const path = "/" + encodeURIComponent(bucket) + "/" + key.split("/").map((s) => encodeURIComponent(s)).join("/");
	const url = new URL(endpoint + path);
	const now = Math.floor(Date.now() / 1000);
	const amzDate = new Date(now * 1000).toISOString().replace(/[-:]/g, "").replace(/\.\d{3}Z$/, "Z");
	const date = amzDate.slice(0, 8);
	const region = String(envSingleton.R2_REGION || "auto");
	const accessKey = String(envSingleton.R2_ACCESS_KEY_ID || "");
	const secretKey = String(envSingleton.R2_SECRET_ACCESS_KEY || "");
	if (!accessKey || !secretKey) throw new Error("R2_ACCESS_KEY_ID/R2_SECRET_ACCESS_KEY not configured");
	const headers = { host: url.host };
	const names = ["host"];
	if (method === "PUT") {
		headers["content-type"] = String(payload.content_type || "application/octet-stream");
		headers["content-length"] = String(Math.trunc(Number(payload.content_length) || 0));
		names.push("content-type", "content-length");
	}
	names.sort();
	const signedHeaders = names.join(";");
	const canonicalHeaders = names.map((n) => `${n}:${String(headers[n]).trim().replace(/ +/g, " ")}\n`).join("");
	const params = [
		["X-Amz-Algorithm", "AWS4-HMAC-SHA256"],
		["X-Amz-Credential", `${accessKey}/${date}/${region}/s3/aws4_request`],
		["X-Amz-Date", amzDate],
		["X-Amz-Expires", String(ttl)],
		["X-Amz-SignedHeaders", signedHeaders],
	];
	if (payload.response_content_type) params.push(["response-content-type", String(payload.response_content_type)]);
	if (payload.response_content_disposition) params.push(["response-content-disposition", String(payload.response_content_disposition)]);
	if (payload.response_cache_control) params.push(["response-cache-control", String(payload.response_cache_control)]);
	const encoded = params.map(([k, v]) => [encAws(k), encAws(v)]);
	encoded.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));
	const canonicalQuery = encoded.map(([k, v]) => `${k}=${v}`).join("&");
	const canonicalRequest = [method, url.pathname, canonicalQuery, canonicalHeaders, signedHeaders, "UNSIGNED-PAYLOAD"].join("\n");
	const scope = `${date}/${region}/s3/aws4_request`;
	const stringToSign = ["AWS4-HMAC-SHA256", amzDate, scope, await sha256hex(canonicalRequest)].join("\n");
	let signingKey = await hmac(enc.encode("AWS4" + secretKey), date);
	signingKey = await hmac(signingKey, region);
	signingKey = await hmac(signingKey, "s3");
	signingKey = await hmac(signingKey, "aws4_request");
	const signature = hex(await hmac(signingKey, stringToSign));
	return `${url.origin}${url.pathname}?${canonicalQuery}&X-Amz-Signature=${signature}`;
}


async function postHeartbeat(env) {
	const url = env.HEARTBEAT_SWEEP_URL;
	if (!url) return;
	try {
		const res = await fetch(url, { method: "POST", signal: AbortSignal.timeout(5000) });
		if (res.status >= 300) console.error("vupload sweep heartbeat answered", res.status);
	} catch (e) {
		console.error("vupload sweep heartbeat failed:", e?.name ?? "Error");
	}
}

function stackFrames(stack) {
	if (!stack) return [];
	const frames = [];
	for (const line of String(stack).split("\n").slice(1, 20)) {
		const m = /^\s*at\s+(?:(.*?)\s+\()?(.*?):(\d+):(\d+)\)?$/.exec(line);
		if (m) frames.push({ function: m[1] || "<anonymous>", filename: m[2], lineno: Number(m[3]), colno: Number(m[4]), in_app: false });
	}
	return frames.reverse();
}

// Sentry/GlitchTip envelope: one error event, never request headers, bodies, keys or signed URLs.
async function reportGlitchTip(env, err, tags = {}) {
	const dsn = env.SENTRY_DSN;
	if (!dsn) return;
	try {
		const u = new URL(dsn);
		const key = decodeURIComponent(u.username || "");
		const project = u.pathname.replace(/^\/+/, "").split("/")[0];
		if (!key || !project) throw new Error("invalid SENTRY_DSN");
		const endpoint = `${u.protocol}//${u.host}/api/${project}/envelope/`;
		const eventId = crypto.randomUUID().replaceAll("-", "");
		const message = String(err?.message ?? err ?? "sweep failed");
		const event = {
			event_id: eventId,
			timestamp: Date.now() / 1000,
			platform: "javascript",
			level: "error",
			logger: "vupload",
			environment: env.SENTRY_ENVIRONMENT || "production",
			...(env.SENTRY_RELEASE ? { release: env.SENTRY_RELEASE } : {}),
			server_name: "vupload",
			message: { formatted: message },
			exception: {
				values: [{
					type: err?.name || "Error",
					value: message,
					...(err?.stack ? { stacktrace: { frames: stackFrames(err.stack) } } : {}),
				}],
			},
			tags: { service: "vupload", ...tags },
			sdk: { name: "vupload-worker", version: "0.1.0" },
		};
		const envelope = [
			JSON.stringify({ event_id: eventId, sent_at: new Date().toISOString() }),
			JSON.stringify({ type: "event" }),
			JSON.stringify(event),
		].join("\n") + "\n";
		const res = await fetch(endpoint, {
			method: "POST",
			headers: {
				"content-type": "application/x-sentry-envelope",
				"x-sentry-auth": `Sentry sentry_version=7, sentry_client=vupload-worker/0.1, sentry_key=${key}`,
			},
			body: envelope,
			signal: AbortSignal.timeout(5000),
		});
		if (res.status >= 300) console.error("vupload glitchtip report answered", res.status);
	} catch (e) {
		console.error("vupload glitchtip report failed:", e?.name ?? "Error");
	}
}

installOutboundFetch({
	timeoutMs: 20_000,
	before: async (input, init) => {
		let url;
		try { url = new URL(typeof input === "string" || input instanceof URL ? input : input.url); } catch { return undefined; }
		if (url.hostname === "r2.internal") {
			const key = url.searchParams.get("key") ?? "";
			if (url.pathname === "/head") {
				counters.r2Head += 1;
				const obj = await envSingleton.FILES.head(key);
				if (!obj) return new Response("not found", { status: 404 });
				let ct = "application/octet-stream";
				try {
					if (obj.httpMetadata?.contentType) ct = obj.httpMetadata.contentType;
					else if (typeof obj.writeHttpMetadata === "function") {
						const h = new Headers(); obj.writeHttpMetadata(h);
						ct = h.get("content-type") || ct;
					}
				} catch {}
				return new Response(JSON.stringify({ size: Number(obj.size), content_type: ct }), { status: 200, headers: { "content-type": "application/json" } });
			}
			if (url.pathname === "/delete") {
				counters.r2DeleteCalls += 1;
				counters.r2DeleteKeys += 1;
				await envSingleton.FILES.delete(key);
				return new Response(null, { status: 204 });
			}
			if (url.pathname === "/delete-many") {
				const raw = init?.body ? await new Response(init.body).text() : (typeof input === "string" || input instanceof URL ? "" : await input.text());
				const keys = JSON.parse(raw || "[]");
				if (Array.isArray(keys) && keys.length > 0) {
					if (keys.length > 1000) return new Response("too many keys", { status: 400 });
					counters.r2DeleteCalls += 1;
					counters.r2DeleteKeys += keys.length;
					const n = faults.get("delete-many") ?? 0;
					if (n > 0) { faults.set("delete-many", n - 1); return new Response("forced r2 delete failure", { status: 500 }); }
					await envSingleton.FILES.delete(keys);
				}
				return new Response(null, { status: 204 });
			}
			counters.r2Read += 1;
			const offset = Number(url.searchParams.get("offset") ?? 0);
			const length = Number(url.searchParams.get("length") ?? 0);
			const obj = await envSingleton.FILES.get(key, { range: length > 0 ? { offset, length } : undefined });
			if (!obj) return new Response("not found", { status: 404 });
			return new Response(await obj.arrayBuffer(), { status: 200, headers: { "content-type": "application/octet-stream" } });
		}
		if (url.hostname === "pause.internal") {
			const point = url.searchParams.get("point") ?? "";
			const gate = gates.get(point);
			if (!gate || gate.mode !== "hold") return new Response(null, { status: 204 });
			gate.arrived += 1;
			while (gates.get(point) === gate && gate.mode === "hold") await new Promise((resolve) => setTimeout(resolve, 10));
			return new Response(null, { status: 204 });
		}
		if (url.hostname === "presign.internal") {
			try {
				const raw = init?.body ? await new Response(init.body).text() : (typeof input === "string" || input instanceof URL ? "" : await input.text());
				const result = await presign(JSON.parse(raw || "{}"));
				return new Response(JSON.stringify({ url: result }), { status: 200, headers: { "content-type": "application/json" } });
			} catch (e) {
				return new Response(JSON.stringify({ error: String(e?.message ?? e) }), { status: 500, headers: { "content-type": "application/json" } });
			}
		}
		return undefined;
	},
});

function cleanHeaders(headers) {
	const h = new Headers(headers);
	for (const name of [...h.keys()]) if (name.toLowerCase().startsWith("x-vupload-")) h.delete(name);
	return h;
}

async function openState(env) {
	if (!env.DB) return "unopened";
	const row = await env.DB.prepare("SELECT opened_at, closed_at FROM move_guard WHERE id = 1 LIMIT 1").first();
	if (!row || !row.opened_at) return "unopened";
	if (row.closed_at) return "closed";
	return "open";
}

// --- The nightly export: by the timer, or now because the operator asked ---

/** Longer than a timer may run (15 minutes). One that began before that was cut off, and the next takes over from it. */
const EXPORT_MOST = 960_000;

/** Every export goes through here, so that two never run together. `make` does the work. */
async function exportOnce(env, make) {
	const now = Date.now();
	const mine = await env.DB.prepare("INSERT INTO export_job (id, state, started_ms) VALUES (1, 'running', ?1) ON CONFLICT (id) DO UPDATE SET state = 'running', asked = 0, started_ms = ?1, error = '' WHERE NOT (state = 'running' AND started_ms > ?2)").bind(now, now - EXPORT_MOST).run();
	if (!mine.meta.changes) return console.log("vupload: an export is running already");
	const ended = (state, error) => env.DB.prepare("UPDATE export_job SET state = ?, error = ? WHERE id = 1 AND started_ms = ?").bind(state, error, now).run();
	try {
		await make();
		await ended("done", "");
	} catch (e) {
		try { await ended("failed", String(e?.message ?? e).slice(0, 200)); } catch {}
		throw e;
	}
}

const exportAsked = async (env) => (await env.DB.prepare("SELECT asked FROM export_job WHERE id = 1").first())?.asked === 1;

/** The key of the move, compared in constant time. Without a proper one set there is no door. */
async function moveKey(request, env) {
	const want = String(env.LOADER_TOKEN ?? ""), got = request.headers.get("x-loader-token") ?? "";
	if (want.length < 32 || !got) return false;
	const digest = (s) => crypto.subtle.digest("SHA-256", new TextEncoder().encode(s));
	return crypto.subtle.timingSafeEqual(await digest(want), await digest(got));
}

/** POST /_load/export_now, for move/export_now.py: {"action":"ask"} wants an export now, and the minute timer makes it; anything else
 * says how it goes. Never what is in it. Nothing without the key: then it is an address like any other that isn't there. */
async function exportNow(request, env) {
	if (!(await moveKey(request, env))) return null;
	const say = (status, body) => new Response(JSON.stringify(body) + "\n", { status, headers: { "content-type": "application/json", "cache-control": "no-store" } });
	if (request.method !== "POST") return say(405, { error: "POST only" });
	let ask = false;
	try { ask = (await request.json())?.action === "ask"; } catch {}
	if (ask) {
		if ((await openState(env)) !== "open") return say(409, { error: "vUpload isn't open, and only an open app makes an export" });
		const res = await env.DB.prepare("INSERT INTO export_job (id, asked) VALUES (1, 1) ON CONFLICT (id) DO UPDATE SET asked = 1 WHERE NOT (state = 'running' AND started_ms > ?)").bind(Date.now() - EXPORT_MOST).run();
		if (!res.meta.changes) return say(409, { error: "an export is running" });
	}
	const job = await env.DB.prepare("SELECT asked, state, error FROM export_job WHERE id = 1").first();
	return say(ask ? 202 : 200, job?.asked ? { state: "asked", error: "" } : { state: job?.state ?? "none", error: job?.error ?? "" });
}

async function handle(request, env, ctx) {
	envSingleton = env;
	const hooks = String(env.VUP_TEST_HOOKS ?? "") === "1";
	const headers = cleanHeaders(request.headers);
	headers.set("x-vupload-now", String(Math.floor(Date.now() / 1000)));
	headers.set("x-vupload-now-us", String(Date.now() * 1000));
	const url = new URL(request.url);
	if (hooks && url.pathname.startsWith("/__internal/test/")) return testControl(request, url);
	if (url.pathname === "/_load/export_now") {
		const said = await exportNow(request, env);
		if (said) return said;
	}
	if (url.pathname.startsWith("/v1/")) {
		const st = await openState(env);
		if (st !== "open") {
			return new Response(JSON.stringify({ error: { code: "unavailable", message: st === "closed" ? "vUpload is closed" : "vUpload is not open yet" } }) + "\n", {
				status: 503,
				headers: { "content-type": "application/json", "cache-control": "no-store", "retry-after": "60" },
			});
		}
	}
	const knownMethod = request.method === "GET" || request.method === "HEAD" || request.method === "POST" || request.method === "PUT" || request.method === "PATCH" || request.method === "DELETE";
	if (!knownMethod) {
		return new Response(JSON.stringify({ error: { code: "not_found", message: "no such endpoint" } }) + "\n", {
			status: 404,
			headers: { "content-type": "application/json", "cache-control": "no-store" },
		});
	}
	let response;
	try {
		const body = request.method === "GET" || request.method === "HEAD" ? undefined : await request.arrayBuffer();
		const appEnv = hooks ? instrumentEnv(env) : env;
		response = await app.fetch(new Request(url, { method: request.method, headers, body }), appEnv, ctx);
	} catch (e) {
		console.error("vupload: request failed:", e?.stack ?? e);
		return new Response(JSON.stringify({ error: { code: "internal", message: "internal error" } }) + "\n", {
			status: 500,
			headers: { "content-type": "application/json", "cache-control": "no-store" },
		});
	}
	const out = new Headers(response.headers);
	if (response.status === 204 || response.status === 304) return new Response(null, { status: response.status, headers: out });
	return new Response(response.body, { status: response.status, headers: out });
}

export default {
	async fetch(request, env, ctx) {
		return handle(request, env, ctx);
	},
	async scheduled(event, env, ctx) {
		envSingleton = env;
		const cron = String(event.cron ?? "");
		// Every minute only to see whether the operator asked for an export.
		const minute = cron === "* * * * *";
		const job = minute || (cron && !cron.startsWith("*/15")) ? "export" : "sweep";
		const nowMs = event.scheduledTime ? new Date(event.scheduledTime).getTime() : Date.now();
		const nowSec = Math.floor(nowMs / 1000);
		const nowUs = nowSec * 1000000;
		const work = async () => {
			const res = await app.fetch(new Request(`http://vupload.internal/__internal/${job}`, {
				method: "POST",
				headers: {
					"x-vupload-internal": String(env.INTERNAL_KEY ?? ""),
					"x-vupload-now": String(nowSec),
					"x-vupload-now-us": String(nowUs),
				},
			}), String(env.VUP_TEST_HOOKS ?? "") === "1" ? instrumentEnv(env) : env, ctx);
			if (!res.ok) {
				let detail = "";
				try { detail = (await res.text()).slice(0, 200); } catch {}
				throw new Error(`${job} failed with HTTP ${res.status}${detail ? `: ${detail}` : ""}`);
			}
		};
		try {
			if (job === "export" && (await openState(env)) !== "open") return;
			if (minute && !(await exportAsked(env))) return;
			await (job === "export" ? exportOnce(env, work) : work());
			if (job === "sweep") await postHeartbeat(env);
		} catch (e) {
			console.error(`vupload ${job} failed:`, e?.message ?? e);
			await reportGlitchTip(env, e, { job });
			throw e;
		}
	},
};
