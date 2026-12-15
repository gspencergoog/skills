"""Unit tests for `serve_cli.py` and `DryRunStore`."""

from __future__ import annotations

import argparse
import io
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import serve_cli
from db_store import PackratStore
from gh_transport import BudgetDeferred, GhApiError, GhCommandResult
from models import PrRecord, SyncStats, TimelineMode, TimelineStats
from rate_budget import RATE_BUDGET_FILENAME, Priority, RateBudget
from serve_cli import (
    DryRunRunner,
    DryRunStore,
    MirrorAdapter,
    TimelineAdapter,
    build_service,
    changes_payload,
    cmd_watch,
    format_service_status,
    github_sync_stopped,
    service_status,
)


class TestDryRunStore(unittest.TestCase):
    """Tests that `DryRunStore` blocks unverified store attributes and drops writes."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="packrat-serve-cli-"))
        self.store = PackratStore(self.tmp / "repos.sqlite")

    def tearDown(self) -> None:
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_blocks_unprefixed_write_methods_and_conn(self) -> None:
        dry = DryRunStore(self.store)
        for blocked in (
            "register_repo",
            "rename_repo",
            "conn",
            "close",
            "unknown_method",
        ):
            with (
                self.subTest(blocked=blocked),
                self.assertRaisesRegex(
                    AttributeError, "DryRunStore blocks unverified store attribute"
                ),
            ):
                getattr(dry, blocked)

    def test_drops_writes_and_allows_verified_reads(self) -> None:
        self.store.register_repo("octo-org", "widgets")
        self.store.request_refresh(["octo-org/widgets#7"], now=100.0)
        dry = DryRunStore(self.store)

        self.assertEqual(dry.take_refresh_requests(), ["octo-org/widgets#7"])
        # Queue remains intact on the underlying store.
        self.assertEqual(dry.take_refresh_requests(), ["octo-org/widgets#7"])
        self.assertFalse(dry.replace_thread_activity(1, 7, []))
        self.assertEqual(len(dry.list_repos()), 1)
        self.assertIsNotNone(dry.get_repo("octo-org/widgets"))
        placeholder = dry.ensure_items_repo("other", "repo")
        self.assertEqual(placeholder.repo_id, 0)
        self.assertIsNone(self.store.get_repo("other/repo"))

    def test_take_refresh_requests_delegates_to_peek_refresh_requests(self) -> None:
        class FakePeekStore:
            def peek_refresh_requests(self) -> list[str]:
                return ["octo-org/widgets#42"]

        dry = DryRunStore(FakePeekStore())  # type: ignore[arg-type]
        self.assertEqual(dry.take_refresh_requests(), ["octo-org/widgets#42"])


class TestDryRunRunner(unittest.TestCase):
    """Tests `DryRunRunner` canned responses and summary formatting."""

    def test_records_rest_and_graphql_calls(self) -> None:
        runner = DryRunRunner()
        rest_res = runner(["api", "-i", "notifications"])
        gql_res = runner(
            ["api", "-i", "graphql", "-f", "query=query { viewer { login } }"]
        )
        self.assertIn("304 Not Modified", rest_res.stdout)
        self.assertIn('"data": {}', gql_res.stdout)
        self.assertEqual(
            runner.summary(),
            ["GET notifications", "graphql query { viewer { login } }"],
        )


class TestTimelineAdapters(unittest.TestCase):
    """Tests the timeline passes of `MirrorAdapter`, `TimelineAdapter`, and a dry run."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="packrat-serve-timeline-"))
        self.db_path = self.tmp / "repos.sqlite"
        self.store = PackratStore(self.db_path)
        self.mirror = self.store.register_repo("octo-org", "widgets")
        self.items = self.store.ensure_items_repo("octo-org", "gadgets")
        self.budget = RateBudget(self.tmp / RATE_BUDGET_FILENAME)
        self.transport = mock.Mock()
        self.transport.as_runner.side_effect = lambda worker, priority: (
            worker,
            priority,
        )

    def tearDown(self) -> None:
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mirror_sync(self, gh: SyncStats, timeline: TimelineStats) -> tuple[Any, Any]:
        """Runs `MirrorAdapter.sync_mirror` with faked GitHub and timeline syncs."""
        adapter = MirrorAdapter(self.store, self.transport, self.budget)
        with (
            mock.patch("serve_cli.sync_github_metadata", return_value=gh) as gh_mock,
            mock.patch("serve_cli.sync_repo_timelines", return_value=timeline) as tl,
        ):
            try:
                result: Any = adapter.sync_mirror(
                    [self.mirror.repo_id, self.items.repo_id]
                )
            except (BudgetDeferred, GhApiError) as exc:
                result = exc
        self.assertEqual(gh_mock.call_args.kwargs.get("backfill_max_pages"), 0)
        return result, tl

    def test_mirror_run_adds_incremental_timeline_pass(self) -> None:
        gh = SyncStats(repo_full_name="octo-org/widgets")
        result, tl = self._mirror_sync(
            gh, TimelineStats(items_synced=3, graphql_cost=2)
        )
        self.assertEqual([s.timeline.items_synced for s in result], [3])
        tl.assert_called_once()
        kwargs = tl.call_args.kwargs
        self.assertEqual(tl.call_args.args[1].full_name, "octo-org/widgets")
        self.assertEqual(kwargs["mode"], TimelineMode.INCREMENTAL)
        self.assertTrue(kwargs["drain_xrefs"])
        self.assertEqual(kwargs["runner"], ("mirror", Priority.MIRROR))
        self.assertEqual(kwargs["priority"], Priority.MIRROR)

    def test_deferred_mirror_timeline_raises_budget_deferred(self) -> None:
        gh = SyncStats(repo_full_name="octo-org/widgets")
        deferred = TimelineStats(
            deferred=True, errors=["timeline: rate_limited: slow down"]
        )
        result, _ = self._mirror_sync(gh, deferred)
        self.assertIsInstance(result, BudgetDeferred)
        self.assertIn("timeline", str(result))
        self.assertEqual(gh.deferred_streams, ["timeline"])
        self.assertEqual(gh.errors, [])

    def test_failed_mirror_timeline_raises_api_error(self) -> None:
        gh = SyncStats(repo_full_name="octo-org/widgets")
        result, _ = self._mirror_sync(
            gh, TimelineStats(errors=["timeline: http_error: 502"])
        )
        self.assertIsInstance(result, GhApiError)

    def test_mirror_skips_timeline_after_keyring_lock(self) -> None:
        gh = SyncStats(
            repo_full_name="octo-org/widgets",
            errors=["github prs sync failed after 0 page(s) (keyring_locked: locked)"],
        )
        result, tl = self._mirror_sync(gh, TimelineStats())
        self.assertIsInstance(result, GhApiError)
        tl.assert_not_called()
        self.assertTrue(github_sync_stopped(gh))
        self.assertFalse(
            github_sync_stopped(
                SyncStats(repo_full_name="x/y", deferred=True, deferred_streams=["prs"])
            )
        )

    def test_mirror_skips_timeline_and_does_not_retry_private_repo(self) -> None:
        import github_sync

        self.assertEqual(
            serve_cli._PRIVATE_REPO_MARKER, github_sync.PRIVATE_REPO_SKIP_REASON
        )
        gh = SyncStats(
            repo_full_name="octo-org/widgets",
            skipped_reason="github_private_repo: octo-org/widgets is private on GitHub",
        )
        adapter = MirrorAdapter(
            self.store, self.transport, self.budget, forbid_private=True
        )
        err = io.StringIO()
        with (
            mock.patch("serve_cli.sync_github_metadata", return_value=gh) as gh_mock,
            mock.patch("serve_cli.sync_repo_timelines") as tl,
            mock.patch("sys.stderr", err),
        ):
            # No error and no deferral: the service clears the repo from its
            # pending set instead of retrying the visibility check every run.
            first = adapter.sync_mirror([self.mirror.repo_id])
            adapter.sync_mirror([self.mirror.repo_id])
        self.assertEqual(first, [gh])
        self.assertTrue(gh_mock.call_args.kwargs["forbid_private"])
        tl.assert_not_called()
        self.assertTrue(github_sync_stopped(gh))
        self.assertEqual(err.getvalue().count("mirror skipped"), 1, err.getvalue())

    def test_mirror_omits_forbid_private_keyword_by_default(self) -> None:
        gh = SyncStats(repo_full_name="octo-org/widgets")
        adapter = MirrorAdapter(self.store, self.transport, self.budget)
        with (
            mock.patch("serve_cli.sync_github_metadata", return_value=gh) as gh_mock,
            mock.patch("serve_cli.sync_repo_timelines", return_value=TimelineStats()),
        ):
            adapter.sync_mirror([self.mirror.repo_id])
        self.assertNotIn("forbid_private", gh_mock.call_args.kwargs)

    def test_items_adapter_skips_mirror_repos_and_uses_viewer_runner(self) -> None:
        adapter = TimelineAdapter(self.store, self.transport, self.budget)
        self.transport.as_runner.assert_called_with("timeline", Priority.VIEWER)
        with mock.patch(
            "serve_cli.sync_repo_timelines", return_value=TimelineStats(items_synced=1)
        ) as tl:
            results = adapter.sync_items_timelines()
        self.assertEqual([r.items_synced for r in results], [1])
        self.assertEqual(
            [c.args[1].full_name for c in tl.call_args_list], ["octo-org/gadgets"]
        )
        kwargs = tl.call_args.kwargs
        self.assertEqual(kwargs["mode"], TimelineMode.ALL)
        self.assertFalse(kwargs["drain_xrefs"])
        self.assertEqual(kwargs["priority"], Priority.VIEWER)
        self.assertEqual(kwargs["runner"], ("timeline", Priority.VIEWER))

        for stats, expected in (
            (TimelineStats(deferred=True), BudgetDeferred),
            (TimelineStats(errors=["timeline: http_error: 502"]), GhApiError),
        ):
            with (
                self.subTest(expected=expected.__name__),
                mock.patch("serve_cli.sync_repo_timelines", return_value=stats),
                self.assertRaises(expected),
            ):
                adapter.sync_items_timelines()

    def test_dry_run_tick_with_timeline_work_writes_nothing(self) -> None:
        self.store.upsert_pull_requests(
            [
                PrRecord(
                    repo_id=self.items.repo_id,
                    number=5,
                    title="Add gadgets",
                    state="OPEN",
                    updated_at="2027-01-05T00:00:00Z",
                    node_id="PR_5",
                ),
                PrRecord(
                    repo_id=self.mirror.repo_id,
                    number=6,
                    title="Add widgets",
                    state="OPEN",
                    updated_at="2027-01-05T00:00:00Z",
                    node_id="PR_6",
                ),
            ]
        )
        with self.store.conn:
            self.store.conn.execute(
                "UPDATE pull_requests SET timeline_synced_at = '2027-01-01T00:00:00Z' "
                "WHERE number = 6"
            )
        self.store.enqueue_timeline_dirty([(self.mirror.repo_id, 6)], reason="mention")
        dry = DryRunStore(self.store)
        self.assertEqual(dry.take_timeline_dirty(self.mirror.repo_id, 20), [])
        self.assertEqual(dry.upsert_timeline_events([], repo_full_name="x/y"), 0)
        self.assertEqual(dry.count_timeline_pending(self.items.repo_id), 1)

        runner = DryRunRunner()
        service = build_service(dry, self.db_path, once=True, runner=runner)
        report = service.run_once()
        self.assertTrue(report.timeline_ran)
        self.assertEqual(report.errors, [])
        self.assertTrue(
            any("PR_5" in call for call in runner.summary()), runner.summary()
        )
        synced = self.store.conn.execute(
            "SELECT number, timeline_synced_at FROM pull_requests ORDER BY number"
        ).fetchall()
        self.assertEqual(
            [tuple(r) for r in synced], [(5, None), (6, "2027-01-01T00:00:00Z")]
        )
        self.assertEqual(self.store.table_counts()["timeline_dirty"], 1)
        self.assertEqual(self.store.table_counts()["timeline_events"], 0)


class TestDryRunStoreWave4Forwarding(unittest.TestCase):
    """Tests that the store methods added in Waves 1-3 are forwarded or dropped by `DryRunStore`."""

    WRITES = (
        "mark_timelines_synced",
        "update_pr_fork_owners",
        "set_gap_state",
        "touch_live_fetched_at",
        "wal_checkpoint_truncate",
        "set_commits_backfill_state",
        "upsert_indexed_files",
    )
    READS = (
        "get_gap_state",
        "get_live_pr_fingerprints",
        "read_schema_and_views_version",
        "read_snapshot",
        "get_indexed_files",
        "get_parser_overrides",
        "has_any_chunks",
        "query_fts_candidates",
        "read_all_embeddings_for_mmap",
        "resolve_filtered_chunk_ids",
        "stream_filtered_embeddings",
    )

    def test_writes_are_dropped_and_reads_forwarded(self) -> None:
        sentinel = object()

        class Spy:
            def __init__(self) -> None:
                self.calls: list[str] = []

            def __getattr__(self, name: str) -> Any:
                def fn(*_a: Any, **_k: Any) -> object:
                    self.calls.append(name)
                    return sentinel

                return fn

        spy = Spy()
        dry = DryRunStore(spy)  # type: ignore[arg-type]
        for name in self.WRITES:
            with self.subTest(write=name):
                result = getattr(dry, name)(1, 2)
                self.assertIsNot(result, sentinel)
        self.assertEqual(spy.calls, [])
        for name in self.READS:
            with self.subTest(read=name):
                self.assertIs(getattr(dry, name)(), sentinel)
        self.assertEqual(list(spy.calls), list(self.READS))

    def test_take_refresh_requests_has_no_raw_sql_fallback(self) -> None:
        class NoPeekStore:
            conn = object()

        dry = DryRunStore(NoPeekStore())  # type: ignore[arg-type]
        with self.assertRaises(AttributeError):
            dry.take_refresh_requests()


class TestAdapterBudgetHandoff(unittest.TestCase):
    """Tests that adapters pass `budget=None` when the runner is already budgeted."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="packrat-serve-budget-"))
        self.store = PackratStore(self.tmp / "repos.sqlite")
        self.mirror = self.store.register_repo("octo-org", "widgets")
        self.items = self.store.ensure_items_repo("octo-org", "gadgets")
        self.budget = RateBudget(self.tmp / RATE_BUDGET_FILENAME)

    def tearDown(self) -> None:
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _transport(self, budgeted: bool) -> mock.Mock:
        runner = mock.Mock()
        runner.is_budgeted_runner = budgeted
        transport = mock.Mock()
        transport.as_runner.return_value = runner
        return transport

    def test_mirror_adapter_budget_handoff(self) -> None:
        for budgeted, expected in ((True, None), (False, self.budget)):
            with (
                self.subTest(budgeted=budgeted),
                mock.patch(
                    "serve_cli.sync_github_metadata",
                    return_value=SyncStats(repo_full_name="octo-org/widgets"),
                ) as gh,
                mock.patch(
                    "serve_cli.sync_repo_timelines", return_value=TimelineStats()
                ) as tl,
            ):
                adapter = MirrorAdapter(
                    self.store, self._transport(budgeted), self.budget
                )
                adapter.sync_mirror([self.mirror.repo_id])
                self.assertIs(gh.call_args.kwargs["budget"], expected)
                self.assertIs(tl.call_args.kwargs["budget"], expected)

    def test_timeline_adapter_budget_handoff(self) -> None:
        for budgeted, expected in ((True, None), (False, self.budget)):
            with (
                self.subTest(budgeted=budgeted),
                mock.patch(
                    "serve_cli.sync_repo_timelines", return_value=TimelineStats()
                ) as tl,
            ):
                adapter = TimelineAdapter(
                    self.store, self._transport(budgeted), self.budget
                )
                adapter.sync_items_timelines()
                self.assertIs(tl.call_args.kwargs["budget"], expected)


class TestChangesAndStatus(unittest.TestCase):
    """Tests `changes_payload` snapshotting and the service status health fields."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="packrat-serve-status-"))
        self.store = PackratStore(self.tmp / "repos.sqlite")
        self.repo = self.store.register_repo("octo-org", "widgets")

    def tearDown(self) -> None:
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_changes_payload_runs_inside_one_read_snapshot(self) -> None:
        for n in (1, 2, 3):
            self.store.append_change(
                f"octo-org/widgets#{n}", "pr", "updated", now=100.0 + n
            )
        in_tx: list[bool] = []
        real_changes_since = self.store.changes_since

        def spy_changes_since(since: int, limit: int) -> Any:
            in_tx.append(self.store.conn.in_transaction)
            return real_changes_since(since, limit)

        with (
            mock.patch.object(
                self.store, "read_snapshot", wraps=self.store.read_snapshot
            ) as snap,
            mock.patch.object(
                self.store, "changes_since", side_effect=spy_changes_since
            ),
        ):
            payload = changes_payload(self.store, 1, 10)
        snap.assert_called_once()
        self.assertEqual(in_tx, [True])
        self.assertFalse(self.store.conn.in_transaction)
        assert payload is not None
        self.assertEqual(payload["seq"], 3)
        self.assertEqual(len(payload["changes"]), 2)

    def test_service_status_surfaces_code_stale_and_health_fields(self) -> None:
        self.store.write_heartbeat(
            4242,
            "packrat-serve/2+000000000000",
            now=1_000.0,
            last_ok_at="2027-01-01T00:00:00Z",
            consecutive_failed_ticks=4,
        )
        with mock.patch.object(
            serve_cli,
            "format_service_version",
            create=True,
            return_value="packrat-serve/2+ffffffffffff",
        ):
            status = service_status(self.store, now=1_030.0)
        self.assertTrue(status["code_stale"])
        self.assertEqual(status["expected_version"], "packrat-serve/2+ffffffffffff")
        self.assertEqual(status["last_ok_at"], "2027-01-01T00:00:00Z")
        self.assertEqual(status["consecutive_failed_ticks"], 4)
        text = format_service_status(status)
        self.assertIn("Service: degraded", text)
        self.assertIn("consecutive_failed_ticks=4", text)
        self.assertIn("last_ok_at=2027-01-01T00:00:00Z", text)
        self.assertIn("stale code", text)

        stale = format_service_status({**status, "beat_age_s": 400})
        self.assertIn("Service: stale", stale)
        healthy = format_service_status(
            {**status, "consecutive_failed_ticks": 0, "code_stale": False}
        )
        self.assertIn("Service: running", healthy)
        self.assertNotIn("stale code", healthy)


class TestWatchAddProbe(unittest.TestCase):
    """Tests `watch add` validation of unregistered repositories against GitHub."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="packrat-serve-watch-"))
        self.store = PackratStore(self.tmp / "repos.sqlite")

    def tearDown(self) -> None:
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _add(self, stdout: str, returncode: int = 0) -> tuple[list[str], str]:
        args = argparse.Namespace(
            watch_action="add",
            items=["new-org/thing#7"],
            consumer="monitor",
            id="c1",
            freshness=60,
            ttl=600,
            json=True,
        )
        calls: list[list[str]] = []

        def runner(argv: list[str], *_a: Any, **_k: Any) -> GhCommandResult:
            calls.append(list(argv))
            return GhCommandResult(returncode=returncode, stdout=stdout, stderr="")

        err = io.StringIO()
        with (
            mock.patch("serve_cli.run_gh_command", side_effect=runner),
            mock.patch("sys.stdout", io.StringIO()),
            mock.patch("sys.stderr", err),
        ):
            cmd_watch(args, self.store)
        return [" ".join(c) for c in calls], err.getvalue()

    def test_200_registers_items_repo(self) -> None:
        calls, err = self._add('HTTP/2.0 200 OK\r\n\r\n{"full_name": "new-org/thing"}')
        self.assertTrue(any("repos/new-org/thing" in c for c in calls), calls)
        repo = self.store.get_repo("new-org/thing")
        assert repo is not None
        self.assertEqual(repo.mode, "items")
        self.assertIn("registered new-org/thing (items)", err)

    def test_404_rejects_without_ghost_repo(self) -> None:
        with self.assertRaisesRegex(ValueError, "HTTP 404"):
            self._add('HTTP/2.0 404 Not Found\r\n\r\n{"message": "Not Found"}', 1)
        self.assertIsNone(self.store.get_repo("new-org/thing"))

    def test_offline_falls_back_with_warning(self) -> None:
        _, err = self._add("", returncode=4)
        self.assertIn("Warning: could not verify new-org/thing", err)
        self.assertIsNotNone(self.store.get_repo("new-org/thing"))

    def test_registered_repo_is_not_probed(self) -> None:
        self.store.register_repo("new-org", "thing")
        calls, err = self._add("HTTP/2.0 200 OK\r\n\r\n{}")
        self.assertEqual(calls, [])
        self.assertNotIn("registered", err)


class TestManagedGitAdapterAndDryRun(unittest.TestCase):
    """Covers `ManagedGitAdapter`, `DryRunManagedGit`, `_DRY_RUN_READS`, and `scoped_child_argv`."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="packrat-mgr-serve-"))
        self.store = PackratStore(self.tmp / "repos.sqlite")

    def tearDown(self) -> None:
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_adapter_polls_most_overdue_first_without_touching_repos_and_backs_off(
        self,
    ) -> None:
        import subprocess

        from serve_cli import ManagedGitAdapter, read_git_poll, scoped_child_argv

        origin = self.tmp / "origin.git"
        work = self.tmp / "work"
        subprocess.run(
            ["git", "init", "--bare", "--initial-branch=main", str(origin)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "clone", str(origin), str(work)], check=True, capture_output=True
        )
        subprocess.run(["git", "-C", str(work), "config", "user.name", "T"], check=True)
        subprocess.run(
            ["git", "-C", str(work), "config", "user.email", "t@e"], check=True
        )
        subprocess.run(
            ["git", "-C", str(work), "checkout", "-B", "trunk"],
            check=True,
            capture_output=True,
        )
        (work / "a.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "a.txt"], check=True)
        subprocess.run(
            ["git", "-C", str(work), "commit", "-m", "c1"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(work), "push", "-u", "origin", "trunk"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(origin), "symbolic-ref", "HEAD", "refs/heads/trunk"],
            check=True,
        )

        repo = self.store.register_repo(
            "octo",
            "widgets",
            default_branch="main",
            git_source="managed",
            update_binding=True,
        )
        with self.store.conn:
            self.store.conn.execute(
                "UPDATE repos SET git_url = ? WHERE repo_id = ?",
                (origin.as_uri(), repo.repo_id),
            )
        adapter = ManagedGitAdapter(
            self.store, extra_git_config=("-c", "protocol.file.allow=always")
        )
        results = adapter.poll_remotes(1000.0, budget_s=20.0)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].remote_default_branch, "trunk")
        # Service tick records remote_default_branch in git_poll without writing repos.default_branch.
        self.assertEqual(self.store.get_repo("octo/widgets").default_branch, "main")  # type: ignore[union-attr]
        poll = read_git_poll(self.store, repo.repo_id)
        self.assertEqual(poll["remote_default_branch"], "trunk")

        # Missing repo triggers clean clone/fetch on `fetch()`.
        fetched = adapter.fetch([repo.repo_id], budget_s=20.0)
        self.assertEqual(len(fetched), 1)
        self.assertEqual(fetched[0].error, "")

        # Scoped child argv carries --git-only --no-fetch and repeatable --repo.
        builder = scoped_child_argv(self.tmp / "repos.sqlite", self.store)
        argv = builder([repo.repo_id])
        self.assertIn("--git-only", argv)
        self.assertIn("--no-fetch", argv)
        self.assertIn("octo/widgets", argv)

    def test_dry_run_managed_git_and_store_reads_run_no_subprocess(self) -> None:
        from serve_cli import DryRunManagedGit

        repo = self.store.register_repo(
            "octo", "widgets", git_source="managed", update_binding=True
        )
        dry_store = DryRunStore(self.store)
        self.assertEqual(
            dry_store.resolve_git_dir(repo), self.store.resolve_git_dir(repo)
        )
        with mock.patch(
            "git_cmd.run_git_command", side_effect=AssertionError("git called")
        ):
            dry_git = DryRunManagedGit(dry_store)
            self.assertEqual(dry_git.poll_remotes(100.0, budget_s=10.0), [])
            self.assertEqual(dry_git.fetch([repo.repo_id], budget_s=10.0), [])
            self.assertTrue(dry_git.calls)

    def test_managed_git_adapter_poll_one_handles_git_status_timeout_and_skips_on_error(
        self,
    ) -> None:
        import subprocess

        from managed_git import GitResult
        from serve_cli import GIT_BACKOFF_S, ManagedGitAdapter, read_git_poll

        repo = self.store.register_repo(
            "octo", "widgets", git_source="managed", update_binding=True
        )
        adapter = ManagedGitAdapter(self.store)

        # 1. When check_remote fails or times out, git_status should not be invoked.
        failed_remote = GitResult(
            repo.repo_id, "", "", "", 1.0, error="ls-remote timed out", timed_out=True
        )
        err_buf = io.StringIO()
        with (
            mock.patch("serve_cli.check_remote", return_value=failed_remote),
            mock.patch(
                "serve_cli.git_status",
                side_effect=AssertionError(
                    "git_status should be skipped on remote timeout"
                ),
            ),
            mock.patch("sys.stderr", err_buf),
        ):
            results = adapter.poll_remotes(1000.0, budget_s=20.0)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0].timed_out)
        poll_state = read_git_poll(self.store, repo.repo_id)
        self.assertEqual(poll_state["backoff_until"], 1000.0 + GIT_BACKOFF_S)

        # 2. When check_remote succeeds but the real git_status -> _read_local_tip
        # rev-parse subprocess times out, back off and return timed_out=True
        # without mocking git_status itself.
        assert self.store.git_root is not None
        fake_bare = self.store.git_root / "octo" / "widgets.git"
        fake_bare.mkdir(parents=True)
        ok_remote = GitResult(repo.repo_id, "", "abc123", "main", 0.5)
        timeout_exc = subprocess.TimeoutExpired(["git", "rev-parse"], 10)
        with (
            mock.patch("serve_cli.check_remote", return_value=ok_remote),
            mock.patch("managed_git.run_git_command", side_effect=timeout_exc),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            results2 = adapter.poll_remotes(1000.0 + GIT_BACKOFF_S + 1.0, budget_s=20.0)
        self.assertEqual(len(results2), 1)
        self.assertTrue(results2[0].timed_out)
        self.assertIn("timed out", results2[0].error.lower())
        poll_state2 = read_git_poll(self.store, repo.repo_id)
        self.assertEqual(
            poll_state2["backoff_until"],
            1000.0 + GIT_BACKOFF_S + 1.0 + GIT_BACKOFF_S,
        )


class TestMultiUserServeWiring(unittest.TestCase):
    """Covers Commit 2 `DryRunStore` parity, HTTPS git protocol propagation, and `--http-listen`."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="packrat-serve-http-"))
        self.db_path = self.tmp / "repos.sqlite"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dry_run_store_multi_user_parity(self) -> None:
        store = PackratStore(self.db_path)
        try:
            repo = store.register_repo("octo-org", "widgets")
            store.mark_repo_pending_delete(repo.repo_id)
            dry = DryRunStore(store)
            self.assertIsNone(dry.personal_store)
            self.assertEqual(dry.default_cache_dir, store.default_cache_dir)
            self.assertEqual(dry.pending_delete_repo_ids(), {repo.repo_id})
            self.assertIsNone(dry.clear_repo_pending_delete(repo.repo_id))
            self.assertEqual(store.pending_delete_repo_ids(), {repo.repo_id})
            self.assertIsNone(dry.requeue_user_refresh_requests([("u@e", "a/b#1")]))
            self.assertEqual(dry.take_user_refresh_requests(), [])
            self.assertIn("take_user_refresh_requests", DryRunStore._DRY_RUN_READS)
        finally:
            store.close()

    def test_server_config_enforces_https_git_and_child_sync_env(self) -> None:
        from models import SeedRepoSpec, ServerConfig
        from serve_cli import child_sync_env, extra_git_config_for_server

        cfg = ServerConfig(
            allowed_git_protocols=("https",),
            repos=(SeedRepoSpec(full_name="flutter/genui", git_source="none"),),
        )
        self.assertEqual(
            extra_git_config_for_server(cfg), ("-c", "protocol.ssh.allow=never")
        )
        env = child_sync_env(cfg, base_env={"PATH": "/usr/bin"})
        self.assertEqual(env["PACKRAT_GIT_ALLOWED_PROTOCOLS"], "https")
        self.assertNotIn(serve_cli.FORBID_PRIVATE_ENV, env)

        store = PackratStore(self.db_path)
        try:
            svc = build_service(store, self.db_path, once=False, server_config=cfg)
            self.assertEqual(
                svc.managed_git._extra_git_config,  # type: ignore[union-attr]
                ("-c", "protocol.ssh.allow=never"),
            )
            self.assertTrue(svc.hot.forbid_private)  # type: ignore[attr-defined]
            self.assertTrue(svc.viewer._forbid_private)  # type: ignore[attr-defined]
            self.assertTrue(svc.signals._forbid_private)  # type: ignore[attr-defined]
            self.assertTrue(svc.mirror.forbid_private)  # type: ignore[attr-defined]

            with mock.patch("serve_cli.subprocess.Popen") as mock_popen:
                fake_proc = mock.Mock(pid=9999)
                mock_popen.return_value = fake_proc
                svc.spawn(["python3", "packrat.py", "sync"])
                passed_env = mock_popen.call_args.kwargs["env"]
                self.assertEqual(passed_env["PACKRAT_GIT_ALLOWED_PROTOCOLS"], "https")
                self.assertEqual(passed_env[serve_cli.FORBID_PRIVATE_ENV], "1")
                self.assertNotIn("preexec_fn", mock_popen.call_args.kwargs)
        finally:
            store.close()

    def test_child_sync_env_strips_edge_hmac_secrets(self) -> None:
        import github_sync
        from models import ServerConfig
        from serve_cli import child_sync_env

        self.assertEqual(serve_cli.FORBID_PRIVATE_ENV, github_sync.FORBID_PRIVATE_ENV)
        base = {
            "PATH": "/usr/bin",
            "PACKRAT_EDGE_HMAC_KEYS_JSON": '{"k1": "secret"}',
            "PACKRAT_EDGE_HMAC_KEYS_FILE": "/etc/packrat/keys.json",
            "CUSTOM_EDGE_KEYS": '{"k2": "secret"}',
        }
        # Without a server config only the PACKRAT_EDGE_HMAC_* names are known.
        env = child_sync_env(None, base_env=base)
        self.assertEqual(
            env, {"PATH": "/usr/bin", "CUSTOM_EDGE_KEYS": base["CUSTOM_EDGE_KEYS"]}
        )

        cfg = ServerConfig(hmac_secret_env="CUSTOM_EDGE_KEYS")
        env = child_sync_env(cfg, base_env=base, forbid_private=True)
        self.assertEqual(
            env,
            {
                "PATH": "/usr/bin",
                "PACKRAT_GIT_ALLOWED_PROTOCOLS": "https",
                serve_cli.FORBID_PRIVATE_ENV: "1",
            },
        )
        self.assertIn("PACKRAT_EDGE_HMAC_KEYS_JSON", base)  # the input is not mutated

    def test_multi_user_spawner_without_server_config_forbids_private(self) -> None:
        from personal_store import PersonalStore

        store = PackratStore(self.db_path)
        personal = PersonalStore(self.tmp / "personal.sqlite")
        lock = threading.Lock()
        try:
            svc = build_service(
                store,
                self.db_path,
                once=False,
                personal_store=personal,
                repo_write_lock=lock,
            )
            self.assertIs(svc._repo_write_lock, lock)
            with (
                mock.patch("serve_cli.subprocess.Popen") as mock_popen,
                mock.patch.dict(
                    "os.environ", {"PACKRAT_EDGE_HMAC_KEYS_JSON": "{}"}, clear=False
                ),
            ):
                mock_popen.return_value = mock.Mock(pid=9999)
                svc.spawn(["python3", "packrat.py", "sync"])
                passed_env = mock_popen.call_args.kwargs["env"]
            self.assertEqual(passed_env[serve_cli.FORBID_PRIVATE_ENV], "1")
            self.assertNotIn("PACKRAT_EDGE_HMAC_KEYS_JSON", passed_env)
        finally:
            personal.close()
            store.close()

    def test_http_server_kwargs_keeps_only_supported_arguments(self) -> None:
        sentinel = object()
        kept = serve_cli._http_server_kwargs(
            {"embedder": sentinel, "not_a_server_argument": 1}
        )
        self.assertEqual(kept, {"embedder": sentinel})

    def test_cmd_serve_http_listen_lifecycle_and_server_config_reconcile(self) -> None:
        import json
        import time
        import urllib.request

        cfg_path = self.tmp / "server.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "allowlisted_orgs": ["flutter"],
                    "allowed_git_protocols": ["https"],
                    "repos": [
                        {
                            "full_name": "flutter/genui",
                            "default_branch": "main",
                            "git_source": "none",
                        },
                        {
                            "full_name": "flutter/secret-plans",
                            "default_branch": "main",
                            "git_source": "none",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        personal_db = self.tmp / "personal.sqlite"
        captured_srvs: list[Any] = []
        ready = threading.Event()
        real_http_cls = serve_cli._lazy("PackratHttpServer")
        shared_embedder = object()
        visibility_calls: list[str] = []

        def make_http(*a: Any, **kw: Any) -> Any:
            srv = real_http_cls(*a, **kw)
            captured_srvs.append(srv)
            ready.set()
            return srv

        def fake_gh(gh_args: Any, timeout: int = 20) -> GhCommandResult:
            # Seed visibility lookup: `gh api repos/<owner>/<name>`.
            visibility_calls.append(gh_args[1])
            private = gh_args[1].endswith("/secret-plans")
            return GhCommandResult(0, json.dumps({"private": private}), "")

        args = argparse.Namespace(
            once=False,
            dry_run=False,
            json=False,
            http_listen="127.0.0.1:0",
            personal_db=str(personal_db),
            server_config=str(cfg_path),
            trust_edge_proxy=False,
        )
        stop = threading.Event()
        err = io.StringIO()

        def fake_service_run(
            self_svc: Any, stop_evt: threading.Event, **_kwargs: Any
        ) -> int:
            self_svc._beat(self_svc.clock())
            stop_evt.wait(timeout=5.0)
            return 0

        with (
            mock.patch.object(
                serve_cli, "PackratHttpServer", side_effect=make_http, create=True
            ),
            mock.patch.object(
                serve_cli,
                "get_default_embedder",
                return_value=shared_embedder,
                create=True,
            ),
            mock.patch("service.run_gh_command", side_effect=fake_gh),
            mock.patch("sys.stderr", err),
            mock.patch.object(
                serve_cli._lazy("PackratService"), "run", fake_service_run
            ),
        ):
            rc_box: list[int] = []
            t = threading.Thread(
                target=lambda: rc_box.append(
                    serve_cli.cmd_serve(args, self.db_path, stop=stop)
                )
            )
            t.start()
            self.assertTrue(ready.wait(timeout=5.0))
            srv = captured_srvs[0]
            # The server has its own stop event and the one shared embedder.
            self.assertIsNot(srv.stop_event, stop)
            self.assertIs(srv.embedder, shared_embedder)
            base_url = srv.base_url
            deadline = time.monotonic() + 5.0
            health_data: dict[str, Any] = {}
            while time.monotonic() < deadline:
                with urllib.request.urlopen(
                    f"{base_url}/api/v1/health", timeout=2
                ) as resp:
                    health_data = json.loads(resp.read().decode("utf-8"))
                if health_data.get("pid") is not None:
                    break
                time.sleep(0.05)
            self.assertEqual(health_data.get("status"), "ok")

            with urllib.request.urlopen(f"{base_url}/api/v1/repos", timeout=2) as resp:
                repos_data = json.loads(resp.read().decode("utf-8"))
            # The private seed is rejected; the public one is registered.
            self.assertEqual(
                [r["full_name"] for r in repos_data["repos"]], ["flutter/genui"]
            )

            stop.set()
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(rc_box, [0])
            self.assertTrue(srv.stop_event.is_set())
        self.assertTrue(personal_db.is_file())
        self.assertEqual(
            visibility_calls, ["repos/flutter/genui", "repos/flutter/secret-plans"]
        )
        self.assertIn("flutter/secret-plans skipped", err.getvalue())

    def test_http_serve_stays_paused_after_database_corruption(self) -> None:
        """Closing the HTTP server after corruption must not stop the paused daemon."""
        import time

        from sync_runtime import read_db_corrupt_state

        PackratStore(self.db_path).close()
        args = argparse.Namespace(
            once=False,
            dry_run=False,
            json=False,
            http_listen="127.0.0.1:0",
            personal_db=str(self.tmp / "personal.sqlite"),
            server_config=None,
            trust_edge_proxy=False,
        )
        stop = threading.Event()
        corrupt_err = serve_cli._lazy("DatabaseCorruptError")
        runs: list[int] = []

        def corrupt_run(self_svc: Any, stop_evt: threading.Event, **_kw: Any) -> int:
            runs.append(1)
            raise corrupt_err("database disk image is malformed", db_path=self.db_path)

        with (
            mock.patch.object(
                serve_cli, "get_default_embedder", return_value=object(), create=True
            ),
            mock.patch("sys.stderr", io.StringIO()),
            mock.patch.object(serve_cli._lazy("PackratService"), "run", corrupt_run),
        ):
            rc_box: list[int] = []
            t = threading.Thread(
                target=lambda: rc_box.append(
                    serve_cli.cmd_serve(
                        args, self.db_path, stop=stop, corrupt_poll_s=0.05
                    )
                )
            )
            t.start()
            deadline = time.monotonic() + 5.0
            while (
                read_db_corrupt_state(self.db_path) is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
            self.assertIsNotNone(read_db_corrupt_state(self.db_path))
            time.sleep(0.2)  # several corrupt_poll_s intervals
            self.assertTrue(t.is_alive(), "serve must wait for a replacement database")
            self.assertFalse(stop.is_set())
            self.assertTrue(runs)
            stop.set()
            t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(rc_box, [0])


class TestServeCorruptionCircuitBreaker(unittest.TestCase):
    """Tests that `packrat serve` pauses on corrupt DB instead of crash-looping."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="packrat-serve-corrupt-"))
        self.db_path = self.tmp / "repos.sqlite"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _serve_args(self, *, once: bool = False) -> argparse.Namespace:
        return argparse.Namespace(
            once=once,
            dry_run=False,
            json=False,
            http_listen=None,
            personal_db=None,
            server_config=None,
            trust_edge_proxy=False,
        )

    def test_cmd_serve_once_returns_nonzero_with_recovery_hint_on_corrupt_db(
        self,
    ) -> None:
        self.db_path.write_bytes(b"not a valid sqlite database at all")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc = serve_cli.cmd_serve(self._serve_args(once=True), self.db_path)
        self.assertEqual(rc, 1)
        output = err.getvalue()
        self.assertIn("not a database", output.lower())
        self.assertIn("packrat auto-sync off", output)

    def test_cmd_serve_pauses_once_on_corrupt_db_stops_cleanly_and_recovers_on_replace(
        self,
    ) -> None:
        import os
        import threading
        import time

        from sync_runtime import read_db_corrupt_state

        self.db_path.write_bytes(b"corrupt sqlite header bytes")
        stop = threading.Event()
        err = io.StringIO()
        rc_box: list[int] = []

        # Part 1: Daemon pauses cleanly without crash-looping or log spam, exits 0 on stop.
        with mock.patch("sys.stderr", err):
            t = threading.Thread(
                target=lambda: rc_box.append(
                    serve_cli.cmd_serve(
                        self._serve_args(once=False),
                        self.db_path,
                        stop=stop,
                        corrupt_poll_s=0.05,
                    )
                )
            )
            t.start()
            deadline = time.monotonic() + 3.0
            while (
                read_db_corrupt_state(self.db_path) is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
            state = read_db_corrupt_state(self.db_path)
            self.assertIsNotNone(state)
            # Wait through several poll intervals to verify no repeated error logging.
            time.sleep(0.2)
            self.assertTrue(
                t.is_alive(), "serve must stay paused rather than exit-looping"
            )
            stop.set()
            t.join(timeout=3.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(rc_box, [0])
        logged = err.getvalue()
        self.assertEqual(logged.count("database corruption detected"), 1, logged)
        self.assertIn("packrat auto-sync off", logged)

        # Part 2: While paused, replacing repos.sqlite with a healthy DB triggers auto-resume.
        stop2 = threading.Event()
        resumed = threading.Event()
        err2 = io.StringIO()
        rc_box2: list[int] = []

        def fake_run(self_svc: Any, stop_evt: threading.Event, **_kwargs: Any) -> int:
            resumed.set()
            stop_evt.set()
            return 0

        with (
            mock.patch("sys.stderr", err2),
            mock.patch.object(serve_cli._lazy("PackratService"), "run", fake_run),
        ):
            t2 = threading.Thread(
                target=lambda: rc_box2.append(
                    serve_cli.cmd_serve(
                        self._serve_args(once=False),
                        self.db_path,
                        stop=stop2,
                        corrupt_poll_s=0.05,
                    )
                )
            )
            t2.start()
            deadline = time.monotonic() + 3.0
            while "pausing" not in err2.getvalue() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIn("pausing", err2.getvalue())

            # Deleting the corrupt file alone must NOT auto-resume into an empty DB.
            self.db_path.unlink()
            self.assertFalse(resumed.wait(timeout=0.2))
            self.assertFalse(self.db_path.exists())

            # Replace corrupt file with a fresh valid SQLite DB.
            fresh_path = self.tmp / "fresh.sqlite"
            PackratStore(fresh_path).close()
            os.replace(fresh_path, self.db_path)

            self.assertTrue(resumed.wait(timeout=3.0), err2.getvalue())
            t2.join(timeout=3.0)
        self.assertEqual(rc_box2, [0])
        self.assertIsNone(read_db_corrupt_state(self.db_path))
        self.assertIn("database recovered; resuming service", err2.getvalue())

    def test_service_status_and_format_surface_paused_corrupt_state(self) -> None:
        from sync_runtime import write_db_corrupt_state

        store = PackratStore(self.db_path)
        try:
            write_db_corrupt_state(self.db_path, "database disk image is malformed")
            st = service_status(store, now=1_000.0)
            self.assertEqual(st["db_corrupt"], "database disk image is malformed")
            text = format_service_status(st)
            self.assertIn("paused", text.lower())
            self.assertIn("database disk image is malformed", text)
            self.assertIn("packrat auto-sync off", text)
            self.assertIn("packrat repo add", text)
        finally:
            store.close()

    def test_cmd_serve_once_and_dry_run_do_not_install_stop_handlers(self) -> None:
        PackratStore(self.db_path).close()
        for once, dry_run in ((True, False), (False, True)):
            with self.subTest(once=once, dry_run=dry_run):
                args = argparse.Namespace(
                    once=once,
                    dry_run=dry_run,
                    json=True,
                    http_listen=None,
                    personal_db=None,
                    server_config=None,
                    trust_edge_proxy=False,
                )
                with (
                    mock.patch.object(
                        serve_cli, "install_stop_handlers", create=True
                    ) as mock_install,
                    mock.patch("sys.stdout", io.StringIO()),
                    mock.patch("sys.stderr", io.StringIO()),
                    mock.patch.object(
                        serve_cli._lazy("PackratService"),
                        "run_once",
                        return_value=serve_cli._lazy("TickReport")(at=1000.0),
                    ),
                ):
                    rc = serve_cli.cmd_serve(args, self.db_path)
                self.assertEqual(rc, 0)
                mock_install.assert_not_called()

    def test_cmd_serve_corrupt_personal_db_targets_personal_db_and_resumes_on_replace(
        self,
    ) -> None:
        import os
        import threading
        import time

        from personal_store import PersonalStore
        from sync_runtime import read_db_corrupt_state

        PackratStore(self.db_path).close()
        personal_db = self.tmp / "custom_users.sqlite"
        personal_db.write_bytes(b"corrupt personal sqlite bytes")

        args = argparse.Namespace(
            once=False,
            dry_run=False,
            json=False,
            http_listen=None,
            personal_db=str(personal_db),
            server_config=None,
            trust_edge_proxy=False,
        )
        stop = threading.Event()
        resumed = threading.Event()
        err = io.StringIO()
        rc_box: list[int] = []

        def fake_run(self_svc: Any, stop_evt: threading.Event, **_kwargs: Any) -> int:
            resumed.set()
            stop_evt.set()
            return 0

        with (
            mock.patch("sys.stderr", err),
            mock.patch.object(serve_cli._lazy("PackratService"), "run", fake_run),
        ):
            t = threading.Thread(
                target=lambda: rc_box.append(
                    serve_cli.cmd_serve(
                        args, self.db_path, stop=stop, corrupt_poll_s=0.05
                    )
                )
            )
            t.start()
            deadline = time.monotonic() + 3.0
            while (
                read_db_corrupt_state(self.db_path) is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
            state = read_db_corrupt_state(self.db_path)
            self.assertIsNotNone(state)
            assert state is not None
            self.assertEqual(state.corrupt_db_path, str(personal_db))

            # Status on the healthy repos.sqlite surfaces personal.sqlite corruption.
            healthy_store = PackratStore(self.db_path, read_only=True)
            try:
                st = service_status(healthy_store, now=1_000.0)
                self.assertEqual(st.get("db_corrupt_path"), str(personal_db))
                self.assertIn(str(personal_db), st.get("recovery_hint", ""))
                self.assertNotIn(str(self.db_path), st.get("recovery_hint", ""))
                self.assertNotIn("packrat repo add", st.get("recovery_hint", ""))
            finally:
                healthy_store.close()

            # Replacing personal.sqlite (without touching repos.sqlite) resumes serve.
            fresh_personal = self.tmp / "fresh_personal.sqlite"
            PersonalStore(fresh_personal).close()
            os.replace(fresh_personal, personal_db)

            self.assertTrue(resumed.wait(timeout=3.0), err.getvalue())
            t.join(timeout=3.0)
        self.assertEqual(rc_box, [0])
        self.assertIsNone(read_db_corrupt_state(self.db_path))
        logged = err.getvalue()
        self.assertIn(str(personal_db), logged)
        self.assertNotIn(f"remove `{self.db_path}`", logged)
        self.assertIn("database recovered; resuming service", logged)

    def test_cmd_serve_value_error_pauses_when_db_corrupt_and_reraises_when_healthy(
        self,
    ) -> None:
        import threading
        import time

        from sync_runtime import read_db_corrupt_state

        # 1. Corrupt DB + ValueError("Invalid isoformat string") -> pauses cleanly.
        PackratStore(self.db_path).close()
        stop = threading.Event()
        err = io.StringIO()
        rc_box: list[int] = []

        def corrupt_then_value_error(
            self_svc: Any, stop_evt: threading.Event, **_kwargs: Any
        ) -> int:
            del stop_evt
            self_svc.store.close()
            self.db_path.write_bytes(b"corrupted page bytes")
            raise ValueError("Invalid isoformat string: '\\x10\\x08'")

        with (
            mock.patch("sys.stderr", err),
            mock.patch.object(
                serve_cli._lazy("PackratService"), "run", corrupt_then_value_error
            ),
        ):
            t = threading.Thread(
                target=lambda: rc_box.append(
                    serve_cli.cmd_serve(
                        self._serve_args(once=False),
                        self.db_path,
                        stop=stop,
                        corrupt_poll_s=0.05,
                    )
                )
            )
            t.start()
            deadline = time.monotonic() + 3.0
            while (
                read_db_corrupt_state(self.db_path) is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.02)
            self.assertIsNotNone(read_db_corrupt_state(self.db_path))
            stop.set()
            t.join(timeout=3.0)
        self.assertEqual(rc_box, [0])
        self.assertIn("database corruption detected", err.getvalue())

        # 2. Healthy DB + genuine ValueError -> re-raises unchanged.
        healthy = self.tmp / "healthy.sqlite"
        PackratStore(healthy).close()

        def genuine_value_error(
            self_svc: Any, stop_evt: threading.Event, **_kwargs: Any
        ) -> int:
            del self_svc, stop_evt
            raise ValueError("unexpected genuine bug")

        with (
            mock.patch.object(
                serve_cli._lazy("PackratService"), "run", genuine_value_error
            ),
            self.assertRaisesRegex(ValueError, "unexpected genuine bug"),
        ):
            serve_cli.cmd_serve(self._serve_args(once=False), healthy)


if __name__ == "__main__":
    unittest.main()
