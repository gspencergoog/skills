#!/usr/bin/env python3
"""Prepares deterministic context for /design-review runs.

Classifies target inputs (design-doc, code-architecture, or conformance),
evaluates One-Way vs. Two-Way Door reversibility, stages Markdown files via
context-indexer with file:// and repo-root link post-resolution, and collects
module architecture metrics (import cycles, cognitive complexity hotspots, and
read-only packrat churn).
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlparse

_CONTEXT_INDEXER_SCRIPTS = (
    Path(__file__).resolve().parents[2] / "context-indexer" / "scripts"
)
if str(_CONTEXT_INDEXER_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_CONTEXT_INDEXER_SCRIPTS))

import diff_weight

VALID_MODES = ("design-doc", "code-architecture", "conformance")
PROSE_SUFFIXES = frozenset({".md", ".mdx", ".rst", ".adoc", ".txt"})
CODE_SUFFIXES = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".dart", ".swift", ".kt", ".cc", ".cpp", ".h"}
)
SKIP_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        "dist",
        "build",
        ".dart_tool",
    }
)
PUBLIC_MANIFEST_NAMES = frozenset(
    {
        "package.json",
        "pubspec.yaml",
        "pyproject.toml",
        "Cargo.toml",
        "public_skills.json",
    }
)

MAX_COMPLEXITY_HOTSPOTS = 20
MAX_CC_BISECT_CALLS = 20
_CC_TIMEOUT_SECONDS = 30

ONE_WAY_DOOR_PATTERNS: tuple[tuple[str, str], ...] = (
    (
        "persisted-schema",
        r"\b(?:CREATE\s+TABLE|ALTER\s+TABLE|sqlite3?|postgres|spanner|migration\s+schema)\b",
    ),
    (
        "wire-protocol",
        r"\b(?:protobuf|json-rpc|wire\s+(?:format|envelope|protocol)|websocket|sse|openapi|graphql\s+schema)\b",
    ),
    (
        "public-contract",
        r"\b(?:public\s+api|breaking\s+change|public_skills\.json|exported\s+interface|cli\s+contract)\b",
    ),
    (
        "trust-boundary",
        r"\b(?:trust\s+boundary|authentication|authorization|credential|sandbox\s+(?:boundary|escape|isolation|policy)|csrf|csp)\b",
    ),
    (
        "cross-repo-split",
        r"\b(?:cross-repo|companion\s+pr|multi-repo|package\s+split)\b",
    ),
)

_COMPILED_DOOR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pat, re.IGNORECASE)) for name, pat in ONE_WAY_DOOR_PATTERNS
)
_DECISION_LINE_RE = re.compile(
    r"^\s*(?:[-*+]|\d+\.)\s+\*\*(?P<id>[DQ]\d+[^*]*)\*\*:?\s*(?P<rest>.+)$"
)
_ASSUMED_TAG_RE = re.compile(r"\[assumed(?::[^\]]*)?\]", re.IGNORECASE)
_DEFERRED_HEADING_RE = re.compile(
    r"^(?P<hashes>#{2,3})\s+Deferred\s+Decisions\b", re.IGNORECASE
)
_EXCLUDED_DOOR_HEADING_RE = re.compile(
    r"^(?P<hashes>#{2,3})\s+(?:(?:Explicit\s+)?Non-Goals|Anti-Goals|Deferred\s+Decisions)\b",
    re.IGNORECASE,
)
_ATX_HEADING_RE = re.compile(r"^(?P<hashes>#{1,6})\s+")
_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+(?P<text>.+)$")
_FENCE_RE = re.compile(r"^\s*(?P<fence>`{3,}|~{3,})(?P<rest>.*)$")


@dataclass(frozen=True)
class DoorClassification:
    """Reversibility classification and recommended review depth flags.

    Attributes:
        overall: Either 'one-way' or 'two-way'.
        signals: Matched signal identifiers explaining the classification.
        recommended_flags: Suggested review flags (['--panel'] for one-way).
    """

    overall: str
    signals: list[str]
    recommended_flags: list[str]


def _is_json_schema_file(path: Path) -> bool:
    """Returns whether path is a JSON Schema document."""
    if path.name.endswith(".schema.json"):
        return True
    if path.suffix.lower() != ".json" or not path.is_file():
        return False
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:4096]
    except OSError:
        return False
    return '"$schema"' in head and "json-schema.org" in head


def _is_prose_or_schema(path: Path) -> bool:
    """Returns whether path is a prose document or JSON Schema file."""
    return path.suffix.lower() in PROSE_SUFFIXES or _is_json_schema_file(path)


def classify_target_mode(targets: Sequence[Path], against_spec: Path | None) -> str:
    """Classifies the review mode from target paths and optional governing spec.

    Args:
        targets: Target files or directories under review.
        against_spec: Optional governing specification path for conformance checks.

    Returns:
        One of 'design-doc', 'code-architecture', or 'conformance'.
    """
    if against_spec is not None:
        return "conformance"
    if all(t.is_file() and _is_prose_or_schema(t) for t in targets):
        return "design-doc"
    return "code-architecture"


def _walk_directory_files(directory: Path) -> list[Path]:
    """Collects non-ignored files recursively under directory."""
    collected: list[Path] = []
    for entry in sorted(directory.rglob("*")):
        if entry.is_file() and not any(part in SKIP_DIRS for part in entry.parts):
            collected.append(entry)
    return collected


def _collect_target_files(targets: Sequence[Path]) -> list[Path]:
    """Expands file and directory targets into a deduplicated file list."""
    seen: set[Path] = set()
    files: list[Path] = []
    for target in targets:
        candidates = [target] if target.is_file() else _walk_directory_files(target)
        for item in candidates:
            resolved = item.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(resolved)
    return files


def _rel_posix_path(path: Path, repo_root: Path | None = None) -> str:
    """Formats path as a root-relative POSIX path for diff_weight helpers."""
    if repo_root is not None:
        for candidate, root in (
            (path, repo_root),
            (path.resolve(), repo_root.resolve()),
        ):
            try:
                return PurePosixPath(candidate.relative_to(root)).as_posix()
            except ValueError:
                continue
    if not path.is_absolute():
        return PurePosixPath(path).as_posix()
    return PurePosixPath(path.name).as_posix()


def _count_file_substantive_lines(
    path: Path, repo_root: Path | None = None
) -> float:
    """Computes weighted non-blank lines for a single file."""
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return 0.0
    if _is_prose_or_schema(path):
        return float(sum(1 for ln in lines if ln.strip()))
    if path.suffix.lower() not in CODE_SUFFIXES:
        return 0.0
    rel_path = _rel_posix_path(path, repo_root)
    if diff_weight.classify_low_content_path(rel_path) is not None:
        return 0.0
    code_lines = sum(1 for ln in lines if diff_weight.is_logic_line(ln))
    weight = (
        diff_weight.TEST_LINE_WEIGHT
        if diff_weight.is_test_path(rel_path)
        else 1.0
    )
    return code_lines * weight


def count_substantive_lines(
    files: Sequence[Path], repo_root: Path | None = None
) -> int:
    """Returns total rounded substantive lines across files."""
    return round(sum(_count_file_substantive_lines(f, repo_root) for f in files))


def _has_public_surface_file(files: Sequence[Path]) -> bool:
    """Returns whether files include package manifests or schema definitions."""
    for path in files:
        if (
            path.name in PUBLIC_MANIFEST_NAMES
            or path.suffix.lower() == ".proto"
            or _is_json_schema_file(path)
        ):
            return True
    return False


def _next_excluded_door_level(line: str, active_level: int) -> int | None:
    """Returns updated excluded-section heading level if line is a heading, else None."""
    heading = _ATX_HEADING_RE.match(line)
    if not heading:
        return None
    excluded = _EXCLUDED_DOOR_HEADING_RE.match(line)
    if excluded:
        return len(excluded.group("hashes"))
    if active_level and len(heading.group("hashes")) <= active_level:
        return 0
    return active_level


def _strip_non_normative_markdown(text: str) -> str:
    """Strips fenced code blocks and Non-Goals, Anti-Goals, and Deferred Decisions."""
    kept: list[str] = []
    active_level = 0
    for line in _iter_non_fenced_lines(text.splitlines()):
        next_level = _next_excluded_door_level(line, active_level)
        if next_level is not None:
            active_level = next_level
            if active_level == 0:
                kept.append(line)
            continue
        if not active_level:
            kept.append(line)
    return "\n".join(kept)


def classify_door_reversibility(
    text: str,
    substantive_lines: int,
    is_code_public_surface: bool,
) -> DoorClassification:
    """Classifies architectural reversibility into one-way or two-way doors.

    Args:
        text: Combined text of the target specification or module interfaces.
        substantive_lines: Weighted line count of the target.
        is_code_public_surface: Whether target files include public manifests/schemas.

    Returns:
        A DoorClassification with matched signals and recommended flags.
    """
    normative_text = _strip_non_normative_markdown(text)
    signals = [
        name for name, regex in _COMPILED_DOOR_PATTERNS if regex.search(normative_text)
    ]
    if is_code_public_surface and "public-contract" not in signals:
        signals.append("public-contract")
    if substantive_lines > 400:
        signals.append("large-spec")
    if signals:
        return DoorClassification(
            overall="one-way", signals=signals, recommended_flags=["--panel"]
        )
    return DoorClassification(overall="two-way", signals=[], recommended_flags=[])


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Reads newline-delimited JSON objects from path if present."""
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if raw.strip():
            rows.append(json.loads(raw))
    return rows


def _broken_entry(row: dict[str, Any], reason: str) -> dict[str, Any]:
    """Formats a broken link dictionary from a staged link row."""
    return {
        "file_path": row.get("file_path", ""),
        "line_num": row.get("line_num", 0),
        "label": row.get("label", ""),
        "raw_target": row.get("raw_target", ""),
        "reason": reason,
    }


def _check_file_uri_link(row: dict[str, Any]) -> dict[str, Any] | None:
    """Validates a file:// link target directly on disk, stripping #L... anchors."""
    raw_target = str(row.get("raw_target", ""))
    parsed = urlparse(raw_target)
    fs_path = Path(unquote(parsed.path))
    if fs_path.exists():
        return None
    return _broken_entry(row, "missing_file")


def _is_outside_root(file_path_str: str, repo_root: Path) -> bool:
    """Returns whether file_path_str refers to an absolute path outside repo_root."""
    candidate = Path(file_path_str)
    if not candidate.is_absolute():
        return False
    try:
        candidate.resolve().relative_to(repo_root.resolve())
        return False
    except ValueError:
        return True


def _recheck_external_relative_link(
    row: dict[str, Any], repo_root: Path
) -> dict[str, Any] | None:
    """Re-evaluates a broken relative link from an external artifact against repo_root."""
    raw_target = str(row.get("raw_target", ""))
    path_part = raw_target.split("#", 1)[0].strip()
    if path_part and (repo_root / path_part).exists():
        return None
    return _broken_entry(row, str(row.get("reason") or "missing_file"))


def _load_staged_slugs(md_links_path: Path) -> dict[str, set[str]]:
    """Loads {file_path: {anchor_slug, ...}} from sibling md_sections.jsonl."""
    slugs: dict[str, set[str]] = {}
    for row in _read_jsonl(md_links_path.parent / "md_sections.jsonl"):
        fpath = str(row.get("file_path", ""))
        slug = str(row.get("anchor_slug", ""))
        slugs.setdefault(fpath, set())
        if slug:
            slugs[fpath].add(slug)
    return slugs


def _resolve_single_link_row(
    row: dict[str, Any], repo_root: Path, slugs_by_file: dict[str, set[str]]
) -> dict[str, Any] | None:
    """Resolves one md_links.jsonl entry, returning a broken record or None."""
    raw_target = str(row.get("raw_target", ""))
    if raw_target.startswith("file://"):
        return _check_file_uri_link(row)
    if row.get("is_external"):
        return None
    is_missing = row.get("target_exists") is False or bool(row.get("broken"))
    if is_missing:
        if _is_outside_root(str(row.get("file_path", "")), repo_root):
            return _recheck_external_relative_link(row, repo_root)
        return _broken_entry(row, str(row.get("reason") or "missing_file"))
    anchor = str(row.get("anchor", ""))
    t_path = str(row.get("target_path", ""))
    if anchor and t_path in slugs_by_file and anchor not in slugs_by_file[t_path]:
        return _broken_entry(row, "broken_anchor")
    return None


def _candidate_link_paths(row: dict[str, Any], repo_root: Path) -> list[Path]:
    """Builds candidate filesystem paths from one staged md_links.jsonl row."""
    raw_str = str(row.get("raw_target", "")).strip()
    token = raw_str.split()[0].strip("<>") if raw_str else ""
    if token.startswith("file://"):
        parsed = urlparse(token)
        return [Path(unquote(parsed.path))]
    if row.get("is_external"):
        return []
    candidates: list[Path] = []
    for raw_part in (
        str(row.get("target_path", "")).strip(),
        token.split("#", 1)[0].strip(),
    ):
        if not raw_part or raw_part.startswith("#"):
            continue
        p = Path(raw_part)
        candidates.append(p if p.is_absolute() else repo_root / p)
    return candidates


def _resolve_linked_code_path(row: dict[str, Any], repo_root: Path) -> Path | None:
    """Resolves a staged link row to an existing in-repo code file, or None."""
    resolved_root = repo_root.resolve()
    for cand in _candidate_link_paths(row, repo_root):
        try:
            resolved = cand.resolve()
            rel = resolved.relative_to(resolved_root)
        except (OSError, ValueError):
            continue
        if (
            resolved.is_file()
            and resolved.suffix.lower() in CODE_SUFFIXES
            and not any(part in SKIP_DIRS for part in rel.parts)
        ):
            return resolved
    return None


def _extract_linked_code_files(md_links_path: Path, repo_root: Path) -> list[Path]:
    """Extracts deduplicated existing in-repo code files linked in md_links.jsonl."""
    seen: set[Path] = set()
    for row in _read_jsonl(md_links_path):
        resolved = _resolve_linked_code_path(row, repo_root)
        if resolved is not None:
            seen.add(resolved)
    return sorted(seen)


def resolve_staged_links(md_links_path: Path, repo_root: Path) -> list[dict[str, Any]]:
    """Post-processes md_links.jsonl for file:// URIs, external artifacts, and anchors.

    Args:
        md_links_path: Path to md_links.jsonl produced by stage_markdown.py.
        repo_root: Repository root directory for workspace-relative fallback checks.

    Returns:
        List of genuinely broken link records.
    """
    slugs_by_file = _load_staged_slugs(md_links_path)
    broken: list[dict[str, Any]] = []
    for row in _read_jsonl(md_links_path):
        issue = _resolve_single_link_row(row, repo_root, slugs_by_file)
        if issue is not None:
            broken.append(issue)
    return broken


def _iter_non_fenced_lines(lines: Sequence[str]) -> Iterator[str]:
    """Yields lines outside Markdown backtick or tilde fenced code blocks."""
    fence_char = ""
    fence_len = 0
    for line in lines:
        match = _FENCE_RE.match(line)
        if not fence_char:
            if match:
                fence = match.group("fence")
                fence_char = fence[0]
                fence_len = len(fence)
                continue
            yield line
            continue
        if (
            match
            and match.group("fence")[0] == fence_char
            and len(match.group("fence")) >= fence_len
            and not match.group("rest").strip()
        ):
            fence_char = ""
            fence_len = 0


def _read_non_fenced_lines(path: Path) -> list[str]:
    """Reads non-fenced lines from a Markdown file, returning empty on OSError."""
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    return list(_iter_non_fenced_lines(raw_lines))


def _extract_settled_decisions(md_files: Sequence[Path]) -> list[str]:
    """Extracts recorded D<n> or Q<n> decision lines from Markdown files."""
    decisions: list[str] = []
    for path in md_files:
        for line in _read_non_fenced_lines(path):
            match = _DECISION_LINE_RE.match(line)
            if match:
                decisions.append(
                    f"{match.group('id').strip()}: {match.group('rest').strip()}"
                )
    return decisions


def _next_deferred_level(line: str, active_level: int) -> int | None:
    """Returns updated Deferred Decisions heading level if line is a heading, else None."""
    heading = _ATX_HEADING_RE.match(line)
    if not heading:
        return None
    deferred_head = _DEFERRED_HEADING_RE.match(line)
    if deferred_head:
        return len(deferred_head.group("hashes"))
    if active_level and len(heading.group("hashes")) <= active_level:
        return 0
    return active_level


def _extract_file_deferred_decisions(lines: Sequence[str]) -> list[str]:
    """Extracts bullet items under Deferred Decisions headings from non-fenced lines."""
    deferred: list[str] = []
    active_level = 0
    for line in lines:
        next_level = _next_deferred_level(line, active_level)
        if next_level is not None:
            active_level = next_level
            continue
        if not active_level:
            continue
        bullet = _BULLET_LINE_RE.match(line)
        if bullet:
            deferred.append(bullet.group("text").strip())
    return deferred


def _extract_deferred_decisions(md_files: Sequence[Path]) -> list[str]:
    """Extracts bullet items under '## Deferred Decisions' or '### Deferred Decisions'."""
    deferred: list[str] = []
    for path in md_files:
        deferred.extend(_extract_file_deferred_decisions(_read_non_fenced_lines(path)))
    return deferred


def _extract_assumed_defaults(md_files: Sequence[Path]) -> list[str]:
    """Extracts non-fenced lines containing inline '[assumed]' or '[assumed: ...]' tags."""
    assumed: list[str] = []
    for path in md_files:
        for line in _read_non_fenced_lines(path):
            if _ASSUMED_TAG_RE.search(line):
                assumed.append(line.strip())
    return assumed


def _format_stage_input(path: Path, repo_root: Path) -> str:
    """Formats path as repo-relative when inside repo_root, else absolute."""
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


def _stage_markdown_script() -> Path:
    """Returns the sibling context-indexer stage_markdown.py path."""
    return (
        Path(__file__).resolve().parents[2]
        / "context-indexer"
        / "scripts"
        / "stage_markdown.py"
    )


def stage_design_markdown(
    md_files: Sequence[Path],
    repo_root: Path,
    scratch_dir: Path,
) -> dict[str, Any]:
    """Stages Markdown documents via stage_markdown.py and resolves links.

    Args:
        md_files: Markdown files to stage.
        repo_root: Target repository root directory.
        scratch_dir: Output scratch directory.

    Returns:
        Dictionary summarizing staged chunks, sections, links, Mermaid count, and decisions.
    """
    if not md_files:
        return {
            "staged_dir": None,
            "chunks": [],
            "section_count": 0,
            "broken_links": [],
            "mermaid_count": 0,
            "settled_decisions": [],
            "deferred_decisions": [],
            "assumed_defaults": [],
        }
    staged_dir = scratch_dir / "staged_md"
    staged_dir.mkdir(parents=True, exist_ok=True)
    total_lines = sum(
        len(p.read_text(encoding="utf-8", errors="ignore").splitlines())
        for p in md_files
    )
    cmd = [
        sys.executable,
        str(_stage_markdown_script()),
        "--root",
        str(repo_root.resolve()),
        "--output-dir",
        str(staged_dir),
    ]
    if total_lines > 500:
        cmd.append("--split-chunks")
    cmd.extend(_format_stage_input(p, repo_root) for p in md_files)
    subprocess.run(cmd, check=True, capture_output=True, text=True)

    sections = _read_jsonl(staged_dir / "md_sections.jsonl")
    non_empty_inputs = any(
        p.read_text(encoding="utf-8", errors="ignore").strip() for p in md_files
    )
    if non_empty_inputs and not sections:
        raise RuntimeError(
            "stage_markdown.py produced zero sections for non-empty Markdown input."
        )
    code_blocks = _read_jsonl(staged_dir / "md_code_blocks.jsonl")
    mermaid_count = sum(
        1
        for b in code_blocks
        if str(b.get("lang", b.get("language", ""))).lower() == "mermaid"
    )
    chunks = sorted(p.name for p in staged_dir.glob("md_chunk_*.md"))
    return {
        "staged_dir": str(staged_dir),
        "chunks": chunks,
        "section_count": len(sections),
        "broken_links": resolve_staged_links(staged_dir / "md_links.jsonl", repo_root),
        "mermaid_count": mermaid_count,
        "settled_decisions": _extract_settled_decisions(md_files),
        "deferred_decisions": _extract_deferred_decisions(md_files),
        "assumed_defaults": _extract_assumed_defaults(md_files),
    }


def _module_name_for_py(py_file: Path, base_root: Path) -> str:
    """Computes a dotted module identifier relative to base_root."""
    rel = py_file.resolve().relative_to(base_root.resolve())
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) or py_file.stem


def _imported_module_names(node: ast.AST) -> list[str]:
    """Returns candidate dotted module names referenced by an import AST node."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module:
        return [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
    return []


def _extract_import_targets(tree: ast.AST, known_modules: dict[str, str]) -> set[str]:
    """Extracts internal module dependencies from an AST."""
    deps: set[str] = set()
    for node in ast.walk(tree):
        for raw_name in _imported_module_names(node):
            if raw_name in known_modules:
                deps.add(known_modules[raw_name])
    return deps


def _find_graph_cycles(adj: dict[str, set[str]]) -> list[list[str]]:
    """Finds elementary import cycles across a small module adjacency graph."""
    visited: set[str] = set()
    active: list[str] = []
    active_set: set[str] = set()
    cycles: list[list[str]] = []

    def visit(node: str) -> None:
        visited.add(node)
        active.append(node)
        active_set.add(node)
        for nxt in sorted(adj.get(node, ())):
            if nxt in active_set:
                idx = active.index(nxt)
                cycles.append([*active[idx:], nxt])
            elif nxt not in visited:
                visit(nxt)
        active.pop()
        active_set.remove(node)

    for start in sorted(adj):
        if start not in visited:
            visit(start)
    return cycles


def find_python_import_cycles(
    code_files: Sequence[Path], repo_root: Path
) -> list[list[str]]:
    """Detects circular import chains among Python files in code_files."""
    py_files = [
        f
        for f in code_files
        if f.suffix == ".py"
        and not diff_weight.is_test_path(_rel_posix_path(f, repo_root))
    ]
    if len(py_files) < 2:
        return []
    known: dict[str, str] = {}
    file_labels: dict[Path, str] = {}
    for py_file in py_files:
        try:
            label = py_file.resolve().relative_to(repo_root.resolve()).as_posix()
            mod_name = _module_name_for_py(py_file, repo_root)
        except ValueError:
            label = py_file.name
            mod_name = py_file.stem
        file_labels[py_file] = label
        known[mod_name] = label
        known[py_file.stem] = label

    adj: dict[str, set[str]] = {}
    for py_file, label in file_labels.items():
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8", errors="ignore"))
        except SyntaxError:
            continue
        deps = _extract_import_targets(tree, known)
        deps.discard(label)
        adj[label] = deps
    return _find_graph_cycles(adj)


def _sort_and_cap_hotspots(hotspots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sorts complexity hotspots by descending score and caps to top entries."""
    hotspots.sort(key=lambda h: (-h["score"], h["file"], h["line"], h["function"]))
    return hotspots[:MAX_COMPLEXITY_HOTSPOTS]


def _run_cc_command(
    script: Path, targets: Sequence[str]
) -> tuple[list[dict[str, Any]], bool]:
    """Runs cognitive_complexity.py on targets and returns (hotspots, succeeded)."""
    try:
        res = subprocess.run(
            [sys.executable, str(script), "--format", "json", "-t", "15", *targets],
            capture_output=True,
            text=True,
            check=False,
            timeout=_CC_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return [], False
    if res.stdout.strip():
        try:
            payload = json.loads(res.stdout)
        except json.JSONDecodeError:
            return [], False
        return _extract_complexity_hotspots(payload), True
    return [], res.returncode != 2


def _probe_cc_bisect(
    script: Path, targets: Sequence[str], budget: list[int]
) -> list[dict[str, Any]]:
    """Recursively bisects targets to isolate parse-failing files within budget."""
    if not targets or budget[0] <= 0:
        return []
    budget[0] -= 1
    hotspots, ok = _run_cc_command(script, targets)
    if ok or len(targets) == 1:
        return hotspots
    mid = len(targets) // 2
    left = _probe_cc_bisect(script, targets[:mid], budget)
    right = _probe_cc_bisect(script, targets[mid:], budget)
    return left + right


def _probe_cognitive_complexity(
    code_files: Sequence[Path], repo_root: Path | None = None
) -> tuple[list[dict[str, Any]], bool]:
    """Runs cognitive_complexity.py when available and returns top functions > 15."""
    script = (
        Path(__file__).resolve().parents[2]
        / "cognitive-complexity"
        / "scripts"
        / "cognitive_complexity.py"
    )
    supported = [
        str(f)
        for f in code_files
        if f.suffix.lower()
        in {".py", ".ts", ".tsx", ".js", ".dart", ".swift", ".kt", ".cc", ".cpp"}
        and not diff_weight.is_test_path(_rel_posix_path(f, repo_root))
    ]
    if not script.is_file() or not supported:
        return [], False
    hotspots, ok = _run_cc_command(script, supported)
    if not ok and len(supported) > 1:
        mid = len(supported) // 2
        budget = [MAX_CC_BISECT_CALLS]
        hotspots = _sort_and_cap_hotspots(
            _probe_cc_bisect(script, supported[:mid], budget)
            + _probe_cc_bisect(script, supported[mid:], budget)
        )
    return hotspots, True


def _hotspot_from_fn(fpath: str, fn: dict[str, Any]) -> dict[str, Any] | None:
    """Converts a cognitive_complexity function dict into a hotspot if score > 15."""
    score = int(fn.get("score", fn.get("complexity", 0)))
    if score <= 15:
        return None
    raw_line = fn.get("line")
    line_num = int(raw_line if raw_line is not None else fn.get("line_number") or 0)
    return {
        "file": fpath,
        "function": fn.get("name", ""),
        "score": score,
        "line": line_num,
    }


def _extract_complexity_hotspots(payload: Any) -> list[dict[str, Any]]:
    """Extracts top functions exceeding score 15 from cognitive_complexity JSON."""
    if isinstance(payload, dict):
        items = payload.get("files", [])
    elif isinstance(payload, list):
        items = payload
    else:
        items = []
    hotspots: list[dict[str, Any]] = []
    for file_entry in items:
        if not isinstance(file_entry, dict):
            continue
        fpath = file_entry.get("file") or file_entry.get("path", "")
        for fn in file_entry.get("functions", []):
            entry = _hotspot_from_fn(fpath, fn)
            if entry is not None:
                hotspots.append(entry)
    return _sort_and_cap_hotspots(hotspots)


def _probe_packrat_hotspots(
    code_files: Sequence[Path], repo_root: Path
) -> tuple[list[dict[str, Any]], str, bool]:
    """Queries packrat_context.py read-only for historical file churn hotspots."""
    packrat_dir = Path(__file__).resolve().parents[2] / "code-review" / "scripts"
    if not (packrat_dir / "packrat_context.py").is_file() or not code_files:
        return [], "", False
    if str(packrat_dir) not in sys.path:
        sys.path.insert(0, str(packrat_dir))
    import packrat_context  # type: ignore[import-not-found]

    rel_paths: list[str] = []
    for f in code_files:
        try:
            rel_paths.append(f.resolve().relative_to(repo_root.resolve()).as_posix())
        except ValueError:
            continue
    if not rel_paths:
        return [], "", True
    probe = packrat_context.probe_packrat(repo_root)
    if probe.status != "ready" or not probe.db_path or not probe.repo:
        return [], str(probe.user_note or ""), True
    ctx = packrat_context.query_changed_files_context(
        Path(probe.db_path),
        probe.repo,
        rel_paths,
        probe=probe,
        root=repo_root,
    )
    return list(ctx.get("hotspots", []))[:10], str(probe.user_note or ""), True


def collect_code_metrics(code_files: Sequence[Path], repo_root: Path) -> dict[str, Any]:
    """Collects architectural metrics for code files with graceful tool fallback.

    Args:
        code_files: Non-prose files belonging to the target module(s) or linked by spec.
        repo_root: Repository root directory.

    Returns:
        Dictionary of file count, import cycles, complexity hotspots, packrat hotspots, and tool status.
    """
    if not code_files:
        return {
            "file_count": 0,
            "high_complexity_functions": [],
            "dependency_cycles": [],
            "packrat_hotspots": [],
            "tools_used": [],
            "skipped_probes": [],
            "_user_note": "",
        }
    tools_used: list[str] = []
    skipped_probes: list[str] = []
    if shutil.which("sem"):
        tools_used.append("sem")
    else:
        skipped_probes.append("sem")

    hotspots, cc_ran = _probe_cognitive_complexity(code_files, repo_root)
    (tools_used if cc_ran else skipped_probes).append("cognitive-complexity")
    packrat_hotspots, user_note, pk_ran = _probe_packrat_hotspots(code_files, repo_root)
    (tools_used if pk_ran else skipped_probes).append("packrat")

    return {
        "file_count": len(code_files),
        "high_complexity_functions": hotspots,
        "dependency_cycles": find_python_import_cycles(code_files, repo_root),
        "packrat_hotspots": packrat_hotspots,
        "tools_used": tools_used,
        "skipped_probes": skipped_probes,
        "_user_note": user_note,
    }


def _read_combined_text(files: Sequence[Path], max_bytes_per_file: int = 32768) -> str:
    """Reads bounded text snippets per file, stripping non-normative Markdown."""
    chunks: list[str] = []
    for path in files[:40]:
        try:
            raw = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if path.suffix.lower() in {".md", ".mdx"}:
            raw = _strip_non_normative_markdown(raw)
        chunks.append(raw[:max_bytes_per_file])
    return "\n".join(chunks)


def _resolve_one_path(raw: str | Path, repo_root: Path) -> Path:
    """Resolves raw against repo_root when relative."""
    p = Path(raw)
    return p.resolve() if p.is_absolute() else (repo_root / p).resolve()


def _resolve_cli_inputs(
    targets: Sequence[str], against_spec: Path | None, repo_root: Path
) -> tuple[list[Path], Path | None]:
    """Resolves and validates target paths and optional --against spec."""
    resolved_targets: list[Path] = []
    for raw in targets:
        resolved = _resolve_one_path(raw, repo_root)
        if not resolved.exists():
            raise FileNotFoundError(f"Target path does not exist: {raw}")
        resolved_targets.append(resolved)
    if against_spec is None:
        return resolved_targets, None
    resolved_against = _resolve_one_path(against_spec, repo_root)
    if not resolved_against.is_file():
        raise FileNotFoundError(f"--against spec file does not exist: {against_spec}")
    return resolved_targets, resolved_against


def build_design_context(
    targets: Sequence[str],
    repo_root: Path,
    output_dir: Path,
    against_spec: Path | None = None,
) -> dict[str, Any]:
    """Builds and writes design_context.json for a /design-review invocation.

    Args:
        targets: Target file or directory path strings.
        repo_root: Target repository root path.
        output_dir: Scratch directory where design_context.json is written.
        against_spec: Optional governing specification file for conformance mode.

    Returns:
        The serialized context dictionary written to design_context.json.

    Raises:
        FileNotFoundError: If any target or against_spec path does not exist.
    """
    resolved_targets, resolved_against = _resolve_cli_inputs(
        targets, against_spec, repo_root
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    mode = classify_target_mode(resolved_targets, resolved_against)
    all_files = _collect_target_files(resolved_targets)
    md_files = [f for f in all_files if f.suffix.lower() in {".md", ".mdx"}]
    if (
        resolved_against is not None
        and resolved_against not in md_files
        and resolved_against.suffix.lower() in {".md", ".mdx"}
    ):
        md_files.append(resolved_against)
    code_files = [f for f in all_files if not _is_prose_or_schema(f)]

    subst_lines = count_substantive_lines(all_files, repo_root)
    combined_text = _read_combined_text([*md_files, *code_files])
    door = classify_door_reversibility(
        combined_text, subst_lines, _has_public_surface_file(all_files)
    )
    md_info = stage_design_markdown(md_files, repo_root, output_dir)
    probe_code_files = list(code_files)
    if not probe_code_files and md_info["staged_dir"]:
        probe_code_files = _extract_linked_code_files(
            Path(md_info["staged_dir"]) / "md_links.jsonl", repo_root
        )
    code_info = collect_code_metrics(probe_code_files, repo_root)
    user_note = code_info.pop("_user_note", "")

    payload: dict[str, Any] = {
        "mode": mode,
        "targets": [str(t) for t in targets],
        "against_spec": str(against_spec) if against_spec is not None else None,
        "substantive_lines": subst_lines,
        "door_classification": asdict(door),
        "markdown": md_info,
        "code_metrics": code_info,
        "packrat_user_note": user_note,
    }
    (output_dir / "design_context.json").write_text(
        json.dumps(payload, indent=2) + "\n", encoding="utf-8"
    )
    return payload


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Parses CLI arguments for prepare_design_context.py."""
    parser = argparse.ArgumentParser(
        description="Prepare staged context for /design-review."
    )
    parser.add_argument(
        "--root",
        default=".",
        help="Repository root directory (default: current directory).",
    )
    parser.add_argument(
        "--output-dir",
        required=True,
        help="Scratch directory to write design_context.json.",
    )
    parser.add_argument(
        "--against",
        default=None,
        help="Optional governing design spec for conformance mode.",
    )
    parser.add_argument(
        "targets", nargs="+", help="Target files or directories to review."
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning 0 on success or 2 on usage/path errors."""
    try:
        args = _parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    repo_root = Path(args.root).resolve()
    output_dir = Path(args.output_dir).resolve()
    against = Path(args.against) if args.against else None
    try:
        payload = build_design_context(
            args.targets, repo_root, output_dir, against_spec=against
        )
    except (FileNotFoundError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
