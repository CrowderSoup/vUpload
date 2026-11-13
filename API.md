# vUpload API (v1)

Base URL inside the droplet's Docker network: `http://vupload:8080`.
Every `/v1` call sends `Authorization: Bearer <app key>`. Bodies and responses
are JSON. An app only ever sees its own files: another app's file id is a 404.

Errors are `{"error": {"code": "...", "message": "..."}}`:

| Status | code | When |
|---|---|---|
| 400 | `invalid_request` | bad JSON, unknown field, bad owner/filename/size |
| 401 | `unauthorized` | missing or unknown key |
| 404 | `not_found` | no such file for this app |
| 409 | `quota_exceeded` | the owner's total (including pending uploads) would pass the limit |
| 409 | `upload_missing` | `complete` before anything was PUT. The file stays pending; retry. |
| 409 | `not_ready` | asked for a download URL of a pending file |
| 413 | `file_too_large` | size is over the per-file limit |
| 415 | `unsupported_type` | type isn't in the app's allowlist |
| 422 | `upload_rejected` | `complete` found the wrong size, type or content. The upload is deleted. |

**owner** is an opaque string the app chooses, scoped to that app: 1–200 of
`A–Z a–z 0–9 : . _ @ -`. vTodo uses `workspace:<id>`.

A **file** looks like:

```json
{"id": "6f1c…", "owner": "workspace:12", "filename": "receipt.pdf",
 "content_type": "application/pdf", "size": 48213, "status": "ready",
 "created_at": "2026-11-13T18:00:00Z", "completed_at": "2026-11-13T18:00:04Z"}
```

`filename` is for display only. Control characters are dropped, `/` and `\`
become `_`, and it's cut to 255 characters.

## `POST /v1/uploads`

```json
{"owner": "workspace:12", "filename": "receipt.pdf", "content_type": "application/pdf", "size": 48213}
```

`content_type` is lowercased and its parameters dropped. → **201**

```json
{"file": {…, "status": "pending"},
 "upload_url": "https://crowdersoup-vupload.sfo3.digitaloceanspaces.com/vtodo/6f1c…?X-Amz-…",
 "upload_method": "PUT",
 "upload_headers": {"Content-Type": "application/pdf"},
 "expires_at": "2026-11-13T18:15:00Z"}
```

The device then PUTs exactly `size` bytes to `upload_url` with those headers
(`curl -T file -H 'Content-Type: application/pdf' "$url"` works). The URL lasts
15 minutes. Any other length or type gets a 403 from Spaces.

## `POST /v1/files/{id}/complete`

No body. → **200** with the file, `status: "ready"`. Calling it again on a ready
file returns 200. Errors: `upload_missing` (409, retry after the PUT) and
`upload_rejected` (422, gone: start a new upload).

Pending files that are never completed are removed after 24 hours.

## `GET /v1/files/{id}`

→ **200** with the file.

## `GET /v1/files/{id}/url?disposition=inline|attachment`

→ **200** `{"url": "…", "disposition": "attachment", "expires_at": "…"}`, a
presigned GET that lasts 5 minutes. It's `attachment` (download, with the
filename) unless you ask for `inline` and the file is PNG, JPEG, WebP or GIF.
`disposition` in the response says which you got. Text is served with
`charset=utf-8`. Redirect the user to it, and don't store it.

## `DELETE /v1/files/{id}`

→ **204**. Deletes the object, then the record. The bucket keeps the bytes as a
noncurrent version for 30 days.

## `GET /v1/owners/{owner}/usage`

→ **200** `{"bytes": 1048576, "files": 3, "limit_bytes": 1073741824}`. `bytes`
includes pending uploads, and `files` counts ready ones.

## `DELETE /v1/owners/{owner}`

→ **200** `{"deleted": 12}`. Everything that owner has in the calling app, pending
or ready. Safe to retry. Use it for workspace and account deletion.

## `GET /healthz`

No auth. → **200** `{"status": "ok"}` when the database answers.
