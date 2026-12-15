#!/usr/bin/env python3
"""Shared DuckDB CLI resolution, execution, JSON parsing, prose wrapping, and rendering."""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from .models import UNTRUSTED_PROSE_COLUMNS, wrap_untrusted_text
except ImportError:
    from models import (  # type: ignore[no-redef]
        UNTRUSTED_PROSE_COLUMNS,
        wrap_untrusted_text,
    )

_STARTUP_HOME = Path.home()

_REL_CANDIDATES: tuple[Path, ...] = (
    Path(".local/share/mise/installs/github-duckdb-duckdb/2/duckdb"),
    Path(".local/share/mise/installs/duckdb/2/duckdb"),
    Path(".local/share/mise/installs/duckdb/latest/duckdb"),
    Path("cmd/duckdb"),
    Path(".local/bin/duckdb"),
)

_SOURCE_REF_KEYS: tuple[str, ...] = (
    "item_key",
    "source_ref",
    "repo_full_name",
    "repo",
    "full_name",
)


def _candidate_bases(which_bin: str | None) -> list[Path]:
    """Returns deduplicated base directories to probe for a DuckDB binary."""
    bases: list[Path] = []
    seen: set[Path] = set()
    for raw in (Path.home(), _STARTUP_HOME):
        if raw not in seen:
            seen.add(raw)
            bases.append(raw)
    if which_bin:
        parent = Path(which_bin).expanduser().resolve().parent
        for anc in (parent, parent.parent):
            if anc not in seen:
                seen.add(anc)
                bases.append(anc)
    return bases


def resolve_bin(explicit: str | None = None) -> str:
    """Resolves the DuckDB v2.0 CLI binary consistently across CLI, client, and server."""
    if explicit and explicit.strip():
        return explicit.strip()
    env_bin = os.environ.get("DUCKDB_BIN", "").strip()
    if env_bin:
        return env_bin

    which_bin = shutil.which("duckdb")
    for base in _candidate_bases(which_bin):
        for rel in _REL_CANDIDATES:
            candidate = base / rel
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)

    homebrew = Path("/opt/homebrew/bin/duckdb")
    if homebrew.is_file() and os.access(homebrew, os.X_OK):
        return str(homebrew)
    return which_bin or str(_STARTUP_HOME / ".local" / "bin" / "duckdb")


def run_duckdb(
    init_sql_path: Path,
    fmt_flag: str,
    query: str,
    *,
    timeout_s: float = 60.0,
    duckdb_bin: str | None = None,
) -> subprocess.CompletedProcess[str] | None:
    """Runs one read-only DuckDB query, returning None on launch or timeout error."""
    argv = [
        resolve_bin(duckdb_bin),
        "-batch",
        "-dark-mode",
        "-no-agent",
        "-no-stdin",
        "-init",
        str(init_sql_path),
        fmt_flag,
        ":memory:",
        query,
    ]
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"Error executing duckdb: {exc}\n")
        return None


def parse_duckdb_json(stdout: str) -> list[dict[str, Any]]:
    """Parses `duckdb -json` output (one JSON array per statement) into the last result set."""
    rows: list[dict[str, Any]] = []
    decoder = json.JSONDecoder()
    idx = 0
    text = stdout.strip()
    while idx < len(text):
        parsed, end = decoder.raw_decode(text, idx)
        if isinstance(parsed, list):
            rows = [r for r in parsed if isinstance(r, dict)]
        idx = end
        while idx < len(text) and text[idx].isspace():
            idx += 1
    return rows


def sql_source_ref(row: Mapping[str, Any], col: str) -> str:
    """Picks the most specific identifier of `row` to label wrapped untrusted prose."""
    for key in _SOURCE_REF_KEYS:
        val = row.get(key)
        if isinstance(val, str) and val:
            return val
    return f"packrat:sql:{col}"


def wrap_untrusted_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Wraps string values of untrusted prose columns in `<untrusted_repo_content>`."""
    wrapped: list[dict[str, Any]] = []
    for row in rows:
        out = dict(row)
        for col, val in row.items():
            if isinstance(val, str) and col.lower() in UNTRUSTED_PROSE_COLUMNS:
                out[col] = wrap_untrusted_text(sql_source_ref(row, col), val)
        wrapped.append(out)
    return wrapped


def _cell_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def _render_csv(cols: list[str], rows: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(cols)
    for row in rows:
        writer.writerow([_cell_text(row.get(c)) for c in cols])
    return buf.getvalue()


def _render_markdown(cols: list[str], cells: list[list[str]]) -> str:
    esc = [[c.replace("|", "\\|") for c in r] for r in cells]
    lines = [
        "| " + " | ".join(cols) + " |",
        "|" + "|".join("---" for _ in cols) + "|",
    ]
    lines.extend("| " + " | ".join(r) + " |" for r in esc)
    return "\n".join(lines) + "\n"


def _render_box(cols: list[str], cells: list[list[str]]) -> str:
    widths = [max(len(c), *(len(r[i]) for r in cells)) for i, c in enumerate(cols)]
    border = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    header = "|" + "|".join(f" {c.ljust(w)} " for c, w in zip(cols, widths)) + "|"
    lines = [border, header, border]
    lines.extend(
        "|" + "|".join(f" {v.ljust(w)} " for v, w in zip(r, widths)) + "|"
        for r in cells
    )
    lines.append(border)
    return "\n".join(lines) + "\n"


def render_table(rows: list[dict[str, Any]], fmt: str) -> str:
    """Renders rows as `json`, `csv`, `markdown`, or `box` text without truncating cells."""
    if fmt == "json":
        return json.dumps(rows, ensure_ascii=False, indent=2) + "\n"
    if not rows:
        return ""
    cols = list(rows[0].keys())
    if fmt == "csv":
        return _render_csv(cols, rows)
    cells = [
        [_cell_text(row.get(c)).replace("\n", "\\n") for c in cols] for row in rows
    ]
    if fmt == "markdown":
        return _render_markdown(cols, cells)
    return _render_box(cols, cells)
