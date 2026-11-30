#!/usr/bin/env python3
"""Resolve a local checkout or Jetski project and launch /pr-feedback-handler."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlparse

LaunchMode = Literal[
    "project",
    "create_workspace",
    "needs_clone_confirmation",
    "needs_clone_dir",
]

RunnerFn = Callable[..., subprocess.CompletedProcess[str]]

_WORKTREE_INSTRUCTION = (
    "If the main checkout has uncommitted changes or is on a different branch, "
    "create or use a dedicated git worktree for this PR's branch instead of "
    "disturbing the main checkout."
)


@dataclass(frozen=True)
class LaunchTarget:
    """Resolved destination for launching a PR feedback conversation."""

    mode: LaunchMode
    project_id: str | None = None
    workspace_path: Path | None = None
    suggested_clone_dir: Path | None = None


def _default_new_convo_bin() -> str:
    found = shutil.which("new_convo")
    if found:
        return found
    repo_bin = Path(__file__).resolve().parents[4] / "cmd" / "new_convo"
    return str(repo_bin)


def parse_packrat_repo_list(output: str) -> dict[str, Path]:
    """Parses ``packrat repo list`` tab-separated output into ``{repo: Path}``."""
    repos: dict[str, Path] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\t")
        repo_name = parts[0].strip()
        attrs = _parse_tab_attrs(parts[1:])
        path_val = attrs.get("path", "-")
        if attrs.get("git") == "path" and path_val and path_val != "-":
            repos[repo_name] = Path(path_val)
    return repos


def _parse_tab_attrs(fields: Sequence[str]) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for field in fields:
        if "=" in field:
            key, val = field.split("=", 1)
            attrs[key.strip()] = val.strip()
    return attrs


def load_packrat_repos(runner: RunnerFn = subprocess.run) -> dict[str, Path]:
    """Loads local checkouts registered in ``packrat repo list``."""
    try:
        proc = runner(
            ["packrat", "repo", "list"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return {}
    if proc.returncode != 0:
        return {}
    return parse_packrat_repo_list(proc.stdout)


def _lookup_packrat_checkout(
    repo: str,
    packrat_repos: Mapping[str, Path],
) -> Path | None:
    if repo in packrat_repos:
        return packrat_repos[repo]
    target = repo.lower()
    for name, path in packrat_repos.items():
        if name.lower() == target:
            return path
    return None


def _remote_matches_repo(remote_output: str, repo: str) -> bool:
    target = repo.strip().lower()
    for line in remote_output.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        slug = _extract_repo_slug(parts[1])
        if slug == target:
            return True
    return False


def _extract_repo_slug(remote_url: str) -> str:
    if "://" in remote_url:
        path_part = urlparse(remote_url).path
    elif ":" in remote_url:
        path_part = remote_url.split(":", 1)[1]
    else:
        path_part = remote_url
    cleaned = path_part.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned.lower()


def _find_sandbox_checkout(
    repo: str,
    sandboxes_dir: Path | None,
    runner: RunnerFn = subprocess.run,
) -> Path | None:
    if sandboxes_dir is None or not sandboxes_dir.is_dir():
        return None
    repo_name = repo.split("/", 1)[-1]
    candidates = (sandboxes_dir / repo_name, sandboxes_dir / repo_name / "main")
    for candidate in candidates:
        if not candidate.is_dir():
            continue
        try:
            proc = runner(
                ["git", "-C", str(candidate), "remote", "-v"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            continue
        if proc.returncode == 0 and _remote_matches_repo(proc.stdout, repo):
            return candidate
    return None


def _extract_project_folders(json_file: Path) -> tuple[str, list[Path]] | None:
    try:
        data = json.loads(json_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("archived") is True or data.get("sidecar"):
        return None
    resources = data.get("projectResources", {})
    if not isinstance(resources, dict):
        return None
    items = resources.get("resources", [])
    if not isinstance(items, list):
        return None
    folders = _parse_folder_uris(items)
    if not folders:
        return None
    project_id = str(data.get("id") or json_file.stem)
    return project_id, folders


def _parse_folder_uris(items: Sequence[Any]) -> list[Path]:
    folders: list[Path] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        uri = item.get("folderUri")
        if not isinstance(uri, str):
            continue
        parsed = urlparse(uri)
        if parsed.scheme == "file" and parsed.path:
            folders.append(Path(unquote(parsed.path)).resolve())
    return folders


def _match_project(checkout_path: Path, projects_dir: Path) -> str | None:
    if not projects_dir.is_dir():
        return None
    resolved_checkout = checkout_path.resolve()
    related_match: str | None = None
    for json_file in sorted(projects_dir.glob("*.json")):
        extracted = _extract_project_folders(json_file)
        if extracted is None:
            continue
        project_id, folders = extracted
        for folder in folders:
            if resolved_checkout == folder:
                return project_id
            if related_match is None and _paths_related(resolved_checkout, folder):
                related_match = project_id
    return related_match


def _paths_related(path_a: Path, path_b: Path) -> bool:
    return path_a.is_relative_to(path_b) or path_b.is_relative_to(path_a)


def resolve_launch_target(
    repo: str,
    *,
    packrat_repos: Mapping[str, Path],
    projects_dir: Path,
    sandboxes_dir: Path | None,
    runner: RunnerFn = subprocess.run,
) -> LaunchTarget:
    """Resolves the target Jetski project, workspace, or clone requirement for ``repo``."""
    checkout = _lookup_packrat_checkout(repo, packrat_repos)
    if checkout is None:
        checkout = _find_sandbox_checkout(repo, sandboxes_dir, runner=runner)
    if checkout is not None:
        project_id = _match_project(checkout, projects_dir)
        if project_id is not None:
            return LaunchTarget(
                mode="project",
                project_id=project_id,
                workspace_path=checkout,
            )
        return LaunchTarget(mode="create_workspace", workspace_path=checkout)
    if sandboxes_dir is not None:
        repo_name = repo.split("/", 1)[-1]
        return LaunchTarget(
            mode="needs_clone_confirmation",
            suggested_clone_dir=sandboxes_dir / repo_name,
        )
    return LaunchTarget(mode="needs_clone_dir")


def build_feedback_prompt(url: str) -> str:
    """Builds the ``/pr-feedback-handler`` prompt for a pull request URL."""
    return f"/pr-feedback-handler {url}\n\n{_WORKTREE_INSTRUCTION}"


def _build_new_convo_cmd(
    new_convo_bin: str,
    target: LaunchTarget,
    title: str,
    prompt: str,
) -> list[str]:
    if target.mode == "project" and target.project_id:
        return [
            new_convo_bin,
            "--project",
            target.project_id,
            "--title",
            title,
            "--",
            prompt,
        ]
    return [
        new_convo_bin,
        "--create-workspace",
        "--workspace",
        str(target.workspace_path),
        "--title",
        title,
        "--",
        prompt,
    ]


def _run_new_convo(
    cmd: Sequence[str],
    runner: RunnerFn,
) -> tuple[str | None, str | None]:
    try:
        proc = runner(list(cmd), capture_output=True, text=True, check=False)
    except OSError as exc:
        return None, str(exc)
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        return None, err
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return (lines[0] if lines else None), None


def _run_clone(
    repo: str,
    clone_dir: Path,
    runner: RunnerFn,
) -> tuple[list[str], str | None]:
    cmd = ["gh", "repo", "clone", repo, str(clone_dir)]
    try:
        proc = runner(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        return cmd, str(exc)
    if proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        return cmd, err
    return cmd, None


def _resolve_sandboxes_dir() -> Path | None:
    raw = os.environ.get("JETSKI_SANDBOXES", "").strip()
    return Path(raw) if raw else None


def launch_feedback_conversation(
    repo: str,
    number: int,
    url: str,
    *,
    head_ref: str = "",
    clone_dir: Path | None = None,
    dry_run: bool = False,
    runner: RunnerFn = subprocess.run,
    packrat_repos: Mapping[str, Path] | None = None,
    projects_dir: Path | None = None,
    sandboxes_dir: Path | None = None,
    new_convo_bin: str | None = None,
) -> dict[str, Any]:
    """Resolves the target for ``repo`` and launches ``/pr-feedback-handler``."""
    _ = head_ref
    title = f"Feedback {repo}#{number}"
    prompt = build_feedback_prompt(url)
    convo_bin = new_convo_bin or _default_new_convo_bin()

    if clone_dir is not None:
        return _launch_with_clone(
            repo,
            number,
            clone_dir,
            title,
            prompt,
            convo_bin,
            dry_run=dry_run,
            runner=runner,
        )

    effective_projects = projects_dir or (Path.home() / ".gemini" / "config" / "projects")
    effective_sandboxes = sandboxes_dir if sandboxes_dir is not None else _resolve_sandboxes_dir()
    effective_packrat = (
        packrat_repos if packrat_repos is not None else load_packrat_repos(runner=runner)
    )
    target = resolve_launch_target(
        repo,
        packrat_repos=effective_packrat,
        projects_dir=effective_projects,
        sandboxes_dir=effective_sandboxes,
        runner=runner,
    )
    return _execute_target(target, repo, number, title, prompt, convo_bin, dry_run, runner)


def _launch_with_clone(
    repo: str,
    number: int,
    clone_dir: Path,
    title: str,
    prompt: str,
    convo_bin: str,
    *,
    dry_run: bool,
    runner: RunnerFn,
) -> dict[str, Any]:
    target = LaunchTarget(mode="create_workspace", workspace_path=clone_dir)
    convo_cmd = _build_new_convo_cmd(convo_bin, target, title, prompt)
    clone_cmd = ["gh", "repo", "clone", repo, str(clone_dir)]
    if dry_run:
        return {
            "status": "dry_run",
            "mode": target.mode,
            "repo": repo,
            "pr": number,
            "workspace_path": str(clone_dir),
            "title": title,
            "clone_command": clone_cmd,
            "command": convo_cmd,
        }
    _, clone_err = _run_clone(repo, clone_dir, runner)
    if clone_err is not None:
        return {"status": "error", "repo": repo, "pr": number, "error": clone_err}
    convo_id, convo_err = _run_new_convo(convo_cmd, runner)
    if convo_err is not None:
        return {"status": "error", "repo": repo, "pr": number, "error": convo_err}
    return {
        "status": "launched",
        "mode": target.mode,
        "repo": repo,
        "pr": number,
        "workspace_path": str(clone_dir),
        "title": title,
        "conversation_id": convo_id,
    }


def _execute_target(
    target: LaunchTarget,
    repo: str,
    number: int,
    title: str,
    prompt: str,
    convo_bin: str,
    dry_run: bool,
    runner: RunnerFn,
) -> dict[str, Any]:
    if target.mode == "needs_clone_confirmation":
        return {
            "status": "needs_clone_confirmation",
            "repo": repo,
            "suggested_clone_dir": str(target.suggested_clone_dir),
        }
    if target.mode == "needs_clone_dir":
        return {"status": "needs_clone_dir", "repo": repo}

    cmd = _build_new_convo_cmd(convo_bin, target, title, prompt)
    base: dict[str, Any] = {
        "mode": target.mode,
        "repo": repo,
        "pr": number,
        "project_id": target.project_id,
        "workspace_path": str(target.workspace_path) if target.workspace_path else None,
        "title": title,
    }
    if dry_run:
        return {"status": "dry_run", **base, "command": cmd}
    convo_id, err = _run_new_convo(cmd, runner)
    if err is not None:
        return {"status": "error", "repo": repo, "pr": number, "error": err}
    return {"status": "launched", **base, "conversation_id": convo_id}


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for launching a ``/pr-feedback-handler`` conversation."""
    parser = argparse.ArgumentParser(
        description="Resolve a local checkout/project and launch /pr-feedback-handler.",
    )
    parser.add_argument("--repo", required=True, help="GitHub owner/repo.")
    parser.add_argument("--pr", type=int, required=True, help="Pull request number.")
    parser.add_argument("--url", required=True, help="Pull request URL.")
    parser.add_argument("--head-ref", default="", help="PR head branch name.")
    parser.add_argument(
        "--create-clone-in",
        type=Path,
        default=None,
        help="Clone repo into this directory and create a workspace.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned action and commands without executing them.",
    )
    args = parser.parse_args(argv)
    result = launch_feedback_conversation(
        args.repo,
        args.pr,
        args.url,
        head_ref=args.head_ref,
        clone_dir=args.create_clone_in,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, indent=2))
    return 1 if result.get("status") == "error" else 0


if __name__ == "__main__":
    raise SystemExit(main())
