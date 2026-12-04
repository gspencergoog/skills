#!/usr/bin/env python3
"""
launch_dashboard.py - Launches a local HTTP server serving the PR review dashboard.

Blocks until the user saves approved review decisions or aborts the session,
then exits with status 0 (saved), 1 (aborted by user), or 2 (startup/validation error).
"""

import argparse
import contextlib
import http.server
import json
import re
import secrets
import socket
import sys
import urllib.parse
import webbrowser
from pathlib import Path
from typing import List, Optional, Tuple

from dashboard_net import (
    ConfigError,
    DashboardNetworkConfig,
    RequestGuard,
    add_network_args,
    atomic_write_json,
    bind_dashboard_server,
    read_json_body,
    resolve_network_config,
)
from diff_parser import (
    _clean_overview_text,
    _normalize_file_path,
    _strip_file_links,
    normalize_findings_payload,
)


def find_free_port() -> int:
    """Finds an available TCP port on localhost."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# Metadata fields the dashboard needs to render the header and submit a review.
REQUIRED_META_FIELDS = ("pull_number", "owner", "repo", "head_sha", "title")
PINNED_DECISION_FIELDS = ("pull_number", "owner", "repo", "head_sha")

ALIGNMENT_HEADING_RE = re.compile(
    r"^\s*#{1,4}\s*Intent Alignment\s*[:\-—]\s*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)


def parse_alignment_status(markdown_text: str) -> str:
    """Extracts the alignment token from an 'Intent Alignment:' heading.

    Returns 'MATCHES', 'PARTIAL', 'DIVERGES', 'UNSTATED', or '' when no
    recognized alignment heading is present.
    """
    match = ALIGNMENT_HEADING_RE.search(markdown_text or "")
    if not match:
        return ""
    heading_val = match.group(1).casefold()
    if "partial" in heading_val:
        return "PARTIAL"
    if any(
        k in heading_val
        for k in (
            "diverge",
            "conflict",
            "mismatch",
            "not match",
            "n't match",
            "n\u2019t match",
        )
    ):
        return "DIVERGES"
    if "unstated" in heading_val:
        return "UNSTATED"
    if "match" in heading_val:
        return "MATCHES"
    return ""


def _normalize_pr_description(
    raw_desc: object, description_markdown: Optional[str] = None
) -> dict:
    """Normalizes the reviewer-only PR description and alignment status."""
    md = ""
    align = ""
    if isinstance(raw_desc, dict):
        md = str(raw_desc.get("markdown") or "").strip()
        align = str(raw_desc.get("alignment") or "").strip().upper()
    elif isinstance(raw_desc, str):
        md = raw_desc.strip()

    if description_markdown is not None and description_markdown.strip():
        md = description_markdown.strip()
        align = parse_alignment_status(md) or align
    elif md and not align:
        align = parse_alignment_status(md)

    return {"markdown": md, "alignment": align}


def _normalize_pr_metadata(data: dict, meta: Optional[dict]) -> dict:
    """Merges `pr_meta`, `pr_metadata`, top-level `head_sha`, and external `meta`."""
    pr_metadata = dict(data.get("pr_meta") or {})
    pr_metadata.update(data.get("pr_metadata") or {})
    if not pr_metadata.get("head_sha") and data.get("head_sha"):
        pr_metadata["head_sha"] = data["head_sha"]
    for key, value in (meta or {}).items():
        if not pr_metadata.get(key) and value:
            pr_metadata[key] = value
    return pr_metadata


def _normalize_finding(finding: dict) -> dict:
    """Normalizes a single finding dict and sets `approved` to True by default."""
    item = dict(finding)
    # Every finding starts approved in the dashboard; the user unchecks any to omit.
    item["approved"] = True
    if item.get("file_path"):
        item["file_path"] = _normalize_file_path(str(item["file_path"]))
    description = _strip_file_links((item.get("description") or "").strip())
    comment = _strip_file_links(
        (item.get("draft_comment") or item.get("comment_body") or "").strip()
    )
    if not comment and description:
        comment = description
    item["description"] = description
    item["draft_comment"] = comment
    return item


def normalize_review_data(
    data: dict,
    meta: Optional[dict] = None,
    description_markdown: Optional[str] = None,
) -> Tuple[dict, List[str]]:
    """Converts findings JSON into the shape the dashboard reads.

    Accepts the canonical schema (see references/findings_schema.md) and the
    aliases agents have written in practice: `pr_meta` for `pr_metadata`, a
    top-level `head_sha`, `summary_comment` / `summary` / `verdict` for
    `review_summary`, and `inline_findings` / `general_findings` / `file` /
    `start_line` / `line` / `title` / `body` for `findings`.

    Args:
      data: Parsed contents of review_findings.json.
      meta: Optional parsed pr_meta.json. Its values fill fields missing from
        the findings file; they never override values already present.
      description_markdown: Optional Markdown string from `--description-file`
        containing the blind-first PR description and intent annotations.

    Returns:
      A (normalized, warnings) tuple. `normalized` has `pr_metadata`,
      `review_summary`, `pr_description`, and `findings`. Every finding starts
      with `approved: True`, and falls back to `description` only when
      `draft_comment` is empty.
      `warnings` names each required metadata field that is still missing.
    """
    canonical_input = normalize_findings_payload(data)
    normalized = dict(canonical_input)
    pr_metadata = _normalize_pr_metadata(canonical_input, meta)
    normalized["pr_metadata"] = pr_metadata
    normalized.pop("pr_meta", None)

    summary = dict(canonical_input.get("review_summary") or {})
    if not summary.get("overview") and canonical_input.get("summary_comment"):
        summary["overview"] = _clean_overview_text(
            str(canonical_input["summary_comment"])
        )
    elif summary.get("overview"):
        summary["overview"] = _clean_overview_text(str(summary["overview"]))
    if not summary.get("verdict") and canonical_input.get("verdict"):
        summary["verdict"] = canonical_input["verdict"]
    normalized["review_summary"] = summary
    normalized.pop("summary_comment", None)
    normalized.pop("verdict", None)

    normalized["pr_description"] = _normalize_pr_description(
        canonical_input.get("pr_description"), description_markdown
    )
    normalized["findings"] = [
        _normalize_finding(finding)
        for finding in (canonical_input.get("findings") or [])
    ]

    warnings = [
        f"pr_metadata.{field} is missing"
        for field in REQUIRED_META_FIELDS
        if not pr_metadata.get(field)
    ]
    return normalized, warnings


def load_review_data(
    findings_file: Path,
    meta_file: Optional[Path] = None,
    description_file: Optional[Path] = None,
) -> Tuple[dict, List[str]]:
    """Reads the findings file (and optional meta/description files) and normalizes them."""
    data = json.loads(findings_file.read_text(encoding="utf-8"))
    meta = None
    if meta_file is not None and meta_file.is_file():
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
    description_md = None
    if description_file is not None and description_file.is_file():
        description_md = description_file.read_text(encoding="utf-8")
    return normalize_review_data(data, meta, description_md)


def script_safe_json(data: dict) -> str:
    """Serializes `data` for embedding inside an inline <script> element.

    Escapes `</` so PR content such as `</script>` in a comment or code
    snippet can't end the script element early.
    """
    return json.dumps(data).replace("</", "<\\/")


class ReviewDashboardHandler(http.server.BaseHTTPRequestHandler):
    timeout = 10.0
    findings_file: Path
    output_file: Path
    html_template_path: Path
    meta_file: Optional[Path] = None
    description_file: Optional[Path] = None
    review_token: str = ""

    def log_message(self, format: str, *args: object) -> None:
        # Suppress noisy standard request logging to keep agent output clean
        pass

    def _server_path(self, name: str) -> Optional[Path]:
        if hasattr(self.server, name):
            return getattr(self.server, name)
        return getattr(self, name, None)

    def _get_request_guard(self) -> RequestGuard:
        guard = getattr(self.server, "request_guard", None)
        if guard is not None:
            return guard
        token = self.review_token or secrets.token_urlsafe(32)
        return RequestGuard(
            allowed_hosts=frozenset({"127.0.0.1", "localhost", "::1"}),
            server_port=self.server.server_port,
            review_token=token,
            require_session_gate=False,
        )

    def _signal_shutdown(self, status: int) -> None:
        event = getattr(self.server, "shutdown_event", None)
        if event is not None and not event.is_set():
            self.server.exit_status = status
            event.set()

    def send_json(
        self,
        status: int,
        data: dict,
        extra_headers: Tuple[Tuple[str, str], ...] = (),
    ) -> None:
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for header_name, header_value in extra_headers:
            self.send_header(header_name, header_value)
        self.end_headers()
        self.wfile.write(body)

    def _check_api_security(self) -> bool:
        """Validates Host, Origin, session cookie (when gated), and X-Review-Token."""
        guard = self._get_request_guard()
        host_err = guard.validate_host_and_origin(
            self.headers.get("Host", ""),
            self.headers.get("Origin", ""),
        )
        if host_err is not None:
            self.send_json(
                host_err[0],
                {"error": host_err[1]},
                extra_headers=(("Cache-Control", "no-store"),),
            )
            return False

        api_err = guard.check_api_request(
            self.headers.get("X-Review-Token", ""),
            self.headers.get("Cookie", ""),
            require_header_token=True,
        )
        if api_err is not None:
            self.send_json(
                api_err[0],
                {"error": api_err[1]},
                extra_headers=(("Cache-Control", "no-store"),),
            )
            return False

        return True

    def _handle_page_get(self) -> None:
        guard = self._get_request_guard()
        host_err = guard.validate_host_and_origin(
            self.headers.get("Host", ""),
            self.headers.get("Origin", ""),
            path_with_query=self.path,
        )
        if host_err is not None:
            self.send_json(
                host_err[0],
                {"error": host_err[1]},
                extra_headers=(("Cache-Control", "no-store"),),
            )
            return

        auth = guard.check_page_request(
            self.path,
            self.headers.get("Cookie", ""),
        )
        if auth.status == 303:
            self.send_response(303)
            for header_name, header_value in auth.headers:
                self.send_header(header_name, header_value)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if auth.status == 403:
            self.send_json(
                403,
                {"error": auth.error or "Forbidden"},
                extra_headers=auth.headers,
            )
            return

        self._serve_dashboard_html(guard.review_token, auth.headers)

    def _serve_dashboard_html(
        self,
        review_token: str,
        extra_headers: Tuple[Tuple[str, str], ...] = (),
    ) -> None:
        html_template_path = self._server_path("html_template_path")
        findings_file = self._server_path("findings_file")
        meta_file = self._server_path("meta_file")
        description_file = self._server_path("description_file")

        if html_template_path is None or not html_template_path.is_file():
            self.send_error(404, "Dashboard HTML template not found")
            return
        try:
            html_content = html_template_path.read_text(encoding="utf-8")
            injected_html = html_content.replace(
                '/* __REVIEW_TOKEN__ */ ""',
                json.dumps(review_token),
            )
            if findings_file is not None and findings_file.is_file():
                data, _ = load_review_data(findings_file, meta_file, description_file)
                injected_html = injected_html.replace(
                    "/* __INITIAL_DATA__ */ null",
                    script_safe_json(data),
                )

            body = injected_html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for header_name, header_value in extra_headers:
                self.send_header(header_name, header_value)
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            self.send_error(500, f"Error rendering dashboard: {e}")

    def _serve_findings_json(self) -> None:
        findings_file = self._server_path("findings_file")
        meta_file = self._server_path("meta_file")
        description_file = self._server_path("description_file")
        if findings_file is None or not findings_file.is_file():
            self.send_json(404, {"error": "Findings file not found"})
            return
        try:
            data, _ = load_review_data(findings_file, meta_file, description_file)
            self.send_json(200, data, extra_headers=(("Cache-Control", "no-store"),))
        except Exception as e:
            self.send_json(500, {"error": str(e)})

    def _pin_decision_metadata(self, decisions_data: dict) -> None:
        findings_file = self._server_path("findings_file")
        if findings_file is None or not findings_file.is_file():
            return
        pinned_data, _ = load_review_data(
            findings_file,
            self._server_path("meta_file"),
            self._server_path("description_file"),
        )
        pinned_meta = pinned_data.get("pr_metadata") or {}
        for field in PINNED_DECISION_FIELDS:
            if pinned_meta.get(field):
                decisions_data[field] = pinned_meta[field]

    def _handle_save(self, body: str) -> None:
        try:
            decisions_data = json.loads(body)
        except ValueError as e:
            self.send_json(400, {"error": f"Invalid payload: {e}"})
            return
        if not isinstance(decisions_data, dict):
            self.send_json(400, {"error": "Invalid payload: Expected JSON object"})
            return

        output_file = self._server_path("output_file")
        if output_file is None:
            self.send_json(500, {"error": "Output file path is not configured"})
            return

        lock = getattr(self.server, "state_lock", None) or contextlib.nullcontext()
        with lock:
            try:
                self._pin_decision_metadata(decisions_data)
                atomic_write_json(output_file, decisions_data)
            except (OSError, ValueError, TypeError) as e:
                self.send_json(500, {"error": f"Failed to save decisions: {e}"})
                return

            self.send_json(200, {"status": "ok", "saved_to": str(output_file)})
            self.wfile.flush()
            self._signal_shutdown(0)

    def _handle_abort(self) -> None:
        lock = getattr(self.server, "state_lock", None) or contextlib.nullcontext()
        with lock:
            self.send_json(200, {"status": "aborted"})
            self.wfile.flush()
            self._signal_shutdown(1)

    def do_GET(self) -> None:
        path = urllib.parse.urlsplit(self.path).path

        if path in ("/", "/index.html"):
            self._handle_page_get()
            return

        if path == "/api/findings":
            if not self._check_api_security():
                return
            self._serve_findings_json()
            return

        self.send_error(404, "Not found")

    def do_POST(self) -> None:
        if not self._check_api_security():
            return

        path = urllib.parse.urlsplit(self.path).path
        if path not in ("/api/save", "/api/abort"):
            self.send_error(404, "Not found")
            return

        body, body_err = read_json_body(self)
        if body_err is not None:
            self.send_json(body_err[0], {"error": body_err[1]})
            return

        if path == "/api/save":
            self._handle_save(body or "")
            return

        self._handle_abort()


def run_dashboard_server(
    findings_file: Path,
    output_file: Path,
    html_template_path: Path,
    port: int = 0,
    open_browser: bool = True,
    meta_file: Optional[Path] = None,
    description_file: Optional[Path] = None,
    network_config: Optional[DashboardNetworkConfig] = None,
    url_file: Optional[Path] = None,
) -> int:
    # Report missing metadata before serving; the page also shows a banner.
    normalized, warnings = load_review_data(findings_file, meta_file, description_file)
    for warning in warnings:
        print(
            f"Warning: {warning}; the dashboard header or submission will be incomplete.",
            file=sys.stderr,
        )
    sys.stderr.flush()

    resolved_config = (
        network_config
        if network_config is not None
        else DashboardNetworkConfig(
            bind_host="127.0.0.1",
            port=max(port, 0),
            open_browser=open_browser,
        )
    )
    review_token = secrets.token_urlsafe(32)

    try:
        bound = bind_dashboard_server(
            resolved_config,
            ReviewDashboardHandler,
            review_token,
            url_file=url_file,
        )
    except ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        hint = (
            " (try --port 0 for a random free port)"
            if resolved_config.port != 0
            else ""
        )
        print(
            f"Error: Could not bind dashboard server on "
            f"{resolved_config.bind_host}:{resolved_config.port}: {e}{hint}",
            file=sys.stderr,
        )
        return 2

    with bound:
        bound.server.findings_file = findings_file
        bound.server.output_file = output_file
        bound.server.html_template_path = html_template_path
        bound.server.meta_file = meta_file
        bound.server.description_file = description_file
        sys.stderr.flush()

        print(f"DASHBOARD_URL={bound.primary_url}")
        print(f"PR Review Dashboard running at: {bound.primary_url}")
        for alt_url in bound.alternate_urls:
            print(f"Alternate URL: {alt_url}")
        print(
            f"Loaded {len(normalized.get('findings', []))} findings from: {findings_file}"
        )
        if meta_file is not None:
            print(f"Reading PR metadata from: {meta_file}")
        if description_file is not None:
            print(f"Reading PR description from: {description_file}")
        print(f"Decisions will be saved to: {output_file}")
        sys.stdout.flush()

        if bound.should_open_browser:
            webbrowser.open(bound.primary_url)

        return bound.serve_until_shutdown()


def _validate_input_files(
    *,
    dump_json: bool,
    html_template_path: Path,
    findings_file: Path,
    meta_file: Optional[Path],
    description_file: Optional[Path],
) -> Optional[str]:
    if not dump_json and not html_template_path.is_file():
        return f"Dashboard HTML template does not exist: {html_template_path}"
    if not findings_file.is_file():
        return f"Findings file does not exist: {findings_file}"
    if meta_file is not None and not meta_file.is_file():
        return f"Meta file does not exist: {meta_file}"
    if description_file is not None and not description_file.is_file():
        return f"Description file does not exist: {description_file}"
    return None


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Launch interactive PR review dashboard."
    )
    parser.add_argument(
        "--findings-file", required=True, help="Path to review_findings.json."
    )
    parser.add_argument("--output-file", help="Path to save review_decisions.json.")
    parser.add_argument(
        "--meta-file",
        help="Path to pr_meta.json from review_engine.py; fills PR metadata missing from the findings file.",
    )
    parser.add_argument(
        "--description-file",
        help="Path to pr_description.md containing the blind-first PR description and intent annotations.",
    )
    parser.add_argument(
        "--dump-json",
        action="store_true",
        help="Print normalized review payload (plus _warnings) as JSON to stdout and exit.",
    )
    add_network_args(parser)
    args = parser.parse_args(argv)

    if not args.dump_json and not args.output_file:
        print(
            "Error: --output-file is required unless --dump-json is set.",
            file=sys.stderr,
        )
        return 2

    findings_file = Path(args.findings_file)
    output_file = (
        Path(args.output_file) if args.output_file else Path("review_decisions.json")
    )
    meta_file = Path(args.meta_file) if args.meta_file else None
    description_file = Path(args.description_file) if args.description_file else None

    script_dir = Path(__file__).resolve().parent
    html_template_path = script_dir.parent / "assets" / "review_dashboard.html"

    missing_err = _validate_input_files(
        dump_json=args.dump_json,
        html_template_path=html_template_path,
        findings_file=findings_file,
        meta_file=meta_file,
        description_file=description_file,
    )
    if missing_err is not None:
        print(f"Error: {missing_err}", file=sys.stderr)
        return 2

    try:
        normalized, warnings = load_review_data(
            findings_file, meta_file, description_file
        )
    except (OSError, ValueError) as e:
        print(f"Error: Could not read review data: {e}", file=sys.stderr)
        return 2

    if args.dump_json:
        out = dict(normalized)
        out["_warnings"] = warnings
        print(json.dumps(out))
        sys.stdout.flush()
        return 0

    try:
        network_config = resolve_network_config(args)
    except ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2

    url_file = Path(args.url_file) if args.url_file else None
    return run_dashboard_server(
        findings_file=findings_file,
        output_file=output_file,
        html_template_path=html_template_path,
        meta_file=meta_file,
        description_file=description_file,
        network_config=network_config,
        url_file=url_file,
    )


if __name__ == "__main__":
    sys.exit(main())
