# Ideas (do not build without Aaron's approval)

- **Upload URLs can overwrite already-checked files for their 15-minute lifetime**: a presigned
  PUT URL is valid until `expires_at`; re-PUTting to it can replace the bytes (and declared type,
  though size/type are pinned) after `complete` already checked and exposed the file. Today's Go
  server has the same behaviour. A future fix could make complete consume/revoke the upload URL or
  use a one-time PUT/version check; do not change it now.

- **`If-None-Match: *` on presigned PUT URLs (not built, 2026-12-28)**: R2/S3 supports
  conditional writes, and the Worker could sign `if-none-match: *` into the presigned PUT URL, but
  the signed header would then be mandatory on every request. vTodo's MCP tool
  `t17_tool_create_attachment_upload` builds its documented `curl` command with only
  `Content-Type` (`worker/app/t17_mcp_tools.blood:800`), even though the API returns
  `upload_headers`; vTodo/vHub response parity tests also expect `upload_headers` to be exactly
  `{"Content-Type": ...}`. Signing an extra header would make that curl command (and any old client
  or agent that sends only the documented `Content-Type`) fail with 403, so it cannot be done
  without changing vTodo's client and MCP tool first. Left out on purpose; keeping the overwrite
  window is the same as today's Go server.
