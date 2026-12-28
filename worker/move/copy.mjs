#!/usr/bin/env node
// Copy vUpload objects from Spaces (source S3) to R2 (target S3) with the same keys,
// content types and bytes. Restartable: existing matching objects are skipped. Pass --prune
// on the short second pass to remove target keys that are no longer in the source.
// Usage: [SPACES_* R2_* VUPLOAD_D1_ID|VUPLOAD_D1_SQLITE] node worker/move/copy.mjs [--prune]
import { die, openD1, readArgs, refuseIfOpened, sourceStore, targetStore, together } from "./lib.mjs";

const { flags } = readArgs();
const prune = flags.prune === true;
const pauseMs = Math.max(0, Number(process.env.MOVE_COPY_PAUSE_MS || 0));
const source = sourceStore();
const target = targetStore();
const d1 = await openD1(flags);
try {
refuseIfOpened(d1);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const sourceEntries = await source.list();
const sourceByKey = new Map(sourceEntries.map((e) => [e.key, e]));
// The sizes are those of the listings: an answer to HEAD may come without one.
const targetSizes = new Map((await target.list()).map((e) => [e.key, e.size]));
let copied = 0, skipped = 0, pruned = 0;
await together(sourceEntries, async (entry) => {
	const [src, dst] = await Promise.all([source.head(entry.key), targetSizes.has(entry.key) ? target.head(entry.key) : null]);
	if (!src) return; // deleted from source while copying (old app is still running during the bulk pass)
	if (dst && targetSizes.get(entry.key) === entry.size && dst.etag === src.etag && dst.contentType === src.contentType) {
		skipped++;
	} else {
		const obj = await source.get(entry.key);
		if (!obj) return;
		if (obj.size !== entry.size) throw new Error(`source ${entry.key} changed size while reading (${entry.size} -> ${obj.size}); rerun the pass`);
		await target.put(entry.key, obj.bytes, obj.contentType);
		copied++;
	}
	if (pauseMs) await sleep(pauseMs);
});
if (prune) {
	const targetEntries = await target.list();
	for (const t of targetEntries) {
		if (!sourceByKey.has(t.key)) {
			await target.delete(t.key);
			pruned++;
		}
	}
}
console.log(`Copied ${copied}, skipped ${skipped}, pruned ${pruned}; source objects=${sourceEntries.length}`);
} finally {
	d1.close();
}
