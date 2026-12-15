"""Hybrid Reciprocal Rank Fusion (FTS5 BM25 + 384-dim cosine) search engine for packrat."""

from __future__ import annotations

import contextlib
import fcntl
import heapq
import json
import os
import re
import secrets
import sys
import time
from collections.abc import Collection, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any, Literal

from db_store import PackratStore
from embedder import Embedder, ensure_onnx_deps, get_default_embedder
from models import (
    EMBEDDING_DIM,
    SearchFilters,
    SearchHit,
    TextChunk,
    l2_normalize,
    normalize_utc_iso,
    wrap_untrusted_text,
)

SearchMode = Literal["hybrid", "fts", "vector"]
VALID_SEARCH_MODES: tuple[SearchMode, ...] = ("hybrid", "fts", "vector")

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")
RRF_K_DEFAULT = 60
_MMAP_BLOCK_ROWS = 8192
_UV_SITE_CACHE_FILE = "uv_site_packages.json"
_MMAP_META_FILE = "vectors.meta.json"
_MMAP_LOCK_FILE = "vectors.lock"
_MMAP_U8_FILE = "vectors.u8.mmap"
_MMAP_SCALES_FILE = "vectors.scales.f32.mmap"
_MMAP_ROWIDS_FILE = "vectors.rowids.i64.mmap"


def _can_import_numpy() -> bool:
    """Returns True if numpy can be imported from current sys.path."""
    try:
        import numpy  # noqa: F401

        return True
    except ImportError:
        return False


def _insert_missing_paths(paths: list[Any]) -> list[str]:
    """Prepends existing string paths not yet in sys.path and returns added entries."""
    inserted: list[str] = []
    for p in reversed(paths):
        if isinstance(p, str) and p not in sys.path and Path(p).exists():
            sys.path.insert(0, p)
            inserted.append(p)
    return inserted


def _try_load_cached_uv_paths(cache_dir: Path, py_tag: str) -> bool:
    """Attempts to load numpy using cached uv site-packages paths."""
    cache_file = cache_dir / _UV_SITE_CACHE_FILE
    if not cache_file.exists():
        return False
    inserted: list[str] = []
    try:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        paths = data.get(py_tag) if isinstance(data, dict) else None
        if not isinstance(paths, list):
            return False
        inserted = _insert_missing_paths(paths)
        return _can_import_numpy()
    except (OSError, ValueError):
        return False
    finally:
        if inserted and not _can_import_numpy():
            for p in inserted:
                if p in sys.path:
                    sys.path.remove(p)


def _save_cached_uv_paths(cache_dir: Path, py_tag: str) -> None:
    """Atomically persists discovered uv site-packages paths under cache_dir."""
    if not cache_dir.exists():
        return
    cache_file = cache_dir / _UV_SITE_CACHE_FILE
    payload: dict[str, Any] = {}
    if cache_file.exists():
        try:
            existing = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                payload = existing
        except (OSError, ValueError):
            pass
    payload[py_tag] = [
        p for p in sys.path if "uv/archive-v0" in p or "site-packages" in p
    ]
    tmp_file = cache_dir / f"{_UV_SITE_CACHE_FILE}.tmp.{os.getpid()}"
    try:
        tmp_file.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp_file, cache_file)
    except OSError:
        tmp_file.unlink(missing_ok=True)


def _ensure_numpy(
    cache_dir: Path | None = None, *, allow_cache_write: bool = True
) -> bool:
    """Returns True when numpy is importable, discovering uv site-packages if needed."""
    if _can_import_numpy():
        return True
    py_tag = f"python{sys.version_info.major}.{sys.version_info.minor}"
    if cache_dir is not None and _try_load_cached_uv_paths(cache_dir, py_tag):
        return True
    if not allow_cache_write or not ensure_onnx_deps():
        return False
    if not _can_import_numpy():
        return False
    if cache_dir is not None:
        _save_cached_uv_paths(cache_dir, py_tag)
    return True


def sanitize_fts5_query(raw_query: str) -> str:
    """Converts arbitrary user/code query strings into a safe FTS5 MATCH expression."""
    tokens = _TOKEN_RE.findall(raw_query)
    if not tokens:
        return ""
    seen: list[str] = []
    for tok in tokens:
        low = tok.lower()
        if low not in seen:
            seen.append(low)
    quoted = [f'"{tok}"' for tok in seen[:16]]
    if len(quoted) == 1:
        return quoted[0]
    phrase = " ".join(quoted[:6])
    or_clause = " OR ".join(quoted)
    return f"({phrase}) OR ({or_clause})"


def _build_filter_sql(filters: SearchFilters) -> tuple[str, list[Any]]:
    """Builds SQL WHERE predicates and bind parameters for SearchFilters."""
    return PackratStore.build_search_filter_sql(filters)


def search_fts5_bm25(
    store: PackratStore,
    query: str,
    filters: SearchFilters,
    limit: int = 50,
) -> list[tuple[str, int, float]]:
    """Executes an FTS5 BM25 lexical search and returns (chunk_id, rank_1_based, score)."""
    fts_expr = sanitize_fts5_query(query)
    if not fts_expr:
        return []
    rows = store.query_fts_candidates(fts_expr, filters, limit=limit)
    return [
        (chunk_id, idx + 1, raw_bm25) for idx, (chunk_id, raw_bm25) in enumerate(rows)
    ]


def _query_mmap_watermark(store: PackratStore) -> list[Any]:
    """Computes an O(log N) watermark tuple over service_state, chunk_embeddings, chunks, and repos."""
    return store.vector_cache_watermark()


def _mmap_paths(cache_dir: Path) -> tuple[Path, Path, Path, Path]:
    """Returns (meta_path, u8_path, scales_path, rowids_path) in cache_dir."""
    return (
        cache_dir / _MMAP_META_FILE,
        cache_dir / _MMAP_U8_FILE,
        cache_dir / _MMAP_SCALES_FILE,
        cache_dir / _MMAP_ROWIDS_FILE,
    )


@contextlib.contextmanager
def _vector_mmap_lock(cache_dir: Path) -> Iterator[None]:
    """Acquires an exclusive advisory flock on `vectors.lock` inside `cache_dir`."""
    lock_path = cache_dir / _MMAP_LOCK_FILE
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _resolve_meta_mmap_path(
    cache_dir: Path, meta: dict[str, Any], key: str, default_name: str
) -> Path | None:
    """Resolves a validated sidecar filename from metadata, defaulting to legacy names."""
    raw = meta.get(key)
    name = default_name if raw is None else str(raw)
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    return cache_dir / name


def _read_meta_mmap_filenames(meta_path: Path) -> set[str]:
    """Returns sidecar filenames referenced by `vectors.meta.json`, or an empty set."""
    if not meta_path.exists():
        return set()
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(meta, dict):
        return set()
    return {
        str(meta.get(key) or default)
        for key, default in (
            ("u8_file", _MMAP_U8_FILE),
            ("scales_file", _MMAP_SCALES_FILE),
            ("rowids_file", _MMAP_ROWIDS_FILE),
        )
    }


def _mmap_files_complete(
    u8_path: Path | None,
    scales_path: Path | None,
    rowids_path: Path | None,
    count: int,
) -> bool:
    """Returns True when all three sidecar files exist and match expected byte sizes."""
    if count < 0 or u8_path is None or scales_path is None or rowids_path is None:
        return False
    if not (u8_path.exists() and scales_path.exists() and rowids_path.exists()):
        return False
    return (
        u8_path.stat().st_size == count * EMBEDDING_DIM
        and scales_path.stat().st_size == count * 4
        and rowids_path.stat().st_size == count * 8
    )


def _try_load_existing_mmap(
    cache_dir: Path, watermark: list[Any] | None
) -> dict[str, Any] | None:
    """Returns mmap cache metadata if all sidecar files exist and match watermark (or any complete cache when None)."""
    meta_path = cache_dir / _MMAP_META_FILE
    if not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            return None
        if watermark is not None and meta.get("watermark") != watermark:
            return None
        count = int(meta.get("count", -1))
        u8_path = _resolve_meta_mmap_path(cache_dir, meta, "u8_file", _MMAP_U8_FILE)
        scales_path = _resolve_meta_mmap_path(
            cache_dir, meta, "scales_file", _MMAP_SCALES_FILE
        )
        rowids_path = _resolve_meta_mmap_path(
            cache_dir, meta, "rowids_file", _MMAP_ROWIDS_FILE
        )
        if not _mmap_files_complete(u8_path, scales_path, rowids_path, count):
            return None
        return {
            "count": count,
            "uniform_model_id": meta.get("uniform_model_id"),
            "u8_path": u8_path,
            "scales_path": scales_path,
            "rowids_path": rowids_path,
        }
    except (OSError, ValueError, TypeError):
        return None


def _prune_mmap_generations(cache_dir: Path, keep_names: set[str]) -> None:
    """Deletes older vector `.mmap` files not present in `keep_names`."""
    for path in cache_dir.glob("vectors.*.mmap"):
        if path.name not in keep_names:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _flush_mmap_block(
    u8_f: Any,
    scales_f: Any,
    rowids_f: Any,
    block: list[tuple[int, float, bytes, str]],
    models: set[str],
) -> None:
    """Writes one block of embedding rows to the open mmap temp files."""
    import numpy as np

    raw_u8 = b"".join(bytes(r[2]) for r in block)
    u8_arr = np.frombuffer(raw_u8, dtype=np.uint8).reshape(len(block), EMBEDDING_DIM)
    scales_arr = np.array([float(r[1]) for r in block], dtype=np.float32)
    rowids_arr = np.array([int(r[0]) for r in block], dtype=np.int64)
    u8_f.write(u8_arr.tobytes())
    scales_f.write(scales_arr.tobytes())
    rowids_f.write(rowids_arr.tobytes())
    for row in block:
        if row[3]:
            models.add(str(row[3]))


def _stream_embeddings_to_tmp(
    rows_iter: Iterable[tuple[int, float, bytes, str]],
    u8_tmp: Path,
    scales_tmp: Path,
    rowids_tmp: Path,
) -> tuple[int, str | None]:
    """Streams embedding rows in `_MMAP_BLOCK_ROWS` blocks into temp mmap files."""
    n_rows = 0
    models: set[str] = set()
    block: list[tuple[int, float, bytes, str]] = []
    with (
        open(u8_tmp, "wb") as u8_f,
        open(scales_tmp, "wb") as scales_f,
        open(rowids_tmp, "wb") as rowids_f,
    ):
        for row in rows_iter:
            block.append(row)
            if len(block) >= _MMAP_BLOCK_ROWS:
                _flush_mmap_block(u8_f, scales_f, rowids_f, block, models)
                n_rows += len(block)
                block.clear()
        if block:
            _flush_mmap_block(u8_f, scales_f, rowids_f, block, models)
            n_rows += len(block)
    uniform_model = next(iter(models)) if len(models) == 1 else None
    return n_rows, uniform_model


def _write_vector_mmap_files(
    cache_dir: Path,
    rows_iter: Iterable[tuple[int, float, bytes, str]],
    watermark: list[Any],
    *,
    prev_files: set[str] | None = None,
) -> dict[str, Any] | None:
    """Streams generation-stamped sidecar `.mmap` files atomically and prunes older generations."""
    meta_path, legacy_u8, legacy_scales, legacy_rowids = _mmap_paths(cache_dir)
    gen = f"{int(time.time() * 1000)}_{os.getpid()}_{secrets.token_hex(4)}"
    u8_name = f"vectors.{gen}.u8.mmap"
    scales_name = f"vectors.{gen}.scales.f32.mmap"
    rowids_name = f"vectors.{gen}.rowids.i64.mmap"
    u8_path = cache_dir / u8_name
    scales_path = cache_dir / scales_name
    rowids_path = cache_dir / rowids_name
    u8_tmp = cache_dir / f"{u8_name}.tmp"
    scales_tmp = cache_dir / f"{scales_name}.tmp"
    rowids_tmp = cache_dir / f"{rowids_name}.tmp"
    meta_tmp = cache_dir / f"{_MMAP_META_FILE}.tmp.{gen}"
    prior_keep = (
        prev_files if prev_files is not None else _read_meta_mmap_filenames(meta_path)
    )
    published_meta = False
    try:
        n_rows, uniform_model = _stream_embeddings_to_tmp(
            rows_iter, u8_tmp, scales_tmp, rowids_tmp
        )
        if n_rows == 0:
            meta_path.unlink(missing_ok=True)
            _prune_mmap_generations(cache_dir, set())
            return {
                "count": 0,
                "uniform_model_id": None,
                "u8_path": legacy_u8,
                "scales_path": legacy_scales,
                "rowids_path": legacy_rowids,
            }
        meta_payload = {
            "watermark": watermark,
            "count": n_rows,
            "uniform_model_id": uniform_model,
            "generation": gen,
            "u8_file": u8_name,
            "scales_file": scales_name,
            "rowids_file": rowids_name,
        }
        meta_tmp.write_text(json.dumps(meta_payload), encoding="utf-8")
        os.replace(u8_tmp, u8_path)
        os.replace(scales_tmp, scales_path)
        os.replace(rowids_tmp, rowids_path)
        os.replace(meta_tmp, meta_path)
        published_meta = True
    except (OSError, ValueError):
        return None
    finally:
        for tmp in (u8_tmp, scales_tmp, rowids_tmp, meta_tmp):
            tmp.unlink(missing_ok=True)
        if not published_meta:
            for gen_path in (u8_path, scales_path, rowids_path):
                gen_path.unlink(missing_ok=True)
    _prune_mmap_generations(
        cache_dir, {u8_name, scales_name, rowids_name} | prior_keep
    )
    return {
        "count": n_rows,
        "uniform_model_id": uniform_model,
        "u8_path": u8_path,
        "scales_path": scales_path,
        "rowids_path": rowids_path,
    }


def _ensure_vector_mmap_cache(
    store: PackratStore,
    *,
    cache_dir: Path | None = None,
    allow_rebuild: bool = True,
) -> dict[str, Any] | None:
    """Ensures sidecar np.memmap files match SQLite chunk_embeddings and returns cache metadata."""
    resolved_dir = cache_dir if cache_dir is not None else store.default_cache_dir
    if resolved_dir is None or not resolved_dir.exists():
        return None

    watermark = _query_mmap_watermark(store)
    existing = _try_load_existing_mmap(resolved_dir, watermark)
    if existing is not None:
        return existing
    if not allow_rebuild:
        return _try_load_existing_mmap(resolved_dir, None)

    try:
        with _vector_mmap_lock(resolved_dir):
            existing = _try_load_existing_mmap(resolved_dir, watermark)
            if existing is not None:
                return existing
            prev_files = _read_meta_mmap_filenames(resolved_dir / _MMAP_META_FILE)
            return _write_vector_mmap_files(
                resolved_dir,
                store.iter_embeddings_for_mmap(),
                watermark,
                prev_files=prev_files,
            )
    except OSError:
        return None


def rebuild_vector_mmap_cache(
    store: PackratStore, *, cache_dir: Path | None = None
) -> dict[str, Any] | None:
    """Rebuilds or validates the sidecar `.mmap` vector files for `store`."""
    resolved_dir = cache_dir if cache_dir is not None else store.default_cache_dir
    if resolved_dir is None or not _ensure_numpy(resolved_dir, allow_cache_write=True):
        return None
    return _ensure_vector_mmap_cache(store, cache_dir=resolved_dir, allow_rebuild=True)


def repo_watermarks(
    store: PackratStore, repo_ids: Iterable[int] | None = None
) -> dict[str, dict[str, str | None]]:
    """Returns `{full_name_lower: {sync_watermark, last_indexed_sha, last_commit_at}}`."""
    repos = store.list_repos()
    if repo_ids is not None:
        wanted = {int(rid) for rid in repo_ids}
        repos = [r for r in repos if r.repo_id in wanted]
    commit_times = store.latest_commit_timestamps([r.repo_id for r in repos])
    out: dict[str, dict[str, str | None]] = {}
    for repo in repos:
        watermarks = [
            normalize_utc_iso(w)
            for w in (
                repo.issues_watermark,
                repo.prs_watermark,
                repo.discussions_watermark,
            )
            if w
        ]
        sync_wm = max(watermarks) if watermarks else None
        out[repo.full_name.lower()] = {
            "repo_full_name": repo.full_name,
            "sync_watermark": sync_wm,
            "last_indexed_sha": repo.last_indexed_sha,
            "last_commit_at": commit_times.get(repo.repo_id),
        }
    return out


def _resolve_filtered_mmap_indices(
    store: PackratStore,
    rowids_mmap: Any,
    filters: SearchFilters,
    model_id: str | None,
) -> Any:
    """Returns sorted mmap row indices matching `filters` and `model_id`."""
    import numpy as np

    rowids = store.resolve_filtered_chunk_ids(filters, model_id)
    if not rowids:
        return np.empty(0, dtype=np.int64)
    n_rows = len(rowids_mmap)
    matching_rowids = np.array(rowids, dtype=np.int64)
    idx = np.searchsorted(rowids_mmap, matching_rowids)
    valid_mask = (idx < n_rows) & (
        rowids_mmap[np.minimum(idx, n_rows - 1)] == matching_rowids
    )
    return idx[valid_mask]


def _score_mmap_rows(
    u8_mmap: Any,
    scales_mmap: Any,
    rowids_mmap: Any,
    q_f32: Any,
    idx: Any | None,
) -> tuple[Any, Any]:
    """Computes cosine similarity scores in blocks over all rows or `idx` subset."""
    import numpy as np

    q_offset = np.float32(128.0 * float(np.sum(q_f32)))
    if idx is None:
        n_rows = len(rowids_mmap)
        scores = np.empty(n_rows, dtype=np.float32)
        for start in range(0, n_rows, _MMAP_BLOCK_ROWS):
            end = min(start + _MMAP_BLOCK_ROWS, n_rows)
            raw_dots = u8_mmap[start:end].astype(np.float32) @ q_f32
            scores[start:end] = (raw_dots - q_offset) * scales_mmap[start:end]
        return scores, rowids_mmap

    m_rows = len(idx)
    scores = np.empty(m_rows, dtype=np.float32)
    for start in range(0, m_rows, _MMAP_BLOCK_ROWS):
        end = min(start + _MMAP_BLOCK_ROWS, m_rows)
        sub_idx = idx[start:end]
        raw_dots = u8_mmap[sub_idx].astype(np.float32) @ q_f32
        scores[start:end] = (raw_dots - q_offset) * scales_mmap[sub_idx]
    return scores, rowids_mmap[idx]


def _top_k_rowid_pairs(
    scores: Any, target_rowids: Any, limit: int
) -> list[tuple[int, float]]:
    """Selects the top `limit` (rowid, score) pairs from `scores`."""
    import numpy as np

    k = min(limit, len(scores))
    if len(scores) <= limit:
        top_idx = np.argsort(scores)[::-1]
    else:
        part_idx = np.argpartition(scores, -k)[-k:]
        top_idx = part_idx[np.argsort(scores[part_idx])[::-1]]
    return [(int(target_rowids[i]), float(scores[i])) for i in top_idx]


def _map_winning_rowids_to_chunks(
    store: PackratStore,
    winning_pairs: list[tuple[int, float]],
    limit: int,
    *,
    excluded_repo_ids: Collection[int] = (),
) -> list[tuple[str, int, float]]:
    """Resolves chunk_ids for `winning_pairs` and returns ranked (chunk_id, rank, score) tuples."""
    if not winning_pairs:
        return []
    winning_rowids = [rid for rid, _ in winning_pairs]
    if excluded_repo_ids:
        rowid_to_cid = store.get_embedding_chunk_ids_by_rowids(
            winning_rowids, excluded_repo_ids=excluded_repo_ids
        )
    else:
        rowid_to_cid = store.get_embedding_chunk_ids_by_rowids(winning_rowids)
    scored_hits = [
        (score_val, rowid_to_cid[rid])
        for rid, score_val in winning_pairs
        if rid in rowid_to_cid
    ]
    scored_hits.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [(cid, rank + 1, sim) for rank, (sim, cid) in enumerate(scored_hits[:limit])]


def _search_pending_delete_overfetch(
    store: PackratStore,
    u8_mmap: Any,
    scales_mmap: Any,
    rowids_mmap: Any,
    q_f32: Any,
    filters: SearchFilters,
    limit: int,
    model_id: str | None,
    pending_ids: set[int],
) -> list[tuple[str, int, float]]:
    """Scores full mmap and post-filters `pending_ids`, falling back only when `< limit` survive."""
    scores, target_rowids = _score_mmap_rows(
        u8_mmap, scales_mmap, rowids_mmap, q_f32, None
    )
    fetch_k = min(len(scores), max(limit * 8, 400))
    winning_pairs = _top_k_rowid_pairs(scores, target_rowids, fetch_k)
    hits = _map_winning_rowids_to_chunks(
        store, winning_pairs, limit, excluded_repo_ids=pending_ids
    )
    if len(hits) >= limit or fetch_k >= len(scores):
        return hits
    idx = _resolve_filtered_mmap_indices(store, rowids_mmap, filters, model_id)
    if len(idx) == 0:
        return []
    fallback_pairs = _top_k_rowid_pairs(scores[idx], rowids_mmap[idx], limit)
    return _map_winning_rowids_to_chunks(store, fallback_pairs, limit)


def _search_vector_numpy(
    store: PackratStore,
    q_norm: Sequence[float],
    filters: SearchFilters,
    limit: int,
    model_id: str | None,
    *,
    cache_dir: Path | None = None,
    allow_rebuild: bool = True,
) -> list[tuple[str, int, float]] | None:
    """Scores vectors using sidecar np.memmap SIMD matrix multiplication."""
    cache = _ensure_vector_mmap_cache(
        store, cache_dir=cache_dir, allow_rebuild=allow_rebuild
    )
    if cache is None:
        return None
    n_rows = int(cache["count"])
    if n_rows == 0 or limit <= 0:
        return []

    import numpy as np

    try:
        u8_mmap = np.memmap(
            cache["u8_path"], dtype=np.uint8, mode="r", shape=(n_rows, EMBEDDING_DIM)
        )
        scales_mmap = np.memmap(
            cache["scales_path"], dtype=np.float32, mode="r", shape=(n_rows,)
        )
        rowids_mmap = np.memmap(
            cache["rowids_path"], dtype=np.int64, mode="r", shape=(n_rows,)
        )
        q_f32 = np.asarray(q_norm, dtype=np.float32)

        has_filters = bool(
            filters.repo
            or filters.kinds
            or filters.path_prefix
            or filters.state
            or filters.as_of
        )
        pending_ids = store.pending_delete_repo_ids()
        needs_model_filter = bool(
            model_id and model_id != cache.get("uniform_model_id")
        )
        if not has_filters and not needs_model_filter and pending_ids:
            return _search_pending_delete_overfetch(
                store,
                u8_mmap,
                scales_mmap,
                rowids_mmap,
                q_f32,
                filters,
                limit,
                model_id,
                pending_ids,
            )
        idx = None
        if has_filters or needs_model_filter:
            idx = _resolve_filtered_mmap_indices(store, rowids_mmap, filters, model_id)
            if len(idx) == 0:
                return []

        scores, target_rowids = _score_mmap_rows(
            u8_mmap, scales_mmap, rowids_mmap, q_f32, idx
        )
        winning_pairs = _top_k_rowid_pairs(scores, target_rowids, limit)
    except (OSError, ValueError):
        return None
    return _map_winning_rowids_to_chunks(store, winning_pairs, limit)


def _search_vector_stdlib(
    store: PackratStore,
    q_norm: Sequence[float],
    filters: SearchFilters,
    limit: int,
    model_id: str | None,
) -> list[tuple[str, int, float]]:
    """Pure-stdlib Python fallback scanning offset uint8 blobs over active query dimensions."""
    if limit <= 0:
        return []
    nz_dims = [
        (i, round(q_i * 16384.0)) for i, q_i in enumerate(q_norm) if abs(q_i) > 1e-6
    ]
    if not nz_dims:
        return []
    q_offset_int = 128 * sum(w for _, w in nz_dims)
    inv_q_scale = 1.0 / 16384.0

    heap: list[tuple[float, str]] = []
    for chunk_id, scale, blob in store.stream_filtered_embeddings(filters, model_id):
        dot_int = sum(w * blob[i] for i, w in nz_dims) - q_offset_int
        sim = dot_int * scale * inv_q_scale
        item = (sim, chunk_id)
        if len(heap) < limit:
            heapq.heappush(heap, item)
        elif item > heap[0]:
            heapq.heapreplace(heap, item)

    heap.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [(chunk_id, idx + 1, float(sim)) for idx, (sim, chunk_id) in enumerate(heap)]


def search_vector_cosine(
    store: PackratStore,
    query_vec: Sequence[float],
    filters: SearchFilters,
    limit: int = 50,
    model_id: str | None = None,
    *,
    cache_dir: Path | None = None,
    allow_cache_rebuild: bool = True,
) -> list[tuple[str, int, float]]:
    """Scores 384-dim offset uint8 embeddings via np.memmap SIMD or pure-stdlib fallback."""
    q_norm = l2_normalize(query_vec)
    if not any(q_norm):
        return []
    resolved_cache_dir = cache_dir if cache_dir is not None else store.default_cache_dir
    if resolved_cache_dir is not None and _ensure_numpy(
        resolved_cache_dir, allow_cache_write=allow_cache_rebuild
    ):
        mmap_hits = _search_vector_numpy(
            store,
            q_norm,
            filters,
            limit,
            model_id,
            cache_dir=resolved_cache_dir,
            allow_rebuild=allow_cache_rebuild,
        )
        if mmap_hits is not None:
            return mmap_hits
    return _search_vector_stdlib(store, q_norm, filters, limit, model_id)


def _format_snippet(chunk: TextChunk, max_chars: int = 420) -> str:
    """Formats a chunk snippet and wraps untrusted external GitHub prose in XML tags."""
    raw = chunk.text.strip()
    if len(raw) > max_chars:
        raw = raw[: max_chars - 3].rstrip() + "..."
    if chunk.is_untrusted:
        return wrap_untrusted_text(chunk.source_ref, raw)
    return raw


def _repo_names_by_id(store: PackratStore) -> dict[int, str]:
    """Returns a lookup map of repo_id -> full_name."""
    return {r.repo_id: r.full_name for r in store.list_repos()}


def _compute_rrf_scores(
    fts_ranks: dict[str, int],
    vec_ranks: dict[str, int],
    rrf_k: int,
) -> dict[str, float]:
    """Computes Reciprocal Rank Fusion scores across lexical and vector rank maps."""
    scores: dict[str, float] = {}
    for cid in set(fts_ranks) | set(vec_ranks):
        total = 0.0
        if cid in fts_ranks:
            total += 1.0 / (rrf_k + fts_ranks[cid])
        if cid in vec_ranks:
            total += 1.0 / (rrf_k + vec_ranks[cid])
        scores[cid] = total
    return scores


def _build_search_hits(
    store: PackratStore,
    ranked_ids: list[str],
    rrf_scores: dict[str, float],
    fts_ranks: dict[str, int],
    vec_ranks: dict[str, int],
    vec_scores: dict[str, float],
) -> list[SearchHit]:
    """Materializes `SearchHit` records for the top `ranked_ids`."""
    chunk_map = store.get_chunks_by_ids(ranked_ids)
    repo_names = _repo_names_by_id(store)
    hits: list[SearchHit] = []
    for cid in ranked_ids:
        ch = chunk_map.get(cid)
        if ch is None:
            continue
        hits.append(
            SearchHit(
                chunk_id=cid,
                repo_full_name=repo_names.get(ch.repo_id, str(ch.repo_id)),
                source_kind=ch.source_kind,
                source_ref=ch.source_ref,
                title=ch.title,
                snippet=_format_snippet(ch),
                rrf_score=round(rrf_scores[cid], 6),
                bm25_rank=fts_ranks.get(cid),
                vector_rank=vec_ranks.get(cid),
                cosine_score=round(vec_scores[cid], 4) if cid in vec_scores else None,
                is_untrusted=ch.is_untrusted,
                file_path=ch.file_path,
                item_number=ch.item_number,
            )
        )
    return hits


def hybrid_rrf_search(
    store: PackratStore,
    query: str,
    filters: SearchFilters | None = None,
    mode: SearchMode = "hybrid",
    limit: int = 15,
    rrf_k: int = RRF_K_DEFAULT,
    embedder: Embedder | None = None,
    *,
    cache_dir: Path | None = None,
    allow_cache_rebuild: bool = True,
) -> list[SearchHit]:
    """Runs FTS5 BM25, 384-dim cosine, or Reciprocal Rank Fusion hybrid search."""
    if mode not in VALID_SEARCH_MODES:
        raise ValueError(
            f"Unknown search mode {mode!r}; expected one of {VALID_SEARCH_MODES}."
        )
    active_filters = filters or SearchFilters()
    candidate_pool = max(limit * 4, 50)

    fts_ranks: dict[str, int] = {}
    if mode in ("hybrid", "fts"):
        fts_ranks = {
            cid: rank
            for cid, rank, _ in search_fts5_bm25(
                store, query, active_filters, limit=candidate_pool
            )
        }

    vec_ranks: dict[str, int] = {}
    vec_scores: dict[str, float] = {}
    if mode in ("hybrid", "vector"):
        active_embedder = embedder or get_default_embedder()
        q_vec = active_embedder.embed_query(query)
        for cid, rank, sim in search_vector_cosine(
            store,
            q_vec,
            active_filters,
            limit=candidate_pool,
            model_id=active_embedder.model_id,
            cache_dir=cache_dir,
            allow_cache_rebuild=allow_cache_rebuild,
        ):
            vec_ranks[cid] = rank
            vec_scores[cid] = sim

    rrf_scores = _compute_rrf_scores(fts_ranks, vec_ranks, rrf_k)
    if not rrf_scores:
        return []

    ranked_ids = sorted(
        rrf_scores,
        key=lambda cid: (rrf_scores[cid], vec_scores.get(cid, -1.0)),
        reverse=True,
    )[:limit]
    return _build_search_hits(
        store, ranked_ids, rrf_scores, fts_ranks, vec_ranks, vec_scores
    )
