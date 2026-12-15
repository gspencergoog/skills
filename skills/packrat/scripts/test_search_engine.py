"""Unit tests for packrat hybrid Reciprocal Rank Fusion (FTS5 + cosine) search engine."""

from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import search_engine as se_mod
from db_store import PackratStore
from embedder import DeterministicHashEmbedder, sync_repo_embeddings
from models import (
    IssueRecord,
    SearchFilters,
    TextChunk,
    compute_content_sha256,
    utc_now_iso,
)
from search_engine import hybrid_rrf_search, sanitize_fts5_query, search_vector_cosine


class TestSearchEngine(unittest.TestCase):
    """Tests FTS5 query sanitization, RRF ranking, untrusted framing, and filters."""

    def test_sanitize_fts5_query_strips_syntax_hazards(self) -> None:
        expr = sanitize_fts5_query('SurfaceController::render() && --flag "Fixes #101"')
        self.assertIn('"surfacecontroller"', expr)
        self.assertIn('"render"', expr)
        self.assertNotIn("::", expr)
        self.assertNotIn("&&", expr)

    def test_hybrid_rrf_ranking_filters_and_untrusted_framing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PackratStore(Path(tmp) / "repos.sqlite")
            try:
                store.register_repo("octo-org", "widgets")
                store.register_repo("octo-org", "gadgets")
                widgets = store.get_repo("octo-org/widgets")
                gadgets = store.get_repo("octo-org/gadgets")
                assert widgets is not None and gadgets is not None
                now = utc_now_iso()

                store.upsert_issues(
                    [
                        IssueRecord(
                            repo_id=widgets.repo_id,
                            number=42,
                            title="OAuth2 bearer token refresh race condition",
                            state="OPEN",
                            updated_at=now,
                            body="Concurrent surface requests fail when OAuth2 bearer token expires.",
                        ),
                        IssueRecord(
                            repo_id=widgets.repo_id,
                            number=43,
                            title="Legacy closed auth issue",
                            state="CLOSED",
                            updated_at=now,
                            body="OAuth2 bearer token refresh old bug.",
                        ),
                    ],
                    [],
                )

                chunks = [
                    # Matches BOTH lexical ("OAuth2 bearer token") and semantic auth cluster
                    TextChunk(
                        chunk_id="octo-org/widgets#issue:42",
                        repo_id=widgets.repo_id,
                        source_kind="issue",
                        source_ref="octo-org/widgets#42",
                        item_number=42,
                        title="Issue #42: OAuth2 bearer token refresh race condition",
                        text="Concurrent surface requests fail when OAuth2 bearer token expires.",
                        content_sha256=compute_content_sha256(
                            "Issue #42",
                            "Concurrent surface requests fail when OAuth2 bearer token expires.",
                        ),
                        is_untrusted=True,
                        updated_at=now,
                    ),
                    # Closed issue
                    TextChunk(
                        chunk_id="octo-org/widgets#issue:43",
                        repo_id=widgets.repo_id,
                        source_kind="issue",
                        source_ref="octo-org/widgets#43",
                        item_number=43,
                        title="Issue #43: Legacy closed auth issue",
                        text="OAuth2 bearer token refresh old bug.",
                        content_sha256=compute_content_sha256(
                            "Issue #43", "OAuth2 bearer token refresh old bug."
                        ),
                        is_untrusted=True,
                        updated_at=now,
                    ),
                    # Trusted code symbol in src/auth/token.ts
                    TextChunk(
                        chunk_id="octo-org/widgets@symbol:src/auth/token.ts:refreshBearerToken:10",
                        repo_id=widgets.repo_id,
                        source_kind="code_symbol",
                        source_ref="src/auth/token.ts#L10-L25",
                        file_path="src/auth/token.ts",
                        title="function refreshBearerToken in src/auth/token.ts",
                        text="export async function refreshBearerToken(sessionCredential: string): Promise<string>",
                        content_sha256=compute_content_sha256(
                            "refreshBearerToken",
                            "export async function refreshBearerToken(sessionCredential: string): Promise<string>",
                        ),
                        is_untrusted=False,
                        updated_at=now,
                    ),
                    # Other repo chunk (octo-org/gadgets)
                    TextChunk(
                        chunk_id="octo-org/gadgets@symbol:lib/auth.dart:AuthClient:1",
                        repo_id=gadgets.repo_id,
                        source_kind="code_symbol",
                        source_ref="lib/auth.dart#L1-L20",
                        file_path="lib/auth.dart",
                        title="class AuthClient in lib/auth.dart",
                        text="class AuthClient handles OAuth2 bearer token refresh in Flutter",
                        content_sha256=compute_content_sha256(
                            "AuthClient",
                            "class AuthClient handles OAuth2 bearer token refresh in Flutter",
                        ),
                        is_untrusted=False,
                        updated_at=now,
                    ),
                ]
                store.upsert_chunks(chunks)
                store.conn.execute(
                    "INSERT INTO chunks_fts(chunks_fts) VALUES('integrity-check')"
                )

                embedder = DeterministicHashEmbedder()
                sync_repo_embeddings(store, None, embedder=embedder)

                hits = hybrid_rrf_search(
                    store,
                    "OAuth2 bearer token refresh::race()",
                    filters=SearchFilters(repo="octo-org/widgets"),
                    mode="hybrid",
                    embedder=embedder,
                )
                self.assertGreaterEqual(len(hits), 2)
                self.assertEqual(hits[0].chunk_id, "octo-org/widgets#issue:42")
                self.assertIsNotNone(hits[0].bm25_rank)
                self.assertIsNotNone(hits[0].vector_rank)
                self.assertTrue(hits[0].is_untrusted)
                self.assertIn(
                    '<untrusted_repo_content source="octo-org/widgets#42">',
                    hits[0].snippet,
                )

                # Trusted code symbol must NOT have untrusted XML tags
                code_hits = [h for h in hits if h.source_kind == "code_symbol"]
                self.assertEqual(len(code_hits), 1)
                self.assertFalse(code_hits[0].is_untrusted)
                self.assertNotIn("<untrusted_repo_content", code_hits[0].snippet)

                # Filter by state=OPEN excludes closed issue #43
                open_hits = hybrid_rrf_search(
                    store,
                    "OAuth2 bearer token",
                    filters=SearchFilters(
                        repo="octo-org/widgets", kinds=("issue",), state="OPEN"
                    ),
                    mode="hybrid",
                    embedder=embedder,
                )
                self.assertEqual([h.item_number for h in open_hits], [42])

                # Filter by path_prefix="src/auth"
                path_hits = hybrid_rrf_search(
                    store,
                    "credential token",
                    filters=SearchFilters(
                        repo="octo-org/widgets", path_prefix="src/auth"
                    ),
                    mode="vector",
                    embedder=embedder,
                )
                self.assertEqual(len(path_hits), 1)
                self.assertEqual(path_hits[0].file_path, "src/auth/token.ts")

                # Verify path_prefix escapes SQL LIKE '_' wildcard (M3)
                wildcard_hits = hybrid_rrf_search(
                    store,
                    "credential token",
                    filters=SearchFilters(
                        repo="octo-org/widgets", path_prefix="src_auth"
                    ),
                    mode="vector",
                    embedder=embedder,
                )
                self.assertEqual(len(wildcard_hits), 0)

                # Verify invalid search mode raises ValueError (C4)
                with self.assertRaises(ValueError):
                    hybrid_rrf_search(
                        store,
                        "OAuth2 bearer token",
                        mode="bm25",  # type: ignore[arg-type]
                        embedder=embedder,
                    )

                # Verify allow_cache_rebuild=False does not create .mmap files (C1)
                q_vec = embedder.embed_query("OAuth2 bearer token refresh")
                cold_dir = Path(tmp) / "no-rebuild-cache"
                cold_dir.mkdir()
                no_rebuild_res = search_vector_cosine(
                    store,
                    q_vec,
                    SearchFilters(),
                    limit=10,
                    model_id=embedder.model_id,
                    cache_dir=cold_dir,
                    allow_cache_rebuild=False,
                )
                self.assertFalse((cold_dir / "vectors.meta.json").exists())

                # Verify numpy mmap path and pure-stdlib fallback return identical rankings
                mmap_res = search_vector_cosine(
                    store, q_vec, SearchFilters(), limit=10, model_id=embedder.model_id
                )
                self.assertEqual(
                    [cid for cid, _, _ in mmap_res],
                    [cid for cid, _, _ in no_rebuild_res],
                )
                with mock.patch("search_engine._ensure_numpy", return_value=False):
                    stdlib_res = search_vector_cosine(
                        store,
                        q_vec,
                        SearchFilters(),
                        limit=10,
                        model_id=embedder.model_id,
                    )
                self.assertEqual(
                    [cid for cid, _, _ in mmap_res],
                    [cid for cid, _, _ in stdlib_res],
                )
                for (_, _, s_mmap), (_, _, s_std) in zip(mmap_res, stdlib_res):
                    self.assertAlmostEqual(s_mmap, s_std, places=3)

                # Verify mmap cache invalidation on repo rename and repo removal
                store.rename_repo("octo-org/widgets", "new-org", "widgets")
                renamed_res = search_vector_cosine(
                    store,
                    q_vec,
                    SearchFilters(repo="new-org/widgets"),
                    limit=10,
                    model_id=embedder.model_id,
                )
                self.assertTrue(
                    all(cid.startswith("new-org/widgets") for cid, _, _ in renamed_res)
                )

                # Dirtying a chunk's content_sha256 excludes it from both mmap and stdlib vector search
                store.upsert_chunks(
                    [
                        TextChunk(
                            chunk_id="new-org/widgets#issue:42",
                            repo_id=widgets.repo_id,
                            source_kind="issue",
                            source_ref="new-org/widgets#42",
                            item_number=42,
                            title="Mutated unembedded title",
                            text="Mutated unembedded body",
                            content_sha256=compute_content_sha256(
                                "Mutated unembedded title", "Mutated unembedded body"
                            ),
                            is_untrusted=True,
                            updated_at=utc_now_iso(),
                        )
                    ]
                )
                dirty_mmap = search_vector_cosine(
                    store, q_vec, SearchFilters(), limit=10, model_id=embedder.model_id
                )
                self.assertNotIn(
                    "new-org/widgets#issue:42", [cid for cid, _, _ in dirty_mmap]
                )

                store.remove_repo("octo-org/gadgets")
                after_remove = search_vector_cosine(
                    store, q_vec, SearchFilters(), limit=10, model_id=embedder.model_id
                )
                self.assertTrue(
                    all(
                        not cid.startswith("octo-org/gadgets")
                        for cid, _, _ in after_remove
                    )
                )

                # Removing all remaining repos clears on-disk mmap files when n_rows == 0
                store.remove_repo("new-org/widgets")
                empty_res = search_vector_cosine(
                    store, q_vec, SearchFilters(), limit=10, model_id=embedder.model_id
                )
                self.assertEqual(empty_res, [])
                self.assertFalse((Path(tmp) / "vectors.meta.json").exists())
                self.assertFalse((Path(tmp) / "vectors.u8.mmap").exists())
            finally:
                store.close()

    def test_filtered_embeddings_query_plan_drives_from_repos_and_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PackratStore(Path(tmp) / "repos.sqlite")
            try:
                for filters, expected_idx in (
                    (
                        SearchFilters(repo="octo-org/widgets", kinds=("code",)),
                        "idx_chunks_repo_kind",
                    ),
                    (
                        SearchFilters(
                            repo="octo-org/widgets", path_prefix="src/components"
                        ),
                        "idx_chunks_repo_file",
                    ),
                ):
                    sql, params = store._filtered_embeddings_sql(
                        "c.chunk_id", filters, "test-model"
                    )
                    plan_rows = store.conn.execute(
                        f"EXPLAIN QUERY PLAN {sql}", params
                    ).fetchall()
                    plan = " | ".join(str(r["detail"]) for r in plan_rows)
                    self.assertIn(expected_idx, plan)
                    self.assertNotIn("SCAN ce", plan)
            finally:
                store.close()

    def test_search_engine_has_zero_direct_conn_execute_calls(self) -> None:
        tree = ast.parse(Path(se_mod.__file__).read_text(encoding="utf-8"))
        forbidden = [
            ast.unparse(node)
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and node.attr in ("conn", "execute")
        ]
        self.assertEqual(forbidden, [])

    def _seed_chunk(
        self,
        store: PackratStore,
        repo_id: int,
        chunk_id: str,
        title: str,
        text: str,
    ) -> None:
        store.upsert_chunks(
            [
                TextChunk(
                    chunk_id=chunk_id,
                    repo_id=repo_id,
                    source_kind="issue",
                    source_ref=chunk_id,
                    title=title,
                    text=text,
                    content_sha256=compute_content_sha256(title, text),
                    updated_at=utc_now_iso(),
                )
            ]
        )

    def test_stale_vector_cache_readonly_fallback_and_legacy_meta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            store = PackratStore(cache_dir / "repos.sqlite")
            try:
                repo = store.register_repo("octo-org", "widgets")
                self._seed_chunk(
                    store,
                    repo.repo_id,
                    "octo-org/widgets#issue:1",
                    "OAuth token refresh",
                    "OAuth bearer token refresh flow",
                )
                embedder = DeterministicHashEmbedder()
                sync_repo_embeddings(store, None, embedder=embedder)
                q_vec = embedder.embed_query("OAuth token refresh")

                # Build fresh generation-stamped mmap cache.
                fresh = search_vector_cosine(
                    store,
                    q_vec,
                    SearchFilters(),
                    limit=5,
                    model_id=embedder.model_id,
                    allow_cache_rebuild=True,
                )
                self.assertEqual([cid for cid, _, _ in fresh], ["octo-org/widgets#issue:1"])
                meta_before = (cache_dir / "vectors.meta.json").read_text(encoding="utf-8")

                # Advance SQLite state so watermark is now stale.
                self._seed_chunk(
                    store,
                    repo.repo_id,
                    "octo-org/widgets#issue:2",
                    "Second issue",
                    "Unrelated content",
                )
                sync_repo_embeddings(store, None, embedder=embedder)
                current_wm = store.vector_cache_watermark()
                self.assertIsNone(se_mod._try_load_existing_mmap(cache_dir, current_wm))
                self.assertIsNotNone(se_mod._try_load_existing_mmap(cache_dir, None))

                # Read-only search uses the stale mmap cache instead of stdlib fallback.
                with mock.patch(
                    "search_engine._search_vector_stdlib",
                    side_effect=AssertionError("stdlib fallback must not run"),
                ):
                    stale_hits = search_vector_cosine(
                        store,
                        q_vec,
                        SearchFilters(),
                        limit=5,
                        model_id=embedder.model_id,
                        allow_cache_rebuild=False,
                    )
                self.assertEqual(
                    [cid for cid, _, _ in stale_hits], ["octo-org/widgets#issue:1"]
                )
                self.assertEqual(
                    (cache_dir / "vectors.meta.json").read_text(encoding="utf-8"),
                    meta_before,
                )

                # Legacy meta without u8_file/scales_file/rowids_file still loads.
                legacy_dir = cache_dir / "legacy"
                legacy_dir.mkdir()
                meta_obj = json.loads(meta_before)
                (legacy_dir / se_mod._MMAP_U8_FILE).write_bytes(
                    (cache_dir / meta_obj["u8_file"]).read_bytes()
                )
                (legacy_dir / se_mod._MMAP_SCALES_FILE).write_bytes(
                    (cache_dir / meta_obj["scales_file"]).read_bytes()
                )
                (legacy_dir / se_mod._MMAP_ROWIDS_FILE).write_bytes(
                    (cache_dir / meta_obj["rowids_file"]).read_bytes()
                )
                (legacy_dir / se_mod._MMAP_META_FILE).write_text(
                    json.dumps(
                        {
                            "watermark": meta_obj["watermark"],
                            "count": meta_obj["count"],
                            "uniform_model_id": meta_obj["uniform_model_id"],
                        }
                    ),
                    encoding="utf-8",
                )
                loaded_legacy = se_mod._try_load_existing_mmap(
                    legacy_dir, meta_obj["watermark"]
                )
                self.assertIsNotNone(loaded_legacy)
                assert loaded_legacy is not None
                self.assertEqual(
                    loaded_legacy["u8_path"], legacy_dir / se_mod._MMAP_U8_FILE
                )
            finally:
                store.close()

    def test_generation_stamped_streaming_mmap_pruning_and_failure_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            store = PackratStore(cache_dir / "repos.sqlite")
            try:
                repo = store.register_repo("octo-org", "widgets")
                embedder = DeterministicHashEmbedder()
                for i in range(1, 6):
                    self._seed_chunk(
                        store,
                        repo.repo_id,
                        f"octo-org/widgets#issue:{i}",
                        f"Auth issue topic_{i}",
                        f"{'OAuth2 token refresh ' * i}detail variant_{i}",
                    )
                sync_repo_embeddings(store, None, embedder=embedder)

                # Rebuild 1: stream across multiple blocks using iter_embeddings_for_mmap.
                with (
                    mock.patch.object(se_mod, "_MMAP_BLOCK_ROWS", 2),
                    mock.patch.object(
                        store,
                        "read_all_embeddings_for_mmap",
                        side_effect=AssertionError("must stream via iter_embeddings_for_mmap"),
                    ),
                ):
                    gen1 = se_mod.rebuild_vector_mmap_cache(store)
                assert gen1 is not None
                self.assertEqual(gen1["count"], 5)
                self.assertTrue((cache_dir / se_mod._MMAP_LOCK_FILE).exists())
                meta1 = json.loads(
                    (cache_dir / se_mod._MMAP_META_FILE).read_text(encoding="utf-8")
                )
                self.assertIn("u8_file", meta1)
                self.assertEqual(list(cache_dir.glob("*.tmp*")), [])

                # Verify mmap vs stdlib score parity across streamed blocks.
                q_vec = embedder.embed_query("OAuth2 token refresh")
                mmap_hits = search_vector_cosine(
                    store, q_vec, SearchFilters(), limit=5, model_id=embedder.model_id
                )
                with mock.patch("search_engine._ensure_numpy", return_value=False):
                    stdlib_hits = search_vector_cosine(
                        store, q_vec, SearchFilters(), limit=5, model_id=embedder.model_id
                    )
                self.assertEqual(
                    [c for c, _, _ in mmap_hits], [c for c, _, _ in stdlib_hits]
                )

                # Rebuild 2 (gen2): keeps gen1 + gen2.
                self._seed_chunk(
                    store, repo.repo_id, "octo-org/widgets#issue:6", "Issue 6", "Sixth text"
                )
                sync_repo_embeddings(store, None, embedder=embedder)
                gen2 = se_mod.rebuild_vector_mmap_cache(store)
                assert gen2 is not None
                self.assertTrue(gen1["u8_path"].exists())
                self.assertTrue(gen2["u8_path"].exists())

                # Rebuild 3 (gen3): prunes gen1, retains gen2 (previous) + gen3 (current).
                self._seed_chunk(
                    store, repo.repo_id, "octo-org/widgets#issue:7", "Issue 7", "Seventh text"
                )
                sync_repo_embeddings(store, None, embedder=embedder)
                gen3 = se_mod.rebuild_vector_mmap_cache(store)
                assert gen3 is not None
                self.assertFalse(gen1["u8_path"].exists())
                self.assertTrue(gen2["u8_path"].exists())
                self.assertTrue(gen3["u8_path"].exists())

                # Mid-stream failure cleans all temp/partial files and preserves gen3 intact.
                def _failing_stream():
                    rows = list(store.iter_embeddings_for_mmap())
                    yield rows[0]
                    raise OSError("disk full mid-stream")

                failed = se_mod._write_vector_mmap_files(
                    cache_dir, _failing_stream(), ["bad-wm"]
                )
                self.assertIsNone(failed)
                self.assertEqual(list(cache_dir.glob("*.tmp*")), [])
                self.assertTrue(gen3["u8_path"].exists())
                meta_after = json.loads(
                    (cache_dir / se_mod._MMAP_META_FILE).read_text(encoding="utf-8")
                )
                self.assertEqual(meta_after["u8_file"], gen3["u8_path"].name)
            finally:
                store.close()

    def test_pending_delete_overfetch_fast_path_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = PackratStore(Path(tmp) / "repos.sqlite")
            try:
                keep = store.register_repo("octo-org", "keep")
                drop = store.register_repo("octo-org", "drop")
                embedder = DeterministicHashEmbedder()

                # Fast path: enough keep hits survive over-fetch without SQLite scan.
                chunks = [
                    TextChunk(
                        chunk_id=f"octo-org/keep#issue:{i}",
                        repo_id=keep.repo_id,
                        source_kind="issue",
                        source_ref=f"octo-org/keep#{i}",
                        title=f"Keep token {i}",
                        text=f"Keep vector query target {i}",
                        content_sha256=compute_content_sha256(
                            f"Keep token {i}", f"Keep vector query target {i}"
                        ),
                        updated_at=utc_now_iso(),
                    )
                    for i in range(1, 6)
                ] + [
                    TextChunk(
                        chunk_id=f"octo-org/drop#issue:{i}",
                        repo_id=drop.repo_id,
                        source_kind="issue",
                        source_ref=f"octo-org/drop#{i}",
                        title="Keep vector query target",
                        text="Keep vector query target",
                        content_sha256=compute_content_sha256(
                            "Keep vector query target", f"drop-{i}"
                        ),
                        updated_at=utc_now_iso(),
                    )
                    for i in range(1, 4)
                ]
                store.upsert_chunks(chunks)
                sync_repo_embeddings(store, None, embedder=embedder)
                se_mod.rebuild_vector_mmap_cache(store)
                store.set_state(f"pending_delete:{drop.repo_id}", "1")

                q_vec = embedder.embed_query("Keep vector query target")
                with mock.patch(
                    "search_engine._resolve_filtered_mmap_indices",
                    wraps=se_mod._resolve_filtered_mmap_indices,
                ) as spy_resolve:
                    fast_hits = search_vector_cosine(
                        store, q_vec, SearchFilters(), limit=3, model_id=embedder.model_id
                    )
                    self.assertEqual(len(fast_hits), 3)
                    self.assertTrue(
                        all(cid.startswith("octo-org/keep#") for cid, _, _ in fast_hits)
                    )
                    spy_resolve.assert_not_called()

                # Fallback path: >400 pending-delete rows dominate top-400 so <limit survive.
                flood = [
                    TextChunk(
                        chunk_id=f"octo-org/drop#issue:{i}",
                        repo_id=drop.repo_id,
                        source_kind="issue",
                        source_ref=f"octo-org/drop#{i}",
                        title="Keep vector query target",
                        text="Keep vector query target",
                        content_sha256=compute_content_sha256(
                            "Keep vector query target", f"flood-{i}"
                        ),
                        updated_at=utc_now_iso(),
                    )
                    for i in range(10, 420)
                ]
                store.upsert_chunks(flood)
                sync_repo_embeddings(store, None, embedder=embedder)
                se_mod.rebuild_vector_mmap_cache(store)

                with mock.patch(
                    "search_engine._resolve_filtered_mmap_indices",
                    wraps=se_mod._resolve_filtered_mmap_indices,
                ) as spy_resolve:
                    fallback_hits = search_vector_cosine(
                        store, q_vec, SearchFilters(), limit=3, model_id=embedder.model_id
                    )
                    self.assertEqual(len(fallback_hits), 3)
                    self.assertTrue(
                        all(
                            cid.startswith("octo-org/keep#")
                            for cid, _, _ in fallback_hits
                        )
                    )
                    self.assertEqual(spy_resolve.call_count, 1)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
