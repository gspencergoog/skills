# packrat HTTP v1 Wire Reference

This document specifies the HTTP v1 API served by `packrat serve --http-listen HOST:PORT`.

## Transport, Auth, and Versioning

- **API Version Header**: Every response includes `X-Packrat-Api-Version: 1`. Clients compare this header against `API_VERSION` and fail with `version_mismatch` on mismatch.
- **Fail-Closed Loopback Guard**: Binding to a non-loopback address requires `--trust-edge-proxy` and at least one valid HMAC key in `PACKRAT_EDGE_HMAC_KEYS_JSON` (or `server_config.hmac_secret_env`) at startup.
- **Edge Proxy Authentication (`--trust-edge-proxy`)**:
  - `X-Packrat-User` (or `X-Packrat-Verified-User`, `X-Packrat-User-Email`): authenticated caller `owner_id`.
  - `X-Packrat-Edge-Sig`: `v1:<kid>:<epoch_s>:<hmac_sha256_hex>` over `f"{ts}\n{method}\n{raw_path_with_query}\n{raw_user}"` (`max_skew_s = 60`). Assumes a loopback sidecar or mTLS hop between the edge proxy and `packrat`.
  - Optional `Authorization: Bearer <gh-token>` (forwarded only over HTTPS or loopback when client `forward_gh_token: true`) and `X-Packrat-Github-User` (unverified login hint).
- **Limits & Bounds**:
  - Request body cap: `1 MiB` (`HTTP 413`, chunked request bodies rejected).
  - HTTP/1.1 socket idle/read timeout: `120 s`.
  - Bounded worker pool (`max(64, max_waiters + 32)`); overload returns `503 server_busy`.
  - `/api/v1/sql` DuckDB semaphore: `4` concurrent queries, `10 s` acquire timeout (`503 sql_busy`).
  - `/api/v1/watches` `add`: max `50` keys per request (`400 too_many_keys`).
  - `/api/v1/refresh`: max `50` keys per request (`400 too_many_keys`).
  - `/api/v1/changes`: max `64` concurrent long-poll waiters (`429 too_many_waiters`), max `500` rows per response.
  - `/api/v1/export`: serialized cache builds (`BoundedSemaphore(1)`) gated by `disk_high_water_pct` (`503 disk_high_water`).
- **Public-Only Guarantee**: Shared servers host public repositories only. Private repositories remain local via `packrat --local`.

## Error Envelope

Every non-2xx JSON error uses:

```json
{
  "error": {
    "code": "string",
    "message": "string",
    "retryable": false
  }
}
```

CLI exit code mapping in `remote_client.py`:
- `3` (`EXIT_LOCKED_RETRY`): `retryable: true` or `code == "database_locked"`.
- `5` (`EXIT_AUTH_EXPIRED`): `code == "auth_expired"`.
- `2`: non-retryable `4xx` client/validation errors (`invalid_request`, `unknown_op`, `forbidden_catalog`, `too_many_keys`, `private_repository`).
- `1`: `5xx` or transport failures.

## Routes

### GET Routes

| Route | Purpose |
| :--- | :--- |
| `GET /api/v1/health` | Service health, `schema_version`, `views_version`, `beat_age_s`, rate budget, and caller `viewer_login`. |
| `GET /api/v1/repos` | Lists registered repositories (`git_url` and `local_path` redacted) with per-repo counts and watermarks. |
| `GET /api/v1/changes` | Long-poll caller-scoped change feed (`?since=<seq>&wait=<0..60>&limit=<1..500>`). |
| `GET /api/v1/export` | Streams a scrubbed, FTS5-rebuilt single-repository SQLite snapshot (`?repo=owner/name`, supports `If-None-Match` ETag). |

### POST Routes

| Route | Request Fields | Purpose |
| :--- | :--- | :--- |
| `POST /api/v1/auth/link` | `{"github_user": "<login>"}` | Links caller `owner_id` to a GitHub login (verified when Bearer token is forwarded). |
| `POST /api/v1/repos` | `{"full_name": "owner/name", "default_branch"?: "...", "git_source"?: "managed"\|"none"}` | Registers an allowlisted public repository as a mirror. |
| `POST /api/v1/search` | `{"query": "...", "mode"?: "hybrid"\|"fts"\|"vector", "limit"?: 12, "repo"?: "...", "kind"?: [...], "path"?: "...", "state"?: "..."}` | Runs hybrid/FTS/vector search with `<untrusted_repo_content>` wrapping. |
| `POST /api/v1/sql` | `{"sql": "SELECT ...", "raw"?: false}` | Runs read-only sandboxed DuckDB SQL over `v_*` views only (`kb.*` catalog access and bypass functions rejected with `400 forbidden_catalog`). |
| `POST /api/v1/watches` | `{"op": "add"\|"renew"\|"remove", "consumer": "...", "consumer_id": "...", "keys"?: [...], "freshness_s"?: 120, "ttl_s"?: 900}` | Adds, renews, or removes caller leases. |
| `POST /api/v1/refresh` | `{"keys": ["owner/name#123", ...]}` | Queues immediate hot refresh for up to 50 public items. |
| `POST /api/v1/reader/batch` | `{"ops": {"health"?: true, "viewer_items"?: ..., "items"?: ..., "known_keys"?: ..., "stack_neighbors"?: ..., "repo_probe"?: ..., "context"?: ..., "review_signals"?: ...}}` | Executes typed reader batch operations; unknown op keys fail with `400 unknown_op`. |

### DELETE Routes

| Route | Purpose |
| :--- | :--- |
| `DELETE /api/v1/repos/<owner>/<name>` | Admin-only soft-delete (`pending_delete`) drained asynchronously by `PackratService`. |
