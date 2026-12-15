"""Data models, vector serialization helpers, and untrusted-content framing for packrat."""

from __future__ import annotations

import hashlib
import math
import os
import re
import struct
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol, TypedDict, runtime_checkable

EMBEDDING_DIM = 384
_PACK_FORMAT = f"<{EMBEDDING_DIM}f"
_PACK_BYTE_LEN = EMBEDDING_DIM * 4
_CLOSING_UNTRUSTED_RE = re.compile(
    r"</\s*untrusted_repo_content\b[^>]*>", re.IGNORECASE
)

EXIT_LOCKED_RETRY = 3
"""CLI exit code signaling transient SQLite lock contention that callers may retry."""

EXIT_AUTH_EXPIRED = 5
"""CLI exit code signaling expired or missing remote authentication."""

API_VERSION = "1"
"""Wire protocol version advertised in `X-Packrat-Api-Version`."""

PERSONAL_VIEWS: tuple[str, ...] = (
    "v_watches",
    "v_changes",
    "v_viewer_items",
    "v_notifications",
    "v_service_health",
    "v_api_calls",
)
"""Canonical list of per-caller views replaced by the multi-user SQL sandbox."""

UNTRUSTED_PROSE_COLUMNS: frozenset[str] = frozenset(
    {
        "body",
        "title",
        "text",
        "answer_body",
        "message",
        "content",
        "docstring",
        "payload_json",
    }
)
"""Column names carrying untrusted external repository prose wrapped by `packrat sql`."""

GIT_BACKFILL_COLUMNS: tuple[str, ...] = (
    "commits_backfill_cursor",
    "commits_backfill_done_at",
    "parser_fingerprint",
)
"""Git commit history backfill and symbol-parser fingerprint columns on `repos`."""

CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".py",
        ".dart",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".swift",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
    }
)
"""Source code file extensions indexed into `code_symbols`."""

MARKDOWN_EXTENSIONS: frozenset[str] = frozenset({".md", ".mdx"})
"""Documentation file extensions indexed into `doc_sections`."""

SCRIPTS_HASH_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {".build", ".dart_tool", "build", "__pycache__", "node_modules", "fixtures"}
)
"""Directory names skipped when hashing packrat's script and parser source trees."""

SYMBOL_KINDS: tuple[str, ...] = (
    "class",
    "mixin",
    "enum",
    "enum_value",
    "extension",
    "extension_type",
    "interface",
    "protocol",
    "struct",
    "object",
    "namespace",
    "typedef",
    "function",
    "method",
    "constructor",
    "getter",
    "setter",
    "field",
    "variable",
)
"""Canonical code symbol kinds accepted by `decode_symbol` and stored in `code_symbols`."""

SymbolKind = Literal[
    "class",
    "mixin",
    "enum",
    "enum_value",
    "extension",
    "extension_type",
    "interface",
    "protocol",
    "struct",
    "object",
    "namespace",
    "typedef",
    "function",
    "method",
    "constructor",
    "getter",
    "setter",
    "field",
    "variable",
]

RepoMode = Literal["mirror", "items"]
GitSource = Literal["none", "path", "managed"]
BackfillStream = Literal["issues", "prs", "discussions"]
SourceKind = Literal[
    "issue", "pr", "discussion", "commit", "code_symbol", "doc_section"
]
ParentKind = Literal["pr", "issue"]
ChangeKind = Literal[
    "pr",
    "checks",
    "review_requests",
    "reviews",
    "threads",
    "comments",
    "notification",
    "viewer",
]


def iso_at(now: float | None = None) -> str:
    """Formats epoch seconds (default: now) as ISO-8601 UTC with second precision."""
    moment = time.time() if now is None else now
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_iso() -> str:
    """Returns the current UTC timestamp in ISO-8601 format."""
    return iso_at()


def normalize_utc_iso(raw: str | None) -> str:
    """Converts an ISO-8601 timestamp (including non-UTC offsets) to second-precision UTC `Z`.

    Non-ISO placeholders (such as empty strings or synthetic test markers) are
    returned stripped without raising.
    """
    if not raw:
        return ""
    text = raw.strip()
    if not text:
        return ""
    candidate = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        return text
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


_PARSER_SOURCE_SUFFIXES = (".py", ".dart", ".swift", ".json", ".md")


def _iter_parser_source_files(base: Path) -> list[tuple[str, Path]]:
    """Collects `(rel_posix_path, path)` pairs for text sources under `base/parsers`."""
    parsers_dir = base / "parsers"
    if not parsers_dir.is_dir():
        return []
    found: list[tuple[str, Path]] = []
    for root, dirnames, filenames in os.walk(parsers_dir):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in SCRIPTS_HASH_EXCLUDED_DIRS and not d.startswith(".")
        )
        root_path = Path(root)
        for fname in sorted(filenames):
            if not fname.endswith(_PARSER_SOURCE_SUFFIXES):
                continue
            path = root_path / fname
            if path.is_file() and not path.is_symlink():
                found.append((path.relative_to(base).as_posix(), path))
    return found


def compute_scripts_sha256(scripts_dir: Path | None = None) -> str:
    """Computes a deterministic SHA-256 hex digest over packrat's runtime scripts and parser sources."""
    base = (
        Path(scripts_dir)
        if scripts_dir is not None
        else Path(__file__).resolve().parent
    )
    hasher = hashlib.sha256()
    candidates: list[tuple[str, Path]] = []
    for path in base.iterdir():
        if not path.is_file():
            continue
        name = path.name
        if name.endswith(".sql") or (
            name.endswith(".py")
            and not name.startswith("test_")
            and not name.startswith("benchmark_")
        ):
            candidates.append((name, path))
    candidates.extend(_iter_parser_source_files(base))
    for rel_name, path in sorted(candidates, key=lambda item: item[0]):
        hasher.update(rel_name.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(path.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()


def compute_content_sha256(title: str, text: str) -> str:
    """Computes a stable SHA-256 hex digest over normalized title and body text."""
    payload = f"{title.strip()}\n{text.strip()}".encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()


def l2_normalize(vec: Sequence[float]) -> tuple[float, ...]:
    """L2-normalizes a sequence of floats to unit length."""
    sum_sq = sum(v * v for v in vec)
    if sum_sq <= 0.0:
        return tuple(0.0 for _ in vec)
    inv = 1.0 / math.sqrt(sum_sq)
    return tuple(v * inv for v in vec)


def unpack_f32_vector(blob: bytes) -> tuple[float, ...]:
    """Unpacks a little-endian IEEE-754 float32 BLOB into a 384-float tuple."""
    if len(blob) != _PACK_BYTE_LEN:
        raise ValueError(f"Expected {_PACK_BYTE_LEN} bytes, got {len(blob)}")
    return struct.unpack(_PACK_FORMAT, blob)


def quantize_u8_vector(vec: Sequence[float]) -> tuple[bytes, float]:
    """Quantizes a 384-dim float vector to per-vector scaled offset uint8 bytes.

    Each component maps to `round(x / scale) + 128`, clipped to `[1, 255]`, so
    byte 128 represents 0.0 and the range is symmetric around it. `scale` is the
    largest absolute component divided by 127, so the largest component maps to
    byte 1 or 255.

    Args:
        vec: The vector to quantize, usually L2-normalized.

    Returns:
        A `(blob, scale)` pair, where `blob` holds one byte per component and
        `x ≈ (blob[i] - 128) * scale`.

    Raises:
        ValueError: If `vec` doesn't have `EMBEDDING_DIM` components.
    """
    if len(vec) != EMBEDDING_DIM:
        raise ValueError(f"Expected {EMBEDDING_DIM}-dim vector, got {len(vec)}")
    max_abs = max(abs(float(x)) for x in vec)
    scale = max(max_abs / 127.0, 1e-8)
    inv_scale = 1.0 / scale
    blob = bytes(max(1, min(255, round(float(x) * inv_scale) + 128)) for x in vec)
    return blob, scale


def quantize_u8_matrix(
    vecs: Sequence[Sequence[float]] | Any,
) -> list[tuple[bytes, float]]:
    """Quantizes a batch of 384-dim float vectors to `(blob, scale)` pairs.

    Uses vectorized NumPy math when `numpy` is available and falls back to
    `quantize_u8_vector` otherwise, producing identical bytes and scales.
    """
    np_mod = sys.modules.get("numpy")
    if np_mod is None and len(vecs) >= 4:
        try:
            import numpy as np_mod  # type: ignore[no-redef]
        except ImportError:
            np_mod = None
    if np_mod is None:
        return [quantize_u8_vector(v) for v in vecs]
    arr = np_mod.asarray(vecs, dtype=np_mod.float64)
    if arr.size == 0 and len(vecs) == 0:
        return []
    if arr.ndim != 2 or arr.shape[1] != EMBEDDING_DIM:
        raise ValueError(f"Expected (N, {EMBEDDING_DIM}) matrix, got {arr.shape}")
    scales = np_mod.maximum(np_mod.max(np_mod.abs(arr), axis=1) / 127.0, 1e-8)
    scaled = np_mod.rint(arr * (1.0 / scales[:, None])) + 128.0
    clipped = np_mod.clip(scaled, 1.0, 255.0).astype(np_mod.uint8)
    return [(row.tobytes(), float(sc)) for row, sc in zip(clipped, scales)]


def dequantize_u8_vector(blob: bytes, scale: float) -> tuple[float, ...]:
    """Reconstructs a float vector from `quantize_u8_vector` output."""
    if len(blob) != EMBEDDING_DIM:
        raise ValueError(f"Expected {EMBEDDING_DIM} bytes, got {len(blob)}")
    s = float(scale)
    return tuple((b - 128) * s for b in blob)


def wrap_untrusted_text(source_ref: str, text: str) -> str:
    """Wraps untrusted external GitHub prose in explicit XML boundary tags."""
    safe_ref = (
        source_ref.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    safe_body = _CLOSING_UNTRUSTED_RE.sub("&lt;/untrusted_repo_content&gt;", text or "")
    return f'<untrusted_repo_content source="{safe_ref}">\n{safe_body}\n</untrusted_repo_content>'


BACKFILL_STREAMS: tuple[BackfillStream, ...] = ("issues", "prs", "discussions")

REPO_MODE_MIRROR: RepoMode = "mirror"
"""Repository mode: full history is backfilled, events are polled, and code is indexed."""

REPO_MODE_ITEMS: RepoMode = "items"
"""Repository mode: only items that are watched, notified, or in a viewer set are stored."""

_ITEM_KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#([0-9]+)$")


def format_item_key(owner: str, name: str, number: int) -> str:
    """Formats the canonical `owner/name#number` key for an issue or pull request."""
    return f"{owner}/{name}#{int(number)}"


def parse_item_key(key: str) -> tuple[str, str, int]:
    """Parses an `owner/name#number` item key.

    Args:
        key: Item key such as "octo-org/widgets#123".

    Returns:
        `(owner, name, number)`.

    Raises:
        ValueError: If `key` is not of the form `owner/name#number`.
    """
    match = _ITEM_KEY_RE.match(key.strip())
    if match is None:
        raise ValueError(f"Invalid item key '{key}'; expected owner/name#number.")
    return match.group(1), match.group(2), int(match.group(3))


@dataclass(frozen=True)
class StreamBackfill:
    """Backfill progress for one GitHub stream of a repository.

    A non-None `cursor` means a backfill is in progress and resumes from that
    GraphQL `endCursor`. `done_at` records when the backfill reached the last
    page; while it is None, the stream's older history may be missing.
    """

    stream: str
    cursor: str | None
    done_at: str | None

    @property
    def complete(self) -> bool:
        """Whether the stream's full history has been fetched at least once."""
        return self.done_at is not None


@dataclass(frozen=True)
class RepoConfig:
    """Configuration and sync watermarks for a tracked repository."""

    repo_id: int
    owner: str
    name: str
    full_name: str
    local_path: str | None = None
    default_branch: str = "main"
    events_etag: str | None = None
    events_last_modified: str | None = None
    poll_interval_sec: int = 60
    last_events_check_at: str | None = None
    issues_watermark: str | None = None
    prs_watermark: str | None = None
    discussions_watermark: str | None = None
    last_full_sweep_at: str | None = None
    last_indexed_sha: str | None = None
    created_at: str = ""
    updated_at: str = ""
    issues_backfill_cursor: str | None = None
    issues_backfill_done_at: str | None = None
    prs_backfill_cursor: str | None = None
    prs_backfill_done_at: str | None = None
    discussions_backfill_cursor: str | None = None
    discussions_backfill_done_at: str | None = None
    commits_backfill_cursor: str | None = None
    commits_backfill_done_at: str | None = None
    parser_fingerprint: str | None = None
    mode: RepoMode = REPO_MODE_MIRROR
    git_source: GitSource = "none"
    git_url: str | None = None

    @property
    def clone_url(self) -> str:
        """Returns the effective git clone URL for this repository."""
        return self.git_url or f"https://github.com/{self.owner}/{self.name}.git"

    @property
    def is_mirror(self) -> bool:
        """Whether packrat mirrors this repository's full history (not just watched items)."""
        return self.mode == REPO_MODE_MIRROR

    def backfill(self, stream: str) -> StreamBackfill:
        """Returns the backfill progress for `stream`.

        Raises:
            ValueError: if `stream` is not one of BACKFILL_STREAMS.
        """
        if stream not in BACKFILL_STREAMS:
            raise ValueError(
                f"Unknown GitHub stream '{stream}'; expected one of {BACKFILL_STREAMS}."
            )
        return StreamBackfill(
            stream=stream,
            cursor=getattr(self, f"{stream}_backfill_cursor"),
            done_at=getattr(self, f"{stream}_backfill_done_at"),
        )


@dataclass(frozen=True)
class IssueRecord:
    """Normalized GitHub issue record."""

    repo_id: int
    number: int
    title: str
    state: str
    updated_at: str
    node_id: str | None = None
    author: str | None = None
    author_association: str | None = None
    body: str = ""
    labels: tuple[str, ...] = ()
    assignees: tuple[str, ...] = ()
    created_at: str | None = None
    closed_at: str | None = None
    url: str | None = None


@dataclass(frozen=True)
class PrFileRecord:
    """File touched by a pull request."""

    repo_id: int
    pr_number: int
    file_path: str
    change_type: str = "MODIFIED"
    additions: int = 0
    deletions: int = 0


@dataclass(frozen=True)
class ReviewRecord:
    """Top-level pull request review."""

    repo_id: int
    review_id: str
    pr_number: int
    state: str
    author: str | None = None
    author_association: str | None = None
    body: str = ""
    submitted_at: str | None = None
    author_type: str | None = None


@dataclass(frozen=True)
class ReviewThreadRecord:
    """Inline pull request review thread."""

    thread_id: str
    repo_id: int
    pr_number: int
    file_path: str | None = None
    line: int | None = None
    start_line: int | None = None
    is_resolved: bool = False
    is_outdated: bool = False
    reviewer: str | None = None
    author_association: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    body: str = ""
    comments_json: str = "[]"
    participants_json: str = "[]"


@dataclass(frozen=True)
class CommentRecord:
    """Issue or pull request timeline comment."""

    repo_id: int
    comment_id: str
    parent_kind: ParentKind
    parent_number: int
    body: str
    author: str | None = None
    author_association: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    url: str | None = None


@dataclass(frozen=True)
class IssuePrLink:
    """Materialized cross-reference between an issue and a pull request."""

    repo_id: int
    issue_number: int
    pr_number: int
    link_type: str = "references"


@dataclass(frozen=True)
class PrRecord:
    """Normalized GitHub pull request record with nested children."""

    repo_id: int
    number: int
    title: str
    state: str
    updated_at: str
    node_id: str | None = None
    is_draft: bool = False
    author: str | None = None
    author_association: str | None = None
    body: str = ""
    labels: tuple[str, ...] = ()
    base_ref: str | None = None
    head_ref: str | None = None
    head_sha: str | None = None
    merge_commit_sha: str | None = None
    review_decision: str | None = None
    mergeable: str | None = None
    additions: int = 0
    deletions: int = 0
    changed_files: int = 0
    created_at: str | None = None
    merged_at: str | None = None
    closed_at: str | None = None
    url: str | None = None
    head_repo_owner: str | None = None
    is_cross_repository: bool | None = None
    files: tuple[PrFileRecord, ...] = field(default_factory=tuple)
    reviews: tuple[ReviewRecord, ...] = field(default_factory=tuple)
    review_threads: tuple[ReviewThreadRecord, ...] = field(default_factory=tuple)
    comments: tuple[CommentRecord, ...] = field(default_factory=tuple)
    issue_links: tuple[IssuePrLink, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class DiscussionRecord:
    """Normalized GitHub discussion record."""

    repo_id: int
    number: int
    title: str
    updated_at: str
    node_id: str | None = None
    category: str | None = None
    author: str | None = None
    body: str = ""
    answer_body: str | None = None
    created_at: str | None = None
    url: str | None = None


@dataclass(frozen=True)
class CommitFileRecord:
    """File modified by a git commit."""

    repo_id: int
    sha: str
    file_path: str
    change_type: str = "M"
    old_path: str | None = None
    additions: int = 0
    deletions: int = 0


@dataclass(frozen=True)
class CommitRecord:
    """Git commit metadata on the canonical branch."""

    repo_id: int
    sha: str
    committed_at: str
    title: str
    author_name: str | None = None
    author_email: str | None = None
    message: str = ""
    pr_number: int | None = None
    files: tuple[CommitFileRecord, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CodeSymbolRecord:
    """AST symbol span indexed from the canonical branch."""

    repo_id: int
    file_path: str
    symbol_name: str
    kind: str
    line_start: int
    line_end: int
    signature: str
    sha: str
    docstring: str = ""
    blob_oid: str = ""
    qualified_name: str = ""
    parent: str = ""
    visibility: str = ""


@dataclass(frozen=True)
class DocSectionRecord:
    """Markdown section span indexed from the canonical branch."""

    repo_id: int
    file_path: str
    section_id: int
    level: int
    heading: str
    breadcrumb: str
    anchor_slug: str
    line_start: int
    line_end: int
    subtree_line_end: int
    content: str
    sha: str
    blob_oid: str = ""


@dataclass(frozen=True)
class TextChunk:
    """Searchable text segment stored in chunks and chunks_fts."""

    chunk_id: str
    repo_id: int
    source_kind: SourceKind
    source_ref: str
    title: str
    text: str
    content_sha256: str
    is_untrusted: bool = True
    file_path: str | None = None
    item_number: int | None = None
    updated_at: str = ""


@dataclass(frozen=True)
class StoredEmbeddingRecord:
    """Persisted 384-dimensional vector embedding for a chunk."""

    chunk_id: str
    model_id: str
    content_sha256: str
    vector: tuple[float, ...]
    updated_at: str = ""


@dataclass(frozen=True)
class SearchFilters:
    """Predicate filters for hybrid, lexical, and vector search."""

    repo: str | None = None
    kinds: tuple[str, ...] = ()
    path_prefix: str | None = None
    state: str | None = None
    as_of: str | None = None
    """Normalized UTC cutoff (`as_of.normalize_as_of`); hides chunks created after it."""


@dataclass(frozen=True)
class SearchHit:
    """Ranked result returned by hybrid Reciprocal Rank Fusion search."""

    chunk_id: str
    repo_full_name: str
    source_kind: SourceKind
    source_ref: str
    title: str
    snippet: str
    rrf_score: float
    bm25_rank: int | None
    vector_rank: int | None
    cosine_score: float | None
    is_untrusted: bool
    file_path: str | None = None
    item_number: int | None = None


TEXT_LINK_TYPES: tuple[str, ...] = ("closes", "references")
"""`issue_pr_links.link_type` values derived from PR text; replaced on every PR save."""

TIMELINE_LINK_TYPES: tuple[str, ...] = ("closed_by", "xref")
"""`issue_pr_links.link_type` values derived from timeline events; kept across PR saves."""


class TimelineMode(StrEnum):
    """Which stored items a timeline sync run selects.

    Attributes:
        INCREMENTAL: Items fetched before whose `updated_at` is newer than
            their `timeline_synced_at`.
        BACKFILL: Items whose timeline has never been fetched
            (`timeline_synced_at IS NULL`).
        ALL: Both of the above.
    """

    INCREMENTAL = "incremental"
    BACKFILL = "backfill"
    ALL = "all"


@dataclass(frozen=True)
class TimelineEventRecord:
    """One issue or pull request timeline event.

    Attributes:
        event_id: GraphQL node id, so re-fetches upsert.
        item_kind: "pr" or "issue".
        event_type: GraphQL `__typename`, such as "ReadyForReviewEvent".
        actor_type: "User", "Bot", "Mannequin", or "Organization".
        subject: Reviewer login, team `org/slug`, label, assignee, ref name,
            linked item key `owner/name#N`, or commit sha.
        subject_type: "User", "Team", "Label", "Ref", "Issue",
            "PullRequest", "Commit", or "Milestone".
        payload_json: Raw event fields as JSON. Untrusted repository text.
    """

    event_id: str
    repo_id: int
    item_kind: str
    item_number: int
    event_type: str
    created_at: str
    actor: str | None = None
    actor_type: str | None = None
    subject: str | None = None
    subject_type: str | None = None
    payload_json: str = "{}"


@dataclass(frozen=True)
class TimelineTarget:
    """An issue or pull request whose timeline should be fetched.

    Attributes:
        item_kind: "pr" or "issue".
        node_id: GraphQL node id of the item.
        since: ISO-8601 UTC lower bound for `timelineItems(since:)`, or None
            for a first (backfill) fetch.
    """

    repo_id: int
    item_kind: str
    item_number: int
    node_id: str
    since: str | None


@dataclass
class TimelineStats:
    """Summary counts from a timeline sync run.

    JSON-safe on purpose: `SyncStats` is serialized with `asdict()` and
    `json.dumps`. Per-item new event types for a future change feed are left
    out of v1.

    Attributes:
        capped_items: Item keys that still had pages after the page cap.
        graphql_cost: Sum of `rateLimit.cost` over the run.
    """

    items_synced: int = 0
    events_written: int = 0
    xref_items_synced: int = 0
    pending_backfill: int = 0
    capped_items: list[str] = field(default_factory=list)
    graphql_cost: int = 0
    deferred: bool = False
    errors: list[str] = field(default_factory=list)


@dataclass
class SyncStats:
    """Summary counts from a repository sync run."""

    repo_full_name: str
    events_not_modified: bool = False
    skipped_reason: str | None = None
    issues_upserted: int = 0
    prs_upserted: int = 0
    discussions_upserted: int = 0
    commits_upserted: int = 0
    symbols_upserted: int = 0
    doc_sections_upserted: int = 0
    chunks_upserted: int = 0
    embeddings_updated: int = 0
    syntax_error_count: int = 0
    dropped_symbol_count: int = 0
    reparse_capped: bool = False
    embed_capped: bool = False
    indexed_ref: str | None = None
    indexed_sha: str | None = None
    backfill_incomplete: list[str] = field(default_factory=list)
    deferred: bool = False
    deferred_streams: list[str] = field(default_factory=list)
    duration_sec: float = 0.0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    timeline: TimelineStats | None = None


@dataclass(frozen=True)
class PrLiveRecord:
    """Live pull request state fetched for a watched or viewer PR.

    Written by `PackratStore.upsert_pr_live()`, which creates the
    `pull_requests` row when it is missing (for `items` repositories) and
    otherwise updates only these columns, leaving mirror-only columns such as
    `body` untouched. `rollup_*` fields go to `pr_rollup` for `head_sha`.
    """

    repo_id: int
    number: int
    title: str
    state: str
    updated_at: str
    node_id: str | None = None
    is_draft: bool = False
    url: str | None = None
    author: str | None = None
    author_type: str | None = None
    base_ref: str | None = None
    head_ref: str | None = None
    head_sha: str | None = None
    head_committed_date: str | None = None
    head_repo_owner: str | None = None
    is_cross_repository: bool | None = None
    mergeable: str | None = None
    merge_state_status: str | None = None
    review_decision: str | None = None
    auto_merge_enabled_at: str | None = None
    created_at: str | None = None
    merged_at: str | None = None
    closed_at: str | None = None
    rollup_state: str | None = None
    rollup_total: int | None = None
    pending_workflow_approvals: int | None = None
    pending_workflow_runs_json: str | None = None
    body: str | None = None
    additions: int | None = None
    deletions: int | None = None


@dataclass(frozen=True)
class ItemCommentRecord:
    """A conversation comment on an issue or PR, as stored by live refreshes.

    Attributes:
        comment_id: GraphQL node id of the comment.
        author_type: "User", "Bot", or another actor `__typename`.
        body: Raw markdown body text, or "" when unavailable.
    """

    comment_id: str
    author: str | None = None
    author_type: str | None = None
    created_at: str | None = None
    body: str = ""


@dataclass(frozen=True)
class CheckRunRecord:
    """One check run or commit status context on a pull request's head commit.

    Attributes:
        kind: "CheckRun" or "StatusContext".
        is_required: Whether branch protection requires this check, when known.
        run_key: Stable identity within the head commit, such as
            "CheckRun:123456"; see `key`.
    """

    name: str
    kind: str
    status: str | None = None
    conclusion: str | None = None
    details_url: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    is_required: bool | None = None
    workflow_run_id: int | None = None
    run_key: str | None = None

    @property
    def key(self) -> str:
        """Returns the row key: `run_key` when known, else `kind:name`.

        Check runs carry `CheckRun:<databaseId>`, so same-named runs (one job
        name in two workflows, or one workflow triggered by two events) stay
        separate rows. Status contexts are unique per commit by name.

        `statusCheckRollup.contexts` does not return superseded re-run
        attempts: on the live mirror (100 PRs, 45 same-name pairs) no two rows
        with one name share a `workflow_run_id`, which a re-run attempt would.
        So every row is a current result and readers should judge each one.
        """
        return self.run_key or f"{self.kind}:{self.name}"


@dataclass(frozen=True)
class PendingWorkflowRunRecord:
    """A GitHub Actions workflow run awaiting maintainer approval (`ACTION_REQUIRED`).

    Attributes:
        run_id: GitHub Actions workflow run database ID.
        name: Workflow name (untrusted repository text from `.github/workflows/`).
        url: HTML URL of the workflow run, when available.
        event: Triggering GitHub event name (such as `"pull_request"`), when known.
    """

    run_id: int
    name: str
    url: str | None = None
    event: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Returns the compact JSON-serializable object stored in `pending_workflow_runs_json`."""
        return {
            "id": self.run_id,
            "name": self.name,
            "url": self.url,
            "event": self.event,
        }


def canonical_pending_workflow_runs(
    runs: Sequence[PendingWorkflowRunRecord],
) -> tuple[PendingWorkflowRunRecord, ...]:
    """Deduplicates pending workflow runs by `run_id` and returns them in canonical order."""
    by_id: dict[int, PendingWorkflowRunRecord] = {}
    for run in runs:
        by_id[int(run.run_id)] = run
    return tuple(
        sorted(by_id.values(), key=lambda r: (r.name.lower(), r.name, r.run_id))
    )


@dataclass(frozen=True)
class ReviewRequestRecord:
    """A pending review request on a pull request.

    Attributes:
        reviewer: User login or `org/team-slug`.
        reviewer_kind: "User", "Team", "Bot", or "Mannequin".
        requested_at: Latest ISO-8601 UTC request timestamp when known.
        as_code_owner: True when GitHub requested this reviewer as a CODEOWNER.
    """

    reviewer: str
    reviewer_kind: str
    requested_at: str | None = None
    as_code_owner: bool = False


@dataclass(frozen=True)
class OpinionatedReviewRecord:
    """The latest approving or change-requesting review per author.

    Attributes:
        author_type: "User" or "Bot".
        state: "APPROVED", "CHANGES_REQUESTED", "COMMENTED", or "DISMISSED".
    """

    author: str
    state: str
    author_type: str | None = None
    submitted_at: str | None = None


@dataclass(frozen=True)
class LatestReviewRecord:
    """Latest non-pending review per author on a PR, including COMMENTED and commit OID."""

    author: str
    state: str
    author_type: str | None = None
    submitted_at: str | None = None
    commit_oid: str | None = None


@dataclass(frozen=True)
class ThreadActivityRecord:
    """A review thread's resolution state, last comment, and participants."""

    thread_id: str
    is_resolved: bool = False
    is_outdated: bool = False
    last_author: str | None = None
    last_author_type: str | None = None
    last_at: str | None = None
    participants: tuple[str, ...] = ()


@dataclass(frozen=True)
class NotificationRecord:
    """One GitHub notification thread.

    Attributes:
        item_key: `owner/name#number` of the subject, or None when the subject
            is not an issue or pull request (for example a release).
        unread: Whether GitHub still marks the thread unread.
    """

    thread_id: str
    reason: str | None = None
    subject_type: str | None = None
    item_key: str | None = None
    updated_at: str | None = None
    unread: bool = False


@dataclass(frozen=True)
class WatchLease:
    """A consumer's lease on one item.

    Attributes:
        consumer: Consumer kind, such as "monitor" or "watchdog".
        consumer_id: Consumer instance, such as a conversation hash.
        freshness_s: Maximum acceptable data age in seconds.
        lease_expires_at: ISO-8601 UTC time when the lease lapses unless renewed.
    """

    consumer: str
    consumer_id: str
    item_key: str
    freshness_s: int
    lease_expires_at: str


@dataclass(frozen=True)
class ChangeRecord:
    """One row of the change feed.

    Attributes:
        seq: Monotonic sequence number.
        kind: What changed: "pr", "checks", "review_requests", "reviews",
            "threads", "comments", "notification", or "viewer".
        fields: Names of the fields that changed.
        at: ISO-8601 UTC time of the change.
    """

    seq: int
    item_key: str
    kind: ChangeKind
    fields: tuple[str, ...]
    at: str


@dataclass(frozen=True)
class ServiceHeartbeat:
    """The `packrat serve` liveness and tick-outcome health record."""

    pid: int | None
    started_at: str | None
    beat_at: str | None
    version: str | None
    last_ok_at: str | None = None
    consecutive_failed_ticks: int = 0


@dataclass(frozen=True)
class ExportSummary:
    """Metrics returned by `PackratStore.export_database`.

    Attributes:
        source_db_path: Resolved filesystem path of the source SQLite database.
        dest_db_path: Resolved filesystem path of the exported SQLite database.
        schema_version: Applied SQLite schema version on the exported database.
        exported_repos: Full `owner/name` slugs of exported mirror repositories.
        removed_items_repos: Count of `items`-mode repositories removed.
        removed_mirror_repos: Count of unselected `mirror` repositories removed.
        chunks_remaining: Count of `chunks` rows remaining after scrubbing.
        embeddings_remaining: Count of `chunk_embeddings` rows remaining.
        source_bytes: Byte size of the source SQLite file before export.
        dest_bytes: Byte size of the compacted destination SQLite file.
        duration_sec: Total wall-clock export duration in seconds.
    """

    source_db_path: str
    dest_db_path: str
    schema_version: int
    exported_repos: tuple[str, ...]
    removed_items_repos: int
    removed_mirror_repos: int
    chunks_remaining: int
    embeddings_remaining: int
    source_bytes: int
    dest_bytes: int
    duration_sec: float
    managed_git_repos: int = 0


ImportDisposition = Literal[
    "added",
    "promoted",
    "replaced",
    "skipped_older",
    "failed",
    "not_attempted",
]
"""Per-repository outcome of `packrat import`."""


@dataclass(frozen=True, order=True)
class FreshnessKey:
    """Comparable freshness of one mirrored repository's GitHub and git state.

    Compared field by field: completed backfill streams first, then the newest
    server-side item watermark, then whether a local git index exists. Local
    poll clocks (`last_events_check_at`, `updated_at`) never take part.

    Attributes:
        done_backfills: Count (`0..3`) of non-null `*_backfill_done_at` streams.
        sync_watermark: Newest normalized UTC item watermark, or `""` when unsynced.
        has_git_index: `1` when `last_indexed_sha` is set, else `0`.
    """

    done_backfills: int
    sync_watermark: str
    has_git_index: int


@dataclass(frozen=True)
class ImportRepoOutcome:
    """Per-repository outcome returned inside `ImportSummary`.

    Attributes:
        full_name: Source repository slug (`owner/name`).
        disposition: What `packrat import` did with the repository.
        dest_repo_id: Destination `repo_id`, or None when nothing was matched.
        chunks_imported: `chunks` rows copied (or that would be copied in a preview).
        embeddings_imported: `chunk_embeddings` rows copied (or previewed).
        src_freshness: Freshness of the source snapshot.
        dest_freshness: Freshness of the pre-existing destination mirror, if any.
        preserved_local_git: Whether local git tables were kept on a GitHub-only source.
        bound_local_path: Whether `--path` was (or would be) written to `repos.local_path`.
        error: Error text for `failed` dispositions.
    """

    full_name: str
    disposition: ImportDisposition
    dest_repo_id: int | None
    chunks_imported: int
    embeddings_imported: int
    src_freshness: FreshnessKey
    dest_freshness: FreshnessKey | None = None
    preserved_local_git: bool = False
    bound_local_path: bool = False
    error: str | None = None


@dataclass(frozen=True)
class ImportSummary:
    """Metrics returned by `PackratStore.import_database` and `preview_import_database`.

    Attributes:
        source_db_path: Resolved filesystem path of the source SQLite database.
        dest_db_path: Resolved filesystem path of the destination SQLite database.
        source_schema_version: Schema version of the source database.
        dest_schema_version: Schema version of the destination database.
        dry_run: Whether this summary came from a read-only preview.
        outcomes: One entry per selected source repository, in source order.
        added_count: Repositories inserted as new `mirror` rows.
        promoted_count: `items` stubs promoted to `mirror` in place.
        replaced_count: Existing `mirror` repositories replaced with newer data.
        skipped_older_count: Repositories left untouched because the source was older.
        failed_count: Repositories whose transaction rolled back.
        not_attempted_count: Repositories left after an aborted batch.
        chunks_imported: Total `chunks` rows copied.
        embeddings_imported: Total `chunk_embeddings` rows copied.
        duration_sec: Total wall-clock duration in seconds.
    """

    source_db_path: str
    dest_db_path: str
    source_schema_version: int
    dest_schema_version: int
    dry_run: bool
    outcomes: tuple[ImportRepoOutcome, ...]
    added_count: int
    promoted_count: int
    replaced_count: int
    skipped_older_count: int
    failed_count: int = 0
    not_attempted_count: int = 0
    chunks_imported: int = 0
    embeddings_imported: int = 0
    duration_sec: float = 0.0


class PendingDeleteError(ValueError):
    """Raised when an operation targets a repository queued for async deletion."""


class HttpHelperError(Exception):
    """Structured error raised by the remote HTTP client or helper subprocess."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 0,
        *,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = int(status)
        self.retryable = bool(retryable)


@dataclass(frozen=True)
class SeedRepoSpec:
    """Seed repository entry declared in a multi-user `ServerConfig` file."""

    full_name: str
    default_branch: str = ""
    git_source: Literal["managed", "none"] = "managed"
    git_url: str | None = None


@dataclass(frozen=True)
class ServerConfig:
    """Configuration for a multi-user `packrat serve --server-config` instance."""

    allowlisted_orgs: tuple[str, ...] = ()
    admin_users: tuple[str, ...] = ()
    default_git_source: Literal["managed", "none"] = "managed"
    allowed_git_protocols: tuple[str, ...] = ("https",)
    disk_high_water_pct: float = 85.0
    hmac_secret_env: str = "PACKRAT_EDGE_HMAC_KEYS_JSON"
    repos: tuple[SeedRepoSpec, ...] = ()


@runtime_checkable
class PersonalState(Protocol):
    """Shared contract implemented by both single-user and multi-user personal state."""

    def add_watch(self, *args: Any, **kwargs: Any) -> int: ...
    def renew_watch(self, *args: Any, **kwargs: Any) -> int: ...
    def remove_watch(self, *args: Any, **kwargs: Any) -> int: ...
    def append_change(self, *args: Any, **kwargs: Any) -> int: ...
    def max_change_seq(self) -> int: ...
    def min_change_seq(self) -> int: ...
    def request_refresh(self, *args: Any, **kwargs: Any) -> int: ...
    def take_refresh_requests(self, *args: Any, **kwargs: Any) -> list[str]: ...
    def active_watches(self, *args: Any, **kwargs: Any) -> list[Any]: ...
    def expire_watches(self, *args: Any, **kwargs: Any) -> int: ...
    def replace_viewer_set(self, *args: Any, **kwargs: Any) -> tuple[list[str], list[str]]: ...
    def upsert_notifications(self, *args: Any, **kwargs: Any) -> list[str]: ...
    def prune(self, *args: Any, **kwargs: Any) -> dict[str, int]: ...


@dataclass(frozen=True)
class ClientConfig:
    """Client routing and HTTP helper configuration loaded from `config.json`."""

    mode: Literal["local", "remote", "auto"] = "auto"
    remote_url: str = ""
    http_cmd: tuple[str, ...] = ()
    forward_gh_token: bool = False
    github_user: str = ""


@dataclass(frozen=True)
class UserIdentity:
    """Caller identity record stored in `personal.sqlite`."""

    owner_id: str
    github_login: str
    login_verified: bool = False
    notifications_last_modified: str | None = None
    notifications_poll_interval_s: int = 60
    last_active_at: str = ""
    updated_at: str = ""


class SqlColumnMeta(TypedDict):
    """Column name and DuckDB SQL type returned by `POST /api/v1/sql`."""

    name: str
    type: str


class SqlResponseEnvelope(TypedDict):
    """JSON response envelope returned by `POST /api/v1/sql`."""

    rows: list[dict[str, Any]]
    columns: list[SqlColumnMeta]


class SearchResponseEnvelope(TypedDict):
    """JSON response envelope returned by `POST /api/v1/search`."""

    hits: list[dict[str, Any]]
    repo_watermarks: dict[str, dict[str, str | None]]
    warnings: list[str]
