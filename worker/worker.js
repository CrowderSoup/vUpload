// vUpload's Worker entry: Artery's app plus local internal bridges for R2 range reads and
// AWS SigV4 presigned URLs (clients PUT/GET R2 directly; the Worker never sends those URLs
// itself). No public route or hostname is configured.
import app from "./build/worker.js";
import { installOutboundFetch } from "./vendor/vsuite/js/fetch.mjs";

let envSingleton = null;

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

installOutboundFetch({
	timeoutMs: 20_000,
	before: async (input, init) => {
		let url;
		try { url = new URL(typeof input === "string" || input instanceof URL ? input : input.url); } catch { return undefined; }
		if (url.hostname === "r2.internal") {
			const key = url.searchParams.get("key") ?? "";
			const offset = Number(url.searchParams.get("offset") ?? 0);
			const length = Number(url.searchParams.get("length") ?? 0);
			const obj = await envSingleton.FILES.get(key, { range: length > 0 ? { offset, length } : undefined });
			if (!obj) return new Response("not found", { status: 404 });
			return new Response(await obj.arrayBuffer(), { status: 200, headers: { "content-type": "application/octet-stream" } });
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

async function handle(request, env, ctx) {
	envSingleton = env;
	const headers = cleanHeaders(request.headers);
	headers.set("x-vupload-now", String(Math.floor(Date.now() / 1000)));
	headers.set("x-vupload-now-us", String(Date.now() * 1000));
	const url = new URL(request.url);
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
		response = await app.fetch(new Request(url, { method: request.method, headers, body }), env, ctx);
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
		try {
			const res = await app.fetch(new Request("http://vupload.internal/__internal/sweep", { method: "POST", headers: { "x-vupload-internal": "1", "x-vupload-now": String(Math.floor(Date.now() / 1000)), "x-vupload-now-us": String(Date.now() * 1000) } }), env, ctx);
			if (res.status >= 500) console.error("vupload sweep answered", res.status);
		} catch (e) {
			console.error("vupload sweep failed:", e?.message ?? e);
		}
	},
};
