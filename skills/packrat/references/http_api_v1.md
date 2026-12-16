# packrat HTTP v1 Wire Reference

This document specifies the HTTP v1 API served by `packrat serve --http-listen HOST:PORT` (`scripts/http_server.py`).

## Startup and Server Configuration

Start the in-process HTTP server alongside the scheduler with:

```bash
packrat serve --http-listen HOST:PORT [--personal-db PATH] [--server-config PATH] [--trust-edge-proxy]
```

Binding to any non-loopback address (`localhost`, `127.0.0.1`, `::1`, and other loopback IP literals are loopback) fails at startup unless `--trust-edge-proxy` is set. Enabling `--trust-edge-proxy` also fails at startup unless at least one HMAC key is available in the configured environment variable (`PACKRAT_EDGE_HMAC_KEYS_JSON` by default).

Shared servers host public GitHub repositories only. Every write that introduces a repository checks visibility on GitHub and rejects private or inaccessible repositories with `403 private_repository`. Private repositories stay local via `packrat --local`.

When `--server-config PATH` is passed, `packrat` loads and validates a JSON object with these keys (unknown keys fail startup):

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `allowlisted_orgs` | `string[]` | `[]` | GitHub orgs or owners that non-admin callers can register via `POST /api/v1/repos` (matched case-insensitively). |
| `admin_users` | `string[]` | `[]` | Caller `owner_id` values with admin privileges (custom `git_url`, registering any public org, `DELETE /api/v1/repos/<owner>/<name>`). Matched case-insensitively. |
| `default_git_source` | `"managed" \| "none"` | `"managed"` | Default `git_source` when `POST /api/v1/repos` omits it. |
| `allowed_git_protocols` | `("https" \| "ssh")[]` | `["https"]` | URL schemes permitted for admin-supplied `git_url` values. Must be non-empty. |
| `disk_high_water_pct` | `number` | `85.0` | Disk usage percentage threshold above which new mirror registrations and snapshot export builds return `503 disk_high_water`. |
| `hmac_secret_env` | `string` | `"PACKRAT_EDGE_HMAC_KEYS_JSON"` | Environment variable name holding HMAC signing keys (or a path to a JSON key file). |
| `repos` | `object[]` | `[]` | Seed mirror repositories: `{"full_name": "owner/name", "default_branch"?: "...", "git_source"?: "managed"\|"none", "git_url"?: "..."}`. |

## Transport, Framing, and Standard Headers

The server speaks `HTTP/1.1` with a `120 s` socket idle/read timeout. Trailing slashes on request paths are stripped before routing (`split.path.rstrip("/") or "/"`). Only `GET`, `POST`, and `DELETE` are dispatched; other routes return `404 not_found`.

Request framing rules:

- Maximum request body size is `1 MiB` (`1,048,576` bytes). Larger bodies return `413 payload_too_large`.
- Chunked transfer encoding (`Transfer-Encoding` header present) is rejected with `400 bad_request`.
- `POST` requests require a valid non-negative integer `Content-Length` header and a non-empty JSON object body. `POST /api/v1/auth/link` is the one exception: it accepts an omitted or empty body when authenticating with a Bearer token.

Every response (including errors, `304`, and `503` overload responses) includes these headers:

```http
X-Content-Type-Options: nosniff
X-Frame-Options: DENY
Content-Security-Policy: default-src 'none'; frame-ancestors 'none'
Cache-Control: no-store
X-Packrat-Api-Version: 1
```

Clients check `X-Packrat-Api-Version` against `API_VERSION` (`"1"`) and fail with `version_mismatch` if the header is present and differs. Error responses on non-`GET` requests, or on `GET` requests that carry `Content-Length`, close the connection (`Connection: close`).

## Authentication and Caller Identity

### Loopback Mode (default)

When `--trust-edge-proxy` is off, every request authenticates as `owner_id = "local"` without checking edge headers.

### Edge Proxy Mode (`--trust-edge-proxy`)

In edge proxy mode, `packrat` expects an authenticating reverse proxy (over a loopback sidecar or mTLS hop) to sign every request. The proxy must attach both a caller identity header and an HMAC signature header:

1. Caller identity header (first non-empty value wins, whitespace-trimmed):
   - `X-Packrat-User`
   - `X-Packrat-Verified-User`
   - `X-Packrat-User-Email`
2. Signature header `X-Packrat-Edge-Sig`:
   - Format: `kid=<kid>,ts=<ts>,sig=<hex>`
   - Comma-separated `key=value` fields (`kid`, `ts`, `sig`). Duplicate keys, empty values, or non-digit `ts` return `401 unauthorized`.
   - `ts` is Unix epoch seconds (integer). Requests with `abs(now - ts) > 60` fail with `401 unauthorized`.
   - `sig` is the HMAC-SHA256 hex digest (compared case-insensitively via constant-time comparison) of the UTF-8 payload:

```text
{ts}\n{METHOD}\n{raw_path_with_query}\n{raw_user}
```

Details that matter when implementing an edge proxy:

- `METHOD` is uppercase (`GET`, `POST`, `DELETE`).
- `raw_path_with_query` is the exact request target as received on the HTTP request line (including any `?query=string` and any trailing slash before routing strips it).
- `raw_user` is the exact trimmed string from the winning identity header before lowercasing. After signature verification succeeds, `packrat` lowercases `raw_user` to form `owner_id`.

Example:

```http
GET /api/v1/changes?since=10&wait=5 HTTP/1.1
X-Packrat-User: Alice@Example.com
X-Packrat-Edge-Sig: kid=k1,ts=1700000000,sig=<hmac_sha256_hex>
```

Signed payload bytes for that request:

```text
1700000000\nGET\n/api/v1/changes?since=10&wait=5\nAlice@Example.com
```

HMAC key configuration (`$PACKRAT_EDGE_HMAC_KEYS_JSON` or `$<hmac_secret_env>`):

- Accepts either inline JSON text (starting with `{`) or a path to a JSON file.
- Accepts either a flat map `{"k1": "secret1", "k2": "secret2"}` or a wrapped object `{"keys": {"k1": "secret1"}}`.
- File-backed key configs are reloaded automatically when the file's `mtime`, `size`, or `inode` changes, enabling key rotation without restarting `packrat`.

### GitHub Identity and Optional Bearer Token

Callers can optionally associate their `owner_id` with a GitHub login in two ways:

- `Authorization: Bearer <gh-token>`: Verified via GitHub `GET /user` and cached in memory per `owner_id` for a `300 s` sliding TTL (keyed by token SHA-256). A valid token links `owner_id` to the verified GitHub login (`login_verified: true`) and supplies that caller's GitHub transport for visibility checks. Invalid or malformed tokens return `401 unauthorized`; GitHub rate limiting during verification returns `429 rate_limited` (`retryable: true`). `remote_client.py` forwards a Bearer token only over HTTPS or loopback when `forward_gh_token: true`.
- `X-Packrat-Github-User: <login>`: Unverified login hint. Applied only when no Bearer token is sent and the caller does not already have a verified link. Invalid logins or conflicts with an active verified handle are ignored on this passive header (use `POST /api/v1/auth/link` for explicit linking and error reporting).

## Limits and Concurrency Bounds

| Resource | Limit | Exceeded Response |
| :--- | :--- | :--- |
| Request body | `1 MiB` (`1,048,576` bytes) | `413 payload_too_large` |
| HTTP worker pool | `max(64, max_waiters + 32)` workers + `256` backlog | `503 server_busy` (`Retry-After: 1`, `retryable: true`) |
| Socket idle/read timeout | `120 s` | Connection closed |
| `POST /api/v1/sql` concurrency | `4` concurrent queries, `10 s` acquire timeout | `503 sql_busy` (`retryable: true`) |
| `POST /api/v1/sql` execution | `20 s` timeout, `16 MiB` stdout cap, `10,000` rows max | `504 query_timeout`, `413 result_too_large`, `413 too_many_rows` |
| `POST /api/v1/search` `limit` | Default `15`, min `1`, clamped to max `100` | Clamped (or `400 invalid_request` if `< 1`) |
| `POST /api/v1/watches` (`add`) | Max `50` item keys per request | `400 too_many_keys` |
| `POST /api/v1/refresh` | Max `50` item keys per request | `400 too_many_keys` |
| `GET /api/v1/changes` | Max `64` concurrent waiters; `wait` clamped to `60 s`; `limit` clamped to `500` | `429 too_many_waiters` (`retryable: true`) |
| `GET /api/v1/export` | Serialized builds (`1` at a time, `30 s` wait), `3600 s` cache TTL, gated by `disk_high_water_pct` | `503 export_busy` (`retryable: true`), `503 disk_high_water` |

## Error Envelope and Error Codes

Every non-2xx JSON response uses:

```json
{
  "error": {
    "code": "string",
    "message": "string",
    "retryable": false
  }
}
```

### Server Error Codes

| HTTP Status | `code` | `retryable` | Meaning |
| :--- | :--- | :--- | :--- |
| `400` | `bad_request` | `false` | Chunked `Transfer-Encoding` or missing/invalid `Content-Length`. |
| `400` | `invalid_json` | `false` | Empty body where required, invalid UTF-8/JSON, or non-object JSON root. |
| `400` | `invalid_request` | `false` | Missing or invalid parameter, query string, or field value. |
| `400` | `invalid_repo` | `false` | Repository slug is missing or not valid `owner/name`. |
| `400` | `invalid_item_key` | `false` | Item key is not valid `owner/name#number`. |
| `400` | `invalid_login` | `false` | GitHub login fails validation. |
| `400` | `login_mismatch` | `false` | `github_login` in `POST /api/v1/auth/link` does not match the Bearer token user. |
| `400` | `invalid_git_url` | `false` | `git_url` fails validation or uses a disallowed protocol. |
| `400` | `invalid_git_source` | `false` | `git_source` is not `"managed"` or `"none"`. |
| `400` | `invalid_branch` | `false` | `default_branch` fails branch-name validation. |
| `400` | `too_many_keys` | `false` | More than `50` keys sent to `POST /api/v1/watches` (`add`) or `POST /api/v1/refresh`. |
| `400` | `unknown_op` | `false` | Unrecognized operation key in `POST /api/v1/reader/batch`. |
| `400` | `not_mirror_repo` | `false` | `GET /api/v1/export` requested for an `items`-mode repository. |
| `400` | `forbidden_catalog` | `false` | SQL query references `kb`, uses `USE`, modifies `search_path`/`schema`, or calls a blocked dynamic SQL function. |
| `400` | `sql_error` | `false` | DuckDB returned a non-zero exit code (error text has local paths redacted). |
| `401` | `unauthorized` | `false` | Missing/invalid edge auth headers, expired timestamp, unknown `kid`, bad HMAC, or invalid Bearer token. |
| `403` | `forbidden` | `false` | Action requires admin privileges, org is not in `allowlisted_orgs`, or `local_path` was supplied. |
| `403` | `private_repository` | `false` | Repository is private or inaccessible on GitHub. |
| `404` | `not_found` | `false` | Unknown route or unregistered repository. |
| `409` | `delete_pending` | `true` | Target repository is marked `pending_delete` and draining. |
| `409` | `identity_conflict` | `false` | Unverified identity link attempted to claim an active verified GitHub login. |
| `413` | `payload_too_large` | `false` | Request body exceeds `1 MiB`. |
| `413` | `result_too_large` | `false` | SQL query stdout exceeded `16 MiB`. |
| `413` | `too_many_rows` | `false` | SQL query returned more rows than `limit_rows` (or `10,000`). |
| `429` | `rate_limited` | `true` | GitHub API rate limit reached during token verification or repo visibility check. |
| `429` | `too_many_waiters` | `true` | `GET /api/v1/changes` reached `64` concurrent long-poll waiters. |
| `500` | `sql_parse_error` | `false` | Failed to parse DuckDB JSON output. |
| `500` | `database_error` | `false` | Unexpected SQLite operational error. |
| `500` | `internal_error` | `false` | Unhandled server exception. |
| `503` | `server_busy` | `true` | Worker pool and connection backlog are full (`Retry-After: 1`). |
| `503` | `shutting_down` | `true` | Server is shutting down and draining requests. |
| `503` | `database_locked` | `true` | SQLite database is temporarily busy or locked. |
| `503` | `sql_busy` | `true` | All `4` DuckDB query slots stayed busy for `10 s`. |
| `503` | `duckdb_unavailable` | `false` | DuckDB binary could not be spawned. |
| `503` | `disk_high_water` | `false` | Disk usage is at or above `disk_high_water_pct`. |
| `503` | `export_busy` | `true` | Another snapshot export build held the build lock for `30 s`. |
| `504` | `query_timeout` | `false` | SQL query exceeded the `20 s` execution timeout. |

### Client CLI Exit Code Mapping (`remote_client.py`)

`remote_client.py` maps HTTP `401` and `code == "unauthorized"` to internal error code `auth_expired`, then exits with:

- `3` (`EXIT_LOCKED_RETRY`): `retryable: true` or `code == "database_locked"`.
- `5` (`EXIT_AUTH_EXPIRED`): `code == "auth_expired"` (including HTTP `401`).
- `2`: non-retryable `4xx` client/validation errors (`invalid_request`, `unknown_op`, `forbidden_catalog`, `too_many_keys`, `private_repository`, etc.).
- `1`: `5xx`, `version_mismatch`, or transport failures.

## Routes

### `GET /api/v1/health`

Returns service heartbeat, schema versions, disk status, rate-budget snapshots for GitHub, and caller identity.

Response (`200 OK`):

```json
{
  "pid": 12345,
  "started_at": "2026-12-16T10:00:00Z",
  "beat_at": "2026-12-16T12:00:00Z",
  "version": "1.0.0",
  "beat_age_s": 4,
  "last_ok_at": "2026-12-16T12:00:00Z",
  "consecutive_failed_ticks": 0,
  "graphql_remaining": 4800,
  "graphql_reset_at": 1700003600,
  "core_remaining": 4950,
  "core_reset_at": 1700003600,
  "active_leases": 2,
  "viewer_login": "octocat",
  "viewer_sets_synced_at": {"authored": "2026-12-16T11:55:00Z"},
  "status": "ok",
  "schema_version": 16,
  "views_version": "sha256...",
  "free_bytes": 10737418240,
  "used_pct": 42.5,
  "disk": {
    "free_bytes": 10737418240,
    "used_pct": 42.5,
    "high_water_pct": 85.0
  },
  "rate_budget": {
    "core": {"resource": "core", "limit": 5000, "remaining": 4950, "reset_at": 1700003600, "observed_at": 1700000000, "expired": false}
  },
  "owner_id": "alice@example.com",
  "login_verified": true
}
```

### `GET /api/v1/repos`

Lists active (non-`pending_delete`) repositories. `git_url` and `local_path` are omitted, and `git_source` is normalized to `"managed"` or `"none"`.

Query parameters:

- `mode` (optional): `"mirror"` or `"items"`. Any other non-empty value returns `400 invalid_request`.

Response (`200 OK`):

```json
{
  "repos": [
    {
      "repo_id": 1,
      "owner": "flutter",
      "name": "flutter",
      "full_name": "flutter/flutter",
      "mode": "mirror",
      "default_branch": "main",
      "git_source": "managed",
      "clone_status": "cloned",
      "last_indexed_sha": "abc123...",
      "local_tip": "abc123...",
      "size_bytes": 123456789,
      "git_poll": {
        "checked_at": "2026-12-16T12:00:00Z",
        "fetched_at": "2026-12-16T11:50:00Z",
        "remote_sha": "abc123...",
        "backoff_until": null,
        "last_error": null
      },
      "issues_watermark": "2026-12-16T11:55:00Z",
      "prs_watermark": "2026-12-16T11:55:00Z",
      "discussions_watermark": null,
      "last_full_sweep_at": "2026-12-16T06:00:00Z",
      "created_at": "2026-12-01T00:00:00Z",
      "updated_at": "2026-12-16T11:55:00Z",
      "counts": {"issues": 100, "pull_requests": 50},
      "backfill": {
        "issues": {"complete": true, "done_at": "2026-12-01T01:00:00Z", "cursor": null, "resumable": false},
        "prs": {"complete": true, "done_at": "2026-12-01T01:00:00Z", "cursor": null, "resumable": false},
        "discussions": {"complete": false, "done_at": null, "cursor": null, "resumable": false}
      },
      "warnings": []
    }
  ]
}
```

`clone_status` is one of `"none"`, `"pending"`, `"cloning"`, `"cloned"`, or `"error"`.

### `POST /api/v1/repos`

Registers an allowlisted public repository (or promotes an existing `items` repository) as a `mirror`.

Request body:

```json
{
  "full_name": "owner/name",
  "default_branch": "main",
  "git_source": "managed",
  "git_url": "https://github.com/owner/name.git"
}
```

| Field | Required | Default | Notes |
| :--- | :--- | :--- | :--- |
| `full_name` | Yes | | Must be valid `owner/name`. |
| `default_branch` | No | `"main"` | Validated git branch name. |
| `git_source` | No | `server_config.default_git_source` | `"managed"` or `"none"`. |
| `git_url` | No | `null` | Admin-only; scheme must be in `allowed_git_protocols`. |

Supplying `local_path` always returns `403 forbidden`. Non-admin callers receive `403 forbidden` if `git_url` is set or if `owner` is not in `allowlisted_orgs`. New mirror registrations also check `disk_high_water_pct` (`503 disk_high_water`), `pending_delete` (`409 delete_pending`), and public GitHub visibility (`403 private_repository`).

Response (`200 OK`):

```json
{
  "repo": { "...same shape as a GET /api/v1/repos entry..." }
}
```

### `DELETE /api/v1/repos/<owner>/<name>`

Admin-only soft delete. Marks the repository `pending_delete` so `PackratService` drains and removes it asynchronously. `<owner>` and `<name>` are URL-decoded before validation.

Errors: `403 forbidden` (non-admin), `400 invalid_repo`, `404 not_found`.

Response (`202 Accepted`):

```json
{
  "deleted": "owner/name",
  "repo_id": 1,
  "status": "pending_delete"
}
```

### `POST /api/v1/auth/link`

Links the caller's `owner_id` to a GitHub login in `personal.sqlite`.

Request body (optional or `{}` when `Authorization: Bearer <token>` is provided):

```json
{
  "github_login": "octocat"
}
```

Behavior:

- With `Authorization: Bearer <token>`: verifies the token against GitHub `GET /user` and links `owner_id` with `login_verified: true`. If `github_login` is also provided and does not match the token's login (case-insensitive, leading `@` stripped), returns `400 login_mismatch`.
- Without `Authorization: Bearer`: requires `github_login` (else `400 invalid_request`) and links with `login_verified: false`. Fails with `409 identity_conflict` if an active verified link already owns that login.

Response (`200 OK`):

```json
{
  "owner_id": "alice@example.com",
  "github_login": "octocat",
  "login_verified": true,
  "last_active_at": "2026-12-16T12:00:00Z",
  "updated_at": "2026-12-16T12:00:00Z"
}
```

### `POST /api/v1/search`

Runs hybrid (FTS5 BM25 + vector cosine RRF), lexical (`fts`), or semantic (`vector`) search across mirrored repositories. Untrusted repository prose in hits is wrapped in `<untrusted_repo_content source="...">...</untrusted_repo_content>`.

Request body:

```json
{
  "query": "scheduler lock contention",
  "mode": "hybrid",
  "limit": 15,
  "repo": "flutter/flutter",
  "kinds": ["issue", "pr"],
  "path_prefix": "packages/flutter/",
  "state": "OPEN"
}
```

| Field | Required | Default | Notes |
| :--- | :--- | :--- | :--- |
| `query` | Yes | | Non-empty search string. |
| `mode` | No | `"hybrid"` | One of `"hybrid"`, `"fts"`, `"vector"`. |
| `limit` | No | `15` | Integer `>= 1`, clamped to max `100`. |
| `repo` | No | `null` | Filter to one `owner/name` repository. |
| `kinds` | No | `[]` | Array of strings or comma-separated string (`issue`, `pr`, `discussion`, `commit`, `code_symbol`, `doc_section`). |
| `path_prefix` | No | `null` | File path prefix filter. `path` is accepted as an alias (`path_prefix` takes precedence). |
| `state` | No | `null` | Item state filter (for example `"OPEN"`, `"CLOSED"`, `"MERGED"`). |

Response (`200 OK`):

```json
{
  "hits": [
    {
      "chunk_id": "...",
      "repo_full_name": "flutter/flutter",
      "source_kind": "pr",
      "source_ref": "flutter/flutter#123",
      "title": "...",
      "snippet": "<untrusted_repo_content source=\"flutter/flutter#123\">\n...\n</untrusted_repo_content>",
      "rrf_score": 0.031,
      "bm25_rank": 1,
      "vector_rank": 2,
      "cosine_score": 0.82,
      "is_untrusted": true,
      "file_path": null,
      "item_number": 123
    }
  ],
  "repo_watermarks": {
    "flutter/flutter": {
      "repo_full_name": "flutter/flutter",
      "sync_watermark": "2026-12-16T11:55:00Z",
      "last_indexed_sha": "abc123...",
      "last_commit_at": "2026-12-16T11:00:00Z"
    }
  },
  "warnings": []
}
```

### `POST /api/v1/sql`

Executes read-only DuckDB SQL in a fresh locked-down `:memory:` subprocess (`memory_limit = '1GB'`, `threads = 2`, `enable_external_access = false`, `lock_configuration = true`).

Request body:

```json
{
  "query": "SELECT full_name, count(*) AS prs FROM v_prs GROUP BY 1",
  "raw": false,
  "limit_rows": 1000
}
```

| Field | Required | Default | Notes |
| :--- | :--- | :--- | :--- |
| `query` | Yes | | Non-empty DuckDB SQL string. |
| `raw` | No | `false` | When `false`, untrusted prose columns (`body`, `title`, `text`, `answer_body`, `message`, `content`, `docstring`, `payload_json`) are wrapped in `<untrusted_repo_content>`. |
| `limit_rows` | No | `10000` | Optional integer `>= 1`, clamped to `10,000`. Returning more rows than the cap fails with `413 too_many_rows`. |

Sandbox and caller-isolation rules:

- Queries must target `v_*` views only. Queries that reference the `kb` catalog, use `USE`, or change `search_path`/`schema` via `SET`/`RESET`/`PRAGMA` fail with `400 forbidden_catalog`. Calling dynamic SQL functions (`query()`, `query_table()`, `json_execute_serialized_sql()`) also fails with `400 forbidden_catalog`.
- Personal views (`v_watches`, `v_changes`, `v_viewer_items`, `v_notifications`, `v_service_health`) are replaced with temp tables populated strictly for the authenticated caller, filtering out `pending_delete` repositories. `v_api_calls` is exposed as an empty view.
- When a query returns `0` rows, the server runs `DESCRIBE` to populate `columns` with typed column metadata.

Response (`200 OK`):

```json
{
  "rows": [
    {"full_name": "flutter/flutter", "prs": 50}
  ],
  "columns": [
    {"name": "full_name", "type": "VARCHAR"},
    {"name": "prs", "type": "BIGINT"}
  ]
}
```

### `POST /api/v1/watches`

Adds, renews, or removes caller-scoped item leases.

Common required fields: `op` (`"add"`, `"renew"`, or `"remove"`), `consumer` (non-empty string), `consumer_id` (non-empty string).

#### `op: "add"`

Request body:

```json
{
  "op": "add",
  "consumer": "monitor",
  "consumer_id": "session-1",
  "keys": ["flutter/flutter#123"],
  "freshness_s": 120,
  "ttl_s": 900
}
```

`keys` must be a non-empty list of up to `50` `owner/name#number` keys (`400 too_many_keys` if over `50`). Unknown repositories are verified public on GitHub (`403 private_repository`) and auto-registered in `items` mode; repositories pending deletion fail with `409 delete_pending`. `freshness_s` (default `120`) and `ttl_s` (default `900`) must be integers `>= 1`.

Response (`200 OK`):

```json
{
  "leased": 1,
  "expires_at": 1700000900.0,
  "ttl_s": 900,
  "freshness_s": 120
}
```

#### `op: "renew"`

Request body:

```json
{
  "op": "renew",
  "consumer": "monitor",
  "consumer_id": "session-1",
  "keys": ["flutter/flutter#123"],
  "ttl_s": 900
}
```

`keys` is optional; omitting it renews all active leases for `(owner_id, consumer, consumer_id)`. `ttl_s` defaults to `900`.

Response (`200 OK`):

```json
{
  "renewed": 1,
  "ttl_s": 900
}
```

#### `op: "remove"`

Request body:

```json
{
  "op": "remove",
  "consumer": "monitor",
  "consumer_id": "session-1",
  "keys": ["flutter/flutter#123"]
}
```

`keys` is optional; omitting it removes all leases for `(owner_id, consumer, consumer_id)`.

Response (`200 OK`):

```json
{
  "removed": 1
}
```

### `POST /api/v1/refresh`

Queues an immediate high-priority refresh for up to `50` public items. Unknown repositories are verified public on GitHub (`403 private_repository`) and auto-registered in `items` mode; `pending_delete` repositories return `409 delete_pending`.

Request body:

```json
{
  "keys": ["flutter/flutter#123", "flutter/flutter#456"]
}
```

Response (`200 OK`):

```json
{
  "queued": 2,
  "requested": 2
}
```

### `GET /api/v1/changes`

Long-poll caller-scoped change feed.

Query parameters:

- `since` (optional, default `0`, integer `>= 0`): sequence cursor.
- `wait` (optional, default `0.0`, float `>= 0.0`, clamped to `60.0`): seconds to wait for new changes before returning.
- `limit` (optional, default `500`, integer `>= 1`, clamped to `500`): maximum change rows returned.

Cursor reset behavior: if `since < min_seq` or `since > max_seq`, the server returns immediately with `reset: true` and the current `max_seq` so the caller can re-anchor its cursor:

```json
{
  "seq": 42,
  "truncated": false,
  "reset": true,
  "changes": []
}
```

Normal response (`200 OK`):

```json
{
  "seq": 45,
  "truncated": false,
  "changes": [
    {
      "seq": 45,
      "item_key": "flutter/flutter#123",
      "kind": "checks",
      "fields": ["rollup_state"],
      "at": "2026-12-16T12:00:00Z"
    }
  ]
}
```

### `POST /api/v1/reader/batch`

Executes typed read-only batch operations inside a single consistent SQLite read snapshot, excluding `pending_delete` repositories.

Request body: either `{"ops": { ... }}` or the operations map directly at the top level.

Supported operation keys:

- `health`: `true`
- `viewer_items`: `true` or `{"sets"?: [...], "repo"?: "owner/name"}`
- `items`: `{"keys": [...], "include_live"?: true, "include_basic"?: true, "include_issues"?: true, "include_mentions"?: true}`
- `known_keys`: `{"keys": [...]}`
- `stack_neighbors`: `{"keys": [...]}`
- `repo_probe`: `{"repo": "owner/name"}`
- `context`: `{"repo": "owner/name", "files"?: [...], "exclude_pr"?: 42, "exclude_head_sha"?: "..."}`
- `review_signals`: `{"repo": "owner/name", "target_pr"?: 42, "files"?: [...]}`

Unrecognized operation keys return `400 unknown_op`. See [reader_contract.md](reader_contract.md) for the full input and output shapes of each operation.

Response (`200 OK`): JSON object containing one key per requested operation.

### `GET /api/v1/export`

Streams a scrubbed, FTS5-rebuilt single-repository SQLite snapshot for a registered `mirror` repository.

Query parameters:

- `repo` (required): `owner/name`.

Request headers:

- `If-None-Match` (optional): matched against the snapshot `ETag` (weak `W/` prefixes and `*` are supported). When matched, returns `304 Not Modified` with the `ETag` header and standard security headers.

Caching and concurrency:

- Snapshots are cached on disk per repository for `3600 s` while the repository's backfill state, sync watermark, and `last_indexed_sha` remain unchanged.
- Concurrent requests for the same repository coalesce on a per-repo lock. Across different repositories, cache builds are serialized (`1` at a time, `30 s` wait -> `503 export_busy`) and gated by `disk_high_water_pct` (`503 disk_high_water`).

Errors: `400 invalid_repo`, `404 not_found`, `400 not_mirror_repo`, `409 delete_pending`, `503 disk_high_water`, `503 export_busy`.

Response (`200 OK`):

- `Content-Type: application/vnd.sqlite3`
- `Content-Length: <bytes>`
- `ETag: "<repo_id>-<done_backfills>-<sync_watermark>-<last_indexed_sha|none>-<dest_bytes>"`
- Body: raw SQLite database bytes.
