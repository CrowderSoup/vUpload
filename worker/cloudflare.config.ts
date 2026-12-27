import { bindings, defineConfig } from "cf/config";

// vUpload is internal only: no public route or hostname. vTodo/vHub reach it through service
// bindings (VUPLOAD). Clients only load the short-lived presigned R2 S3 URLs it returns.
export default defineConfig({
	worker: {
		name: process.env.VUPLOAD_WORKER || "vupload",
		compatibilityDate: "2026-12-22",
		entrypoint: "./worker.js",
		workersDev: false,
		previewUrls: false,
		triggers: [{ type: "scheduled", schedule: "*/15 * * * *" }, { type: "scheduled", schedule: "0 3 * * *" }],
		env: {
			DB: bindings.d1({ name: process.env.VUPLOAD_D1_NAME || "vupload", id: process.env.VUPLOAD_D1_ID ?? "00000000-0000-4000-8000-000000000000" }),
			FILES: bindings.r2({ name: process.env.VUPLOAD_BUCKET || "crowdersoup-vupload" }),
			R2_ENDPOINT: bindings.text(process.env.VUPLOAD_S3_ENDPOINT || ""),
			R2_BUCKET: bindings.text(process.env.VUPLOAD_BUCKET || "crowdersoup-vupload"),
			R2_REGION: bindings.text(process.env.VUPLOAD_S3_REGION || "auto"),
			R2_ACCESS_KEY_ID: bindings.secret(),
			R2_SECRET_ACCESS_KEY: bindings.secret(),
			// Authenticates the cron triggers' internal sweep/export calls. Empty: those routes answer 404 and the cron fails.
			INTERNAL_KEY: bindings.secret(),
			// Optional: GlitchTip heartbeat URL for the sweep and the project DSN for sweep error reports.
			HEARTBEAT_SWEEP_URL: bindings.secret(),
			SENTRY_DSN: bindings.secret(),
		},
	},
});
