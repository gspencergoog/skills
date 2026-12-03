"""Point-in-time (`--as-of`) filters that hide knowledge-base rows created after a cutoff.

Rows created after the cutoff are dropped. Columns that hold current state
(`state`, `merged_at`, `labels_json`, `is_resolved`, ...) are derived from
timestamps or set to NULL when the row changed after the cutoff. Text columns
(`title`, `body`) always hold the latest edit; `edited_after_as_of` flags rows
whose `updated_at` is past the cutoff.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

Dialect = Literal["sqlite", "duckdb"]

_AS_OF_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")

KB_ATTACH_SUFFIX = "AS kb (TYPE SQLITE, READ_ONLY);"
"""Closing clause of the `ATTACH` statement in `init.sql` that `--as-of` re-points."""

AS_OF_SOURCE_ALIAS = "kb_src"
"""DuckDB alias of the real SQLite database when `kb.*` names are as-of views."""

EMPTY_TABLES = frozenset(
    {
        # Code index at `last_indexed_sha`, not at the cutoff.
        "indexed_files",
        "code_symbols",
        "doc_sections",
        # Live snapshots of the current PR head, checks, and reviewers.
        "pr_rollup",
        "check_runs",
        "review_requests",
        "latest_opinionated_reviews",
        "latest_reviews",
        "thread_activity",
    }
)
"""Tables that only describe the present; `--as-of` shows them empty."""

PASSTHROUGH_TABLES = frozenset(
    {
        # Registry and schema metadata.
        "repos",
        "repo_aliases",
        "schema_version",
        "views_meta",
        "timeline_dirty",
        # State of the local service and its readers, not repository history.
        "service_state",
        "service_heartbeat",
        "api_calls",
        "changes",
        "notifications",
        "viewer_sets",
        "watches",
        "refresh_requests",
    }
)
"""Tables `--as-of` shows unchanged. Tables in no list show empty, so new tables can't leak."""


def normalize_as_of(raw: str) -> str:
    """Returns ISO-8601 `raw` as second-precision UTC `YYYY-MM-DDTHH:MM:SSZ`.

    Dates mean midnight UTC, and datetimes without an offset are read as UTC.

    Raises:
        ValueError: If `raw` is not an ISO-8601 date or datetime.
    """
    text = raw.strip()
    candidate = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        moment = datetime.fromisoformat(candidate)
    except ValueError:
        raise ValueError(
            "--as-of expects an ISO-8601 UTC timestamp such as "
            f"2026-01-31T12:00:00Z, got {raw!r}."
        ) from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lit(as_of: str) -> str:
    """Returns `as_of` as a SQL string literal after re-checking its normalized shape."""
    if not _AS_OF_RE.match(as_of):
        raise ValueError(f"as_of must come from normalize_as_of, got {as_of!r}.")
    return f"'{as_of}'"


def issue_state_sql(alias: str, as_of: str) -> str:
    """Returns the issue state at `as_of`: stored if unchanged since, else from `closed_at`."""
    t = _lit(as_of)
    return (
        f"CASE WHEN {alias}.updated_at <= {t} THEN {alias}.state "
        f"WHEN {alias}.closed_at <= {t} THEN 'CLOSED' ELSE 'OPEN' END"
    )


def pr_state_sql(alias: str, as_of: str) -> str:
    """Returns the PR state at `as_of`: stored if unchanged since, else from `merged_at`/`closed_at`."""
    t = _lit(as_of)
    return (
        f"CASE WHEN {alias}.updated_at <= {t} THEN {alias}.state "
        f"WHEN {alias}.merged_at <= {t} THEN 'MERGED' "
        f"WHEN {alias}.closed_at <= {t} THEN 'CLOSED' ELSE 'OPEN' END"
    )


def _comments_json_sql(json_col: str) -> str:
    """Returns `json_col` with legacy empty strings read as `[]`, like `init.sql`."""
    return f"COALESCE(NULLIF({json_col}, ''), '[]')"


def _max_comment_created_sql(json_col: str, dialect: Dialect) -> str:
    """Returns the newest `createdAt` in a `review_threads.comments_json` column."""
    safe_json = _comments_json_sql(json_col)
    if dialect == "duckdb":
        return f"list_max(json_extract_string({safe_json}, '$[*].createdAt'))"
    return (
        f"(SELECT MAX(json_extract(value, '$.createdAt')) FROM json_each({safe_json}))"
    )


def quote_ident(name: str) -> str:
    """Returns `name` as a double-quoted SQL identifier, escaping embedded quotes."""
    return '"' + name.replace('"', '""') + '"'


def chunk_visible_sql(
    as_of: str, *, dialect: Dialect, schema: str = "", alias: str = "c"
) -> str:
    """Returns a predicate on chunk `alias` that keeps chunks whose whole text existed at `as_of`.

    Issue, PR, comment, and discussion chunks join back to their source row's
    `created_at`. Review-thread chunks also need every comment in the thread
    created by then, and discussion chunks with an accepted answer need the
    discussion unchanged since. Commit chunks carry the commit time in
    `updated_at`. Code-symbol and doc-section chunks describe
    `last_indexed_sha`, not the cutoff, so they never match.

    Args:
        as_of: Cutoff from `normalize_as_of`.
        dialect: SQL dialect of the JSON functions.
        schema: Prefix for the source tables, such as `kb_src.`.
        alias: Alias of the `chunks` table in the enclosing query.
    """
    t = _lit(as_of)
    c = alias
    max_created = _max_comment_created_sql("rt.comments_json", dialect)
    return f"""(
      ({c}.source_kind = 'issue' AND EXISTS (
        SELECT 1 FROM {schema}issues i
        WHERE i.repo_id = {c}.repo_id AND i.number = {c}.item_number AND i.created_at <= {t}
      ))
      OR ({c}.source_kind = 'pr' AND EXISTS (
        SELECT 1 FROM {schema}pull_requests p
        WHERE p.repo_id = {c}.repo_id AND p.number = {c}.item_number AND p.created_at <= {t}
      ))
      OR ({c}.source_kind = 'comment' AND EXISTS (
        SELECT 1 FROM {schema}comments cm
        WHERE cm.repo_id = {c}.repo_id
          AND cm.comment_id = substr({c}.chunk_id, instr({c}.chunk_id, '#comment:') + 9)
          AND cm.created_at <= {t}
      ))
      OR ({c}.source_kind = 'review_thread' AND EXISTS (
        SELECT 1 FROM {schema}review_threads rt
        WHERE rt.thread_id = substr({c}.chunk_id, instr({c}.chunk_id, '#thread:') + 8)
          AND rt.created_at <= {t}
          AND COALESCE({max_created}, '') <= {t}
      ))
      OR ({c}.source_kind = 'discussion' AND EXISTS (
        SELECT 1 FROM {schema}discussions d
        WHERE d.repo_id = {c}.repo_id AND d.number = {c}.item_number AND d.created_at <= {t}
          AND (d.answer_body IS NULL OR d.updated_at <= {t})
      ))
      OR ({c}.source_kind = 'commit' AND {c}.updated_at <= {t})
    )"""


@dataclass(frozen=True)
class ShadowSpec:
    """One table at the cutoff: a row filter, column overrides, and added columns."""

    where: str
    overrides: Mapping[str, str] = field(default_factory=dict)
    extras: Mapping[str, str] = field(default_factory=dict)


def _review_thread_overrides(t: str) -> dict[str, str]:
    """Drops comments created after `t` and rebuilds the thread columns derived from them."""
    kept = (
        f"list_filter(CAST({_comments_json_sql('src.comments_json')} AS JSON[]), "
        f"lambda cm: cm->>'createdAt' <= {t})"
    )
    later = (
        f"COALESCE({_max_comment_created_sql('src.comments_json', 'duckdb')}, '') > {t}"
    )
    # Same text as `_parse_single_review_thread` in github_sync.py.
    body = (
        "array_to_string(list_transform("
        f"list_filter({kept}, lambda cm: trim(COALESCE(cm->>'body', '')) <> ''), "
        "lambda cm: trim(COALESCE(NULLIF(cm->>'$.author.login', ''), 'reviewer') "
        "|| ': ' || COALESCE(cm->>'body', ''))), chr(10) || '---' || chr(10))"
    )
    participants = (
        "CAST(to_json(list_sort(list_distinct(list_filter("
        f"list_transform({kept}, lambda cm: cm->>'$.author.login'), "
        "lambda login: COALESCE(login, '') <> '')))) AS VARCHAR)"
    )
    return {
        "comments_json": (
            f"CASE WHEN {later} THEN CAST(to_json({kept}) AS VARCHAR) "
            "ELSE src.comments_json END"
        ),
        "body": f"CASE WHEN {later} THEN {body} ELSE src.body END",
        "participants_json": (
            f"CASE WHEN {later} THEN {participants} ELSE src.participants_json END"
        ),
        "updated_at": f"CASE WHEN src.updated_at <= {t} THEN src.updated_at END",
        # Resolving a thread leaves no timestamp, so the state at the cutoff is unknown.
        "is_resolved": "CAST(NULL AS BIGINT)",
        "is_outdated": "CAST(NULL AS BIGINT)",
    }


def _timeline_link_sql(t: str, src: str) -> str:
    """Returns a predicate requiring the same-repo timeline event that derived link `src`.

    Mirrors `_derived_issue_pr_link` in db_store.py: `closed_by` needs a
    `ClosedEvent` on the issue naming the PR, `xref` a cross-reference,
    connect, or disconnect event pairing the two.
    """

    def subject_is(kind: str, number_col: str) -> str:
        return (
            f"te.subject_type = '{kind}' AND lower(te.subject) = "
            f"lower(r.full_name || '#' || CAST({number_col} AS VARCHAR))"
        )

    on_issue = "te.item_kind = 'issue' AND te.item_number = src.issue_number"
    on_pr = "te.item_kind = 'pr' AND te.item_number = src.pr_number"
    return (
        f"EXISTS (SELECT 1 FROM {src}timeline_events te "
        f"JOIN {src}repos r ON r.repo_id = te.repo_id "
        f"WHERE te.repo_id = src.repo_id AND te.created_at <= {t} "
        "AND ((src.link_type = 'closed_by' AND te.event_type = 'ClosedEvent' "
        f"AND {on_issue} AND {subject_is('PullRequest', 'src.pr_number')}) "
        "OR (src.link_type = 'xref' AND te.event_type IN "
        "('CrossReferencedEvent', 'ConnectedEvent', 'DisconnectedEvent') "
        f"AND (({on_issue} AND {subject_is('PullRequest', 'src.pr_number')}) "
        f"OR ({on_pr} AND {subject_is('Issue', 'src.issue_number')})))))"
    )


def shadow_specs(as_of: str, src: str) -> dict[str, ShadowSpec]:
    """Returns the as-of view of every time-filtered table, reading base tables from `src`."""
    t = _lit(as_of)

    def until_updated(col: str) -> str:
        return f"CASE WHEN src.updated_at <= {t} THEN src.{col} END"

    def if_before(col: str) -> str:
        return f"CASE WHEN src.{col} <= {t} THEN src.{col} END"

    def same_repo_exists(table: str, cond: str) -> str:
        return (
            f"EXISTS (SELECT 1 FROM {src}{table} x "
            f"WHERE x.repo_id = src.repo_id AND {cond})"
        )

    edited = {"edited_after_as_of": f"COALESCE(src.updated_at > {t}, FALSE)"}
    # A merged PR's head and diff no longer change.
    diff_final = f"(src.updated_at <= {t} OR src.merged_at <= {t})"
    pr_overrides = {
        "state": pr_state_sql("src", as_of),
        "merged_at": if_before("merged_at"),
        "closed_at": if_before("closed_at"),
        "updated_at": if_before("updated_at"),
        "merge_commit_sha": f"CASE WHEN src.merged_at <= {t} THEN src.merge_commit_sha END",
        **{
            col: f"CASE WHEN {diff_final} THEN src.{col} END"
            for col in (
                "head_sha",
                "head_committed_date",
                "additions",
                "deletions",
                "changed_files",
            )
        },
        # The live service rewrites these without bumping `updated_at`, and
        # mergeability also moves with the base branch, so no stored value is safe.
        "mergeable": "CAST(NULL AS VARCHAR)",
        "merge_state_status": "CAST(NULL AS VARCHAR)",
        "live_fetched_at": "CAST(NULL AS VARCHAR)",
        "auto_merge_enabled_at": (
            f"CASE WHEN src.updated_at <= {t} AND src.auto_merge_enabled_at <= {t} "
            "THEN src.auto_merge_enabled_at END"
        ),
        **{
            col: until_updated(col)
            for col in ("is_draft", "labels_json", "review_decision")
        },
    }
    # Timeline-derived links need the event that created them on or before the cutoff.
    timeline_link = _timeline_link_sql(t, src)
    issue_existed = same_repo_exists(
        "issues", f"x.number = src.issue_number AND x.created_at <= {t}"
    )
    pr_existed = same_repo_exists(
        "pull_requests", f"x.number = src.pr_number AND x.created_at <= {t}"
    )
    pr_diff_final = same_repo_exists(
        "pull_requests",
        f"x.number = src.pr_number AND x.created_at <= {t} "
        f"AND (x.updated_at <= {t} OR x.merged_at <= {t})",
    )
    chunk_visible = chunk_visible_sql(as_of, dialect="duckdb", schema=src)
    return {
        "issues": ShadowSpec(
            f"src.created_at <= {t}",
            {
                "state": issue_state_sql("src", as_of),
                "closed_at": if_before("closed_at"),
                "updated_at": if_before("updated_at"),
                "labels_json": until_updated("labels_json"),
                "assignees_json": until_updated("assignees_json"),
            },
            edited,
        ),
        "pull_requests": ShadowSpec(f"src.created_at <= {t}", pr_overrides, edited),
        "pr_files": ShadowSpec(pr_diff_final),
        "reviews": ShadowSpec(f"src.submitted_at <= {t}"),
        "review_threads": ShadowSpec(
            f"src.created_at <= {t}", _review_thread_overrides(t)
        ),
        "comments": ShadowSpec(
            f"src.created_at <= {t}", {"updated_at": if_before("updated_at")}, edited
        ),
        "issue_pr_links": ShadowSpec(
            f"{issue_existed} AND {pr_existed} "
            f"AND (src.link_type IN ('closes', 'references') OR {timeline_link})"
        ),
        "discussions": ShadowSpec(
            f"src.created_at <= {t}",
            {
                "answer_body": until_updated("answer_body"),
                "updated_at": if_before("updated_at"),
            },
            edited,
        ),
        "commits": ShadowSpec(f"src.committed_at <= {t}"),
        "commit_files": ShadowSpec(
            same_repo_exists("commits", f"x.sha = src.sha AND x.committed_at <= {t}")
        ),
        "timeline_events": ShadowSpec(f"src.created_at <= {t}"),
        "chunks": ShadowSpec(
            chunk_visible_sql(as_of, dialect="duckdb", schema=src, alias="src")
        ),
        "chunk_embeddings": ShadowSpec(
            f"EXISTS (SELECT 1 FROM {src}chunks c "
            f"WHERE c.chunk_id = src.chunk_id AND {chunk_visible})"
        ),
        **{name: ShadowSpec("FALSE") for name in EMPTY_TABLES},
    }


def duckdb_shadow_sql(as_of: str, table_columns: Mapping[str, Sequence[str]]) -> str:
    """Returns DuckDB DDL defining each `kb.<table>` as the as-of view of `kb_src.<table>`.

    Every table gets a view, so every `kb.*` name that the normal `init.sql`
    resolves still resolves.
    """
    src = f"{AS_OF_SOURCE_ALIAS}."
    specs = shadow_specs(as_of, src)
    statements = ["CREATE SCHEMA IF NOT EXISTS kb;"]
    for table, columns in table_columns.items():
        spec = specs.get(
            table, ShadowSpec("TRUE" if table in PASSTHROUGH_TABLES else "FALSE")
        )
        select_list = [
            f"{spec.overrides[col]} AS {quote_ident(col)}"
            if col in spec.overrides
            else f"src.{quote_ident(col)}"
            for col in columns
        ]
        select_list.extend(
            f"{expr} AS {quote_ident(name)}" for name, expr in spec.extras.items()
        )
        q_table = quote_ident(table)
        statements.append(
            f"CREATE OR REPLACE VIEW kb.{q_table} AS SELECT {', '.join(select_list)} "
            f"FROM {src}{q_table} AS src WHERE {spec.where};"
        )
    return "\n".join(statements) + "\n"


def render_as_of_init_sql(
    init_sql: str, as_of: str, table_columns: Mapping[str, Sequence[str]]
) -> str:
    """Rewrites a rendered `init.sql` so every `kb.*` reference reads the as-of views.

    Raises:
        ValueError: If `init_sql` lacks exactly one `AS kb` attach clause.
    """
    if init_sql.count(KB_ATTACH_SUFFIX) != 1:
        raise ValueError("init.sql has no single `AS kb` attach clause to re-point.")
    head, tail = init_sql.split(KB_ATTACH_SUFFIX)
    attach = f"AS {AS_OF_SOURCE_ALIAS} (TYPE SQLITE, READ_ONLY);\n"
    return head + attach + duckdb_shadow_sql(as_of, table_columns) + tail
