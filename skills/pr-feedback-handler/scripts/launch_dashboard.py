#!/usr/bin/env python3
import argparse
import http.server
import json
import os
import re
import secrets
import select
import sys
import time
import urllib.parse
import webbrowser
from pathlib import Path

import dashboard_net
from dashboard_net import (
    ConfigError,
    RequestGuard,
    add_network_args,
    atomic_write_json,
    bind_dashboard_server,
    read_json_body,
    resolve_network_config,
)
from utils import run_git

def wait_for_git_changes(head_path, index_path, check_shutdown):
    if hasattr(select, "kqueue"):
        kq = select.kqueue()
        fds = []
        events = []
        try:
            for path in [head_path, index_path]:
                if path and os.path.exists(path):
                    try:
                        fd = os.open(path, os.O_RDONLY)
                        fds.append(fd)
                        ev = select.kevent(
                            fd,
                            filter=select.KQ_FILTER_VNODE,
                            flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                            fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_ATTRIB
                        )
                        events.append(ev)
                    except Exception:
                        pass
                    
            if events:
                kq.control(events, 0)
                while not check_shutdown():
                    triggered = kq.control(None, 1, 1.0)
                    if triggered:
                        return True
        finally:
            try:
                kq.close()
            except Exception:
                pass
            for fd in fds:
                try:
                    os.close(fd)
                except Exception:
                    pass
        return False

    # Fallback to mtime polling
    last_head = os.path.getmtime(head_path) if head_path and os.path.exists(head_path) else 0
    last_index = os.path.getmtime(index_path) if index_path and os.path.exists(index_path) else 0
    
    while not check_shutdown():
        time.sleep(1)
        curr_head = os.path.getmtime(head_path) if head_path and os.path.exists(head_path) else 0
        curr_index = os.path.getmtime(index_path) if index_path and os.path.exists(index_path) else 0
        if curr_head != last_head or curr_index != last_index:
            return True
    return False

def check_git_state(project_dir, expected_branch, expected_repo, head_ref_oid=None):
    cwd = os.path.abspath(os.path.expanduser(project_dir))
    
    # 1. Check if it's a git repo and resolve toplevel path
    toplevel = run_git(["rev-parse", "--show-toplevel"], cwd)
    if not toplevel:
        return {
            "isGit": False,
            "error": f"Path '{cwd}' is not inside a git repository."
        }
        
    # 2. Check branch
    active_branch = run_git(["symbolic-ref", "--short", "HEAD"], cwd)
    if not active_branch:
        # Might be detached HEAD, get OID
        active_branch = run_git(["rev-parse", "--short", "HEAD"], cwd)
        
    is_correct_branch = bool(expected_branch) and (active_branch == expected_branch)
    
    # 3. Check dirty
    status_porcelain = run_git(["status", "--porcelain", "-uno"], cwd)
    is_dirty = len(status_porcelain) > 0
    
    # 4. Check unpushed commits
    unpushed_commits = []
    has_unpushed = False
    if head_ref_oid:
        current_sha = run_git(["rev-parse", "HEAD"], cwd)
        if current_sha and current_sha != head_ref_oid:
            log_out = run_git(["log", f"{head_ref_oid}..HEAD", "--oneline"], cwd)
            if log_out:
                unpushed_commits = [line for line in log_out.splitlines() if line]
                has_unpushed = len(unpushed_commits) > 0
            else:
                cherry_out = run_git(["cherry", "-v"], cwd)
                has_unpushed = len(cherry_out) > 0
                unpushed_commits = [line for line in cherry_out.splitlines() if line]
        else:
            has_unpushed = False
            unpushed_commits = []
    else:
        cherry_out = run_git(["cherry", "-v"], cwd)
        has_unpushed = len(cherry_out) > 0
        unpushed_commits = [line for line in cherry_out.splitlines() if line]
    
    # 5. Check repository URL
    active_repo = ""
    is_correct_repo = False
    
    remotes_output = run_git(["remote"], cwd)
    remotes = [r.strip() for r in remotes_output.splitlines() if r.strip()]
    if not remotes:
        remotes = ["upstream", "origin"]
        
    for remote in remotes:
        remote_url = run_git(["remote", "get-url", remote], cwd)
        if remote_url:
            m = re.search(r'(?:git@github\.com:|https://github\.com/)([^/]+)/([^/]+)', remote_url)
            if m:
                owner = m.group(1)
                repo = m.group(2).strip()
                if repo.endswith(".git"):
                    repo = repo[:-4]
                active_repo = f"{owner}/{repo}"
                if expected_repo and active_repo.lower() == expected_repo.lower():
                    is_correct_repo = True
                    break
                    
    # 6. Check if worktree
    git_dir = run_git(["rev-parse", "--git-dir"], cwd)
    git_common_dir = run_git(["rev-parse", "--git-common-dir"], cwd)
    is_worktree = (git_dir != git_common_dir)
    
    return {
        "isGit": True,
        "isCorrectBranch": is_correct_branch,
        "activeBranch": active_branch,
        "expectedBranch": expected_branch,
        "isDirty": is_dirty,
        "hasUnpushed": has_unpushed,
        "unpushedCommits": unpushed_commits,
        "isCorrectRepo": is_correct_repo,
        "activeRepo": active_repo,
        "expectedRepo": expected_repo,
        "isWorktree": is_worktree,
        "worktreePath": toplevel
    }


def expected_pr_identity(report_data):
    """Extracts (expected_branch, expected_repo, head_ref_oid) from pr_comments.json data."""
    pr_obj = report_data.get("pr") if isinstance(report_data.get("pr"), dict) else {}
    expected_branch = (
        report_data.get("headRefName")
        or pr_obj.get("headRef")
        or pr_obj.get("headRefName")
        or ""
    )
    head_ref_oid = report_data.get("headRefOid", "")
    expected_repo = report_data.get("repo", "")
    if not expected_repo and pr_obj:
        pr_url = pr_obj.get("url", "")
        m = re.search(r"github\.com/([^/]+/[^/]+)/pull", pr_url)
        if m:
            expected_repo = m.group(1)
    return expected_branch, expected_repo, head_ref_oid


ALLOWED_ACTIONS = ("accept", "reply", "clarify", "decline")


def _load_proposals_map(data_dir, proposals_file=None, *, warn_on_error=False):
    """Loads proposals.json as a {thread_id: proposal_dict} mapping."""
    proposals_path = (
        proposals_file if proposals_file else os.path.join(data_dir, "proposals.json")
    )
    if not os.path.exists(proposals_path):
        return {}
    try:
        with open(proposals_path, "r", encoding="utf-8") as pf:
            proposals_data = json.load(pf)
    except Exception as e:
        if warn_on_error:
            print(f"Warning: Failed to parse '{proposals_path}': {e}", file=sys.stderr)
        return {}

    if isinstance(proposals_data, dict):
        nested = proposals_data.get("proposals")
        if isinstance(nested, dict):
            return nested
        return proposals_data
    if isinstance(proposals_data, list):
        return {
            item["threadId"]: item
            for item in proposals_data
            if isinstance(item, dict) and "threadId" in item
        }
    return {}


def _normalize_proposal(proposal):
    """Returns a shallow copy of proposal with allowlisted action and filtered draftReplies."""
    if not isinstance(proposal, dict):
        return {}
    normalized = dict(proposal)
    if "action" in normalized:
        raw_action = normalized["action"]
        normalized["action"] = (
            raw_action if raw_action in ALLOWED_ACTIONS else ALLOWED_ACTIONS[0]
        )
    raw_replies = normalized.get("draftReplies")
    if isinstance(raw_replies, dict):
        filtered = {
            k: v
            for k, v in raw_replies.items()
            if k in ALLOWED_ACTIONS and isinstance(v, str)
        }
        normalized["draftReplies"] = filtered
    elif "draftReplies" in normalized:
        normalized["draftReplies"] = {}
    return normalized


def _resolve_proposal_reply(proposal, thread, action):
    """Resolves the best non-empty agent reply for action, ignoring whitespace-only strings."""
    draft_replies = proposal.get("draftReplies")
    candidates = [
        draft_replies.get(action) if isinstance(draft_replies, dict) else None,
        proposal.get("draftReply"),
        proposal.get("reply"),
        thread.get("draftReply"),
    ]
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate
    return ""


def _attach_local_file_paths(threads, git_state):
    """Attaches verified localPath to each thread whose file exists in the local checkout."""
    if not isinstance(git_state, dict):
        return
    if not (git_state.get("isGit") and git_state.get("isCorrectRepo")):
        return
    worktree_path = git_state.get("worktreePath")
    if not isinstance(worktree_path, str) or not worktree_path:
        return
    root_real = os.path.realpath(worktree_path)
    for thread in threads:
        if not isinstance(thread, dict):
            continue
        rel_path = thread.get("path")
        if not isinstance(rel_path, str) or not rel_path or os.path.isabs(rel_path):
            continue
        candidate = os.path.normpath(os.path.join(worktree_path, rel_path))
        candidate_real = os.path.realpath(candidate)
        try:
            if os.path.commonpath([root_real, candidate_real]) != root_real:
                continue
        except ValueError:
            continue
        if os.path.isfile(candidate_real):
            thread["localPath"] = candidate


def build_comments_payload(data_dir, proposals_file=None, project_dir="."):
    """Loads pr_comments.json, merges proposals.json if present, and attaches gitState."""
    comments_path = os.path.join(data_dir, "pr_comments.json")
    if not os.path.exists(comments_path):
        raise FileNotFoundError(f"PR comments data not found ({comments_path}).")

    with open(comments_path, "r", encoding="utf-8") as f:
        report_data = json.load(f)

    proposals_map = _load_proposals_map(data_dir, proposals_file)
    for thread in report_data.get("threads", []):
        tid = thread.get("id")
        if tid and tid in proposals_map:
            proposal = _normalize_proposal(proposals_map[tid])
            if proposal:
                if "proposedFix" in proposal:
                    thread["proposedFix"] = proposal["proposedFix"]
                if "draftReply" in proposal:
                    thread["draftReply"] = proposal["draftReply"]
                if "draftReplies" in proposal:
                    thread["draftReplies"] = proposal["draftReplies"]
                if "action" in proposal:
                    thread["action"] = proposal["action"]
                if "assessment" in proposal:
                    thread["rating"] = proposal["assessment"]
                elif "rating" in proposal:
                    thread["rating"] = proposal["rating"]

    expected_branch, expected_repo, head_ref_oid = expected_pr_identity(report_data)
    git_state = check_git_state(project_dir, expected_branch, expected_repo, head_ref_oid)
    report_data["gitState"] = git_state
    _attach_local_file_paths(report_data.get("threads", []), git_state)
    return report_data


class DashboardHandler(http.server.BaseHTTPRequestHandler):
    timeout = 10.0
    data_dir = os.path.expanduser("~/.gemini/scratch")
    project_dir = "."
    git_dir = None
    proposals_file = None
    url_file = None

    def log_message(self, format, *args):
        # Suppress logging to keep stdout clean
        pass

    def _guard(self) -> RequestGuard | None:
        return getattr(self.server, "request_guard", None)

    def _data_dir(self) -> str:
        return getattr(self.server, "data_dir", self.data_dir)

    def _project_dir(self) -> str:
        return getattr(self.server, "project_dir", self.project_dir)

    def _git_dir(self) -> str | None:
        return getattr(self.server, "git_dir", self.git_dir)

    def _proposals_file(self) -> str | None:
        return getattr(self.server, "proposals_file", self.proposals_file)

    def _validate_host_origin(
        self, *, path_with_query: str = ""
    ) -> RequestGuard | None:
        guard = self._guard()
        if guard is None:
            self.send_error_json(403, "Server security guard not configured")
            return None
        err = guard.validate_host_and_origin(
            self.headers.get("Host", ""),
            self.headers.get("Origin", ""),
            path_with_query=path_with_query,
        )
        if err is not None:
            self.send_error_json(err[0], err[1])
            return None
        return guard

    def _require_api_auth(self, *, require_header_token: bool) -> RequestGuard | None:
        guard = self._validate_host_origin()
        if guard is None:
            return None
        err = guard.check_api_request(
            self.headers.get("X-Review-Token", ""),
            self.headers.get("Cookie", ""),
            require_header_token=require_header_token,
        )
        if err is not None:
            self.send_error_json(err[0], err[1])
            return None
        return guard

    def _send_json(self, status, data, extra_headers=()):
        response_bytes = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for key, value in extra_headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(response_bytes)))
        self.end_headers()
        self.wfile.write(response_bytes)

    def _serve_html_page(self, guard: RequestGuard) -> None:
        auth = guard.check_page_request(self.path, self.headers.get("Cookie", ""))
        if auth.status == 403:
            self.send_error_json(
                403,
                auth.error or "Forbidden",
                extra_headers=auth.headers,
            )
            return
        if auth.status == 303:
            self.send_response(303)
            for key, value in auth.headers:
                self.send_header(key, value)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        html_path = os.path.join(os.path.dirname(__file__), "../assets/pr_feedback.html")
        with open(html_path, "r", encoding="utf-8") as f:
            html_content = f.read()
        html_content = html_content.replace(
            '/* __REVIEW_TOKEN__ */ ""',
            json.dumps(guard.review_token),
            1,
        )
        body = html_content.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for key, value in auth.headers:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_api_comments(self) -> None:
        try:
            data_dir = self._data_dir()
            comments_path = os.path.join(data_dir, "pr_comments.json")
            if not os.path.exists(comments_path):
                self.send_error_json(404, f"PR comments data not found ({comments_path}).")
                return
            report_data = build_comments_payload(
                data_dir, self._proposals_file(), self._project_dir()
            )
            self._send_json(200, report_data)
        except Exception as e:
            self.send_error_json(500, f"Server error: {str(e)}")

    def _load_expected_pr_identity(self):
        comments_path = os.path.join(self._data_dir(), "pr_comments.json")
        if not os.path.exists(comments_path):
            return "", "", ""
        try:
            with open(comments_path, "r", encoding="utf-8") as f:
                return expected_pr_identity(json.load(f))
        except Exception:
            return "", "", ""

    def _stream_git_events(self) -> None:
        if self.connection is not None:
            self.connection.settimeout(None)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        expected_branch, expected_repo, head_ref_oid = self._load_expected_pr_identity()
        project_dir = self._project_dir()
        git_state = check_git_state(project_dir, expected_branch, expected_repo, head_ref_oid)
        try:
            self.wfile.write(f"data: {json.dumps(git_state)}\n\n".encode("utf-8"))
            self.wfile.flush()
        except Exception:
            return

        git_dir = self._git_dir()
        head_path = os.path.join(git_dir, "HEAD") if git_dir else None
        index_path = os.path.join(git_dir, "index") if git_dir else None
        shutdown_event = self.server.shutdown_event

        try:
            while not shutdown_event.is_set():
                self.wfile.write(b": heartbeat\n\n")
                self.wfile.flush()
                has_changes = wait_for_git_changes(
                    head_path, index_path, shutdown_event.is_set
                )
                if has_changes and not shutdown_event.is_set():
                    time.sleep(0.25)
                    git_state = check_git_state(
                        project_dir, expected_branch, expected_repo, head_ref_oid
                    )
                    self.wfile.write(f"data: {json.dumps(git_state)}\n\n".encode("utf-8"))
                    self.wfile.flush()
        except (ConnectionResetError, BrokenPipeError):
            pass
        except Exception:
            pass

    def _handle_save(self) -> None:
        body_text, err = read_json_body(self)
        if err is not None:
            self.send_error_json(err[0], err[1])
            return
        try:
            data = json.loads(body_text or "")
            state_path = Path(self._data_dir()) / "feedback_state.json"
            with self.server.state_lock:
                atomic_write_json(state_path, data)
                self._send_json(200, {"status": "success"})
                self.wfile.flush()
                self.server.exit_status = 0
                self.server.shutdown_event.set()
        except Exception as e:
            self.send_error_json(500, f"Failed to save state: {str(e)}")

    def _handle_abort(self) -> None:
        with self.server.state_lock:
            self._send_json(200, {"status": "aborted"})
            self.wfile.flush()
            self.server.exit_status = 1
            self.server.shutdown_event.set()

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            guard = self._validate_host_origin(path_with_query=self.path)
            if guard is not None:
                self._serve_html_page(guard)
            return
        if path == "/api/comments":
            if self._require_api_auth(require_header_token=True) is not None:
                self._serve_api_comments()
            return
        if path == "/api/git-events":
            if self._require_api_auth(require_header_token=False) is not None:
                self._stream_git_events()
            return
        if self._validate_host_origin() is None:
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if self._require_api_auth(require_header_token=True) is None:
            return
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/save":
            self._handle_save()
            return
        if path == "/api/abort":
            self._handle_abort()
            return
        self.send_response(404)
        self.end_headers()

    def do_OPTIONS(self):
        if self._validate_host_origin() is None:
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Review-Token")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_error_json(self, status, message, extra_headers=()):
        self._send_json(status, {"error": message}, extra_headers=extra_headers)

def is_remote_or_headless(env=None, platform=None):
    """Detects whether execution is in a remote or headless environment."""
    return dashboard_net.is_remote_or_headless(env=env, platform=platform)

def can_open_local_browser():
    return not is_remote_or_headless()

def generate_artifact_report(data_dir, project_dir):
    comments_path = os.path.join(data_dir, "pr_comments.json")
    with open(comments_path, "r", encoding="utf-8") as f:
        report_data = json.load(f)

    # Proposals overlay
    proposals_map = _load_proposals_map(data_dir)

    expected_branch = report_data.get("headRefName", "")
    head_ref_oid = report_data.get("headRefOid", "")

    pr_num = report_data.get("pr", "N/A")
    repo = report_data.get("repo", "N/A")
    pr_url = report_data.get("prUrl") or f"https://github.com/{repo}/pull/{pr_num}"
    sync_status = report_data.get("syncStatus", {})
    sync_state = sync_status.get("syncState", "unknown")
    sync_icon = "✅" if sync_status.get("isSynced") else "⚠️"

    lines = []
    lines.append(f"# PR Triage Report: #{pr_num} ({repo})")
    lines.append("")
    lines.append(f"**URL**: [{repo}#{pr_num}]({pr_url})")
    lines.append(f"**Branch**: `{expected_branch}`")
    lines.append(f"**Remote Commit**: `{head_ref_oid}`")
    lines.append(f"**Sync Status**: `{sync_state}` {sync_icon}")
    if sync_status.get("warning"):
        lines.append(f"> [!WARNING]\n> {sync_status['warning']}\n")

    threads = report_data.get("threads", [])
    lines.append(f"## Unresolved Review Comments ({len(threads)})")
    lines.append("")

    if not threads:
        lines.append("No unresolved review comments found. 🎉\n")
    else:
        for i, t in enumerate(threads):
            tid = t.get("id", "")
            prop = _normalize_proposal(proposals_map.get(tid, {}))
            action = prop.get("action") or t.get("action") or "accept"
            if action not in ALLOWED_ACTIONS:
                action = ALLOWED_ACTIONS[0]
            proposed_fix = prop.get("proposedFix") or t.get("proposedFix", "")
            draft_reply = _resolve_proposal_reply(prop, t, action)

            lines.append(f"### Comment #{i+1} (Thread `{tid}`): `{t.get('path')}` (Line {t.get('line') or t.get('originalLine') or 'File'})")
            lines.append(f"- **Local Status**: `{t.get('localStatus', 'Pending review')}`")
            lines.append(f"- **Action**: `{action}`")
            if proposed_fix:
                lines.append(f"- **Proposed Fix**: {proposed_fix}")
            if draft_reply:
                lines.append(f"- **Draft Reply**: {draft_reply}")

            for c in t.get("comments", []):
                lines.append(f"\n> **@{c.get('author')}** ({c.get('createdAt')}):")
                lines.append(f"> {c.get('body', '').replace(chr(10), chr(10) + '> ')}")
            lines.append("\n---\n")

    reviews = report_data.get("reviews", [])
    if reviews:
        lines.append(f"## Top-Level Reviews ({len(reviews)})\n")
        for r in reviews:
            lines.append(f"- **@{r.get('author')}** ({r.get('state')}): {r.get('body')}")
        lines.append("")

    comments = report_data.get("comments", [])
    if comments:
        lines.append(f"## Conversation Comments ({len(comments)})\n")
        for c in comments:
            lines.append(f"- **@{c.get('author')}** ({c.get('createdAt')}): {c.get('body')}")
        lines.append("")

    checks = report_data.get("checks", [])
    lines.append(f"## Failed Status Checks ({len(checks)})\n")
    if not checks:
        lines.append("All checks passing! ✅\n")
    else:
        for c in checks:
            lines.append(f"### ❌ {c.get('name')}")
            lines.append(f"Link: {c.get('link')}")
            lines.append("```text")
            lines.append(c.get("logs", "No logs available."))
            lines.append("```\n")

    pending = report_data.get("pendingChecks", [])
    if pending:
        lines.append(f"## Active/Pending Checks ({len(pending)}) ⏳\n")
        for p in pending:
            lines.append(f"- ⏳ **{p.get('name')}**: [{p.get('link')}]({p.get('link')})")
        lines.append("")

    artifact_content = "\n".join(lines)
    artifact_path = os.path.join(data_dir, "pr_triage_report.md")
    with open(artifact_path, "w", encoding="utf-8") as f:
        f.write(artifact_content)
    return artifact_path

def synthesize_auto_approved_state(data_dir, proposals_file=None):
    comments_path = os.path.join(data_dir, "pr_comments.json")
    if not os.path.exists(comments_path):
        raise FileNotFoundError(f"PR comments data file not found at '{comments_path}'.")

    with open(comments_path, "r", encoding="utf-8") as f:
        report_data = json.load(f)

    proposals_map = _load_proposals_map(data_dir, proposals_file, warn_on_error=True)

    decisions = []
    for thread in report_data.get("threads", []):
        tid = thread.get("id")
        if not tid:
            continue

        proposal = _normalize_proposal(proposals_map.get(tid, {}))
        action = proposal.get("action") or thread.get("action") or "accept"
        if action not in ALLOWED_ACTIONS:
            action = ALLOWED_ACTIONS[0]
        rating = proposal.get("assessment") or proposal.get("rating") or thread.get("rating") or "solid"

        reply = _resolve_proposal_reply(proposal, thread, action)
        approved = True
        if not reply:
            if action == "accept":
                reply = "Applied suggestion." if thread.get("suggestion") else "Fixed."
            elif action == "reply":
                reply = "Already addressed."
            else:
                approved = False
                reply = ""
                print(
                    f"Warning: Thread {tid} has action '{action}' without a draft reply; "
                    "marking approved=False to avoid posting an unfinished stub.",
                    file=sys.stderr,
                )

        default_resolve = action != "clarify"
        resolve = proposal.get("resolve", default_resolve)
        agent_instructions = proposal.get("agentInstructions") or proposal.get("instructions") or ""

        decisions.append({
            "threadId": tid,
            "approved": approved,
            "action": action,
            "rating": rating,
            "reply": reply,
            "resolve": resolve,
            "agentInstructions": agent_instructions,
        })

    state_file_path = os.path.join(data_dir, "feedback_state.json")
    payload = {
        "exit_status": 0,
        "decisions": decisions
    }
    with open(state_file_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)

    return state_file_path, len(decisions)

def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Launch PR feedback dashboard.")
    parser.add_argument(
        "--data-dir",
        default="~/.gemini/scratch",
        help="Directory to read/write comments and decisions.",
    )
    parser.add_argument(
        "--project-dir",
        default=".",
        help="Path to the target codebase/repository directory.",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow launching dashboard even if workspace has uncommitted changes to tracked files.",
    )
    parser.add_argument(
        "--mode",
        choices=["auto", "web", "artifact", "auto-approve"],
        default="auto",
        help="Execution mode: auto (default), web, artifact, or auto-approve.",
    )
    parser.add_argument(
        "--auto-approve",
        "--auto",
        dest="auto_approve",
        action="store_true",
        help="Automatically approve all proposed fixes and draft replies, writing feedback_state.json without launching the dashboard server.",
    )
    parser.add_argument(
        "--proposals-file",
        default=None,
        help="Path to proposals.json overlay file (defaults to <data-dir>/proposals.json).",
    )
    parser.add_argument(
        "--dump-json",
        action="store_true",
        help="Print normalized comments + proposals + gitState payload as JSON and exit.",
    )
    parser.add_argument(
        "--git-state-json",
        action="store_true",
        help="Print check_git_state JSON for the PR in data-dir and exit.",
    )
    add_network_args(parser)
    return parser


def _ensure_clean_workspace(project_dir: str, *, allow_dirty: bool, mode_label: str) -> None:
    if allow_dirty:
        return
    status_porcelain = run_git(["status", "--porcelain", "-uno"], project_dir)
    if not status_porcelain:
        return
    print("Error: Tracked workspace files have uncommitted changes.", file=sys.stderr)
    if mode_label == "auto-approve":
        print(
            "Please commit or revert workspace changes before running in auto-approve mode.",
            file=sys.stderr,
        )
    else:
        print(
            "You MUST NOT modify workspace files before reviewing proposed fixes on the dashboard.",
            file=sys.stderr,
        )
        print(
            "Please revert workspace changes and launch the dashboard first.",
            file=sys.stderr,
        )
    sys.exit(1)


def _load_comments_json(data_dir: str) -> dict:
    comments_path = os.path.join(data_dir, "pr_comments.json")
    if not os.path.exists(comments_path):
        print(f"Error: PR comments data file not found at '{comments_path}'.", file=sys.stderr)
        print("Please generate pr_comments.json before launching the dashboard.", file=sys.stderr)
        sys.exit(1)
    try:
        with open(comments_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"Error: Failed to parse '{comments_path}' as valid JSON: {e}", file=sys.stderr)
        sys.exit(1)


def _print_bound_urls_and_open_browser(bound) -> None:
    url = bound.primary_url
    print(f"Starting dashboard on {url}", flush=True)
    print(f"DASHBOARD_URL={url}", flush=True)
    for alt_url in bound.alternate_urls:
        print(f"Alternate URL: {alt_url}", flush=True)

    if bound.should_open_browser:
        print("Opening browser...", flush=True)
        webbrowser.open(url)
    elif is_remote_or_headless():
        print("[Remote/SSH session detected] Skipping automatic browser launch.", flush=True)
        print(f"Please open {url} in your local browser (or via SSH port forwarding).", flush=True)
    else:
        print("Automatic browser launch disabled.", flush=True)
        print(f"Please open {url} in your browser.", flush=True)
    print("Waiting for user decisions in the browser...", flush=True)


def _run_web_dashboard(
    args: argparse.Namespace,
    resolved_data_dir: str,
    resolved_project_dir: str,
    resolved_proposals_file: str | None,
    resolved_url_file: Path,
) -> int:
    _ensure_clean_workspace(resolved_project_dir, allow_dirty=args.allow_dirty, mode_label="web")

    try:
        network_config = resolve_network_config(args)
    except (ConfigError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    raw_git_dir = run_git(["rev-parse", "--git-dir"], resolved_project_dir)
    resolved_git_dir = (
        os.path.abspath(os.path.join(resolved_project_dir, raw_git_dir))
        if raw_git_dir
        else None
    )
    review_token = secrets.token_urlsafe(32)

    try:
        with bind_dashboard_server(
            network_config,
            DashboardHandler,
            review_token,
            url_file=resolved_url_file,
        ) as bound:
            bound.server.data_dir = resolved_data_dir
            bound.server.project_dir = resolved_project_dir
            bound.server.git_dir = resolved_git_dir
            bound.server.proposals_file = resolved_proposals_file
            _print_bound_urls_and_open_browser(bound)
            try:
                return bound.serve_until_shutdown()
            except KeyboardInterrupt:
                print("\nAborted by user (Ctrl+C)", flush=True)
                return 1
    except OSError as exc:
        print(
            f"Error: Failed to bind dashboard server on "
            f"{network_config.bind_host}:{network_config.port}: {exc} "
            "(try --port 0 for an ephemeral port).",
            file=sys.stderr,
        )
        sys.exit(1)


def main():
    args = _build_arg_parser().parse_args()

    resolved_data_dir = os.path.abspath(os.path.expanduser(args.data_dir))
    os.makedirs(resolved_data_dir, exist_ok=True)
    resolved_proposals_file = (
        os.path.abspath(os.path.expanduser(args.proposals_file))
        if args.proposals_file
        else None
    )
    resolved_url_file = Path(
        os.path.abspath(os.path.expanduser(args.url_file))
        if args.url_file
        else os.path.join(resolved_data_dir, "dashboard_url.txt")
    )
    resolved_project_dir = os.path.abspath(os.path.expanduser(args.project_dir))

    report_data = _load_comments_json(resolved_data_dir)

    if args.dump_json:
        payload = build_comments_payload(resolved_data_dir, resolved_proposals_file, resolved_project_dir)
        print(json.dumps(payload), flush=True)
        sys.exit(0)

    if args.git_state_json:
        expected_branch, expected_repo, head_ref_oid = expected_pr_identity(report_data)
        git_state = check_git_state(resolved_project_dir, expected_branch, expected_repo, head_ref_oid)
        print(json.dumps(git_state), flush=True)
        sys.exit(0)

    if args.mode == "artifact":
        report_file = generate_artifact_report(resolved_data_dir, args.project_dir)
        print(f"Generated PR triage report artifact at: {report_file}", flush=True)
        sys.exit(0)

    if args.auto_approve or args.mode == "auto-approve":
        _ensure_clean_workspace(
            resolved_project_dir, allow_dirty=args.allow_dirty, mode_label="auto-approve"
        )
        state_file, count = synthesize_auto_approved_state(resolved_data_dir, resolved_proposals_file)
        print(f"Auto-approved {count} review decision(s) and wrote: {state_file}", flush=True)
        sys.exit(0)

    exit_code = _run_web_dashboard(
        args,
        resolved_data_dir,
        resolved_project_dir,
        resolved_proposals_file,
        resolved_url_file,
    )
    if exit_code == 0:
        print("Plan saved successfully.", flush=True)
        sys.exit(0)
    print("Review aborted by user.", flush=True)
    sys.exit(1)

if __name__ == "__main__":
    main()
