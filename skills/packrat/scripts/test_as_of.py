"""Unit tests for `--as-of` point-in-time filtering of search and DuckDB `kb.*` tables.

The fixture places rows before and after a noon cutoff. The DuckDB tests query
the `duckdb` CLI and are skipped when it is missing.
"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import packrat
from as_of import (
    AS_OF_SOURCE_ALIAS,
    EMPTY_TABLES,
    PASSTHROUGH_TABLES,
    duckdb_shadow_sql,
    normalize_as_of,
    render_as_of_init_sql,
    shadow_specs,
)
from db_store import PackratStore, render_init_sql
from embedder import DeterministicHashEmbedder, sync_repo_embeddings
from models import (
    CommentRecord,
    CommitFileRecord,
    CommitRecord,
    DiscussionRecord,
    IssueRecord,
    PrFileRecord,
    PrRecord,
    ReviewRecord,
    ReviewThreadRecord,
    SearchFilters,
    TextChunk,
    TimelineEventRecord,
    compute_content_sha256,
)
from search_engine import hybrid_rrf_search

CODE_REVIEW_SCRIPTS = Path(__file__).resolve().parents[2] / "code-review" / "scripts"
REPO = "octo-org/widgets"
AS_OF = "2026-03-02T12:00:00Z"
SHA_OLD = "a" * 40
SHA_NEW = "b" * 40


def _at(hhmm: str) -> str:
    """Returns an ISO timestamp on the fixture day for an `HH:MM` time."""
    return f"2026-03-02T{hhmm}:00Z"


def _thread_comment(login: str, body: str, hhmm: str) -> dict[str, Any]:
    return {
        "id": f"{login}-{hhmm}",
        "body": body,
        "createdAt": _at(hhmm),
        "updatedAt": _at(hhmm),
        "author": {"login": login},
    }


def _chunk(
    source_kind: str, chunk_id: str, number: int | None, text: str, **kw: Any
) -> TextChunk:
    return TextChunk(
        chunk_id=f"{REPO}{chunk_id}",
        repo_id=kw.pop("repo_id"),
        source_kind=source_kind,  # type: ignore[arg-type]
        source_ref=f"{REPO}{chunk_id}",
        title=f"{source_kind} {chunk_id}",
        text=text,
        content_sha256=compute_content_sha256(chunk_id, text),
        item_number=number,
        updated_at=kw.pop("updated_at", _at("14:00")),
        **kw,
    )


def _prs(repo_id: int) -> list[PrRecord]:
    thread_old = ReviewThreadRecord(
        thread_id="RT_old",
        repo_id=repo_id,
        pr_number=1,
        file_path="src/a.py",
        is_resolved=True,
        reviewer="bob",
        created_at=_at("10:15"),
        updated_at=_at("12:30"),
        body="bob: retry storm here\n---\nalice: fixed later",
        comments_json=json.dumps(
            [
                _thread_comment("bob", "retry storm here", "10:15"),
                _thread_comment("alice", "fixed later", "12:30"),
            ]
        ),
        participants_json='["alice", "bob"]',
    )
    thread_new = ReviewThreadRecord(
        thread_id="RT_new",
        repo_id=repo_id,
        pr_number=1,
        file_path="src/a.py",
        reviewer="carol",
        created_at=_at("12:45"),
        updated_at=_at("12:45"),
        body="carol: late",
        comments_json=json.dumps([_thread_comment("carol", "late", "12:45")]),
        participants_json='["carol"]',
    )
    thread_early = ReviewThreadRecord(
        thread_id="RT_early",
        repo_id=repo_id,
        pr_number=1,
        file_path="src/a.py",
        reviewer="dave",
        created_at=_at("10:40"),
        updated_at=_at("10:40"),
        body="dave: settled before noon",
        comments_json=json.dumps(
            [_thread_comment("dave", "settled before noon", "10:40")]
        ),
        participants_json='["dave"]',
    )
    # Legacy rows can hold '' instead of '[]'.
    thread_blank = ReviewThreadRecord(
        thread_id="RT_blank",
        repo_id=repo_id,
        pr_number=1,
        file_path="src/a.py",
        reviewer="erin",
        created_at=_at("10:50"),
        updated_at=_at("10:50"),
        body="erin: legacy note",
        comments_json="",
    )
    return [
        PrRecord(
            repo_id=repo_id,
            number=1,
            title="Merged before the cutoff",
            state="MERGED",
            created_at=_at("10:00"),
            merged_at=_at("11:00"),
            closed_at=_at("11:00"),
            updated_at=_at("14:00"),
            head_sha="h1",
            merge_commit_sha=SHA_OLD,
            review_decision="APPROVED",
            additions=5,
            files=(PrFileRecord(repo_id, 1, "src/a.py"),),
            reviews=(
                ReviewRecord(
                    repo_id, "R_early", 1, "COMMENTED", "bob", submitted_at=_at("10:30")
                ),
                ReviewRecord(
                    repo_id, "R_late", 1, "APPROVED", "carol", submitted_at=_at("12:30")
                ),
            ),
            review_threads=(thread_old, thread_new, thread_early, thread_blank),
            comments=(
                CommentRecord(
                    repo_id, "C_early", "pr", 1, "early note", created_at=_at("10:20")
                ),
                CommentRecord(
                    repo_id, "C_late", "pr", 1, "late note", created_at=_at("12:10")
                ),
            ),
        ),
        PrRecord(
            repo_id=repo_id,
            number=2,
            title="Merged after the cutoff",
            state="MERGED",
            is_draft=True,
            labels=("needs-review",),
            created_at=_at("10:00"),
            merged_at=_at("13:00"),
            closed_at=_at("13:00"),
            updated_at=_at("13:00"),
            head_sha="h2",
            merge_commit_sha=SHA_NEW,
            files=(PrFileRecord(repo_id, 2, "src/b.py"),),
        ),
        PrRecord(
            repo_id=repo_id,
            number=3,
            title="Opened after the cutoff",
            state="OPEN",
            created_at=_at("13:00"),
            updated_at=_at("13:00"),
        ),
        # Untouched since the cutoff, but the live service polled it later.
        PrRecord(
            repo_id=repo_id,
            number=4,
            title="Quiet but polled",
            state="OPEN",
            mergeable="CONFLICTING",
            created_at=_at("10:00"),
            updated_at=_at("11:00"),
        ),
    ]


def _seed(store: PackratStore, repo_id: int) -> None:
    """Writes one row before and one after the cutoff for every time-filtered table."""
    store.upsert_issues(
        [
            IssueRecord(
                repo_id=repo_id,
                number=10,
                title="Closed after the cutoff",
                state="CLOSED",
                labels=("bug",),
                created_at=_at("09:00"),
                closed_at=_at("13:00"),
                updated_at=_at("13:00"),
            ),
            IssueRecord(
                repo_id=repo_id,
                number=11,
                title="Untouched since",
                state="OPEN",
                labels=("p1",),
                created_at=_at("09:00"),
                updated_at=_at("10:00"),
            ),
            IssueRecord(
                repo_id=repo_id,
                number=13,
                title="Closed before the cutoff, commented after",
                state="CLOSED",
                created_at=_at("09:00"),
                closed_at=_at("11:30"),
                updated_at=_at("13:00"),
            ),
            IssueRecord(
                repo_id=repo_id,
                number=12,
                title="Opened after the cutoff",
                state="OPEN",
                created_at=_at("13:00"),
                updated_at=_at("13:00"),
            ),
        ]
    )
    store.upsert_pull_requests(_prs(repo_id))
    store.upsert_discussions(
        [
            DiscussionRecord(
                repo_id,
                5,
                "Answered later",
                _at("13:00"),
                answer_body="the answer",
                created_at=_at("09:00"),
            ),
            DiscussionRecord(
                repo_id, 6, "Opened later", _at("13:00"), created_at=_at("13:00")
            ),
            DiscussionRecord(
                repo_id,
                8,
                "Answered early",
                _at("11:00"),
                answer_body="early answer",
                created_at=_at("09:00"),
            ),
            DiscussionRecord(
                repo_id, 7, "Unanswered", _at("13:00"), created_at=_at("09:00")
            ),
        ]
    )
    store.upsert_commits(
        [
            CommitRecord(
                repo_id,
                SHA_OLD,
                _at("11:00"),
                "Fix (#1)",
                pr_number=1,
                files=(CommitFileRecord(repo_id, SHA_OLD, "src/a.py"),),
            ),
            CommitRecord(
                repo_id,
                SHA_NEW,
                _at("13:00"),
                "Feature (#2)",
                pr_number=2,
                files=(CommitFileRecord(repo_id, SHA_NEW, "src/b.py"),),
            ),
        ]
    )
    store.upsert_timeline_events(
        [
            TimelineEventRecord(
                "E_xref",
                repo_id,
                "issue",
                11,
                "CrossReferencedEvent",
                _at("10:30"),
                subject=f"{REPO}#1",
                subject_type="PullRequest",
            ),
            # Earlier events ending in `#2` / `#11` that must not stand in for
            # the post-cutoff E_xref_late link event.
            TimelineEventRecord(
                "E_xref_other_repo",
                repo_id,
                "issue",
                11,
                "CrossReferencedEvent",
                _at("09:30"),
                subject="other-org/elsewhere#2",
                subject_type="PullRequest",
            ),
            TimelineEventRecord(
                "E_label",
                repo_id,
                "pr",
                2,
                "LabeledEvent",
                _at("09:45"),
                subject=f"{REPO}#11",
                subject_type="Label",
            ),
            TimelineEventRecord(
                "E_xref_late",
                repo_id,
                "issue",
                11,
                "CrossReferencedEvent",
                _at("13:00"),
                subject=f"{REPO}#2",
                subject_type="PullRequest",
            ),
            TimelineEventRecord(
                "E_close_early",
                repo_id,
                "issue",
                13,
                "ClosedEvent",
                _at("11:30"),
                subject=f"{REPO}#1",
                subject_type="PullRequest",
            ),
            TimelineEventRecord(
                "E_xref_pr_side",
                repo_id,
                "pr",
                2,
                "CrossReferencedEvent",
                _at("10:50"),
                subject=f"{REPO}#13",
                subject_type="Issue",
            ),
            TimelineEventRecord(
                "E_close",
                repo_id,
                "issue",
                10,
                "ClosedEvent",
                _at("13:00"),
                subject=f"{REPO}#2",
                subject_type="PullRequest",
            ),
        ],
        repo_full_name=REPO,
    )
    with store.conn:
        store.conn.executemany(
            "INSERT INTO issue_pr_links (repo_id, issue_number, pr_number, link_type) "
            "VALUES (?, ?, ?, ?)",
            [(repo_id, 11, 2, "references"), (repo_id, 12, 1, "references")],
        )
        store.conn.execute(
            "INSERT INTO code_symbols (repo_id, file_path, symbol_name, kind, line_start, "
            "line_end, signature, sha) VALUES (?, 'src/a.py', 'retry', 'function', 1, 5, "
            "'def retry()', ?)",
            (repo_id, SHA_NEW),
        )
        store.conn.execute(
            "INSERT INTO review_requests (repo_id, pr_number, reviewer, reviewer_kind) "
            "VALUES (?, 1, 'dave', 'User')",
            (repo_id,),
        )
        store.conn.execute(
            "UPDATE pull_requests SET live_fetched_at = ?, merge_state_status = 'DIRTY', "
            "auto_merge_enabled_at = ? WHERE repo_id = ? AND number = 4",
            (_at("15:00"), _at("12:30"), repo_id),
        )
    store.upsert_chunks(
        [
            _chunk("issue", "#issue:10", 10, "retry storm issue", repo_id=repo_id),
            _chunk("issue", "#issue:12", 12, "retry storm late issue", repo_id=repo_id),
            _chunk(
                "issue", "#issue:13", 13, "retry storm closed issue", repo_id=repo_id
            ),
            _chunk("pr", "#pr:1", 1, "retry storm fix", repo_id=repo_id),
            _chunk("pr", "#pr:2", 2, "retry storm feature", repo_id=repo_id),
            _chunk("pr", "#pr:3", 3, "retry storm late pr", repo_id=repo_id),
            _chunk(
                "comment",
                "#comment:C_early",
                1,
                "retry storm early note",
                repo_id=repo_id,
            ),
            _chunk(
                "comment",
                "#comment:C_late",
                1,
                "retry storm late note",
                repo_id=repo_id,
            ),
            _chunk(
                "review_thread",
                "#thread:RT_old",
                1,
                "retry storm thread",
                repo_id=repo_id,
            ),
            _chunk(
                "review_thread",
                "#thread:RT_early",
                1,
                "retry storm settled",
                repo_id=repo_id,
            ),
            _chunk(
                "review_thread",
                "#thread:RT_blank",
                1,
                "retry storm legacy",
                repo_id=repo_id,
            ),
            _chunk(
                "discussion", "#discussion:5", 5, "retry storm answer", repo_id=repo_id
            ),
            _chunk(
                "discussion",
                "#discussion:8",
                8,
                "retry storm early answer",
                repo_id=repo_id,
            ),
            _chunk(
                "discussion",
                "#discussion:7",
                7,
                "retry storm unanswered",
                repo_id=repo_id,
            ),
            _chunk(
                "commit",
                f"@commit:{SHA_OLD[:12]}",
                1,
                "retry storm commit",
                repo_id=repo_id,
                updated_at=_at("11:00"),
                is_untrusted=False,
            ),
            _chunk(
                "commit",
                f"@commit:{SHA_NEW[:12]}",
                2,
                "retry storm late commit",
                repo_id=repo_id,
                updated_at=_at("13:00"),
                is_untrusted=False,
            ),
            _chunk(
                "code_symbol",
                "@symbol:src/a.py:retry:1",
                None,
                "retry storm symbol",
                repo_id=repo_id,
                file_path="src/a.py",
                is_untrusted=False,
            ),
        ]
    )
    sync_repo_embeddings(store, None, embedder=DeterministicHashEmbedder())


VISIBLE_CHUNKS = {
    f"{REPO}#issue:10",
    f"{REPO}#pr:1",
    f"{REPO}#pr:2",
    f"{REPO}#comment:C_early",
    f"{REPO}#thread:RT_early",
    f"{REPO}#thread:RT_blank",
    f"{REPO}#discussion:7",
    f"{REPO}#discussion:8",
    f"{REPO}#issue:13",
    f"{REPO}@commit:{SHA_OLD[:12]}",
}
"""Chunks whose whole text existed at `AS_OF`."""


class AsOfFixture(unittest.TestCase):
    """Builds the seeded database once per test class."""

    tmp_dir: Path
    db_path: Path
    table_columns: dict[str, list[str]]

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp_dir = Path(tempfile.mkdtemp(prefix="packrat-as-of-"))
        cls.db_path = cls.tmp_dir / "repos.sqlite"
        store = PackratStore(cls.db_path)
        try:
            _seed(store, store.register_repo("octo-org", "widgets").repo_id)
            cls.table_columns = store.table_columns()
        finally:
            store.close()

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp_dir, ignore_errors=True)


class NormalizeAsOfTest(unittest.TestCase):
    def test_accepts_iso_forms_and_normalizes_to_utc_z(self) -> None:
        self.assertEqual(normalize_as_of("2026-03-02T12:00:00Z"), AS_OF)
        self.assertEqual(normalize_as_of("2026-03-02T14:00:00+02:00"), AS_OF)
        self.assertEqual(normalize_as_of("2026-03-02T12:00:00.750"), AS_OF)
        self.assertEqual(normalize_as_of("2026-03-02"), "2026-03-02T00:00:00Z")

    def test_rejects_non_iso_text(self) -> None:
        for raw in ("yesterday", "", "2026-03-02T12:00:00Z' OR 1=1 --"):
            with self.assertRaises(ValueError):
                normalize_as_of(raw)


class TableCoverageTest(AsOfFixture):
    def test_every_table_has_an_as_of_rule(self) -> None:
        filtered = set(shadow_specs(AS_OF, "kb_src.")) - EMPTY_TABLES
        self.assertEqual(filtered & PASSTHROUGH_TABLES, set())
        self.assertEqual(
            sorted(self.table_columns),
            sorted(filtered | EMPTY_TABLES | PASSTHROUGH_TABLES),
        )


class SearchAsOfTest(AsOfFixture):
    def _search_ids(self, filters: SearchFilters, mode: str = "fts") -> set[str]:
        store = PackratStore(self.db_path, read_only=True)
        try:
            hits = hybrid_rrf_search(
                store,
                "retry storm",
                filters=filters,
                mode=mode,  # type: ignore[arg-type]
                limit=50,
                embedder=DeterministicHashEmbedder(),
            )
        finally:
            store.close()
        return {h.chunk_id for h in hits}

    def test_default_search_returns_every_chunk(self) -> None:
        self.assertEqual(len(self._search_ids(SearchFilters())), 17)

    def test_fts_and_vector_hide_chunks_created_after_cutoff(self) -> None:
        for mode in ("fts", "vector"):
            with self.subTest(mode=mode):
                self.assertEqual(
                    self._search_ids(SearchFilters(as_of=AS_OF), mode), VISIBLE_CHUNKS
                )

    def test_state_filter_uses_state_at_cutoff(self) -> None:
        filters = SearchFilters(as_of=AS_OF, state="OPEN", kinds=("issue",))
        self.assertEqual(self._search_ids(filters), {f"{REPO}#issue:10"})
        closed = SearchFilters(as_of=AS_OF, state="CLOSED", kinds=("issue",))
        self.assertEqual(self._search_ids(closed), {f"{REPO}#issue:13"})
        merged = SearchFilters(as_of=AS_OF, state="MERGED", kinds=("pr",))
        self.assertEqual(self._search_ids(merged), {f"{REPO}#pr:1"})
        open_prs = SearchFilters(as_of=AS_OF, state="OPEN", kinds=("pr",))
        self.assertEqual(self._search_ids(open_prs), {f"{REPO}#pr:2"})
        merged_now = SearchFilters(state="MERGED", kinds=("pr",))
        self.assertEqual(self._search_ids(merged_now), {f"{REPO}#pr:1", f"{REPO}#pr:2"})


def _duckdb_json(init_file: Path, query: str) -> list[dict[str, Any]]:
    """Runs `query` through the `duckdb` CLI after `init_file` and returns JSON rows."""
    res = subprocess.run(
        [
            "duckdb",
            "-batch",
            "-no-stdin",
            "-dark-mode",
            "-json",
            "-init",
            str(init_file),
            "-c",
            query,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    out = res.stdout.strip()
    return json.loads(out) if out else []


@unittest.skipUnless(shutil.which("duckdb"), "duckdb CLI not installed")
class ShadowSqlQuotingTest(unittest.TestCase):
    def test_identifiers_with_double_quotes_cannot_break_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "snapshot.sqlite"
            marker = Path(tmp) / "pwned"
            evil_table = f"x\"; COPY (SELECT 1) TO '{marker}'; --"
            evil_col = 'c"; DROP SCHEMA kb CASCADE; --'
            conn = sqlite3.connect(db_path)
            conn.execute(
                f'CREATE TABLE "{evil_table.replace(chr(34), chr(34) * 2)}" '
                f'("{evil_col.replace(chr(34), chr(34) * 2)}" TEXT)'
            )
            conn.execute("CREATE TABLE repos (repo_id INTEGER, full_name TEXT)")
            conn.commit()
            conn.close()
            init = Path(tmp) / "init.sql"
            init.write_text(
                "INSTALL sqlite; LOAD sqlite;\n"
                f"ATTACH '{db_path}' AS {AS_OF_SOURCE_ALIAS} (TYPE SQLITE, READ_ONLY);\n"
                + duckdb_shadow_sql(
                    AS_OF, {evil_table: [evil_col], "repos": ["repo_id", "full_name"]}
                ),
                encoding="utf-8",
            )
            q_table = evil_table.replace('"', '""')
            rows = _duckdb_json(init, f'SELECT COUNT(*) AS n FROM kb."{q_table}"')
            self.assertEqual(rows, [{"n": 0}])
            self.assertFalse(marker.exists())


@unittest.skipUnless(shutil.which("duckdb"), "duckdb CLI not installed")
class DuckDbAsOfTest(AsOfFixture):
    plain_init: Path
    as_of_init: Path

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.plain_init = cls.tmp_dir / "init.sql"
        cls.plain_init.write_text(render_init_sql(cls.db_path), encoding="utf-8")
        cls.as_of_init = cls.tmp_dir / "init_as_of.sql"
        cls.as_of_init.write_text(
            render_as_of_init_sql(
                render_init_sql(cls.db_path), AS_OF, cls.table_columns
            ),
            encoding="utf-8",
        )

    def _query(self, query: str, *, as_of: bool = True) -> list[dict[str, Any]]:
        return _duckdb_json(self.as_of_init if as_of else self.plain_init, query)

    def _column(self, query: str, *, as_of: bool = True) -> list[Any]:
        return [next(iter(row.values())) for row in self._query(query, as_of=as_of)]

    def test_default_views_are_unchanged(self) -> None:
        self.assertEqual(
            self._column("SELECT number FROM kb.issues ORDER BY number", as_of=False),
            [10, 11, 12, 13],
        )
        rows = self._query(
            "SELECT state, review_decision FROM v_pull_requests WHERE number = 2",
            as_of=False,
        )
        self.assertEqual(rows, [{"state": "MERGED", "review_decision": None}])
        self.assertEqual(
            self._column("SELECT COUNT(*) FROM kb.code_symbols", as_of=False), [1]
        )

    def test_issues_hide_later_rows_and_state(self) -> None:
        rows = self._query(
            "SELECT number, state, closed_at, updated_at, labels_json, edited_after_as_of "
            "FROM kb.issues ORDER BY number"
        )
        self.assertEqual(
            rows,
            [
                {
                    "number": 10,
                    "state": "OPEN",
                    "closed_at": None,
                    "updated_at": None,
                    "labels_json": None,
                    "edited_after_as_of": True,
                },
                {
                    "number": 11,
                    "state": "OPEN",
                    "closed_at": None,
                    "updated_at": _at("10:00"),
                    "labels_json": '["p1"]',
                    "edited_after_as_of": False,
                },
                {
                    "number": 13,
                    "state": "CLOSED",
                    "closed_at": _at("11:30"),
                    "updated_at": None,
                    "labels_json": None,
                    "edited_after_as_of": True,
                },
            ],
        )

    def test_pull_requests_derive_state_from_merge_time(self) -> None:
        rows = self._query(
            "SELECT number, state, merged_at, merge_commit_sha, head_sha, is_draft, "
            "labels_json, review_decision FROM v_pull_requests WHERE number IN (1, 2) "
            "ORDER BY number"
        )
        self.assertEqual(
            rows,
            [
                {
                    "number": 1,
                    "state": "MERGED",
                    "merged_at": _at("11:00"),
                    "merge_commit_sha": SHA_OLD,
                    "head_sha": "h1",
                    "is_draft": None,
                    "labels_json": None,
                    "review_decision": None,
                },
                {
                    "number": 2,
                    "state": "OPEN",
                    "merged_at": None,
                    "merge_commit_sha": None,
                    "head_sha": None,
                    "is_draft": None,
                    "labels_json": None,
                    "review_decision": None,
                },
            ],
        )

    def test_live_pr_columns_never_show_later_polls(self) -> None:
        rows = self._query(
            "SELECT state, mergeable, merge_state_status, live_fetched_at, "
            "auto_merge_enabled_at FROM kb.pull_requests WHERE number = 4"
        )
        self.assertEqual(
            rows,
            [
                {
                    "state": "OPEN",
                    "mergeable": None,
                    "merge_state_status": None,
                    "live_fetched_at": None,
                    "auto_merge_enabled_at": None,
                }
            ],
        )
        self.assertEqual(self._column("SELECT COUNT(*) FROM v_pr_live"), [0])
        self.assertEqual(
            self._column("SELECT COUNT(*) FROM v_pr_live", as_of=False), [1]
        )

    def test_pr_children_and_commits_filtered_by_time(self) -> None:
        self.assertEqual(self._column("SELECT pr_number FROM kb.pr_files"), [1])
        self.assertEqual(self._column("SELECT review_id FROM kb.reviews"), ["R_early"])
        self.assertEqual(
            self._column("SELECT comment_id FROM kb.comments"), ["C_early"]
        )
        self.assertEqual(self._column("SELECT sha FROM kb.commits"), [SHA_OLD])
        self.assertEqual(self._column("SELECT sha FROM kb.commit_files"), [SHA_OLD])
        self.assertEqual(
            self._column("SELECT event_id FROM kb.timeline_events ORDER BY event_id"),
            [
                "E_close_early",
                "E_label",
                "E_xref",
                "E_xref_other_repo",
                "E_xref_pr_side",
            ],
        )

    def test_review_thread_comments_filtered_per_comment(self) -> None:
        rows = {
            row["thread_id"]: row
            for row in self._query(
                "SELECT thread_id, body, comments_json, participants_json, "
                "is_resolved, updated_at FROM v_review_threads"
            )
        }
        self.assertEqual(sorted(rows), ["RT_blank", "RT_early", "RT_old"])
        self.assertEqual(rows["RT_early"]["body"], "dave: settled before noon")
        self.assertEqual(rows["RT_blank"]["body"], "erin: legacy note")
        row = rows["RT_old"]
        self.assertEqual(row["body"], "bob: retry storm here")
        self.assertEqual(
            [c["body"] for c in json.loads(row["comments_json"])], ["retry storm here"]
        )
        self.assertEqual(json.loads(row["participants_json"]), ["bob"])
        self.assertIsNone(row["is_resolved"])
        self.assertIsNone(row["updated_at"])

    def test_discussion_answer_hidden_when_changed_later(self) -> None:
        rows = self._query(
            "SELECT number, answer_body, edited_after_as_of FROM kb.discussions ORDER BY number"
        )
        self.assertEqual(
            rows,
            [
                {"number": 5, "answer_body": None, "edited_after_as_of": True},
                {"number": 7, "answer_body": None, "edited_after_as_of": True},
                {
                    "number": 8,
                    "answer_body": "early answer",
                    "edited_after_as_of": False,
                },
            ],
        )

    def test_edited_after_as_of_is_false_without_updated_at(self) -> None:
        rows = self._query(
            "SELECT comment_id, updated_at, edited_after_as_of FROM kb.comments"
        )
        self.assertEqual(
            rows,
            [
                {
                    "comment_id": "C_early",
                    "updated_at": None,
                    "edited_after_as_of": False,
                }
            ],
        )
        self.assertEqual(
            self._column(
                "SELECT comment_id FROM kb.comments WHERE NOT edited_after_as_of"
            ),
            ["C_early"],
        )

    def test_issue_pr_links_need_both_items_and_the_linking_event(self) -> None:
        rows = self._query(
            "SELECT issue_number, pr_number, link_type FROM kb.issue_pr_links "
            "ORDER BY issue_number, pr_number, link_type"
        )
        self.assertEqual(
            rows,
            [
                {"issue_number": 11, "pr_number": 1, "link_type": "xref"},
                {"issue_number": 11, "pr_number": 2, "link_type": "references"},
                {"issue_number": 13, "pr_number": 1, "link_type": "closed_by"},
                {"issue_number": 13, "pr_number": 2, "link_type": "xref"},
            ],
        )
        all_links = self._query(
            "SELECT issue_number, pr_number FROM kb.issue_pr_links "
            "WHERE link_type IN ('closed_by', 'xref') ORDER BY ALL",
            as_of=False,
        )
        self.assertEqual(
            all_links,
            [
                {"issue_number": 10, "pr_number": 2},
                {"issue_number": 11, "pr_number": 1},
                {"issue_number": 11, "pr_number": 2},
                {"issue_number": 13, "pr_number": 1},
                {"issue_number": 13, "pr_number": 2},
            ],
        )

    def test_chunks_and_embeddings_join_back_to_sources(self) -> None:
        self.assertEqual(
            set(self._column("SELECT chunk_id FROM kb.chunks")), VISIBLE_CHUNKS
        )
        self.assertEqual(
            set(self._column("SELECT chunk_id FROM v_chunk_vectors")), VISIBLE_CHUNKS
        )

    def test_present_only_tables_are_empty(self) -> None:
        union = " UNION ALL ".join(
            f"SELECT '{name}' AS t, COUNT(*) AS n FROM kb.{name}"
            for name in sorted(EMPTY_TABLES)
        )
        self.assertEqual({row["n"] for row in self._query(union)}, {0})

    def test_cli_sql_as_of_end_to_end(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        query = "SELECT number, state FROM v_issues ORDER BY number"
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = packrat.main(
                [
                    "--db",
                    str(self.db_path),
                    "sql",
                    "--as-of",
                    AS_OF,
                    "--format",
                    "json",
                    query,
                ]
            )
        self.assertEqual(rc, 0, err.getvalue())
        self.assertEqual(
            json.loads(out.getvalue()),
            [
                {"number": 10, "state": "OPEN"},
                {"number": 11, "state": "OPEN"},
                {"number": 13, "state": "CLOSED"},
            ],
        )

    def test_cli_search_as_of_needs_local_database(self) -> None:
        err = io.StringIO()
        missing = self.tmp_dir / "missing" / "repos.sqlite"
        with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", err):
            rc = packrat.main(
                ["--db", str(missing), "search", "retry", "--as-of", AS_OF]
            )
        self.assertEqual(rc, 2)
        self.assertIn("needs a local packrat database", err.getvalue())

    @unittest.skipUnless(CODE_REVIEW_SCRIPTS.is_dir(), "code-review skill not present")
    def test_code_review_sqlite_rules_match_duckdb_views(self) -> None:
        """Keeps code-review's SQLite copy of the rules in step with `as_of.py`."""
        sys.path.insert(0, str(CODE_REVIEW_SCRIPTS))
        try:
            import packrat_context
        finally:
            sys.path.remove(str(CODE_REVIEW_SCRIPTS))
        keys = {
            "issues": ("repo_id", "number"),
            "pull_requests": ("repo_id", "number"),
            "pr_files": ("repo_id", "pr_number", "file_path"),
            "commits": ("repo_id", "sha"),
            "commit_files": ("repo_id", "sha", "file_path"),
            "review_threads": ("thread_id",),
            "issue_pr_links": ("repo_id", "issue_number", "pr_number", "link_type"),
        }
        views = packrat_context._as_of_views(AS_OF)
        self.assertEqual(sorted(views), sorted(keys))
        conn = sqlite3.connect(f"{self.db_path.as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            packrat_context._install_as_of_views(conn, AS_OF)
            for table, (_where, overrides) in views.items():
                cols = [*keys[table], *overrides]
                query = (
                    f"SELECT {', '.join(cols)} FROM {table} "
                    f"ORDER BY {', '.join(keys[table])}"
                )
                with self.subTest(table=table):
                    sqlite_rows = [_normalize_row(dict(r)) for r in conn.execute(query)]
                    duck_rows = [
                        _normalize_row(r)
                        for r in self._query(
                            query.replace(f"FROM {table}", f"FROM kb.{table}")
                        )
                    ]
                    self.assertTrue(sqlite_rows)
                    self.assertEqual(sqlite_rows, duck_rows)
        finally:
            conn.close()

    def test_untimed_tables_pass_through(self) -> None:
        self.assertEqual(self._column("SELECT full_name FROM kb.repos"), [REPO])
        self.assertEqual(
            self._column("SELECT file_path FROM v_file_hotspots ORDER BY file_path"),
            ["src/a.py"],
        )


def _normalize_row(row: dict[str, Any]) -> dict[str, Any]:
    """Parses JSON text so both engines' serializations compare equal."""
    out = dict(row)
    if out.get("comments_json"):
        out["comments_json"] = json.loads(out["comments_json"])
    return out


if __name__ == "__main__":
    unittest.main()
