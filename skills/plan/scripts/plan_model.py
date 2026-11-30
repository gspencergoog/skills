#!/usr/bin/env python3
"""plan_model.py - Parses implementation plan Markdown into a structured model.

The model is shared by `validate_plan.py` (brief and question checks) and
`plan_surfaces.py` (post-plan A2UI worksheets and the `plan_overview` pane).
It understands these plan conventions:

- `## At a glance` with `- **Field:** value` bullets.
- A pipe table under a `PRs`, `Commits`, or `PR plan` heading.
- `### Q<n>: <title>` questions under `## Open Questions`, each followed by
  option bullets such as `- (Recommended) A: Text. Consequence: ...`.
- Bullets under `## Decisions`.
- `### Wave <n>: <title> [Sequential|Parallel]` headings, `#### Track <id>`
  subheadings, and inline `[Parallel: Wave N]` tags on Phase or Track headings.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

HEADING_RE = re.compile(r"^\s*(?P<hashes>#{1,6})\s+(?P<text>.+?)\s*$")
WAVE_HEADING_RE = re.compile(
    r"^Wave\s+(?P<wave_id>[\w.-]+)\b\s*:?\s*(?P<rest>.*)$", re.IGNORECASE
)
TRACK_HEADING_RE = re.compile(
    r"^(?P<label>Track\s+(?:\d+[A-Za-z0-9.-]*|[A-Z](?=\s*[:\-(]|$)))",
    re.IGNORECASE,
)
HEADING_VERIFICATION_RE = re.compile(
    r"^(?:(?:track|phase)(?:\s+[\w.-]+)?\s+verification(?:\s+command)?|verification(?:\s+command)?)\s*:?\s*$",
    re.IGNORECASE,
)
HEADING_WAVE_FOOTER_RE = re.compile(
    r"^Wave\s+(?P<wave_id>[\w.-]+)\b.*?\b(?:barrier|verifier|verification)\b",
    re.IGNORECASE,
)
INLINE_PARALLEL_WAVE_RE = re.compile(
    r"^(?P<label>(?:Phase|Track)\s+[\w.-]+)\b.*?\[Parallel:\s*(?:Wave\s*)?(?P<wave_id>[\w.-]+)\]",
    re.IGNORECASE,
)
FIELD_BULLET_RE = re.compile(
    r"^\s*[-*+]\s+\*\*(?P<name>[^*]+?)\s*:?\s*\*\*\s*:?\s*(?P<value>.*)$"
)
QUESTION_HEADING_RE = re.compile(
    r"^(?P<qid>Q\d+)\s*[:.)-]\s*(?P<title>.+)$", re.IGNORECASE
)
OPTION_RE = re.compile(
    r"^\s*[-*+]\s+"
    r"(?:"
    r"(?P<rec_plain>\(Recommended\)\s+)?(?P<letter_plain>[A-Z])\s*:\s*"
    r"|"
    r"\*\*(?P<rec_bold>\(Recommended\)\s+)?(?P<letter_bold>[A-Z])(?:\*\*\s*:\s*|:\*\*\s+)"
    r"|"
    r"\*\*(?P<rec_split>\(Recommended\))\*\*\s+"
    r"(?:\*\*(?P<letter_split_b>[A-Z])(?:\*\*\s*:\s*|:\*\*\s+)|(?P<letter_split_p>[A-Z])\s*:\s*)"
    r")"
    r"(?P<body>.+?)\s*$"
)
CONSEQUENCE_SPLIT_RE = re.compile(r"\s+Consequences?:\s*", re.IGNORECASE)
BULLET_RE = re.compile(r"^\s*[-*+]\s+(?P<text>.+?)\s*$")
MODEL_TIER_RE = re.compile(
    r"^\s*[-*+]?\s*\*\*Model tier\s*:?\*\*\s*:?\s*(?P<tier>.+?)\s*$", re.IGNORECASE
)
TRACK_VERIFICATION_RE = re.compile(
    r"(?:\*\*|[-*+]\s+\*\*)(?:track|phase)\b[^*\n]*verification\b[^*\n]*\*\*\s*:?\s*(?P<cmd>.*)$|"
    r"^\s*[-*+]?\s*\*\*verification(?:\s+command)?\s*:?\*\*\s*:?\s*(?P<alt_cmd>.*)$",
    re.IGNORECASE,
)
WAVE_VERIFICATION_RE = re.compile(
    r"\*\*wave\b[^*\n]*verification\b[^*\n]*\*\*\s*:?\s*(?P<cmd>.*)$",
    re.IGNORECASE,
)
WAVE_BARRIER_RE = re.compile(
    r"\*\*wave\b[^*\n]*(?:barrier|verifier)\b[^*\n]*\*\*|wave\s+barrier\s+command\s*:",
    re.IGNORECASE,
)
COMMIT_HANDOFF_RE = re.compile(
    r"\b(?:commit|committed|merge|merged)\b.{0,80}\b(?:before|prior|wave\s+[\w.-]+|fan-?out|worktree|share|parallel)\b"
    r"|\b(?:before|prior\s+to)\b.{0,40}\b(?:fan-?out|spawning|wave\s+[\w.-]+)\b.{0,40}\b(?:commit|merge)\b",
    re.IGNORECASE,
)
CONSUMES_RE = re.compile(
    r"^\s*[-*+]?\s*\*\*Consumes\s*:?\*\*\s*:?\s*(?P<value>.*?)\s*$",
    re.IGNORECASE,
)
PRODUCES_RE = re.compile(
    r"^\s*[-*+]?\s*\*\*Produces\s*:?\*\*\s*:?\s*(?P<value>.*?)\s*$",
    re.IGNORECASE,
)
_INLINE_CODE_SPAN_RE = re.compile(r"(`+)(.+?)\1")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHELL_OPERATORS = frozenset({"&&", "||", ";", "|"})
_SHELL_GROUP_TOKENS = frozenset({"(", ")", "{", "}", "!"})
LIST_FILE_ACTION_RE = re.compile(
    r"^\s*(?:[-*+]|\d+\.)\s+(?:\[[ xX]\]\s+)?(?:\*\*)?\[(?P<action>NEW|MODIFY|DELETE|RENAME)\](?:\*\*)?\s+"
    r"(?:\[(?P<label>[^\]]+)\]\((?P<link>[^\)]+)\)|`?(?P<path>[^\s`\)]+)`?)",
    re.IGNORECASE,
)
FILE_ACTION_RE = LIST_FILE_ACTION_RE
TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
PR_HEADING_RE = re.compile(r"\b(PRs?|Commits|PR plan)\b", re.IGNORECASE)
NO_QUESTIONS_RE = re.compile(r"none currently blocking", re.IGNORECASE)
VERIFIER_RE = re.compile(
    r"(?:\bwave\s+[\w.-]+\s+verifier\b|\*\*[^*\n]*\bverifier\b[^*\n]*\*\*|\bpeer\s+`?verifier`?\b)",
    re.IGNORECASE,
)

FULL_GLANCE_FIELDS = (
    "goal",
    "shape",
    "decisions needed from you",
    "biggest risk",
    "not doing",
)
LIGHTWEIGHT_GLANCE_FIELDS = ("goal", "decisions needed from you", "not doing")


@dataclass(frozen=True)
class Section:
    """A Markdown heading and the 1-based line span it covers (inclusive)."""

    level: int
    heading: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class QuestionOption:
    letter: str
    text: str
    consequence: str
    recommended: bool


@dataclass(frozen=True)
class OpenQuestion:
    qid: str
    title: str
    options: tuple[QuestionOption, ...]
    line: int


@dataclass(frozen=True)
class ShellSegment:
    """One command segment parsed from a shell verification string."""

    argv: tuple[str, ...]
    cwd: str | None = None


@dataclass(frozen=True)
class WaveInfo:
    wave_id: str
    title: str
    mode: str  # "Sequential", "Parallel", or "" when unstated
    model_tier: str | None
    line: int
    has_verifier: bool = False
    verification: str | None = None
    has_barrier: bool = False
    mentions_commit_handoff: bool = False


@dataclass(frozen=True)
class FileAction:
    """A planned file operation parsed from a Markdown list item."""

    action: str  # "NEW" | "MODIFY" | "DELETE" | "RENAME"
    raw_path: str
    line: int
    wave_id: str | None = None
    track_id: str | None = None


@dataclass
class TrackInfo:
    wave_id: str
    track_id: str
    model_tier: str | None = None
    files: list[str] = field(default_factory=list)
    file_actions: list[FileAction] = field(default_factory=list)
    verification: str | None = None
    has_verification: bool = False
    consumes: str | None = None
    produces: str | None = None
    line: int = 0
    heading_level: int = 4
    title: str = ""


@dataclass(frozen=True)
class PlanDocument:
    title: str
    sections: tuple[Section, ...]
    at_a_glance: dict[str, str] | None
    glance_bullet_text: str
    pr_rows: tuple[dict[str, str], ...]
    questions: tuple[OpenQuestion, ...]
    free_question_bullets: tuple[str, ...]
    no_questions_marker: bool
    decisions: tuple[str, ...]
    waves: tuple[WaveInfo, ...]
    tracks: tuple[TrackInfo, ...]
    file_action_count: int
    file_actions: tuple[FileAction, ...] = ()

    @property
    def is_lightweight(self) -> bool:
        """Whether the plan is a lightweight plan (no waves, at most 2 file actions)."""
        return not self.waves and self.file_action_count <= 2

    @property
    def parallel_waves(self) -> tuple[WaveInfo, ...]:
        return tuple(w for w in self.waves if w.mode == "Parallel")

    @property
    def parallel_tracks(self) -> tuple[TrackInfo, ...]:
        """Returns tracks belonging to non-sequential waves (including inline parallel phases)."""
        seq_waves = {w.wave_id for w in self.waves if w.mode == "Sequential"}
        return tuple(t for t in self.tracks if t.wave_id not in seq_waves)


def parse_opening_fence(line: str) -> tuple[str, int, bool] | None:
    """Parses a CommonMark opening fence into `(fence_char, fence_len, is_mermaid)`."""
    stripped = line.lstrip()
    if not stripped.startswith(("```", "~~~")):
        return None
    fence_char = stripped[0]
    rest = stripped.lstrip(fence_char)
    if fence_char == "`" and "`" in rest:
        return None
    fence_len = len(stripped) - len(rest)
    info = rest.strip()
    first_token = info.split(None, 1)[0].lower() if info else ""
    return fence_char, fence_len, first_token == "mermaid"


def is_closing_fence(line: str, fence_char: str, open_len: int) -> bool:
    """Returns whether `line` closes an active CommonMark fence."""
    stripped = line.lstrip()
    if not stripped.startswith(fence_char * open_len):
        return False
    return stripped.lstrip(fence_char).strip() == ""


def iter_non_fenced_lines(lines: list[str]) -> Iterator[tuple[int, str]]:
    """Yields (1-based line number, line) for lines outside fenced code blocks."""
    in_block = False
    fence_char = ""
    fence_len = 0
    for i, line in enumerate(lines, start=1):
        if not in_block:
            opened = parse_opening_fence(line)
            if opened is not None:
                fence_char, fence_len, _ = opened
                in_block = True
                continue
            yield i, line
        elif is_closing_fence(line, fence_char, fence_len):
            in_block = False


def _parse_sections(lines: list[str]) -> tuple[str, tuple[Section, ...]]:
    headings: list[tuple[int, int, str]] = []
    for i, line in iter_non_fenced_lines(lines):
        m = HEADING_RE.match(line)
        if m:
            headings.append((i, len(m.group("hashes")), m.group("text")))

    title = next((text for _, level, text in headings if level == 1), "")
    sections: list[Section] = []
    for idx, (start, level, text) in enumerate(headings):
        end = len(lines)
        for later_start, later_level, _ in headings[idx + 1 :]:
            if later_level <= level:
                end = later_start - 1
                break
        sections.append(Section(level, text, start, end))
    return title, tuple(sections)


def find_section(
    sections: tuple[Section, ...], heading_regex: str, level: int | None = None
) -> Section | None:
    """Returns the first section whose heading matches `heading_regex`."""
    regex = re.compile(heading_regex, re.IGNORECASE)
    for section in sections:
        if level is not None and section.level != level:
            continue
        if regex.search(section.heading):
            return section
    return None


def _section_lines(
    lines: list[str], section: Section | None, stop_at_subheading: bool = False
) -> list[tuple[int, str]]:
    """Returns non-fenced body lines of a section (excluding its heading)."""
    if section is None:
        return []
    body: list[tuple[int, str]] = []
    for i, line in iter_non_fenced_lines(lines):
        if i <= section.start_line or i > section.end_line:
            continue
        if stop_at_subheading and HEADING_RE.match(line):
            break
        body.append((i, line))
    return body


def section_text(text: str, doc: PlanDocument, heading_regex: str) -> str:
    """Returns the raw text of the first matching section, including fenced blocks."""
    section = find_section(doc.sections, heading_regex)
    if section is None:
        return ""
    lines = text.splitlines()
    return "\n".join(lines[section.start_line : section.end_line])


def _parse_glance(
    lines: list[str], sections: tuple[Section, ...]
) -> tuple[dict[str, str] | None, str]:
    section = find_section(sections, r"^at a glance\b", level=2)
    if section is None:
        return None, ""
    fields: dict[str, str] = {}
    bullet_texts: list[str] = []
    for _, line in _section_lines(lines, section, stop_at_subheading=True):
        m = FIELD_BULLET_RE.match(line)
        if m:
            name = m.group("name").strip().rstrip(":").lower()
            fields[name] = m.group("value").strip()
            bullet_texts.append(f"{m.group('name')} {m.group('value')}")
    return fields, "\n".join(bullet_texts)


def _split_row(line: str) -> list[str]:
    stripped = line.strip().strip("|")
    return [cell.strip() for cell in stripped.split("|")]


def _parse_pr_rows(
    lines: list[str], sections: tuple[Section, ...]
) -> tuple[dict[str, str], ...]:
    for section in sections:
        if section.level < 2 or not PR_HEADING_RE.search(section.heading):
            continue
        body = [
            line for _, line in _section_lines(lines, section, stop_at_subheading=True)
        ]
        rows = _first_table(body)
        if rows:
            return rows
    return ()


def _first_table(body: list[str]) -> tuple[dict[str, str], ...]:
    for idx in range(len(body) - 1):
        header, separator = body[idx], body[idx + 1]
        if "|" not in header or not TABLE_SEPARATOR_RE.match(separator):
            continue
        keys = _split_row(header)
        rows: list[dict[str, str]] = []
        for line in body[idx + 2 :]:
            if "|" not in line:
                break
            rows.append(dict(zip(keys, _split_row(line))))
        return tuple(rows)
    return ()


def _parse_option(line: str) -> QuestionOption | None:
    m = OPTION_RE.match(line)
    if not m:
        return None
    letter = (
        m.group("letter_plain")
        or m.group("letter_bold")
        or m.group("letter_split_b")
        or m.group("letter_split_p")
    )
    recommended = bool(
        m.group("rec_plain") or m.group("rec_bold") or m.group("rec_split")
    )
    parts = CONSEQUENCE_SPLIT_RE.split(m.group("body"), maxsplit=1)
    consequence = parts[1].strip() if len(parts) > 1 else ""
    return QuestionOption(
        letter=letter,
        text=parts[0].strip(),
        consequence=consequence,
        recommended=recommended,
    )


def _parse_question_heading(text: str, line_num: int) -> tuple[str, str, int] | None:
    qm = QUESTION_HEADING_RE.match(text)
    if not qm:
        return None
    return (qm.group("qid").upper(), qm.group("title").strip(), line_num)


def _flush_question(
    current: tuple[str, str, int] | None,
    options: list[QuestionOption],
    questions: list[OpenQuestion],
) -> None:
    if current is not None:
        qid, title, line_num = current
        questions.append(OpenQuestion(qid, title, tuple(options), line_num))


def _parse_questions(
    lines: list[str], sections: tuple[Section, ...]
) -> tuple[tuple[OpenQuestion, ...], tuple[str, ...], bool]:
    section = find_section(sections, r"^open questions\b", level=2)
    if section is None:
        return (), (), False

    questions: list[OpenQuestion] = []
    free_bullets: list[str] = []
    marker = False
    current: tuple[str, str, int] | None = None
    options: list[QuestionOption] = []

    for i, line in _section_lines(lines, section):
        marker = marker or bool(NO_QUESTIONS_RE.search(line))
        heading = HEADING_RE.match(line)
        if heading:
            _flush_question(current, options, questions)
            options = []
            current = _parse_question_heading(heading.group("text"), i)
        elif current is not None:
            option = _parse_option(line)
            if option:
                options.append(option)
        else:
            bullet = BULLET_RE.match(line)
            if bullet:
                free_bullets.append(bullet.group("text"))
    _flush_question(current, options, questions)
    return tuple(questions), tuple(free_bullets), marker


def _parse_decisions(
    lines: list[str], sections: tuple[Section, ...]
) -> tuple[str, ...]:
    section = find_section(sections, r"^decisions\b", level=2)
    out: list[str] = []
    for _, line in _section_lines(lines, section):
        bullet = BULLET_RE.match(line)
        if bullet:
            out.append(bullet.group("text"))
    return tuple(out)


@dataclass
class _WaveState:
    waves: list[WaveInfo] = field(default_factory=list)
    tracks: list[TrackInfo] = field(default_factory=list)
    file_actions: list[FileAction] = field(default_factory=list)
    wave_id: str | None = None
    wave_level: int = 0
    wave_index: int = -1
    track: TrackInfo | None = None


def _wave_mode(rest: str) -> str:
    lowered = rest.lower()
    if "[parallel" in lowered:
        return "Parallel"
    if "[sequential" in lowered:
        return "Sequential"
    return ""


def _strip_mode_tag(rest: str) -> str:
    return re.sub(
        r"\s*\[(?:Parallel|Sequential)[^\]]*\]\s*$", "", rest, flags=re.IGNORECASE
    ).strip()


def _heading_title(text: str) -> str:
    """Returns the part of a Track or Phase heading after the first colon."""
    _, sep, rest = text.partition(":")
    return _strip_mode_tag(rest) if sep else ""


def _try_wave_footer_heading(state: _WaveState, text: str) -> bool:
    wave_footer = HEADING_WAVE_FOOTER_RE.match(text)
    if (
        not wave_footer
        or state.wave_id != wave_footer.group("wave_id")
        or state.wave_index < 0
    ):
        return False
    wave_obj = state.waves[state.wave_index]
    lowered = text.lower()
    state.waves[state.wave_index] = replace(
        wave_obj,
        has_barrier=wave_obj.has_barrier
        or "barrier" in lowered
        or "verifier" in lowered,
        has_verifier=wave_obj.has_verifier or "verifier" in lowered,
    )
    state.track = None
    return True


def _handle_heading(state: _WaveState, line_num: int, level: int, text: str) -> None:
    if state.wave_id is not None and level <= state.wave_level:
        state.wave_id, state.wave_level, state.track = None, 0, None
    if state.track is not None and level < state.track.heading_level:
        state.track = None

    inline = INLINE_PARALLEL_WAVE_RE.match(text)
    if inline:
        state.track = TrackInfo(
            inline.group("wave_id"),
            inline.group("label"),
            line=line_num,
            heading_level=level,
            title=_heading_title(text),
        )
        state.tracks.append(state.track)
        return

    if state.track is not None and HEADING_VERIFICATION_RE.match(text):
        state.track.has_verification = True
        return

    if state.track is not None and level <= state.track.heading_level:
        state.track = None

    if _try_wave_footer_heading(state, text):
        return

    wave = WAVE_HEADING_RE.match(text)
    if wave:
        rest = wave.group("rest") or ""
        info = WaveInfo(
            wave.group("wave_id"),
            _strip_mode_tag(rest),
            _wave_mode(rest),
            None,
            line_num,
        )
        state.waves.append(info)
        state.wave_index = len(state.waves) - 1
        state.wave_id, state.wave_level, state.track = info.wave_id, level, None
        return

    track = TRACK_HEADING_RE.match(text)
    if track and state.wave_id is not None:
        state.track = TrackInfo(
            state.wave_id,
            track.group("label"),
            line=line_num,
            heading_level=level,
            title=_heading_title(text),
        )
        state.tracks.append(state.track)
        return


def _set_model_tier(state: _WaveState, tier: str) -> None:
    if state.track is not None:
        state.track.model_tier = tier
    elif state.wave_id is not None and state.wave_index >= 0:
        state.waves[state.wave_index] = replace(
            state.waves[state.wave_index], model_tier=tier
        )


def extract_command_text(raw: str) -> str:
    """Extracts the first inline backtick code span when present, else stripped text."""
    stripped = raw.strip()
    if not stripped:
        return ""
    for match in _INLINE_CODE_SPAN_RE.finditer(stripped):
        span = match.group(2).strip()
        if span:
            return span
    return stripped.strip("`").strip()


def _advance_cwd(current_cwd: str | None, target: str) -> str | None:
    if not target or target == "-":
        return None
    if os.path.isabs(target) or target.startswith("~"):
        return target
    return (
        os.path.normpath(os.path.join(current_cwd, target)) if current_cwd else target
    )


def _split_raw_tokens(command: str) -> list[list[str]]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    groups: list[list[str]] = []
    current: list[str] = []
    for token in lexer:
        if token in _SHELL_OPERATORS:
            if current:
                groups.append(current)
                current = []
            continue
        if token in ("(", ")"):
            if current:
                groups.append(current)
                current = []
            groups.append([token])
            continue
        current.append(token)
    if current:
        groups.append(current)
    return groups


def _strip_group_prefixes(tokens: list[str]) -> list[str]:
    idx = 0
    while idx < len(tokens) and (
        tokens[idx] in _SHELL_GROUP_TOKENS or _ENV_ASSIGN_RE.match(tokens[idx])
    ):
        idx += 1
    while idx < len(tokens) and tokens[-1] in ("}", ")"):
        tokens = tokens[:-1]
    return tokens[idx:]


def _process_shell_group(
    group: list[str],
    cwd: str | None,
    cwd_stack: list[str | None],
    segments: list[ShellSegment],
) -> str | None:
    if group == ["("]:
        cwd_stack.append(cwd)
        return cwd
    if group == [")"]:
        return cwd_stack.pop() if cwd_stack else cwd
    argv = _strip_group_prefixes(group)
    if not argv:
        return cwd
    if argv[0] == "cd":
        return _advance_cwd(cwd, argv[1] if len(argv) > 1 else "")
    segments.append(ShellSegment(argv=tuple(argv), cwd=cwd))
    return cwd


def split_shell_segments(command: str) -> list[ShellSegment]:
    """Splits a shell verification command into segments while preserving quoted operators, subshells, and `cd` state."""
    cleaned = extract_command_text(command)
    if not cleaned:
        return []
    try:
        groups = _split_raw_tokens(cleaned)
    except ValueError:
        return []

    segments: list[ShellSegment] = []
    cwd: str | None = None
    cwd_stack: list[str | None] = []
    for group in groups:
        cwd = _process_shell_group(group, cwd, cwd_stack, segments)
    return segments


def _update_wave_from_line(state: _WaveState, line: str) -> bool:
    """Updates active wave metadata and returns True when `line` begins a wave footer."""
    if state.wave_id is None or state.wave_index < 0:
        return False
    wave = state.waves[state.wave_index]
    updates: dict[str, object] = {}
    is_wave_footer = False
    if VERIFIER_RE.search(line) and not wave.has_verifier:
        updates["has_verifier"] = True
    if WAVE_BARRIER_RE.search(line):
        is_wave_footer = True
        if not wave.has_barrier:
            updates["has_barrier"] = True
    if COMMIT_HANDOFF_RE.search(line) and not wave.mentions_commit_handoff:
        updates["mentions_commit_handoff"] = True
    wave_ver = WAVE_VERIFICATION_RE.search(line)
    if wave_ver:
        is_wave_footer = True
        cmd = extract_command_text(wave_ver.group("cmd") or "")
        if cmd:
            updates["verification"] = cmd
    if updates:
        state.waves[state.wave_index] = replace(wave, **updates)
    return is_wave_footer


def _update_track_from_line(track: TrackInfo, line: str) -> None:
    consumes = CONSUMES_RE.match(line)
    if consumes:
        track.consumes = consumes.group("value").strip() or "(multiline)"
        return
    produces = PRODUCES_RE.match(line)
    if produces:
        track.produces = produces.group("value").strip() or "(multiline)"
        return
    verification = TRACK_VERIFICATION_RE.search(line)
    if verification:
        track.has_verification = True
        raw_cmd = extract_command_text(
            verification.group("cmd") or verification.group("alt_cmd") or ""
        )
        if raw_cmd:
            track.verification = raw_cmd


def _extract_file_action(
    line_num: int, line: str, wave_id: str | None, track_id: str | None
) -> FileAction | None:
    m = LIST_FILE_ACTION_RE.match(line)
    if not m:
        return None
    raw_path = m.group("link") or m.group("path") or m.group("label") or ""
    raw_path = raw_path.removeprefix("file://").split("#")[0].strip()
    if not raw_path or raw_path.startswith(("http://", "https://")):
        return None
    return FileAction(
        action=m.group("action").upper(),
        raw_path=raw_path,
        line=line_num,
        wave_id=wave_id,
        track_id=track_id,
    )


def _handle_body_line(state: _WaveState, line_num: int, line: str) -> None:
    if _update_wave_from_line(state, line):
        state.track = None

    tier = MODEL_TIER_RE.match(line)
    if tier:
        _set_model_tier(state, tier.group("tier"))
        return

    eff_wave_id = state.track.wave_id if state.track is not None else state.wave_id
    eff_track_id = state.track.track_id if state.track is not None else None
    action = _extract_file_action(line_num, line, eff_wave_id, eff_track_id)
    if action is not None:
        state.file_actions.append(action)
        if state.track is not None:
            state.track.files.append(action.raw_path)
            state.track.file_actions.append(action)

    if state.track is not None:
        _update_track_from_line(state.track, line)


def _parse_waves(lines: list[str]) -> _WaveState:
    state = _WaveState()
    for i, line in iter_non_fenced_lines(lines):
        heading = HEADING_RE.match(line)
        if heading:
            _handle_heading(
                state, i, len(heading.group("hashes")), heading.group("text")
            )
        else:
            _handle_body_line(state, i, line)
    return state


def parse_plan(text: str) -> PlanDocument:
    """Parses implementation plan Markdown into a `PlanDocument`."""
    lines = text.splitlines()
    title, sections = _parse_sections(lines)
    glance, glance_text = _parse_glance(lines, sections)
    questions, free_bullets, marker = _parse_questions(lines, sections)
    wave_state = _parse_waves(lines)
    return PlanDocument(
        title=title,
        sections=sections,
        at_a_glance=glance,
        glance_bullet_text=glance_text,
        pr_rows=_parse_pr_rows(lines, sections),
        questions=questions,
        free_question_bullets=free_bullets,
        no_questions_marker=marker,
        decisions=_parse_decisions(lines, sections),
        waves=tuple(wave_state.waves),
        tracks=tuple(wave_state.tracks),
        file_action_count=len(wave_state.file_actions),
        file_actions=tuple(wave_state.file_actions),
    )


_STRIP_PATTERNS = (
    (re.compile(r"```.*?```", re.DOTALL), " "),
    (re.compile(r"~~~.*?~~~", re.DOTALL), " "),
    (re.compile(r"^\s*\|.*$", re.MULTILINE), " "),
    (re.compile(r"`[^`\n]*`"), "code"),
    (re.compile(r"\[([^\]]*)\]\([^)]*\)"), r"\1"),
    (re.compile(r"^\s*#{1,6}\s+.*$", re.MULTILINE), " "),
    (re.compile(r"^\s*>\s*\[![A-Z]+\]\s*$", re.MULTILINE), " "),
    (re.compile(r"[*_>#]"), " "),
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n\s*\n|\n\s*[-+]\s+|\n\s*\d+\.\s+")


def _prose_sentences(markdown: str) -> list[str]:
    """Extracts cleaned prose sentences (> 3 words) from `markdown`."""
    text = "\n" + markdown
    for pattern, replacement in _STRIP_PATTERNS:
        text = pattern.sub(replacement, text)
    sentences: list[str] = []
    for chunk in _SENTENCE_SPLIT_RE.split(text):
        cleaned = " ".join(chunk.split())
        if len(cleaned.split()) > 3:
            sentences.append(cleaned)
    return sentences


def sentence_stats(markdown: str) -> tuple[float, int]:
    """Returns (mean words per sentence, max words) for prose in `markdown`.

    Fenced blocks, tables, and headings are removed; inline code counts as one
    word; fragments of 3 or fewer words are ignored. Returns (0.0, 0) when no
    sentence remains.
    """
    counts = [len(sentence.split()) for sentence in _prose_sentences(markdown)]
    if not counts:
        return 0.0, 0
    return sum(counts) / len(counts), max(counts)


def longest_sentences(markdown: str, limit: int = 3) -> list[tuple[int, str]]:
    """Returns up to `limit` longest prose sentences as `(word_count, text)` pairs."""
    if limit <= 0:
        return []
    ranked = [
        (len(sentence.split()), sentence) for sentence in _prose_sentences(markdown)
    ]
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked[:limit]
