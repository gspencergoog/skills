"""Single-threaded scheduler for `packrat serve`.

`PackratService` owns every GitHub read the long-running service makes. Each
tick it drains queued refresh requests, polls cheap change signals, refreshes
dirty and leased pull requests, and runs the viewer, timeline, and mirror
workers on their own cadences. Backfill and indexing run in a niced child process so that slow
git and embedding work never delays the hot path.

The workers (`signals`, `hot`, `viewer`, `timeline`, `mirror`) are injected and used only
through the `Protocol`s below, so this module does not import the worker
modules. `packrat.py serve` wires the real implementations together.

Locks: the caller holds `serve.lock` (`sync_runtime.acquire_serve_lock`) for the
life of the service. The service takes `sync.lock` without blocking only around
each mirror run and skips the run while another writer (the backfill child or a
manual `packrat sync`) holds it.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from db_store import probe_db_corruption
from gh_transport import (
    BudgetDeferred,
    GhApiError,
    run_gh_command,
    strip_edge_hmac_env,
)
from models import (
    RepoConfig,
    ServerConfig,
    WatchLease,
    compute_scripts_sha256,
    iso_at,
)
from rate_budget import Priority
from sync_runtime import (
    SyncLockInfo,
    acquire_sync_lock,
    is_db_corruption_error,
    stat_file_token,
)

try:
    from .managed_git import GitResult, git_dir, remove_git
except ImportError:
    from managed_git import (  # type: ignore[no-redef]
        GitResult,
        git_dir,
        remove_git,
    )

SERVICE_VERSION = "packrat-serve/2"
"""Version prefix written to `service_heartbeat.version`."""


def format_service_version(scripts_sha: str | None = None) -> str:
    """Formats the `service_heartbeat.version` string with a 12-char scripts SHA-256 suffix."""
    sha = scripts_sha if scripts_sha is not None else compute_scripts_sha256()
    return f"{SERVICE_VERSION}+{sha[:12]}"


TICK_S = 5.0
"""Seconds between ticks; bounds how long a queued refresh request waits."""
SIGNALS_INTERVAL_S = 60
"""Minimum interval between signal polls; GitHub's `X-Poll-Interval` can raise it."""
DEFAULT_FRESHNESS_S = 120
"""Check-run poll interval for a lease that does not set `freshness_s`."""
LEASE_SWEEP_FLOOR_S = 600
"""Every leased item gets a hot refresh at least every `max(freshness_s, this)` seconds."""
VIEWER_INTERVAL_S = 15 * 60
"""Interval of the viewer refresh when no signal asks for one sooner."""
MIRROR_MIN_INTERVAL_S = 120
"""Minimum spacing between mirror runs."""
GIT_POLL_TICK_BUDGET_S = 30.0
"""Maximum wall-clock seconds spent polling and fetching managed git remotes per tick."""
BACKFILL_INTERVAL_S = 600
"""Minimum spacing between backfill child spawns."""
SCOPED_CHILD_BACKOFF_S = 600
"""Backoff seconds applied when a scoped indexing child exits non-zero or fails to spawn."""
PRUNE_INTERVAL_S = 3600
"""Interval between `store.prune()` calls."""
MMAP_REBUILD_MIN_INTERVAL_S = 600
"""Minimum spacing between vector cache rebuilds that follow mirror runs.

A rebuild reads every embedding and blocks the scheduler while it runs, so
mirror runs that land inside this window share one later rebuild.
"""
PERSONAL_SLUG_LOOKBACK_S = 30 * 86400
"""How far back `_reconcile_personal_slugs` looks for repository names in `personal.sqlite`."""
MAX_CHECK_LEASES_PER_TICK = 20
"""Most leases whose check runs are polled in one tick (2 REST calls each).

Polling every due lease at once took minutes with ~90 leases after a restart,
and refresh requests waited behind it; the most overdue leases go first.
"""

MAX_REFRESH_ATTEMPTS = 5
"""Ticks a failing refresh request is retried before it is dropped (M5)."""

CHILD_NICE = 10
"""`os.nice()` increment applied to the backfill child."""
CHILD_TERM_GRACE_S = 10.0
"""Seconds to wait after SIGTERM before SIGKILL when stopping the child."""
_BUDGET_RESOURCE = "graphql"


class DirtySignals(Protocol):
    """What a signal poll found: items to refresh hot, viewer sets, mirror and git repos."""

    hot: set[str]
    viewer: bool
    mirror_repos: set[int]
    git_repos: set[int]


class ManagedGit(Protocol):
    """Managed bare git remote poller and fetcher."""

    def poll_remotes(self, now: float, *, budget_s: float) -> list[GitResult]: ...

    def fetch(self, repo_ids: Sequence[int], *, budget_s: float) -> list[GitResult]: ...


class SignalSource(Protocol):
    """Cheap change detection (Track 2A `SignalPoller`)."""

    def poll_notifications(self, now: float) -> DirtySignals: ...

    def poll_repo_events(
        self, now: float, personal_store: Any | None = None
    ) -> DirtySignals: ...

    def poll_check_runs(
        self, leases: Sequence[WatchLease], now: float
    ) -> DirtySignals: ...


class HotRefresh(Protocol):
    """Full refresh of specific items (Track 2B `HotRefresher`)."""

    def refresh_hot(self, keys: Sequence[str]) -> list[str]: ...


class ViewerRefresh(Protocol):
    """Viewer search sets (Track 2C `ViewerSync`)."""

    def refresh_viewer(self, lookback_days: int = 7) -> list[str]: ...


class TimelineRefresh(Protocol):
    """Timeline events for stored `items`-mode PRs and issues (`serve_cli.TimelineAdapter`)."""

    def sync_items_timelines(self) -> Any: ...


class MirrorSync(Protocol):
    """Incremental repository delta (Wave 3 adapter over `sync_github_metadata()`)."""

    def sync_mirror(self, repo_ids: Collection[int]) -> Any: ...


class BudgetGate(Protocol):
    """Pre-call budget check, implemented by `RateBudget`."""

    def allows(
        self, resource: str, priority: Priority, now: float | None = None
    ) -> bool: ...


class ServiceStore(Protocol):
    """The `PackratStore` methods the scheduler uses."""

    def take_refresh_requests(self) -> list[str]: ...

    def request_refresh(
        self, item_keys: Iterable[str], now: float | None = None
    ) -> list[str]: ...

    def active_watches(self, now: float | None = None) -> list[WatchLease]: ...

    def prune_expired_watches(self, now: float | None = None) -> int: ...

    def write_heartbeat(
        self,
        pid: int,
        version: str,
        now: float | None = None,
        *,
        last_ok_at: str | None = None,
        consecutive_failed_ticks: int | None = None,
    ) -> None: ...

    def get_live_fetched_at(self, item_keys: Iterable[str]) -> dict[str, float]: ...

    def prune(self, now: float | None = None) -> dict[str, int]: ...


class ChildProcess(Protocol):
    """Handle on the backfill child process."""

    pid: int

    def poll(self) -> int | None: ...

    def terminate_group(self) -> None: ...


SyncLockFactory = Callable[[], AbstractContextManager[SyncLockInfo]]
ChildSpawner = Callable[[Sequence[str]], ChildProcess]
ScopedChildArgv = Callable[[Sequence[int]], Sequence[str]]


class DatabaseCorruptError(sqlite3.DatabaseError):
    """Raised by `PackratService.run()` when SQLite reports database corruption."""

    def __init__(self, message: str, *, db_path: Path | None = None) -> None:
        super().__init__(message)
        self.db_path = db_path


@dataclass
class TickReport:
    """What one `run_once()` tick did.

    Attributes:
        at: Epoch seconds of the tick.
        requested: Keys taken from `refresh_requests`.
        hot_keys: Keys passed to `refresh_hot()` after signals and the lease sweep.
        swept: Subset of `hot_keys` refreshed only because their sweep was due.
        changed: Keys `refresh_hot()` reported as changed, across both hot calls.
        signals_polled: Whether notifications and repo events were polled.
        checks_polled: Number of leases whose check runs were polled.
        viewer_ran: Whether the viewer refresh ran.
        timeline_ran: Whether the `items`-repo timeline refresh ran.
        git_polled: Number of managed git remotes polled via `ls-remote`.
        git_fetched: Number of managed git clones fetched.
        mirror_ran: Whether a mirror run happened.
        mirror_skipped_locked: Whether a due mirror run was skipped for `sync.lock`.
        child_spawned: Whether a backfill child was started.
        scoped_child_spawned: Whether an ungated scoped git indexing child was started.
        child_exit: Exit code of a child process reaped this tick.
        pruned: Whether `store.prune()` ran.
        deferred: Workers skipped or stopped for lack of budget.
        errors: Worker failures other than budget deferrals, as `worker: message`.
        upgrade_detected: Whether a schema, views, or scripts hash upgrade was detected.
        yielded: Workers whose SQLite lock error was yielded to an external `sync.lock` holder.
        wal_checkpoint: `(busy, log, checkpointed)` from hourly `wal_checkpoint(TRUNCATE)`.
    """

    at: float
    requested: list[str] = field(default_factory=list)
    hot_keys: list[str] = field(default_factory=list)
    swept: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    signals_polled: bool = False
    checks_polled: int = 0
    viewer_ran: bool = False
    timeline_ran: bool = False
    git_polled: int = 0
    git_fetched: int = 0
    mirror_ran: bool = False
    mirror_skipped_locked: bool = False
    child_spawned: bool = False
    scoped_child_spawned: bool = False
    child_exit: int | None = None
    pruned: bool = False
    deferred: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    yielded: list[str] = field(default_factory=list)
    upgrade_detected: bool = False
    wal_checkpoint: tuple[int, int, int] | None = None
    db_corrupt: str | None = None
    db_corrupt_path: Path | None = None


class _PopenChild:
    """`ChildProcess` over `subprocess.Popen` started in its own session."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self.pid = proc.pid

    def poll(self) -> int | None:
        return self._proc.poll()

    def terminate_group(self) -> None:
        """Sends SIGTERM to the child's process group, then SIGKILL after a grace period."""
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pid, signal.SIGTERM)
        try:
            self._proc.wait(timeout=CHILD_TERM_GRACE_S)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._proc.wait(timeout=2)


def _apply_child_nice(pid: int) -> None:
    """Raises `pid`'s niceness by `CHILD_NICE` without running `preexec_fn` after `fork()`."""
    getpriority = getattr(os, "getpriority", None)
    setpriority = getattr(os, "setpriority", None)
    prio_process = getattr(os, "PRIO_PROCESS", None)
    if getpriority is None or setpriority is None or prio_process is None:
        return
    with contextlib.suppress(OSError):
        current = int(getpriority(prio_process, 0))
        setpriority(prio_process, pid, min(19, current + CHILD_NICE))


def spawn_niced_child(argv: Sequence[str]) -> ChildProcess:
    """Starts `argv` in a new session with raised niceness, detached from stdio.

    The child's environment omits the edge-proxy HMAC secrets
    (`gh_transport.strip_edge_hmac_env`).
    """
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=strip_edge_hmac_env(os.environ),
    )
    _apply_child_nice(proc.pid)
    return _PopenChild(proc)


def _stderr_log(message: str) -> None:
    sys.stderr.write(f"packrat serve: {message}\n")


def _leases_by_key(leases: Iterable[WatchLease]) -> dict[str, WatchLease]:
    """Keeps one lease per item: the one with the smallest `freshness_s`."""
    best: dict[str, WatchLease] = {}
    for lease in leases:
        cur = best.get(lease.item_key)
        if cur is None or _freshness(lease) < _freshness(cur):
            best[lease.item_key] = lease
    return best


def _freshness(lease: WatchLease) -> int:
    return lease.freshness_s if lease.freshness_s > 0 else DEFAULT_FRESHNESS_S


def _read_store_versions(store: Any) -> tuple[int, int] | None:
    """Returns `(schema_version, views_version)` from `store` when supported."""
    reader = getattr(store, "read_schema_and_views_version", None)
    if reader is None:
        return None
    try:
        pair = reader()
    except sqlite3.OperationalError:
        return None
    return int(pair[0]), int(pair[1])


def _init_heartbeat_health(store: Any) -> tuple[str | None, int]:
    """Loads `(last_ok_at, consecutive_failed_ticks)` when the existing heartbeat PID matches."""
    reader = getattr(store, "read_heartbeat", None)
    if reader is None:
        return None, 0
    try:
        beat = reader()
    except sqlite3.OperationalError:
        return None, 0
    if beat is not None and beat.pid == os.getpid():
        return beat.last_ok_at, int(beat.consecutive_failed_ticks or 0)
    return None, 0


def _store_db_token(store: Any) -> Any:
    """Returns a zero-SQL mutation token for a SQLite store, or None for test doubles."""
    conn = getattr(store, "conn", None)
    if conn is None or "read_schema_and_views_version" in getattr(
        store, "__dict__", {}
    ):
        return None
    db_path = getattr(store, "db_path", None)
    if db_path is None:
        return conn.total_changes
    path = Path(db_path)
    return (
        conn.total_changes,
        stat_file_token(path),
        stat_file_token(Path(f"{path}-wal")),
        stat_file_token(Path(f"{path}-shm")),
    )


def _earliest_lease_expiry(leases: Iterable[WatchLease]) -> str | None:
    """Returns the earliest non-empty `lease_expires_at` timestamp among `leases`."""
    expiries = [w.lease_expires_at for w in leases if w.lease_expires_at]
    return min(expiries) if expiries else None


def disk_usage_stats(path: Path) -> tuple[int, float]:
    """Returns `(free_bytes, used_pct)` for the filesystem holding `path`."""
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    used_pct = round((usage.used / usage.total) * 100.0, 2) if usage.total > 0 else 0.0
    return int(usage.free), used_pct


def _accepts_keyword(fn: Callable[..., Any], name: str) -> bool:
    """Returns True when `fn` can be called with the keyword argument `name`."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _seed_default_branch(store: Any, spec: Any) -> tuple[str | None, bool]:
    """Returns `(default_branch, is_new)` for a seed repository.

    The branch is None for a repository that is queued for deletion, which
    must not be seeded again.
    """
    existing = store.get_repo(spec.full_name, include_pending_delete=True)
    if existing is None:
        return spec.default_branch or "main", True
    visible = {r.full_name.lower() for r in store.list_repos()}
    if spec.full_name.lower() not in visible:
        return None, False
    return spec.default_branch or existing.default_branch or "main", False


_SEED_VISIBILITY_TIMEOUT_S = 15


def _gh_reports_public(owner: str, name: str) -> bool:
    """Returns True only when `GET /repos/{owner}/{name}` reports `private: false`.

    Any failure (no network, a locked keyring, a 404) returns False, so the
    caller fails closed.
    """
    res = run_gh_command(["api", f"repos/{owner}/{name}"], _SEED_VISIBILITY_TIMEOUT_S)
    if res.returncode != 0 or res.timed_out:
        return False
    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and payload.get("private") is False


def reconcile_server_config(
    store: Any,
    config: ServerConfig,
    *,
    now: float | None = None,
    public_repo_checker: Callable[[str, str], bool] | None = None,
    forbid_private: bool = False,
    log: Callable[[str], None] = _stderr_log,
) -> list[RepoConfig]:
    """Registers seed `config.repos` in `store` without blocking on cold clones.

    Args:
        store: The packrat store.
        config: Server configuration holding the seed repositories.
        now: Unused; kept for callers that pass it.
        public_repo_checker: Called as `(owner, name)` for each seed that is
            not registered yet; returns True only when GitHub reports the
            repository public. Defaults to a `gh api repos/{owner}/{name}`
            lookup that treats every failure as not public. Used only with
            `forbid_private`.
        forbid_private: Skip new seeds the checker does not confirm public, so
            a multi-user server never starts mirroring a private repository.
            Seeds that are already registered are not checked again here;
            `github_sync.sync_github_metadata(forbid_private=True)` stops
            syncing one that later becomes private.
        log: Receives one line per rejected seed.

    Returns:
        The repositories registered or updated by this call.
    """
    del now
    is_public = public_repo_checker or _gh_reports_public
    registered: list[RepoConfig] = []
    for spec in config.repos:
        owner, name = spec.full_name.split("/", 1)
        branch, is_new = _seed_default_branch(store, spec)
        if branch is None:
            # Skip re-seeding a repo currently queued for pending deletion.
            continue
        if forbid_private and is_new and not is_public(owner, name):
            log(f"seed repository {spec.full_name} skipped: not confirmed public")
            continue
        repo = store.register_repo(
            owner=owner,
            name=name,
            local_path=None,
            default_branch=branch,
            git_source=spec.git_source,
            git_url=spec.git_url,
        )
        registered.append(repo)
    return registered


def _default_rebuild_mmap(store: Any) -> None:
    if getattr(store, "default_cache_dir", None) is None:
        return
    try:
        from search_engine import rebuild_vector_mmap_cache
    except ImportError:
        return
    with contextlib.suppress(OSError, sqlite3.Error, ValueError, RuntimeError):
        rebuild_vector_mmap_cache(store)


@dataclass
class _Dirty:
    """Union of `DirtySignals` gathered during one tick."""

    hot: set[str] = field(default_factory=set)
    viewer: bool = False
    mirror_repos: set[int] = field(default_factory=set)
    git_repos: set[int] = field(default_factory=set)

    def add(self, found: DirtySignals | None) -> None:
        if found is None:
            return
        self.hot |= set(found.hot)
        self.viewer = self.viewer or bool(found.viewer)
        self.mirror_repos |= set(found.mirror_repos)
        self.git_repos |= set(getattr(found, "git_repos", None) or ())


class PackratService:
    """Schedules the signals, hot, viewer, mirror, and backfill work of `packrat serve`."""

    def __init__(
        self,
        store: ServiceStore,
        signals: SignalSource,
        hot: HotRefresh,
        viewer: ViewerRefresh,
        mirror: MirrorSync,
        child_argv: Sequence[str] | None,
        clock: Callable[[], float] = time.time,
        *,
        budget: BudgetGate | None = None,
        sync_lock: SyncLockFactory | None = None,
        spawn: ChildSpawner = spawn_niced_child,
        log: Callable[[str], None] = _stderr_log,
        tick_s: float = TICK_S,
        timeline: TimelineRefresh | None = None,
        managed_git: ManagedGit | None = None,
        scoped_child_argv: ScopedChildArgv | None = None,
        personal_store: Any | None = None,
        server_config: ServerConfig | None = None,
        transport_for_owner: Callable[[str], Any] | None = None,
        remove_git_fn: Callable[[Any], Any] | None = None,
        rebuild_mmap_fn: Callable[[Any], None] | None = None,
        repo_write_lock: threading.Lock | None = None,
    ) -> None:
        """Initializes the scheduler; nothing runs until `run()` or `run_once()`.

        Args:
            store: The packrat store (`PackratStore`).
            signals: Signal poller (Track 2A).
            hot: Hot refresher (Track 2B).
            viewer: Viewer sync (Track 2C).
            mirror: Mirror adapter run for repos with event changes.
            child_argv: Backfill command, or None to never spawn a child.
            clock: Epoch-seconds clock.
            budget: Pre-call budget gate; None allows everything.
            sync_lock: Factory for a non-blocking `sync.lock` context. Defaults to
                `acquire_sync_lock(store.db_path, mode="skip")`.
            spawn: Starts the backfill child.
            log: Receives one-line status messages.
            tick_s: Seconds between ticks in `run()`.
            timeline: Timeline refresh for `items` repositories, run at
                `VIEWER` priority every `VIEWER_INTERVAL_S`; None skips it.
            managed_git: Managed bare git remote poller and fetcher; None skips git polls.
            scoped_child_argv: Builder returning the ungated scoped indexing child argv for
                a sequence of `repo_id`s; None disables scoped child spawns.
            repo_write_lock: Lock shared with the in-process HTTP server's
                `repos.sqlite` writers. The scheduler holds it while it
                deletes repositories, writes the heartbeat, and reconciles
                `personal.sqlite` repository names; None takes no lock.
        """
        self.store = store
        self.signals = signals
        self.hot = hot
        self.viewer = viewer
        self.mirror = mirror
        self.child_argv = list(child_argv) if child_argv else None
        self.clock = clock
        self.budget = budget
        self.sync_lock = sync_lock or self._default_sync_lock
        self.spawn = spawn
        self.log = log
        self.tick_s = tick_s
        self.timeline = timeline
        self.managed_git = managed_git
        self.scoped_child_argv = scoped_child_argv
        self.personal_store = personal_store
        self.server_config = server_config
        self.transport_for_owner = transport_for_owner
        self._remove_git_fn = remove_git_fn
        self._rebuild_mmap_fn = rebuild_mmap_fn or _default_rebuild_mmap
        self._repo_write_lock = repo_write_lock
        self._mmap_stale = False
        self._next_mmap_rebuild = 0.0
        self._known_repo_slugs: set[str] = set()
        self.child: ChildProcess | None = None
        self._child_kind: Literal["backfill", "scoped"] | None = None
        self._scoped_repo_ids: list[int] = []
        self._scoped_backoff_until: dict[int, float] = {}
        self._next_signals = 0.0
        self._next_viewer = 0.0
        self._next_timeline = 0.0
        self._next_prune = 0.0
        self._wal_checkpoint_due = False
        self._next_child = 0.0
        self._last_mirror: float | None = None
        self._pending_mirror: set[int] = set()
        self._pending_git: set[int] = set()
        self._pending_index: set[int] = set()
        self._last_hot: dict[str, float] = {}
        self._last_checks: dict[str, float] = {}
        self._deferred: set[str] = set()
        self._requeue: list[str] = []
        self._request_attempts: dict[str, int] = {}
        self._user_requeue: list[tuple[str, str]] = []
        self._user_request_attempts: dict[tuple[str, str], int] = {}
        self._next_watch_expiry: str | None = None
        versions = _read_store_versions(store)
        self._has_version_reader = versions is not None
        self._startup_schema_version = versions[0] if versions is not None else 0
        self._startup_views_version = versions[1] if versions is not None else 0
        self._startup_scripts_sha = compute_scripts_sha256()
        self._version_string = format_service_version(self._startup_scripts_sha)
        self._last_ok_at, self._consecutive_failed_ticks = _init_heartbeat_health(store)
        self._last_db_token = _store_db_token(store)
        self._pending_delete_checked_token: Any = object()
        self._has_known_pending_deletes = False

    def _default_sync_lock(self) -> AbstractContextManager[SyncLockInfo]:
        db_path = getattr(self.store, "db_path", None)
        if db_path is None:
            raise ValueError("PackratService needs sync_lock or a store with db_path")
        return acquire_sync_lock(Path(db_path), mode="skip")

    def _write_guard(self) -> AbstractContextManager[Any]:
        """Returns the `repo_write_lock` context, or a no-op context without a lock.

        The lock is not reentrant: never call a guarded section from inside
        another one. The HTTP server holds it only around its own short
        `repos.sqlite` writes and takes no other lock inside it.
        """
        if self._repo_write_lock is None:
            return contextlib.nullcontext()
        return self._repo_write_lock

    # ----- budget and error handling -------------------------------------------------

    def _allows(self, priority: Priority, now: float) -> bool:
        return self.budget is None or self.budget.allows(
            _BUDGET_RESOURCE, priority, now
        )

    def _note_deferred(self, worker: str, report: TickReport, detail: str) -> None:
        report.deferred.append(worker)
        if worker not in self._deferred:
            self._deferred.add(worker)
            self.log(f"{worker} deferred: {detail}")

    def _note_ok(self, worker: str) -> None:
        if worker in self._deferred:
            self._deferred.discard(worker)
            self.log(f"{worker} resumed")

    def _is_external_sync_lock_busy(self, exc: sqlite3.OperationalError) -> bool:
        """Returns True when a lock error coincides with an external `sync.lock` holder.

        An external holder is a `packrat import` or manual `packrat sync` run,
        not this service process (which holds `sync.lock` around mirror runs)
        and not its own backfill child. Such ticks are yielded rather than
        counted as failures, so `v_service_health` keeps reporting real problems
        while the service or its child holds the lock.
        """
        text = str(exc).lower()
        if "locked" not in text and "busy" not in text:
            return False
        try:
            with self.sync_lock() as info:
                if info.acquired:
                    return False
                holder = info.holder_pid
        except (OSError, ValueError):
            return False
        if holder == os.getpid():
            return False
        child_pid = self.child.pid if self.child is not None else None
        return not (child_pid is not None and (holder is None or holder == child_pid))

    def _personal_db_path(self) -> Path | None:
        raw = getattr(self.personal_store, "db_path", None)
        return Path(raw) if raw is not None and str(raw) != ":memory:" else None

    def _main_db_path(self) -> Path | None:
        raw = getattr(self.store, "db_path", None)
        return Path(raw) if raw is not None and str(raw) != ":memory:" else None

    def _call_personal(self, call: Callable[[], Any]) -> Any:
        """Runs a `personal_store` call, tagging corruption errors with `personal_store.db_path`."""
        try:
            return call()
        except sqlite3.DatabaseError as exc:
            if is_db_corruption_error(exc):
                raise DatabaseCorruptError(
                    str(exc), db_path=self._personal_db_path()
                ) from exc
            raise

    def _probe_corrupt_db(self) -> tuple[Path | None, str | None]:
        """Probes `personal_store` then `store` with `PRAGMA quick_check(1)`."""
        for candidate in (self._personal_db_path(), self._main_db_path()):
            if candidate is None:
                continue
            err = probe_db_corruption(candidate)
            if err is not None:
                return candidate, err
        return None, None

    def _note_db_corruption(
        self,
        worker: str,
        exc: sqlite3.DatabaseError,
        report: TickReport,
        *,
        db_path: Path | None = None,
    ) -> None:
        """Records SQLite corruption on `report` so the service pauses cleanly."""
        msg = str(exc)
        if report.db_corrupt is None:
            resolved_path = db_path or (
                exc.db_path if isinstance(exc, DatabaseCorruptError) else None
            )
            if resolved_path is None:
                probed_path, _ = self._probe_corrupt_db()
                resolved_path = probed_path or self._main_db_path()
            report.db_corrupt = msg
            report.db_corrupt_path = resolved_path
            self.log(f"database corruption detected in {worker}: {msg}")
        report.errors.append(f"{worker}: {msg}")

    def _note_sqlite_error(
        self, worker: str, exc: sqlite3.OperationalError, report: TickReport
    ) -> None:
        """Records a SQLite error on `report`, or a yield when an external sync holds the lock."""
        if self._is_external_sync_lock_busy(exc):
            report.yielded.append(worker)
            self.log(f"{worker} yielded: sync.lock held by another process ({exc})")
            return
        report.errors.append(f"{worker}: {exc}")
        self.log(f"{worker} failed: {exc}")

    def _guarded(
        self, worker: str, report: TickReport, call: Callable[[], Any]
    ) -> tuple[bool, Any]:
        """Runs `call`, turning budget deferrals and API errors into report entries.

        Returns:
            `(ok, result)`, where `ok` is False when the call raised.
        """
        try:
            result = call()
        except BudgetDeferred as exc:
            self._note_deferred(worker, report, exc.detail)
            return False, None
        except GhApiError as exc:
            report.errors.append(f"{worker}: {exc}")
            self.log(f"{worker} failed: {exc}")
            return False, None
        except subprocess.TimeoutExpired as exc:
            report.errors.append(f"{worker}: {exc}")
            self.log(f"{worker} failed: {exc}")
            return False, None
        except sqlite3.DatabaseError as exc:
            if is_db_corruption_error(exc):
                self._note_db_corruption(worker, exc, report)
                return False, None
            if not isinstance(exc, sqlite3.OperationalError):
                raise
            if self._check_upgrade(report, force_db=True):
                return False, None
            self._note_sqlite_error(worker, exc, report)
            return False, None
        self._note_ok(worker)
        return True, result

    def _gate(
        self, worker: str, priority: Priority, now: float, report: TickReport
    ) -> bool:
        """Checks the budget before a low-priority worker and records a deferral."""
        if self._allows(priority, now):
            return True
        self._note_deferred(
            worker, report, f"budget below threshold for {priority.name}"
        )
        return False

    # ----- workers -------------------------------------------------------------------

    def _call_hot_refresh(
        self,
        keys: list[str],
        transport: Any | None = None,
        *,
        force_workflow_approvals: bool = False,
    ) -> list[str]:
        kwargs: dict[str, Any] = {}
        if transport is not None:
            kwargs["transport"] = transport
        if force_workflow_approvals:
            kwargs["force_workflow_approvals"] = True
        if not kwargs:
            return self.hot.refresh_hot(keys)
        try:
            return self.hot.refresh_hot(keys, **kwargs)  # type: ignore[call-arg]
        except TypeError:
            if transport is not None:
                try:
                    return self.hot.refresh_hot(keys, transport=transport)  # type: ignore[call-arg]
                except TypeError:
                    pass
            return self.hot.refresh_hot(keys)

    def _refresh_hot(
        self,
        keys: list[str],
        now: float,
        report: TickReport,
        *,
        transport: Any | None = None,
        force_workflow_approvals: bool = False,
    ) -> bool:
        # A user-token attempt that fails and is then served by the server
        # transport is not a failed tick, so its report entries are dropped.
        err_start = len(report.errors)
        def_start = len(report.deferred)
        ok, changed = self._guarded(
            "hot",
            report,
            lambda: self._call_hot_refresh(
                keys,
                transport=transport,
                force_workflow_approvals=force_workflow_approvals,
            ),
        )
        if not ok and transport is not None:
            ok, changed = self._guarded(
                "hot",
                report,
                lambda: self._call_hot_refresh(
                    keys,
                    transport=None,
                    force_workflow_approvals=force_workflow_approvals,
                ),
            )
            if ok:
                del report.errors[err_start:]
                del report.deferred[def_start:]
        if not ok:
            return False
        for key in keys:
            self._last_hot[key] = now
        report.changed.extend(k for k in changed or [] if k not in report.changed)
        return True

    def _group_user_refresh_pairs(
        self, pairs: Sequence[tuple[str, str]], requested: list[str]
    ) -> dict[str, list[str]]:
        by_owner: dict[str, list[str]] = {}
        for owner_id, key in pairs:
            owner_list = by_owner.setdefault(owner_id, [])
            if key not in owner_list:
                owner_list.append(key)
            if key not in requested:
                requested.append(key)
        return by_owner

    def _record_owner_refresh_result(
        self, owner_id: str, owner_keys: Sequence[str], ok: bool
    ) -> None:
        if ok:
            for k in owner_keys:
                self._user_request_attempts.pop((owner_id, k), None)
            return
        for k in owner_keys:
            pair = (owner_id, k)
            if pair not in self._user_requeue:
                self._user_requeue.append(pair)

    def _drain_user_requests(self, now: float, report: TickReport) -> None:
        if self.personal_store is None:
            return
        pairs = self._call_personal(self.personal_store.take_user_refresh_requests)
        if not pairs:
            return
        by_owner = self._group_user_refresh_pairs(pairs, report.requested)
        for owner_id, owner_keys in by_owner.items():
            tx = (
                self.transport_for_owner(owner_id)
                if self.transport_for_owner is not None
                else None
            )
            ok = self._refresh_hot(
                owner_keys, now, report, transport=tx, force_workflow_approvals=True
            )
            self._record_owner_refresh_result(owner_id, owner_keys, ok)

    def _drain_requests(self, now: float, report: TickReport) -> None:
        """Serves queued refresh requests; called at the start and again mid-tick.

        Failed keys are held until the end of the tick (`_requeue_failed`), so
        one bad key is retried once per tick, not by every drain.
        """
        self._drain_user_requests(now, report)
        keys = list(dict.fromkeys(self.store.take_refresh_requests()))
        if not keys:
            return
        report.requested.extend(k for k in keys if k not in report.requested)
        if self._refresh_hot(keys, now, report, force_workflow_approvals=True):
            for key in keys:
                self._request_attempts.pop(key, None)
        else:
            self._requeue.extend(k for k in keys if k not in self._requeue)

    def _requeue_user_failed(self, now: float) -> None:
        personal_store = self.personal_store
        if personal_store is None or not self._user_requeue:
            self._user_requeue = []
            return
        keep: list[tuple[str, str]] = []
        for pair in self._user_requeue:
            attempts = self._user_request_attempts.get(pair, 0) + 1
            if attempts >= MAX_REFRESH_ATTEMPTS:
                self._user_request_attempts.pop(pair, None)
                self.log(
                    f"user refresh of {pair[1]} ({pair[0]}) dropped after {attempts} attempts"
                )
                continue
            self._user_request_attempts[pair] = attempts
            keep.append(pair)
        self._user_requeue = []
        if keep:
            self._call_personal(
                lambda: personal_store.requeue_user_refresh_requests(keep, now)
            )

    def _requeue_failed(self, now: float) -> None:
        """Re-queues this tick's failed refresh requests, dropping repeat failures."""
        self._requeue_user_failed(now)
        keep: list[str] = []
        for key in self._requeue:
            attempts = self._request_attempts.get(key, 0) + 1
            if attempts >= MAX_REFRESH_ATTEMPTS:
                self._request_attempts.pop(key, None)
                self.log(f"refresh of {key} dropped after {attempts} failed attempts")
                continue
            self._request_attempts[key] = attempts
            keep.append(key)
        self._requeue = []
        if keep:
            self.store.request_refresh(keep, now)

    def _call_poll_repo_events(self, now: float) -> DirtySignals:
        """Polls repository events, passing `personal_store` to pollers that accept it.

        The personal store's leases let the poller mark an item hot when only a
        remote user watches it. Pollers with the older one-argument signature
        are called without it.
        """
        poll = self.signals.poll_repo_events
        if self.personal_store is not None and _accepts_keyword(poll, "personal_store"):
            return poll(now, personal_store=self.personal_store)
        return poll(now)

    def _poll_signals(self, now: float, dirty: _Dirty, report: TickReport) -> None:
        if now < self._next_signals:
            return
        report.signals_polled = True
        poll_user_fn = getattr(self.signals, "poll_user_notifications", None)
        if self.personal_store is not None and poll_user_fn is not None:
            ok, found = self._guarded(
                "signals",
                report,
                lambda: poll_user_fn(
                    self.personal_store, self.transport_for_owner, now
                ),
            )
        else:
            ok, found = self._guarded(
                "signals", report, lambda: self.signals.poll_notifications(now)
            )
        if ok:
            dirty.add(found)
        ok, found = self._guarded(
            "events", report, lambda: self._call_poll_repo_events(now)
        )
        if ok:
            dirty.add(found)
        interval = getattr(self.signals, "poll_interval_s", SIGNALS_INTERVAL_S)
        self._next_signals = now + max(SIGNALS_INTERVAL_S, int(interval or 0))

    def _poll_checks(
        self,
        leases: dict[str, WatchLease],
        now: float,
        dirty: _Dirty,
        report: TickReport,
    ) -> None:
        due = sorted(
            (
                lease
                for key, lease in leases.items()
                if now - self._last_checks.get(key, float("-inf")) >= _freshness(lease)
            ),
            key=lambda lease: self._last_checks.get(lease.item_key, float("-inf")),
        )[:MAX_CHECK_LEASES_PER_TICK]
        if not due:
            return
        report.checks_polled = len(due)
        ok, found = self._guarded(
            "checks", report, lambda: self.signals.poll_check_runs(due, now)
        )
        if ok:
            for lease in due:
                self._last_checks[lease.item_key] = now
            dirty.add(found)

    def _sweep_due(self, leases: dict[str, WatchLease], now: float) -> list[str]:
        """Returns leased keys whose last hot refresh is older than their sweep interval.

        Filters against in-memory `self._last_hot` first before querying stored
        `live_fetched_at`, caching any fresher database timestamps back into
        `self._last_hot` so idle ticks avoid repeated SQLite lookups (PR-H8).
        """
        if not leases:
            return []
        never = float("-inf")
        candidates = {
            key: lease
            for key, lease in leases.items()
            if now - self._last_hot.get(key, never)
            >= max(_freshness(lease), LEASE_SWEEP_FLOOR_S)
        }
        if not candidates:
            return []
        fetched = self.store.get_live_fetched_at(candidates)
        due: list[str] = []
        for key, lease in candidates.items():
            db_ts = fetched.get(key, never)
            if db_ts > self._last_hot.get(key, never):
                self._last_hot[key] = db_ts
            if now - self._last_hot.get(key, never) >= max(
                _freshness(lease), LEASE_SWEEP_FLOOR_S
            ):
                due.append(key)
        return due

    def _run_hot(
        self,
        leases: dict[str, WatchLease],
        now: float,
        dirty: _Dirty,
        report: TickReport,
    ) -> None:
        done = set(report.requested)
        signalled = sorted(dirty.hot - done)
        swept = [
            k
            for k in self._sweep_due(leases, now)
            if k not in done and k not in dirty.hot
        ]
        keys = signalled + swept
        if not keys:
            return
        report.hot_keys = keys
        report.swept = swept
        self._refresh_hot(keys, now, report)

    def _run_viewer(self, now: float, dirty: _Dirty, report: TickReport) -> None:
        if not (dirty.viewer or now >= self._next_viewer):
            return
        if not self._gate("viewer", Priority.VIEWER, now, report):
            return
        sync_all_fn = getattr(self.viewer, "sync_all_users", None)
        if self.personal_store is not None and sync_all_fn is not None:
            ok, _ = self._guarded(
                "viewer",
                report,
                lambda: sync_all_fn(
                    self.personal_store, self.transport_for_owner, now=now
                ),
            )
        else:
            ok, _ = self._guarded("viewer", report, self.viewer.refresh_viewer)
        report.viewer_ran = ok
        self._next_viewer = now + VIEWER_INTERVAL_S

    def _is_disk_high_water(self) -> bool:
        if self.server_config is None:
            return False
        db_path = getattr(self.store, "db_path", None)
        if db_path is None or str(db_path) == ":memory:":
            return False
        _, used_pct = disk_usage_stats(Path(db_path))
        return used_pct >= float(self.server_config.disk_high_water_pct)

    def _filter_git_targets_for_disk(
        self, targets: list[int], report: TickReport
    ) -> list[int]:
        if not self._is_disk_high_water():
            return targets
        git_root = getattr(self.store, "git_root", None)
        get_by_id = getattr(self.store, "get_repo_by_id", None)
        if git_root is None or get_by_id is None:
            return targets
        allowed: list[int] = []
        skipped_cold = False
        for rid in targets:
            repo = get_by_id(rid)
            if repo is None:
                continue
            if git_dir(git_root, repo.owner, repo.name).is_dir():
                allowed.append(rid)
            else:
                skipped_cold = True
        if skipped_cold:
            self._note_deferred(
                "git_clone", report, "disk usage above disk_high_water_pct"
            )
        return allowed

    def _run_timeline(self, now: float, report: TickReport) -> None:
        """Refreshes `items`-repo timelines every `VIEWER_INTERVAL_S` at `VIEWER` priority.

        Like the hot and viewer workers, it writes without `sync.lock`; each
        batch is a short transaction.
        """
        timeline = self.timeline
        if timeline is None or now < self._next_timeline:
            return
        if not self._gate("timeline", Priority.VIEWER, now, report):
            return
        ok, _ = self._guarded("timeline", report, timeline.sync_items_timelines)
        report.timeline_ran = ok
        self._next_timeline = now + VIEWER_INTERVAL_S

    def _run_git_poll(self, now: float, dirty: _Dirty, report: TickReport) -> None:
        """Polls due managed git remotes and fetches queued repos within a 30 s tick budget."""
        self._pending_git |= dirty.git_repos
        managed_git = self.managed_git
        if managed_git is None:
            return
        ok, polled = self._guarded(
            "git",
            report,
            lambda: managed_git.poll_remotes(now, budget_s=GIT_POLL_TICK_BUDGET_S),
        )
        if not ok:
            return
        polled_list = list(polled or [])
        report.git_polled = len(polled_list)
        for res in polled_list:
            if not res.error and not res.timed_out and res.new_tip != res.old_tip:
                self._pending_git.add(res.repo_id)
        spent = sum(max(0.0, res.duration_s) for res in polled_list)
        remaining = GIT_POLL_TICK_BUDGET_S - spent
        if not self._pending_git or remaining <= 0:
            return
        targets = self._filter_git_targets_for_disk(sorted(self._pending_git), report)
        if not targets:
            return
        ok, fetched = self._guarded(
            "git",
            report,
            lambda: managed_git.fetch(targets, budget_s=remaining),
        )
        if not ok:
            return
        fetched_list = list(fetched or [])
        report.git_fetched = len(fetched_list)
        self._apply_fetch_results(fetched_list)

    def _apply_fetch_results(self, fetched: Sequence[GitResult]) -> None:
        """Updates `_pending_git` and `_pending_index` from `fetch()` outcomes."""
        for res in fetched:
            if not res.timed_out and not res.error:
                self._pending_git.discard(res.repo_id)
            if res.timed_out or (not res.error and res.new_tip != res.old_tip):
                self._pending_index.add(res.repo_id)

    def _mirror_due(self, now: float) -> bool:
        if not self._pending_mirror:
            return False
        return (
            self._last_mirror is None
            or now - self._last_mirror >= MIRROR_MIN_INTERVAL_S
        )

    def _vector_watermark(self) -> Any:
        """Returns the store's vector cache watermark, or None when it has none."""
        reader = getattr(self.store, "vector_cache_watermark", None)
        if reader is None:
            return None
        try:
            return reader()
        except sqlite3.OperationalError:
            return None

    def _maybe_rebuild_mmap(self, now: float) -> None:
        """Rebuilds the vector cache when a mirror run left it stale and a rebuild is due.

        Rebuilds are at least `MMAP_REBUILD_MIN_INTERVAL_S` apart. A stale
        cache inside that window is rebuilt by a later tick.
        """
        if not self._mmap_stale or now < self._next_mmap_rebuild:
            return
        self._mmap_stale = False
        self._next_mmap_rebuild = now + MMAP_REBUILD_MIN_INTERVAL_S
        self._rebuild_mmap_fn(self.store)

    def _rebuild_mmap_at_startup(self) -> None:
        """Rebuilds a missing or stale vector cache once, when a mirror repository exists.

        `_rebuild_mmap_fn` returns early for a cache that already matches the
        database, so a current cache costs one watermark query.
        """
        list_repos = getattr(self.store, "list_repos", None)
        if list_repos is None:
            return
        with contextlib.suppress(sqlite3.OperationalError):
            if list_repos("mirror"):
                self._rebuild_mmap_fn(self.store)

    def _run_mirror(self, now: float, dirty: _Dirty, report: TickReport) -> None:
        """Runs a due mirror sync, then rebuilds the vector cache when it is stale and due."""
        self._sync_pending_mirrors(now, dirty, report)
        self._maybe_rebuild_mmap(now)

    def _sync_pending_mirrors(
        self, now: float, dirty: _Dirty, report: TickReport
    ) -> None:
        self._pending_mirror |= dirty.mirror_repos
        if not self._mirror_due(now) or not self._gate(
            "mirror", Priority.MIRROR, now, report
        ):
            return
        repos = sorted(self._pending_mirror)
        watermark_before = self._vector_watermark()
        with self.sync_lock() as lock:
            if not lock.acquired:
                report.mirror_skipped_locked = True
                return
            ok, _ = self._guarded(
                "mirror", report, lambda: self.mirror.sync_mirror(repos)
            )
        self._last_mirror = now
        if ok:
            self._pending_mirror.difference_update(repos)
            report.mirror_ran = True
        # A failed run can still have written chunks or embeddings.
        if self._vector_watermark() != watermark_before:
            self._mmap_stale = True

    # ----- backfill and scoped child -------------------------------------------------

    def _drain_pending_deletes(self, report: TickReport) -> None:
        pending_fn = getattr(self.store, "pending_delete_repo_ids", None)
        if pending_fn is None:
            return
        current_token = _store_db_token(self.store)
        if (
            not self._has_known_pending_deletes
            and current_token is not None
            and current_token == self._pending_delete_checked_token
        ):
            return
        pending_ids = pending_fn()
        if not pending_ids:
            self._has_known_pending_deletes = False
            self._pending_delete_checked_token = current_token
            return
        self._has_known_pending_deletes = True
        with self.sync_lock() as lock:
            if not lock.acquired:
                return
            for rid in sorted(pending_ids):
                self._execute_pending_delete(rid, report)
            self._rebuild_mmap_fn(self.store)
        # Read the token before the query, so a marker written in between is
        # seen as a change by the next tick instead of being masked.
        post_token = _store_db_token(self.store)
        remaining = pending_fn()
        self._has_known_pending_deletes = bool(remaining)
        if not remaining:
            self._pending_delete_checked_token = post_token

    def _execute_pending_delete(self, repo_id: int, report: TickReport) -> None:
        """Removes one repository queued for deletion: its managed clone, then its rows.

        Only the `repos.sqlite` writes hold `repo_write_lock`. Removing the
        clone can wait on a git lock held by a child process, and HTTP writers
        must not wait behind that.
        """
        get_by_id = getattr(self.store, "get_repo_by_id", None)
        remove_repo_fn = getattr(self.store, "remove_repo", None)
        if get_by_id is None or remove_repo_fn is None:
            return
        repo = get_by_id(repo_id, include_pending_delete=True)
        if repo is None:
            clear_fn = getattr(self.store, "clear_repo_pending_delete", None)
            if clear_fn is not None:
                with self._write_guard():
                    clear_fn(repo_id)
            return
        try:
            if self._remove_git_fn is not None:
                self._remove_git_fn(repo)
            else:
                git_root = getattr(self.store, "git_root", None)
                if git_root is not None and repo.git_source == "managed":
                    remove_git(git_root, repo, blocking_lock=True)
            with self._write_guard():
                remove_repo_fn(repo.full_name)
            self._pending_mirror.discard(repo_id)
            self._pending_git.discard(repo_id)
            self._pending_index.discard(repo_id)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            report.errors.append(f"delete:{repo.full_name}: {exc}")
            self.log(f"pending delete failed for {repo.full_name}: {exc}")

    def _reap_child(self, report: TickReport, now: float | None = None) -> None:
        if self.child is None:
            return
        code = self.child.poll()
        if code is None:
            return
        moment = self.clock() if now is None else now
        kind = self._child_kind or "backfill"
        report.child_exit = code
        self.log(f"{kind} child {self.child.pid} exited with {code}")
        if kind == "scoped":
            self._handle_scoped_child_exit(code, moment)
        elif code == 0:
            self._rebuild_mmap_fn(self.store)
        self.child = None
        self._child_kind = None
        self._scoped_repo_ids = []

    def _handle_scoped_child_exit(self, code: int, now: float) -> None:
        if code == 0:
            for repo_id in self._scoped_repo_ids:
                self._scoped_backoff_until.pop(repo_id, None)
            self._rebuild_mmap_fn(self.store)
            return
        until = now + SCOPED_CHILD_BACKOFF_S
        for repo_id in self._scoped_repo_ids:
            self._scoped_backoff_until[repo_id] = until
            self._pending_index.add(repo_id)

    def _ready_scoped_repo_ids(self, now: float) -> list[int]:
        return sorted(
            rid
            for rid in self._pending_index
            if self._scoped_backoff_until.get(rid, 0.0) <= now
        )

    def _maybe_spawn_scoped_child(self, now: float, report: TickReport) -> bool:
        if self.scoped_child_argv is None or not self._pending_index:
            return False
        ready_ids = self._ready_scoped_repo_ids(now)
        if not ready_ids:
            return False
        argv = list(self.scoped_child_argv(ready_ids))
        self._pending_index.difference_update(ready_ids)
        if not argv:
            return False
        try:
            self.child = self.spawn(argv)
        except OSError as exc:
            until = now + SCOPED_CHILD_BACKOFF_S
            for repo_id in ready_ids:
                self._scoped_backoff_until[repo_id] = until
                self._pending_index.add(repo_id)
            report.errors.append(f"scoped: {exc}")
            self.log(f"scoped spawn failed: {exc}")
            return True
        self._child_kind = "scoped"
        self._scoped_repo_ids = ready_ids
        report.scoped_child_spawned = True
        self.log(f"scoped child {self.child.pid} started")
        return True

    def _maybe_spawn_child(self, now: float, report: TickReport) -> None:
        if self.child is not None:
            return
        if self._maybe_spawn_scoped_child(now, report):
            return
        if self.child_argv is None or now < self._next_child:
            return
        if self._is_disk_high_water():
            self._note_deferred(
                "backfill", report, "disk usage above disk_high_water_pct"
            )
            self._next_child = now + BACKFILL_INTERVAL_S
            return
        list_repos = getattr(self.store, "list_repos", None)
        if list_repos is not None and not list_repos("mirror"):
            self._next_child = now + BACKFILL_INTERVAL_S
            return
        if not self._gate("backfill", Priority.BACKFILL, now, report):
            return
        try:
            self.child = self.spawn(self.child_argv)
        except OSError as exc:
            report.errors.append(f"backfill: {exc}")
            self.log(f"backfill spawn failed: {exc}")
        else:
            self._child_kind = "backfill"
            self._scoped_repo_ids = []
            report.child_spawned = True
            self.log(f"backfill child {self.child.pid} started")
        self._next_child = now + BACKFILL_INTERVAL_S

    def stop_child(self) -> None:
        """Terminates the backfill or scoped child's process group, if one is running."""
        if self.child is not None and self.child.poll() is None:
            self.child.terminate_group()
        self.child = None
        self._child_kind = None
        self._scoped_repo_ids = []

    # ----- housekeeping and the loop -------------------------------------------------

    def _upgrade_drift_reason(self, *, force_db: bool) -> str | None:
        """Returns a human-readable upgrade reason if schema, views, or scripts drifted."""
        current_sha = compute_scripts_sha256()
        if current_sha != self._startup_scripts_sha:
            return f"scripts sha changed {self._startup_scripts_sha[:12]} -> {current_sha[:12]}"
        if not self._has_version_reader:
            return None
        current_token = _store_db_token(self.store)
        if (
            not force_db
            and current_token is not None
            and current_token == self._last_db_token
        ):
            return None
        versions = _read_store_versions(self.store)
        if versions is None:
            return None
        schema_ver, views_ver = versions
        if schema_ver != self._startup_schema_version:
            return (
                f"schema version changed {self._startup_schema_version} -> {schema_ver}"
            )
        if views_ver != self._startup_views_version:
            return f"views version changed {self._startup_views_version} -> {views_ver}"
        # The versions were read after `current_token`, so the database is
        # known good as of that token. `_write_store_heartbeat` advances it
        # only while nothing else has written since.
        self._last_db_token = current_token
        return None

    def _check_upgrade(self, report: TickReport, *, force_db: bool = False) -> bool:
        """Checks for schema, views, or code drift and flags `report.upgrade_detected`."""
        if report.upgrade_detected:
            return True
        reason = self._upgrade_drift_reason(force_db=force_db)
        if reason is None:
            return False
        report.upgrade_detected = True
        self.log(f"upgrade detected ({reason}); exiting for restart")
        return True

    def _write_store_heartbeat(self, beat_at: float) -> None:
        """Persists the heartbeat, falling back for 3-arg test doubles.

        `_last_db_token` and `_pending_delete_checked_token` let idle ticks
        skip the version and pending-delete queries while the database is
        unchanged. The heartbeat is itself a change, so both tokens move past
        it, but only when the database still matched `_last_db_token` just
        before the write. Otherwise another writer got in since the last
        check (such as `DELETE /api/v1/repos` queuing a repository mid-tick),
        and moving the tokens would hide that write from the next tick.

        The whole section holds `repo_write_lock`, so an in-process HTTP write
        cannot land between reading the tokens and writing the heartbeat.
        """
        with self._write_guard():
            prev_token = self._last_db_token
            before_token = _store_db_token(self.store)
            try:
                self.store.write_heartbeat(
                    os.getpid(),
                    self._version_string,
                    beat_at,
                    last_ok_at=self._last_ok_at,
                    consecutive_failed_ticks=self._consecutive_failed_ticks,
                )
            except TypeError:
                self.store.write_heartbeat(os.getpid(), self._version_string, beat_at)
            after_token = _store_db_token(self.store)
        if before_token != prev_token:
            return
        self._last_db_token = after_token
        if (
            not self._has_known_pending_deletes
            and self._pending_delete_checked_token == prev_token
        ):
            self._pending_delete_checked_token = after_token

    def _beat(self, now: float, report: TickReport | None = None) -> None:
        """Writes the heartbeat stamped with the later of `now` and the clock."""
        beat_at = max(now, self.clock())
        try:
            self._write_store_heartbeat(beat_at)
        except sqlite3.DatabaseError as exc:
            if is_db_corruption_error(exc):
                if report is not None:
                    self._note_db_corruption(
                        "heartbeat", exc, report, db_path=self._main_db_path()
                    )
                    return
                raise DatabaseCorruptError(
                    str(exc), db_path=self._main_db_path()
                ) from exc
            if not isinstance(exc, sqlite3.OperationalError):
                raise
            if report is not None:
                report.errors.append(f"heartbeat: {exc}")
            self.log(f"heartbeat failed: {exc}")

    def _run_wal_checkpoint(self, report: TickReport) -> None:
        """Runs `PRAGMA wal_checkpoint(TRUNCATE)` when supported by `self.store`."""
        checkpoint = getattr(self.store, "wal_checkpoint_truncate", None)
        if checkpoint is None:
            return
        result = checkpoint()
        if isinstance(result, tuple) and len(result) == 3:
            triple = (int(result[0]), int(result[1]), int(result[2]))
            report.wal_checkpoint = triple
            self.log(
                f"wal_checkpoint(TRUNCATE): busy={triple[0]} log={triple[1]} checkpointed={triple[2]}"
            )

    def _update_watch_expiry_cache(self, active: Sequence[WatchLease]) -> None:
        """Updates the earliest seen `lease_expires_at` across active watches."""
        earliest = _earliest_lease_expiry(active)
        if earliest is not None and (
            self._next_watch_expiry is None or earliest < self._next_watch_expiry
        ):
            self._next_watch_expiry = earliest

    def _should_prune_watches(self, now: float) -> bool:
        """Returns True when a cached lease has expired or hourly prune is due."""
        if now >= self._next_prune:
            return True
        return (
            self._next_watch_expiry is not None
            and self._next_watch_expiry <= iso_at(now)
        )

    def _maybe_run_deferred_wal_checkpoint(self, report: TickReport) -> None:
        """Runs a due WAL truncate checkpoint when no child is running (before spawning another)."""
        if not self._wal_checkpoint_due or self.child is not None:
            return
        try:
            self._run_wal_checkpoint(report)
            self._wal_checkpoint_due = False
        except sqlite3.DatabaseError as exc:
            if is_db_corruption_error(exc):
                self._note_db_corruption(
                    "housekeeping", exc, report, db_path=self._main_db_path()
                )
                return
            if not isinstance(exc, sqlite3.OperationalError):
                raise
            if self._check_upgrade(report, force_db=True):
                return
            self._note_sqlite_error("housekeeping", exc, report)

    def _reconcile_one_slug(self, slug: str, repo: Any, known_before: set[str]) -> None:
        """Rewrites or deletes the `personal.sqlite` rows stored under `slug`.

        Args:
            slug: Lowercase `owner/name` found in `personal.sqlite`.
            repo: The repository `slug` resolves to (aliases included), or None.
            known_before: Lowercase canonical names seen by the previous pass.
        """
        personal = self.personal_store
        if repo is None:
            if slug in known_before:
                self._call_personal(lambda: personal.delete_repo_rows(slug))
                self.log(f"personal rows of removed repository {slug} deleted")
            return
        if repo.full_name.lower() != slug:
            self._call_personal(
                lambda: personal.rewrite_repo_full_name(slug, repo.full_name)
            )
            self.log(f"personal rows of {slug} renamed to {repo.full_name}")

    def _reconcile_personal_slugs(self, now: float) -> None:
        """Aligns repository names in `personal.sqlite` with `repos.sqlite`.

        The store rewrites or deletes the personal rows right after it renames
        or removes a repository, but the two databases commit separately. A
        crash between the commits, or a `packrat repo rename` or `repo remove`
        run on the host without the personal database, leaves personal rows
        under a name `repos.sqlite` no longer uses. This hourly pass repairs
        both cases:

        - A name that resolves through `repo_aliases` to a repository with a
          different name is rewritten to the canonical name.
        - A name that resolves to nothing is deleted only when the previous
          pass saw that repository. A name this process has never seen is left
          alone: after `repos.sqlite` is restored from a snapshot the missing
          `items` repositories are registered again on demand, and their
          personal rows must survive until then.

        Names that differ only by letter case are left as they are; lookups
        compare them case-insensitively.
        """
        personal = self.personal_store
        refs_fn = getattr(personal, "referenced_repo_names", None)
        get_repo = getattr(self.store, "get_repo", None)
        list_repos = getattr(self.store, "list_repos", None)
        if refs_fn is None or get_repo is None or list_repos is None:
            return
        cutoff_iso = iso_at(now - PERSONAL_SLUG_LOOKBACK_S)
        with self._write_guard():
            slugs = self._call_personal(
                lambda: refs_fn(cutoff_iso, now_iso=iso_at(now))
            )
            for slug in sorted(slugs):
                self._reconcile_one_slug(
                    slug,
                    get_repo(slug, include_pending_delete=True),
                    self._known_repo_slugs,
                )
            self._known_repo_slugs = {
                repo.full_name.lower()
                for repo in list_repos(include_pending_delete=True)
            }

    def _prune_and_checkpoint(
        self,
        now: float,
        active: Sequence[WatchLease],
        report: TickReport,
        *,
        prune_due: bool,
    ) -> None:
        """Drops expired leases, runs the hourly prune and reconcile, and truncates the WAL."""
        if self._should_prune_watches(now):
            self.store.prune_expired_watches(now)
            personal_store = self.personal_store
            if personal_store is not None:
                self._call_personal(lambda: personal_store.prune_expired_watches(now))
            self._next_watch_expiry = _earliest_lease_expiry(active)
        if prune_due:
            self.store.prune(now)
            report.pruned = True
            self._next_prune = now + PRUNE_INTERVAL_S
            self._wal_checkpoint_due = True
            self._reconcile_personal_slugs(now)
        if self._wal_checkpoint_due and self.child is None:
            self._run_wal_checkpoint(report)
            self._wal_checkpoint_due = False

    def _housekeeping(
        self, now: float, active: Sequence[WatchLease], report: TickReport
    ) -> None:
        if report.db_corrupt is not None:
            return
        prune_due = now >= self._next_prune
        if self._check_upgrade(report, force_db=prune_due):
            return
        try:
            self._prune_and_checkpoint(now, active, report, prune_due=prune_due)
        except sqlite3.DatabaseError as exc:
            if is_db_corruption_error(exc):
                self._note_db_corruption("housekeeping", exc, report)
                return
            if not isinstance(exc, sqlite3.OperationalError):
                raise
            if self._check_upgrade(report, force_db=True):
                return
            self._note_sqlite_error("housekeeping", exc, report)
        if report.errors:
            self._consecutive_failed_ticks += 1
        elif not report.yielded:
            self._consecutive_failed_ticks = 0
            self._last_ok_at = iso_at(now)
        self._beat(now, report)

    def run_once(self, now: float | None = None) -> TickReport:
        """Runs one scheduler tick and reports what it did.

        Order: reap the child, drain refresh requests, poll signals and due
        check runs, refresh dirty and sweep-due leased items, then the viewer,
        `items` timelines, mirror, any deferred WAL truncate checkpoint, and
        backfill child when due, and finally housekeeping (upgrade check,
        pruning, WAL truncate, and heartbeat).
        """
        moment = self.clock() if now is None else now
        report = TickReport(at=moment)
        self._reap_child(report, moment)
        active: list[WatchLease] = []
        try:
            self._drain_pending_deletes(report)
            self._drain_requests(moment, report)
            active = list(self.store.active_watches(moment))
            personal_store = self.personal_store
            if personal_store is not None:
                active.extend(
                    self._call_personal(lambda: personal_store.active_watches(moment))
                )
            self._update_watch_expiry_cache(active)
            leases = _leases_by_key(active)
            dirty = _Dirty()
            self._poll_signals(moment, dirty, report)
            self._poll_checks(leases, moment, dirty, report)
            if report.signals_polled or report.checks_polled:
                self._drain_requests(moment, report)
            self._run_hot(leases, moment, dirty, report)
            self._run_viewer(moment, dirty, report)
            self._run_timeline(moment, report)
            if report.viewer_ran or report.timeline_ran:
                self._drain_requests(moment, report)
            self._run_git_poll(moment, dirty, report)
            self._run_mirror(moment, dirty, report)
            if report.mirror_ran:
                self._drain_requests(moment, report)
            self._requeue_failed(moment)
        except sqlite3.DatabaseError as exc:
            if is_db_corruption_error(exc):
                self._note_db_corruption("sqlite", exc, report)
            elif isinstance(exc, sqlite3.OperationalError):
                if not self._check_upgrade(report, force_db=True):
                    self._note_sqlite_error("sqlite", exc, report)
            else:
                raise
        except ValueError as exc:
            corrupt_path, probe_err = self._probe_corrupt_db()
            if probe_err is None:
                raise
            self._note_db_corruption(
                "sqlite",
                DatabaseCorruptError(f"{exc} ({probe_err})", db_path=corrupt_path),
                report,
                db_path=corrupt_path,
            )
        if report.db_corrupt is None:
            self._maybe_run_deferred_wal_checkpoint(report)
        if report.db_corrupt is None:
            self._maybe_spawn_child(moment, report)
            self._housekeeping(moment, active, report)
        return report

    def run(self, stop: threading.Event, *, install_signals: bool = True) -> int:
        """Ticks until `stop` is set or an upgrade is detected, then stops the child and returns 0.

        When called from the main thread with `install_signals=True`, SIGTERM
        and SIGINT set `stop`, so the current tick finishes before the service
        exits.

        Raises:
            DatabaseCorruptError: When SQLite reports database corruption so the
                caller can close the database and pause instead of crash-looping.
        """
        restore = install_stop_handlers(stop) if install_signals else (lambda: None)
        try:
            if self._upgrade_drift_reason(force_db=True) is None:
                self._beat(self.clock())
                self._rebuild_mmap_at_startup()
            while not stop.is_set():
                report = self.run_once()
                if report.db_corrupt is not None:
                    raise DatabaseCorruptError(
                        report.db_corrupt, db_path=report.db_corrupt_path
                    )
                if report.upgrade_detected:
                    break
                stop.wait(self.tick_s)
        finally:
            self.stop_child()
            restore()
        return 0


def install_stop_handlers(stop: threading.Event) -> Callable[[], None]:
    """Makes SIGTERM and SIGINT set `stop`; returns a function restoring the old handlers.

    Does nothing (and returns a no-op) outside the main thread, where Python
    does not allow installing signal handlers.
    """
    if threading.current_thread() is not threading.main_thread():
        return lambda: None

    def _handler(_signum: int, _frame: Any) -> None:
        stop.set()

    previous = {
        sig: signal.signal(sig, _handler) for sig in (signal.SIGTERM, signal.SIGINT)
    }

    def _restore() -> None:
        for sig, handler in previous.items():
            signal.signal(sig, handler)

    return _restore
