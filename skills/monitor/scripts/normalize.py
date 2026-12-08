"""Normalizes raw GitHub GraphQL pull request nodes into PrSnapshot objects."""

from __future__ import annotations

from typing import Any

from models import (
    FAILED_CONCLUSIONS,
    CheckRun,
    PendingWorkflowRun,
    PrSnapshot,
    Thread,
    ViewerReview,
    is_bot,
    parse_iso_seconds,
    parse_pr_ref,
    pr_key,
)

_WORKFLOW_APPROVAL_MERGE_STATES: frozenset[str] = frozenset(
    {"BLOCKED", "UNKNOWN", "BEHIND", "DIRTY"}
)

_STATUS_CONTEXT_MAP: dict[str, tuple[str, str | None]] = {
    "SUCCESS": ("COMPLETED", "SUCCESS"),
    "FAILURE": ("COMPLETED", "FAILURE"),
    "ERROR": ("COMPLETED", "ERROR"),
    "PENDING": ("IN_PROGRESS", None),
    "EXPECTED": ("IN_PROGRESS", None),
}


def _check_truncation(conn: dict[str, Any] | None, label: str, out: list[str]) -> list[Any]:
    if not isinstance(conn, dict):
        return []
    nodes = [n for n in (conn.get("nodes") or []) if isinstance(n, dict)]
    total = conn.get("totalCount")
    if isinstance(total, int) and total > len(nodes):
        out.append(label)
    return nodes


def _extract_run_id(node: dict[str, Any]) -> int | None:
    suite = node.get("checkSuite") if isinstance(node.get("checkSuite"), dict) else {}
    wf_run = suite.get("workflowRun") if isinstance(suite.get("workflowRun"), dict) else {}
    db_id = wf_run.get("databaseId")
    return int(db_id) if isinstance(db_id, int) else None


def _normalize_check_run(node: dict[str, Any]) -> CheckRun | None:
    name = str(node.get("name") or "").strip()
    if not name:
        return None
    return CheckRun(
        name=name,
        status=str(node.get("status") or "QUEUED"),
        conclusion=node.get("conclusion"),
        required=bool(node.get("isRequired", False)),
        url=node.get("detailsUrl"),
        run_id=_extract_run_id(node),
        started_at=node.get("startedAt"),
        completed_at=node.get("completedAt"),
    )


def _normalize_status_context(node: dict[str, Any]) -> CheckRun | None:
    name = str(node.get("context") or "").strip()
    if not name:
        return None
    raw_state = str(node.get("state") or "PENDING").upper()
    status, conclusion = _STATUS_CONTEXT_MAP.get(raw_state, ("COMPLETED", raw_state))
    created = node.get("createdAt")
    return CheckRun(
        name=name,
        status=status,
        conclusion=conclusion,
        required=bool(node.get("isRequired", False)),
        url=node.get("targetUrl"),
        run_id=None,
        started_at=created,
        completed_at=created if status == "COMPLETED" else None,
    )


def _normalize_check_node(node: dict[str, Any]) -> CheckRun | None:
    typename = node.get("__typename")
    if typename == "CheckRun":
        return _normalize_check_run(node)
    if typename == "StatusContext":
        return _normalize_status_context(node)
    return None


def normalize_checks(
    rollup: dict[str, Any] | None, truncated: list[str] | None = None
) -> list[CheckRun]:
    """Converts a ``statusCheckRollup`` object into ``CheckRun`` items, one per check name.

    When multiple runs share a name (for example, a re-run or duplicate workflow job), the
    newer run wins by timestamp or run ID, falling back to the worst status on ties.
    """
    if not isinstance(rollup, dict):
        return []
    trunc_list = truncated if truncated is not None else []
    nodes = _check_truncation(rollup.get("contexts"), "contexts", trunc_list)
    by_name: dict[str, CheckRun] = {}
    for node in nodes:
        run = _normalize_check_node(node)
        if run is None:
            continue
        kept = by_name.get(run.name)
        if kept is None or _check_sort_key(run) >= _check_sort_key(kept):
            by_name[run.name] = run
    return list(by_name.values())


def _check_sort_key(run: CheckRun) -> tuple[float, float, int, int]:
    """Orders same-named checks by recency, falling back to worst status on ties."""
    started = parse_iso_seconds(run.started_at)
    completed = parse_iso_seconds(run.completed_at)
    primary_ts = started if started is not None else completed
    return (
        primary_ts if primary_ts is not None else -1.0,
        completed if completed is not None else -1.0,
        run.run_id if run.run_id is not None else -1,
        _check_rank(run),
    )


def _check_rank(run: CheckRun) -> int:
    """Orders same-named checks so a failing one wins over pending, and pending over passing."""
    if run.conclusion in FAILED_CONCLUSIONS:
        return 2
    return 1 if run.status != "COMPLETED" else 0


def _extract_reviewers(raw: dict[str, Any], truncated: list[str]) -> tuple[list[str], list[str]]:
    nodes = _check_truncation(raw.get("reviewRequests"), "reviewRequests", truncated)
    reviewers: list[str] = []
    code_owners: list[str] = []
    for node in nodes:
        req = node.get("requestedReviewer")
        if not isinstance(req, dict):
            continue
        if req.get("login"):
            name = str(req["login"])
        elif req.get("slug"):
            name = f"team:{req['slug']}"
        else:
            continue
        reviewers.append(name)
        if bool(node.get("asCodeOwner")):
            code_owners.append(name)
    return sorted(set(reviewers)), sorted(set(code_owners))


def _extract_reviews(raw: dict[str, Any]) -> tuple[list[str], list[str]]:
    conn = raw.get("latestOpinionatedReviews")
    nodes = (conn.get("nodes") or []) if isinstance(conn, dict) else []
    approvals: set[str] = set()
    changes_req: set[str] = set()
    for node in nodes:
        if not isinstance(node, dict):
            continue
        author = node.get("author")
        login = str(author.get("login") or "") if isinstance(author, dict) else ""
        if not login:
            continue
        state = str(node.get("state") or "")
        if state == "APPROVED":
            approvals.add(login)
        elif state == "CHANGES_REQUESTED":
            changes_req.add(login)
    return sorted(approvals), sorted(changes_req)


def _node_author_login(node: Any) -> str:
    if not isinstance(node, dict):
        return ""
    author = node.get("author")
    return str(author.get("login") or "").strip() if isinstance(author, dict) else ""


def _extract_viewer_opinionated_state(raw: dict[str, Any], viewer: str) -> str | None:
    viewer_norm = viewer.strip().lower()
    if not viewer_norm:
        return None
    conn = raw.get("latestOpinionatedReviews")
    nodes = (conn.get("nodes") or []) if isinstance(conn, dict) else []
    result: str | None = None
    for node in nodes:
        login = _node_author_login(node)
        if not login or login.lower() != viewer_norm:
            continue
        state = str(node.get("state") or "")
        result = state if state in {"APPROVED", "CHANGES_REQUESTED"} else None
    return result


def _parse_viewer_review_node(node: Any, viewer_norm: str) -> ViewerReview | None:
    login = _node_author_login(node)
    if not login or login.lower() != viewer_norm:
        return None
    state = str(node.get("state") or "").strip()
    if not state or state == "PENDING":
        return None
    submitted_at = str(node.get("submittedAt") or "")
    commit = node.get("commit") if isinstance(node.get("commit"), dict) else {}
    commit_oid = commit.get("oid") or None
    return ViewerReview(
        state=state,
        submitted_at=submitted_at,
        commit_oid=str(commit_oid) if commit_oid else None,
    )


def _latest_viewer_review_in_conn(conn: Any, viewer_norm: str) -> ViewerReview | None:
    nodes = (conn.get("nodes") or []) if isinstance(conn, dict) else []
    best: ViewerReview | None = None
    for node in nodes:
        candidate = _parse_viewer_review_node(node, viewer_norm)
        if candidate is None:
            continue
        if best is None or candidate.submitted_at >= best.submitted_at:
            best = candidate
    return best


def _extract_viewer_last_review(raw: dict[str, Any], viewer: str) -> ViewerReview | None:
    viewer_norm = viewer.strip().lower()
    if not viewer_norm:
        return None
    return _latest_viewer_review_in_conn(
        raw.get("reviews"), viewer_norm
    ) or _latest_viewer_review_in_conn(raw.get("latestOpinionatedReviews"), viewer_norm)


def _conn_nodes(conn: Any) -> list[dict[str, Any]]:
    if not isinstance(conn, dict):
        return []
    return [n for n in (conn.get("nodes") or []) if isinstance(n, dict)]


def _dedup_logins(values: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for val in values:
        cleaned = val.strip()
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            ordered.append(cleaned)
    return tuple(ordered)


def _thread_participants(node: dict[str, Any]) -> tuple[str, ...]:
    raw_list = node.get("participants")
    if isinstance(raw_list, (list, tuple)):
        return _dedup_logins([str(item) for item in raw_list if item])
    comment_items = [
        *_conn_nodes(node.get("firstComment")),
        *_conn_nodes(node.get("comments")),
    ]
    return _dedup_logins([_node_author_login(item) for item in comment_items])


def _extract_threads(raw: dict[str, Any], truncated: list[str]) -> list[Thread]:
    nodes = _check_truncation(raw.get("reviewThreads"), "reviewThreads", truncated)
    threads: list[Thread] = []
    for node in nodes:
        tid = str(node.get("id") or "")
        if not tid:
            continue
        c_nodes = _conn_nodes(node.get("comments"))
        last = c_nodes[-1] if c_nodes else {}
        author_obj = last.get("author") if isinstance(last.get("author"), dict) else None
        last_login = str((author_obj or {}).get("login") or "")
        threads.append(
            Thread(
                id=tid,
                resolved=bool(node.get("isResolved", False)),
                last_author=last_login,
                last_author_is_bot=is_bot(author_obj),
                last_comment_at=str(last.get("createdAt") or ""),
                outdated=bool(node.get("isOutdated", False)),
                participants=_thread_participants(node),
            )
        )
    return threads


def _extract_commit(
    raw: dict[str, Any], truncated: list[str]
) -> tuple[str | None, str | None, str | None, list[CheckRun], dict[str, Any]]:
    c_nodes = _conn_nodes(raw.get("commits"))
    if not c_nodes:
        return None, None, None, [], {}
    commit = c_nodes[-1].get("commit")
    if not isinstance(commit, dict):
        return None, None, None, [], {}
    committer = commit.get("committer") if isinstance(commit.get("committer"), dict) else {}
    user = committer.get("user") if isinstance(committer.get("user"), dict) else {}
    last_committer = str(user["login"]) if user.get("login") else None
    committed_raw = commit.get("committedDate")
    committed_date = str(committed_raw) if committed_raw else None
    rollup = commit.get("statusCheckRollup")
    rollup_dict = rollup if isinstance(rollup, dict) else None
    rollup_state = str(rollup_dict["state"]) if rollup_dict and rollup_dict.get("state") else None
    checks = normalize_checks(rollup_dict, truncated)
    return last_committer, committed_date, rollup_state, checks, commit


def _canonical_pending_runs(runs: list[PendingWorkflowRun]) -> list[PendingWorkflowRun]:
    by_id = {run.id: run for run in runs}
    return sorted(by_id.values(), key=lambda r: (r.name.lower(), r.name, r.id))


def _parse_pending_run_node(suite: dict[str, Any]) -> PendingWorkflowRun | None:
    if str(suite.get("conclusion") or "").upper() != "ACTION_REQUIRED":
        return None
    app = suite.get("app") if isinstance(suite.get("app"), dict) else {}
    slug = app.get("slug")
    if slug is not None and str(slug) != "github-actions":
        return None
    wf_run = suite.get("workflowRun") if isinstance(suite.get("workflowRun"), dict) else {}
    run_id = _opt_int(wf_run.get("databaseId"))
    if run_id is None:
        return None
    workflow = wf_run.get("workflow") if isinstance(wf_run.get("workflow"), dict) else {}
    raw_url = wf_run.get("url")
    raw_event = wf_run.get("event")
    return PendingWorkflowRun(
        id=run_id,
        name=str(workflow.get("name") or ""),
        url=str(raw_url) if isinstance(raw_url, str) and raw_url else None,
        event=str(raw_event) if isinstance(raw_event, str) and raw_event else None,
    )


def _parse_explicit_pending_approvals(
    raw: dict[str, Any],
) -> tuple[int | None, list[PendingWorkflowRun]]:
    count = _opt_int(raw.get("pendingWorkflowApprovals"))
    raw_runs = raw.get("pendingWorkflowRuns")
    if not isinstance(raw_runs, list):
        return count, []
    parsed = [
        PendingWorkflowRun.from_dict(item)
        for item in raw_runs
        if isinstance(item, dict) and _opt_int(item.get("id")) is not None
    ]
    return count, _canonical_pending_runs(parsed)


def _extract_pending_workflow_approvals(
    raw: dict[str, Any], commit: dict[str, Any]
) -> tuple[int | None, list[PendingWorkflowRun]]:
    if "pendingWorkflowApprovals" in raw:
        return _parse_explicit_pending_approvals(raw)
    suites_conn = commit.get("checkSuites")
    if not isinstance(suites_conn, dict):
        return None, []
    merge_state = str(raw.get("mergeStateStatus") or "UNKNOWN")
    if (
        _resolve_pr_state(raw) != "OPEN"
        or bool(raw.get("isDraft", False))
        or raw.get("isCrossRepository") is not True
        or merge_state not in _WORKFLOW_APPROVAL_MERGE_STATES
    ):
        return None, []
    runs = [
        run
        for suite in _conn_nodes(suites_conn)
        if (run := _parse_pending_run_node(suite)) is not None
    ]
    ordered = _canonical_pending_runs(runs)
    return len(ordered), ordered


def _is_newer_or_equal_ts(candidate: str, current: str) -> bool:
    cand_ts = parse_iso_seconds(candidate)
    curr_ts = parse_iso_seconds(current)
    if cand_ts is not None and curr_ts is not None:
        return cand_ts >= curr_ts
    return candidate >= current


def _is_strictly_newer_ts(candidate: str, anchor: str) -> bool:
    cand_ts = parse_iso_seconds(candidate)
    anch_ts = parse_iso_seconds(anchor)
    if cand_ts is not None and anch_ts is not None:
        return cand_ts > anch_ts
    return candidate > anchor


def _pick_latest_ts(timestamps: list[str]) -> str | None:
    best: str | None = None
    for ts in timestamps:
        if best is None or _is_newer_or_equal_ts(ts, best):
            best = ts
    return best


def _reviewer_login(node: dict[str, Any]) -> str:
    req = node.get("requestedReviewer")
    return str(req.get("login") or "").strip() if isinstance(req, dict) else ""


def _extract_viewer_requested_at(raw: dict[str, Any], viewer: str) -> str | None:
    viewer_norm = viewer.strip().lower()
    if not viewer_norm:
        return None
    candidates: list[str] = []
    for node in _conn_nodes(raw.get("timelineItems")):
        created_at = str(node.get("createdAt") or "").strip()
        if created_at and _reviewer_login(node).lower() == viewer_norm:
            candidates.append(created_at)
    for node in _conn_nodes(raw.get("reviewRequests")):
        requested_at = str(node.get("requestedAt") or "").strip()
        if requested_at and _reviewer_login(node).lower() == viewer_norm:
            candidates.append(requested_at)
    return _pick_latest_ts(candidates)


def _is_viewer_directly_requested(raw: dict[str, Any], viewer_norm: str) -> bool:
    if not viewer_norm:
        return False
    return any(
        _reviewer_login(node).lower() == viewer_norm
        for node in _conn_nodes(raw.get("reviewRequests"))
    )


def _is_slash_command(node: dict[str, Any]) -> bool:
    if bool(node.get("isCommand")):
        return True
    body = node.get("body")
    return isinstance(body, str) and body.lstrip().startswith("/")


def _human_issue_comments(raw: dict[str, Any]) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    for node in _conn_nodes(raw.get("comments")):
        author_obj = node.get("author") if isinstance(node.get("author"), dict) else None
        if is_bot(author_obj) or _is_slash_command(node):
            continue
        created_at = str(node.get("createdAt") or "").strip()
        if not created_at:
            continue
        comment_id = str(node.get("id") or "").strip()
        login = str((author_obj or {}).get("login") or "").strip().lower()
        out.append((comment_id, created_at, login))
    return out


def _latest_comment_pair(human_comments: list[tuple[str, str, str]]) -> tuple[str, str]:
    latest_id = ""
    latest_at = ""
    for comment_id, created_at, _login in human_comments:
        if not latest_at or _is_newer_or_equal_ts(created_at, latest_at):
            latest_id = comment_id
            latest_at = created_at
    return latest_id, latest_at


def _should_emit_watermark(
    latest_at: str,
    last_review: ViewerReview | None,
    viewer_last_comment_at: str | None,
    direct_requested: bool,
) -> bool:
    if last_review is not None and last_review.submitted_at:
        return _is_strictly_newer_ts(latest_at, last_review.submitted_at)
    return last_review is None and viewer_last_comment_at is not None and direct_requested


def _extract_comment_watermarks(
    raw: dict[str, Any],
    viewer: str,
    author: str,
    last_review: ViewerReview | None,
) -> tuple[str | None, str | None, str | None]:
    viewer_norm = viewer.strip().lower()
    author_norm = author.strip().lower()
    human_comments = _human_issue_comments(raw)
    if not human_comments:
        return None, None, None
    viewer_ts = (
        _pick_latest_ts([ts for _cid, ts, login in human_comments if login == viewer_norm])
        if viewer_norm
        else None
    )
    author_ts = (
        _pick_latest_ts([ts for _cid, ts, login in human_comments if login == author_norm])
        if author_norm and author_norm != viewer_norm
        else None
    )
    latest_id, latest_at = _latest_comment_pair(human_comments)
    direct_req = _is_viewer_directly_requested(raw, viewer_norm)
    watermark = (
        f"{latest_id}:{latest_at}"
        if _should_emit_watermark(latest_at, last_review, viewer_ts, direct_req)
        else None
    )
    return viewer_ts, author_ts, watermark


def _resolve_pr_state(raw: dict[str, Any]) -> str:
    raw_state = str(raw.get("state") or "OPEN").upper()
    if raw.get("merged") or raw_state == "MERGED":
        return "MERGED"
    if raw_state == "CLOSED":
        return "CLOSED"
    return "OPEN"


def _extract_assignees(raw: dict[str, Any]) -> list[str]:
    conn = raw.get("assignees")
    nodes = (conn.get("nodes") or []) if isinstance(conn, dict) else []
    return sorted({str(n["login"]) for n in nodes if isinstance(n, dict) and n.get("login")})


def canonical_pr_repo(raw: dict[str, Any], fallback_repo: str | None = None) -> str:
    """Returns the canonical ``owner/repo`` from a raw PR payload (`nameWithOwner` or `url`)."""
    repo_node = raw.get("repository")
    if isinstance(repo_node, dict):
        name_with_owner = str(repo_node.get("nameWithOwner") or "").strip()
        if name_with_owner:
            return name_with_owner
    url = str(raw.get("url") or "").strip()
    if url:
        try:
            return parse_pr_ref(url)[0]
        except ValueError:
            pass
    if fallback_repo:
        return fallback_repo
    raise ValueError("Cannot determine repository from PR payload")


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def normalize_pr(raw: dict[str, Any], viewer: str, repo: str | None = None) -> PrSnapshot:
    """Maps a GraphQL ``pullRequest`` node into a ``PrSnapshot``."""
    url = str(raw.get("url") or "")
    number = int(raw["number"])
    resolved_repo = canonical_pr_repo(raw, repo)
    author_obj = raw.get("author") if isinstance(raw.get("author"), dict) else {}
    author = str(author_obj.get("login") or "")

    truncated: list[str] = []
    reviewers, code_owner_reviewers = _extract_reviewers(raw, truncated)
    approvals, changes_req = _extract_reviews(raw)
    threads = _extract_threads(raw, truncated)
    last_committer, committed_date, rollup_state, checks, commit = _extract_commit(raw, truncated)
    pending_count, pending_runs = _extract_pending_workflow_approvals(raw, commit)
    last_review = _extract_viewer_last_review(raw, viewer)
    viewer_comment_at, author_comment_at, watermark = _extract_comment_watermarks(
        raw, viewer, author, last_review
    )

    return PrSnapshot(
        key=pr_key(resolved_repo, number),
        number=number,
        repo=resolved_repo,
        title=str(raw.get("title") or ""),
        url=url,
        author=author,
        mine=bool(viewer and author == viewer),
        state=_resolve_pr_state(raw),
        draft=bool(raw.get("isDraft", False)),
        head_sha=str(raw.get("headRefOid") or ""),
        head_ref=str(raw.get("headRefName") or ""),
        base_ref=str(raw.get("baseRefName") or ""),
        last_committer=last_committer,
        rollup_state=rollup_state,
        mergeable=str(raw.get("mergeable") or "UNKNOWN"),
        merge_state=str(raw.get("mergeStateStatus") or "UNKNOWN"),
        review_decision=raw.get("reviewDecision"),
        requested_reviewers=reviewers,
        code_owner_reviewers=code_owner_reviewers,
        assignees=_extract_assignees(raw),
        approvals=approvals,
        changes_requested=changes_req,
        checks=checks,
        threads=threads,
        auto_merge=raw.get("autoMergeRequest") is not None,
        stack_parent=None,
        stack_parent_state=None,
        truncated=truncated,
        updated_at=str(raw.get("updatedAt") or ""),
        viewer_last_review=last_review,
        viewer_opinionated_state=_extract_viewer_opinionated_state(raw, viewer),
        head_committed_date=committed_date,
        viewer_requested_at=_extract_viewer_requested_at(raw, viewer),
        viewer_last_comment_at=viewer_comment_at,
        author_last_comment_at=author_comment_at,
        discussion_watermark=watermark,
        additions=_opt_int(raw.get("additions")),
        deletions=_opt_int(raw.get("deletions")),
        pending_workflow_approvals=pending_count,
        pending_workflow_runs=pending_runs,
    )


def resolve_stack_parents(snapshots: dict[str, PrSnapshot]) -> None:
    """Populates ``stack_parent`` and ``stack_parent_state`` across watched snapshots."""
    by_head: dict[tuple[str, str], PrSnapshot] = {
        (snap.repo, snap.head_ref): snap for snap in snapshots.values() if snap.head_ref
    }
    for snap in snapshots.values():
        parent = by_head.get((snap.repo, snap.base_ref))
        if parent is not None and parent.key != snap.key:
            snap.stack_parent = parent.key
            snap.stack_parent_state = parent.state
        else:
            snap.stack_parent = None
            snap.stack_parent_state = None
