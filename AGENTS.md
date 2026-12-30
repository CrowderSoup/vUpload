# vUpload

Cloudflare Worker in Blood (`0.0.28`) with `blood-web`, D1, and R2. Read `README.md`, then `API.md`: `API.md` is the contract apps code against, so change it in the same commit as any API change.

- Build & unit tests: `npm run build` and `npm test` (`node tools/blood.mjs test app`).
- Integration checks: `npm run check` (`python3 dev/check_vupload.py`), plus `dev/check_batch_delete.py`, `dev/check_orders.py`, `dev/check_safety.py`, and `dev/check_sweep_telemetry.py`.
- Migrations are plain SQL in `migrations/`, applied in name order during deploy (`cf d1 migrations apply`). Never edit one that has shipped; add the next number.
- `app/vup_filetype.blood` decides what's allowed and what's served inline. A new type needs a real content check there and a test. Never make SVG, HTML, PDF or text inline.
- Never log headers, bodies, keys or signed URLs.
- Merging to `main` deploys to Cloudflare (Forgejo Actions → `ci/deploy.sh`).
