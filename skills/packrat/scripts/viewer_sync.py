"""The packrat service's `viewer` worker: the viewer's own PRs, review requests, and issues.

`ViewerSync` runs five GitHub searches and records their members in the
`viewer_sets` table:

- `authored`: PRs the viewer wrote (open, merged, or closed), updated within
  the lookback window, so recently merged PRs stay on the board.
- `authored_open`: open PRs the viewer wrote, drafts included, of any age.
- `review_requested`: open PRs that request the viewer's review. No lookback
  applies, because a pending request stays actionable however old the PR is.
- `reviewed`: open PRs that the viewer has reviewed (excluding the viewer's own
  PRs), so active review turns stay tracked while the PR remains open.
- `issues`: issues (open or closed) that involve the viewer, updated within
  the lookback window.

PR search results carry only node ids, keys, and state. Full PR fields come
from the injected `HotRefresh`, so the PR field list lives in one place
(`hot_sync`). Issue fields and their latest comments are stored in `issues`
and `comments`. Repositories that are not yet registered are created in
`items` mode. The viewer's open PRs get a service-owned lease so the service's
lease sweep keeps them fresh. The viewer's login is saved in `service_state`
(`viewer_login`).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from db_store import PackratStore
from gh_transport import BudgetDeferred, GhApiError
from hot_sync import item_comments_from_graphql
from models import (
    IssueRecord,
    ItemCommentRecord,
    PendingDeleteError,
    RepoConfig,
    format_item_key,
)
from rate_budget import Priority

LOGGER = logging.getLogger(__name__)

WORKER_NAME = "viewer"
"""Worker name recorded in `api_calls`."""

SEARCH_PAGE_SIZE = 20
"""Search page size; `first: 50` returned HTTP 502 in earlier GitHub GraphQL tests."""

MIN_PAGE_SIZE = 5
"""Smallest page size tried after halving on server errors."""

PAGE_RECOVERY_COOLDOWN = 1
"""Clean search pages required after a 5xx step-down before doubling `_page_size`."""

MAX_SEARCH_PAGES = 25
"""Upper bound on search pages per refresh."""

VIEWER_LOGIN_STATE_KEY = "viewer_login"
"""`service_state` key holding the authenticated user's login (`v_service_health.viewer_login`)."""

VIEWER_CONSUMER = "packrat-viewer"
"""`watches.consumer` of the service-owned leases on the viewer's PRs."""

VIEWER_CONSUMER_ID = "viewer"
"""`watches.consumer_id` of the service-owned leases on the viewer's PRs."""

VIEWER_FRESHNESS_S = 600
"""Freshness requested by the viewer's leases, in seconds."""

VIEWER_LEASE_TTL_S = 1800
"""Lease lifetime in seconds: two 15-minute viewer intervals, so one missed run keeps it."""

SET_AUTHORED = "authored"
SET_AUTHORED_OPEN = "authored_open"
SET_REVIEW_REQUESTED = "review_requested"
SET_REVIEWED = "reviewed"
SET_ISSUES = "issues"

_ALIAS_TO_SET: dict[str, str] = {
    "authored": SET_AUTHORED,
    "authoredOpen": SET_AUTHORED_OPEN,
    "reviewRequested": SET_REVIEW_REQUESTED,
    "reviewed": SET_REVIEWED,
    "issues": SET_ISSUES,
}
"""Maps each search alias in `SEARCH_QUERY` to its `viewer_sets.set_name`."""

_ALIAS_VARIABLES: dict[str, tuple[str, str, str]] = {
    "authored": ("authored", "afterAuthored", "withAuthored"),
    "authoredOpen": ("authoredOpen", "afterAuthoredOpen", "withAuthoredOpen"),
    "reviewRequested": ("reviewReq", "afterReview", "withReview"),
    "reviewed": ("reviewed", "afterReviewed", "withReviewed"),
    "issues": ("issues", "afterIssues", "withIssues"),
}
"""Per alias: the query-string, cursor, and include-flag variable names."""

SEARCH_QUERY = """
query PackratViewerSearch(
  $authored: String!, $authoredOpen: String!, $reviewReq: String!, $reviewed: String!, $issues: String!, $first: Int!,
  $afterAuthored: String, $afterAuthoredOpen: String, $afterReview: String, $afterReviewed: String, $afterIssues: String,
  $withAuthored: Boolean!, $withAuthoredOpen: Boolean!, $withReview: Boolean!, $withReviewed: Boolean!, $withIssues: Boolean!
) {
  rateLimit { cost remaining limit resetAt }
  viewer { login }
  authored: search(type: ISSUE, query: $authored, first: $first, after: $afterAuthored)
    @include(if: $withAuthored) {
    pageInfo { hasNextPage endCursor }
    nodes { ...PrKey }
  }
  authoredOpen: search(type: ISSUE, query: $authoredOpen, first: $first, after: $afterAuthoredOpen)
    @include(if: $withAuthoredOpen) {
    pageInfo { hasNextPage endCursor }
    nodes { ...PrKey }
  }
  reviewRequested: search(type: ISSUE, query: $reviewReq, first: $first, after: $afterReview)
    @include(if: $withReview) {
    pageInfo { hasNextPage endCursor }
    nodes { ...PrKey }
  }
  reviewed: search(type: ISSUE, query: $reviewed, first: $first, after: $afterReviewed)
    @include(if: $withReviewed) {
    pageInfo { hasNextPage endCursor }
    nodes { ...PrKey }
  }
  issues: search(type: ISSUE, query: $issues, first: $first, after: $afterIssues)
    @include(if: $withIssues) {
    pageInfo { hasNextPage endCursor }
    nodes { ...IssueFields }
  }
}
fragment PrKey on PullRequest {
  id number state repository { nameWithOwner isPrivate }
}
fragment IssueFields on Issue {
  id number title body state url createdAt updatedAt closedAt
  repository { nameWithOwner isPrivate }
  author { login }
  authorAssociation
  labels(first: 20) { nodes { name } }
  assignees(first: 10) { nodes { login } }
  comments(last: 10) { nodes { id createdAt body author { login __typename } } }
}
"""
"""Paged search over authored PRs, review requests, and issues.

The issue fragment selects every `IssueRecord` field, so an issue in a
`mirror` repository is refreshed rather than overwritten with blanks.
"""


class HotRefresh(Protocol):
    """Refreshes full PR fields by item key (satisfied by `hot_sync.HotRefresher`)."""

    def refresh_hot(self, keys: Sequence[str]) -> list[str]:
        """Refreshes the PRs and returns the item keys whose stored data changed."""
        ...


class GraphqlTransport(Protocol):
    """The part of `gh_transport.GhTransport` this worker uses."""

    def graphql(
        self,
        query: str,
        variables: Mapping[str, Any],
        *,
        worker: str,
        priority: Priority,
    ) -> dict[str, Any]:
        """Runs one budgeted GraphQL query and returns the decoded payload."""
        ...


@dataclass
class _SearchResult:
    """Raw search nodes and paging state per alias."""

    nodes: dict[str, list[dict[str, Any]]] = field(
        default_factory=lambda: {alias: [] for alias in _ALIAS_TO_SET}
    )
    cursors: dict[str, str | None] = field(
        default_factory=lambda: dict.fromkeys(_ALIAS_TO_SET)
    )
    active: dict[str, bool] = field(
        default_factory=lambda: dict.fromkeys(_ALIAS_TO_SET, True)
    )
    viewer_login: str | None = None

    def absorb(self, data: Mapping[str, Any]) -> None:
        """Adds one page's nodes and advances each active alias's cursor.

        An active alias missing from `data` is treated as finished.
        """
        viewer = data.get("viewer")
        if isinstance(viewer, dict) and isinstance(viewer.get("login"), str):
            self.viewer_login = viewer["login"]
        for alias in _ALIAS_TO_SET:
            if not self.active[alias]:
                continue
            connection = data.get(alias)
            if not isinstance(connection, dict):
                self.active[alias] = False
                continue
            self.nodes[alias].extend(
                n for n in connection.get("nodes") or [] if _is_node(n)
            )
            page_info = connection.get("pageInfo") or {}
            self.cursors[alias] = page_info.get("endCursor")
            self.active[alias] = bool(
                page_info.get("hasNextPage") and self.cursors[alias]
            )


def lookback_date(lookback_days: int, now: float) -> str:
    """Returns the UTC date `lookback_days` before `now`, as `YYYY-MM-DD`."""
    return datetime.fromtimestamp(now - lookback_days * 86400, UTC).strftime("%Y-%m-%d")


def search_strings(lookback_days: int, now: float | None = None) -> dict[str, str]:
    """Builds the five search strings, keyed by search alias."""
    moment = time.time() if now is None else now
    since = f"updated:>={lookback_date(lookback_days, moment)}"
    return {
        "authored": f"is:pr author:@me archived:false {since}",
        "authoredOpen": "is:pr is:open author:@me archived:false",
        "reviewRequested": "is:pr is:open review-requested:@me archived:false",
        "reviewed": "is:pr is:open reviewed-by:@me -author:@me archived:false",
        "issues": f"is:issue involves:@me archived:false {since}",
    }


def search_strings_for_user(
    github_login: str, lookback_days: int, now: float | None = None
) -> dict[str, str]:
    """Builds public-only viewer search strings for a named `github_login`."""
    clean = github_login.strip().lstrip("@")
    moment = time.time() if now is None else now
    since = f"updated:>={lookback_date(lookback_days, moment)}"
    return {
        "authored": f"is:pr author:{clean} is:public archived:false {since}",
        "authoredOpen": f"is:pr is:open author:{clean} is:public archived:false",
        "reviewRequested": f"is:pr is:open review-requested:{clean} is:public archived:false",
        "reviewed": f"is:pr is:open reviewed-by:{clean} -author:{clean} is:public archived:false",
        "issues": f"is:issue involves:{clean} is:public archived:false {since}",
    }


def _is_node(node: Any) -> bool:
    """Search nodes are `{}` for non-matching types and None for hidden items."""
    return isinstance(node, dict) and bool(node)


def _logins(connection: Any, key: str) -> tuple[str, ...]:
    """Extracts `nodes[*].<key>` strings from a GraphQL connection."""
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    values = (n.get(key) for n in nodes or [] if isinstance(n, dict))
    return tuple(v for v in values if isinstance(v, str))


class ViewerSync:
    """Refreshes the viewer's PR and issue sets."""

    def __init__(
        self,
        transport: GraphqlTransport,
        store: PackratStore,
        hot: HotRefresh,
        *,
        clock: Callable[[], float] = time.time,
        page_size: int = SEARCH_PAGE_SIZE,
        forbid_private: bool = False,
    ) -> None:
        """Initializes the worker.

        Args:
            transport: Budgeted GraphQL transport, usually a `GhTransport`.
            store: Store that receives viewer sets, issues, node ids, and leases.
            hot: Refresher for full PR fields of newly seen PRs.
            clock: Returns the current time in epoch seconds.
            page_size: Initial search page size; halved on server errors.
            forbid_private: Skip private repository items before registering `items` repos.
        """
        self._transport = transport
        self._store = store
        self._hot = hot
        self._clock = clock
        self._initial_page_size = page_size
        self._page_size = page_size
        self._clean_pages = 0
        self._forbid_private = forbid_private
        self._repo_cache: dict[str, RepoConfig] = {}

    def refresh_viewer(
        self, lookback_days: int = 7, now: float | None = None
    ) -> list[str]:
        """Runs the viewer searches and stores the results.

        Nothing is written unless every search page succeeds, so a failed
        search never looks like items leaving a set.

        Args:
            lookback_days: Only authored PRs and issues updated this many days
                ago or later are included.
            now: Current time in epoch seconds (default: the clock).

        Returns:
            Sorted item keys that entered or left any viewer set.

        Raises:
            BudgetDeferred: The budget denied a search request.
            GhApiError: A search failed even at the smallest page size.
        """
        moment = self._clock() if now is None else now
        self._repo_cache = {}
        result = self._search_all(search_strings(lookback_days, moment))
        if result.viewer_login:
            self._store.set_state(
                VIEWER_LOGIN_STATE_KEY, result.viewer_login, now=moment
            )
        sets, open_prs = self._extract_sets_and_open_prs(result)
        changed: set[str] = set()
        new_prs: set[str] = set()
        for set_name, keys in sets.items():
            added, removed = self._store.replace_viewer_set(set_name, keys, now=moment)
            changed.update(added, removed)
            if set_name != SET_ISSUES:
                new_prs.update(added)
        unleased = self._update_leases(open_prs, moment)
        # PRs that just closed or merged lose their lease here, so refresh them
        # once now; otherwise their live row could stay OPEN indefinitely (H2).
        self._refresh_new_prs(sorted(new_prs | unleased))
        return sorted(changed)

    def _extract_sets_and_open_prs(
        self, result: _SearchResult
    ) -> tuple[dict[str, set[str]], set[str]]:
        pending_node_ids: dict[str, str] = {}
        authored_keys, authored_open = self._pr_keys(
            result.nodes["authored"], pending_node_ids
        )
        authored_open_keys, authored_open_prs = self._pr_keys(
            result.nodes["authoredOpen"], pending_node_ids
        )
        review_keys, review_open = self._pr_keys(
            result.nodes["reviewRequested"], pending_node_ids
        )
        reviewed_keys, reviewed_open = self._pr_keys(
            result.nodes["reviewed"], pending_node_ids
        )
        self._sync_pr_node_ids(pending_node_ids)
        open_prs = authored_open | authored_open_prs | review_open | reviewed_open
        sets = {
            SET_AUTHORED: authored_keys,
            SET_AUTHORED_OPEN: authored_open_keys,
            SET_REVIEW_REQUESTED: review_keys,
            SET_REVIEWED: reviewed_keys,
            SET_ISSUES: self._store_issues(result.nodes["issues"]),
        }
        return sets, open_prs

    def sync_all_users(
        self,
        personal_store: Any,
        transport_for_owner: Callable[[str], GraphqlTransport | None] | None = None,
        *,
        lookback_days: int = 7,
        now: float | None = None,
    ) -> list[str]:
        """Refreshes public viewer sets across all active `PersonalStore` identities.

        One user's `GhApiError` (a revoked token, a 5xx on that user's search)
        is logged and skipped so the remaining users still refresh. A
        `BudgetDeferred` still ends the round: every later user would spend
        the same exhausted budget.

        Raises:
            BudgetDeferred: The rate budget denied a request.
        """
        moment = self._clock() if now is None else now
        self._repo_cache = {}
        changed: set[str] = set()
        for ident in personal_store.active_identities(within_days=7, now=moment):
            user_tx = (
                transport_for_owner(ident.owner_id)
                if transport_for_owner is not None
                else None
            )
            try:
                changed.update(
                    self._sync_one_user(
                        ident, personal_store, user_tx, lookback_days, moment
                    )
                )
            except GhApiError as exc:
                LOGGER.warning(
                    "viewer sync failed for %s (%s); continuing with the next user",
                    ident.github_login,
                    exc,
                )
        return sorted(changed)

    def _search_user_with_fallback(
        self,
        strings: Mapping[str, str],
        user_tx: GraphqlTransport | None,
    ) -> tuple[_SearchResult, GraphqlTransport | None]:
        if user_tx is not None:
            try:
                return self._search_all(strings, transport=user_tx), user_tx
            except (BudgetDeferred, GhApiError) as exc:
                LOGGER.info(
                    "user token viewer search failed (%s); falling back to server transport",
                    exc,
                )
        return self._search_all(strings, transport=self._transport), None

    def _sync_one_user(
        self,
        ident: Any,
        personal_store: Any,
        user_tx: GraphqlTransport | None,
        lookback_days: int,
        moment: float,
    ) -> set[str]:
        strings = search_strings_for_user(ident.github_login, lookback_days, moment)
        result, effective_tx = self._search_user_with_fallback(strings, user_tx)
        sets, open_prs = self._extract_sets_and_open_prs(result)
        changed: set[str] = set()
        new_prs: set[str] = set()
        for set_name, keys in sets.items():
            added, removed = personal_store.replace_viewer_set(
                ident.github_login, set_name, sorted(keys), now=moment
            )
            changed.update(added, removed)
            if set_name != SET_ISSUES:
                new_prs.update(added)
        unleased = self._update_personal_leases(
            personal_store, ident.owner_id, open_prs, moment
        )
        self._refresh_new_prs_for_owner(
            sorted(new_prs | unleased),
            personal_store,
            ident.owner_id,
            effective_tx,
            moment,
        )
        return changed

    # ----- search -----------------------------------------------------------------

    def _search_all(
        self,
        strings: Mapping[str, str],
        *,
        transport: GraphqlTransport | None = None,
    ) -> _SearchResult:
        """Pages every search until none has a next page, or the page cap is hit."""
        self._page_size = self._initial_page_size
        self._clean_pages = 0
        result = _SearchResult()
        for _ in range(MAX_SEARCH_PAGES):
            result.absorb(
                self._search_page(
                    strings, result.cursors, result.active, transport=transport
                )
            )
            if not any(result.active.values()):
                return result
        LOGGER.warning("viewer search stopped at the %d-page cap", MAX_SEARCH_PAGES)
        return result

    def _record_clean_page(self) -> None:
        """Doubles `_page_size` back toward `_initial_page_size` after clean recovery pages."""
        if self._page_size >= self._initial_page_size:
            return
        self._clean_pages += 1
        if self._clean_pages >= PAGE_RECOVERY_COOLDOWN:
            self._page_size = min(self._initial_page_size, self._page_size * 2)
            self._clean_pages = 0

    def _search_page(
        self,
        strings: Mapping[str, str],
        cursors: Mapping[str, str | None],
        active: Mapping[str, bool],
        *,
        transport: GraphqlTransport | None = None,
    ) -> dict[str, Any]:
        """Runs one search page, halving the page size on server errors down to 5."""
        active_transport = self._transport if transport is None else transport
        while True:
            variables: dict[str, Any] = {"first": self._page_size}
            for alias, (query_var, cursor_var, flag_var) in _ALIAS_VARIABLES.items():
                variables[query_var] = strings[alias]
                variables[cursor_var] = cursors[alias]
                variables[flag_var] = active[alias]
            try:
                payload = active_transport.graphql(
                    SEARCH_QUERY,
                    variables,
                    worker=WORKER_NAME,
                    priority=Priority.VIEWER,
                )
            except GhApiError as exc:
                if exc.status < 500 or self._page_size <= MIN_PAGE_SIZE:
                    raise
                self._page_size = max(MIN_PAGE_SIZE, self._page_size // 2)
                self._clean_pages = 0
                LOGGER.info(
                    "viewer search failed (%s); retrying with first=%d",
                    exc,
                    self._page_size,
                )
                continue
            self._record_clean_page()
            data = payload.get("data")
            return data if isinstance(data, dict) else {}

    # ----- results ----------------------------------------------------------------

    def _cache_repo(self, full_name: str, config: RepoConfig) -> RepoConfig:
        """Stores `config` in `_repo_cache` under both `full_name` and `config.full_name`."""
        self._repo_cache[full_name.lower()] = config
        self._repo_cache[config.full_name.lower()] = config
        return config

    def _resolve_repo_for_node(self, full_name: str, node_id: object) -> RepoConfig:
        """Resolves or registers the repository for `full_name`, consulting `_repo_cache` and `get_repo` before `find_repo_by_node_id`."""
        cache_key = full_name.lower()
        cached = self._repo_cache.get(cache_key)
        if cached is not None:
            return cached
        existing = self._store.get_repo(full_name)
        if existing is not None:
            return self._cache_repo(full_name, existing)
        if isinstance(node_id, str) and node_id:
            prior = self._store.find_repo_by_node_id(node_id)
            if prior is not None and prior.full_name.lower() != cache_key:
                merged = self._store.merge_repo_alias(prior.repo_id, full_name)
                return self._cache_repo(full_name, merged)
        owner, name = full_name.split("/", 1)
        config = self._store.ensure_items_repo(owner, name)
        if config.full_name.lower() != cache_key:
            config = self._store.merge_repo_alias(config.repo_id, full_name)
        return self._cache_repo(full_name, config)

    def _node_key(self, node: Mapping[str, Any]) -> tuple[int, str] | None:
        """Returns `(repo_id, canonical_key)` for a search node, registering its repo."""
        repo = node.get("repository") or {}
        if (
            self._forbid_private
            and isinstance(repo, Mapping)
            and repo.get("isPrivate") is True
        ):
            return None
        full_name = repo.get("nameWithOwner") if isinstance(repo, dict) else None
        number = node.get("number")
        if (
            not isinstance(full_name, str)
            or "/" not in full_name
            or not isinstance(number, int)
        ):
            return None
        try:
            config = self._resolve_repo_for_node(full_name, node.get("id"))
        except PendingDeleteError:
            return None
        return config.repo_id, format_item_key(config.owner, config.name, number)

    def _sync_pr_node_ids(self, pending_node_ids: Mapping[str, str]) -> None:
        """Persists PR GraphQL node IDs that are missing or differ from stored values."""
        if not pending_node_ids:
            return
        existing = self._store.get_node_ids(list(pending_node_ids))
        for key, node_id in pending_node_ids.items():
            if existing.get(key) != node_id:
                self._store.set_node_id(key, node_id)

    def _pr_keys(
        self,
        nodes: Iterable[Mapping[str, Any]],
        pending_node_ids: dict[str, str] | None = None,
    ) -> tuple[set[str], set[str]]:
        """Resolves PR search nodes to `(keys, page_open_prs)` and collects their node ids."""
        keys: set[str] = set()
        page_open_prs: set[str] = set()
        local_node_ids: dict[str, str] = (
            pending_node_ids if pending_node_ids is not None else {}
        )
        for node in nodes:
            resolved = self._node_key(node)
            if resolved is None:
                continue
            keys.add(resolved[1])
            if node.get("state") == "OPEN":
                page_open_prs.add(resolved[1])
            node_id = node.get("id")
            if isinstance(node_id, str) and node_id:
                local_node_ids[resolved[1]] = node_id
        if pending_node_ids is None:
            self._sync_pr_node_ids(local_node_ids)
        return keys, page_open_prs

    def _store_issues(self, nodes: Iterable[Mapping[str, Any]]) -> set[str]:
        """Upserts issue search nodes into `issues` and returns their canonical keys."""
        keys: set[str] = set()
        records: list[IssueRecord] = []
        comments: list[tuple[IssueRecord, tuple[ItemCommentRecord, ...]]] = []
        for node in nodes:
            resolved = self._node_key(node)
            if resolved is None:
                continue
            keys.add(resolved[1])
            record = _issue_record(resolved[0], node)
            records.append(record)
            comments.append((record, item_comments_from_graphql(node.get("comments"))))
        self._store.upsert_issues(records)
        for record, latest in comments:
            self._store.upsert_item_comments(
                record.repo_id, "issue", record.number, latest
            )
        return keys

    # ----- leases and hot refresh -------------------------------------------------

    def _update_leases(self, pr_keys: set[str], now: float) -> set[str]:
        """Leases the viewer's open PRs and drops the other viewer leases.

        Returns:
            Keys whose viewer lease was dropped (closed, merged, or out of every set).
        """
        if pr_keys:
            self._store.add_watch(
                VIEWER_CONSUMER,
                VIEWER_CONSUMER_ID,
                sorted(pr_keys),
                VIEWER_FRESHNESS_S,
                VIEWER_LEASE_TTL_S,
                now=now,
            )
        stale = {
            w.item_key
            for w in self._store.active_watches(now=now)
            if w.consumer == VIEWER_CONSUMER and w.consumer_id == VIEWER_CONSUMER_ID
        } - pr_keys
        if stale:
            self._store.remove_watch(VIEWER_CONSUMER, VIEWER_CONSUMER_ID, sorted(stale))
        return stale

    def _update_personal_leases(
        self, personal_store: Any, owner_id: str, pr_keys: set[str], now: float
    ) -> set[str]:
        """Leases `owner_id`'s open PRs in `personal_store` and drops stale viewer leases."""
        if pr_keys:
            personal_store.add_watch(
                owner_id,
                VIEWER_CONSUMER,
                owner_id,
                sorted(pr_keys),
                VIEWER_FRESHNESS_S,
                VIEWER_LEASE_TTL_S,
                now=now,
            )
        stale = {
            w.item_key
            for w in personal_store.active_watches(now=now, owner_id=owner_id)
            if w.consumer == VIEWER_CONSUMER and w.consumer_id == owner_id
        } - pr_keys
        if stale:
            personal_store.remove_watch(
                owner_id, VIEWER_CONSUMER, owner_id, sorted(stale)
            )
        return stale

    def _call_hot_refresh(
        self, keys: Sequence[str], transport: GraphqlTransport | None = None
    ) -> None:
        if transport is None:
            self._hot.refresh_hot(keys)
            return
        try:
            self._hot.refresh_hot(keys, transport=transport)  # type: ignore[call-arg]
        except TypeError:
            self._hot.refresh_hot(keys)

    def _refresh_new_prs(self, keys: Sequence[str]) -> None:
        """Fetches full fields for PRs new to the viewer sets or just unleased.

        On a budget deferral, a rate limit (`RateLimited` is a `BudgetDeferred`),
        or an API error, the keys are queued as refresh requests, which the
        service retries; unleased PRs would otherwise never be refreshed again.
        """
        if not keys:
            return
        try:
            self._hot.refresh_hot(keys)
        except (BudgetDeferred, GhApiError) as exc:
            LOGGER.info(
                "viewer hot refresh of %d PRs queued for retry: %s", len(keys), exc
            )
            self._store.request_refresh(keys)

    def _refresh_new_prs_for_owner(
        self,
        keys: Sequence[str],
        personal_store: Any,
        owner_id: str,
        transport: GraphqlTransport | None,
        now: float,
    ) -> None:
        if not keys:
            return
        try:
            self._call_hot_refresh(keys, transport=transport)
        except (BudgetDeferred, GhApiError) as exc:
            LOGGER.info(
                "user viewer hot refresh of %d PRs queued for %s: %s",
                len(keys),
                owner_id,
                exc,
            )
            personal_store.request_refresh(owner_id, keys, now=now)


def _issue_record(repo_id: int, node: Mapping[str, Any]) -> IssueRecord:
    """Builds an `IssueRecord` from an `IssueFields` search node."""
    author = node.get("author")
    return IssueRecord(
        repo_id=repo_id,
        number=int(node["number"]),
        title=str(node.get("title") or ""),
        state=str(node.get("state") or "OPEN"),
        updated_at=str(node.get("updatedAt") or ""),
        node_id=node.get("id"),
        author=author.get("login") if isinstance(author, dict) else None,
        author_association=node.get("authorAssociation"),
        body=str(node.get("body") or ""),
        labels=_logins(node.get("labels"), "name"),
        assignees=_logins(node.get("assignees"), "login"),
        created_at=node.get("createdAt"),
        closed_at=node.get("closedAt"),
        url=node.get("url"),
    )
