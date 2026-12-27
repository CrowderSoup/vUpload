# Ideas (do not build without Aaron's approval)

- **Upload URLs can overwrite already-checked files for their 15-minute lifetime**: a presigned
  PUT URL is valid until `expires_at`; re-PUTting to it can replace the bytes (and declared type,
  though size/type are pinned) after `complete` already checked and exposed the file. Today's Go
  server has the same behaviour. A future fix could make complete consume/revoke the upload URL or
  use a one-time PUT/version check; do not change it now.
