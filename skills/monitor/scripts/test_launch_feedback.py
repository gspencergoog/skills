"""Unit tests for launch_feedback.py."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from launch_feedback import (
    LaunchTarget,
    build_feedback_prompt,
    launch_feedback_conversation,
    main,
    parse_packrat_repo_list,
    resolve_launch_target,
)


def _write_project(
    projects_dir: Path,
    project_id: str,
    folder_uris: list[str],
    *,
    archived: bool = False,
    sidecar: dict[str, str] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "id": project_id,
        "name": project_id,
        "projectResources": {
            "resources": [{"folderUri": uri} for uri in folder_uris],
        },
        "archived": archived,
    }
    if sidecar is not None:
        payload["sidecar"] = sidecar
    (projects_dir / f"{project_id}.json").write_text(
        json.dumps(payload),
        encoding="utf-8",
    )


class TestParsePackratRepoList(unittest.TestCase):
    def test_parses_only_git_path_entries(self) -> None:
        sample = "\n".join(
            [
                "a2ui-project/a2ui\tbranch=main\tgit=path\tpath=/tmp/code/a2ui/main",
                "flutter/flutter\tbranch=master\tgit=managed\tpath=-",
                "flutter/ai\tbranch=main\tgit=none\tpath=-\tmode=items",
                "flutter/genui\tbranch=main\tgit=path\tpath=/tmp/code/genui/main",
            ]
        )
        parsed = parse_packrat_repo_list(sample)
        self.assertEqual(
            parsed,
            {
                "a2ui-project/a2ui": Path("/tmp/code/a2ui/main"),
                "flutter/genui": Path("/tmp/code/genui/main"),
            },
        )


class TestResolveLaunchTarget(unittest.TestCase):
    def test_matches_project_ancestor_and_skips_archived_and_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            checkout = root / "code" / "a2ui" / "main"
            checkout.mkdir(parents=True)

            _write_project(
                projects_dir,
                "archived-proj",
                [checkout.as_uri()],
                archived=True,
            )
            _write_project(
                projects_dir,
                "sidecar-proj",
                [checkout.as_uri()],
                sidecar={"sidecarId": "some/sidecar"},
            )
            _write_project(
                projects_dir,
                "a2ui-proj",
                [(root / "code" / "a2ui").as_uri()],
            )

            target = resolve_launch_target(
                "a2ui-project/a2ui",
                packrat_repos={"a2ui-project/a2ui": checkout},
                projects_dir=projects_dir,
                sandboxes_dir=None,
            )
            self.assertEqual(
                target,
                LaunchTarget(
                    mode="project",
                    project_id="a2ui-proj",
                    workspace_path=checkout,
                ),
            )

    def test_matches_project_with_url_encoded_path_and_child_folder(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            checkout = root / "my code" / "repo"
            child = checkout / "packages" / "app"
            child.mkdir(parents=True)

            _write_project(projects_dir, "child-proj", [child.as_uri()])

            target = resolve_launch_target(
                "owner/repo",
                packrat_repos={"owner/repo": checkout},
                projects_dir=projects_dir,
                sandboxes_dir=None,
            )
            self.assertEqual(
                target,
                LaunchTarget(
                    mode="project",
                    project_id="child-proj",
                    workspace_path=checkout,
                ),
            )

    def test_sandbox_scan_verifies_git_remote_and_creates_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            sandboxes_dir = root / "sandboxes"
            wrong_repo = sandboxes_dir / "widgets"
            right_repo = sandboxes_dir / "widgets" / "main"
            wrong_repo.mkdir(parents=True)
            right_repo.mkdir(parents=True)

            def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                _ = kwargs
                if str(wrong_repo) == cmd[2]:
                    out = "origin\thttps://github.com/other/widgets.git (fetch)\n"
                else:
                    out = "origin\tgit@github.com:acme/widgets.git (fetch)\n"
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

            target = resolve_launch_target(
                "acme/widgets",
                packrat_repos={},
                projects_dir=projects_dir,
                sandboxes_dir=sandboxes_dir,
                runner=fake_runner,
            )
            self.assertEqual(
                target,
                LaunchTarget(mode="create_workspace", workspace_path=right_repo),
            )

    def test_needs_clone_confirmation_when_sandboxes_dir_set(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            sandboxes_dir = root / "sandboxes"
            sandboxes_dir.mkdir()

            target = resolve_launch_target(
                "acme/missing-repo",
                packrat_repos={},
                projects_dir=projects_dir,
                sandboxes_dir=sandboxes_dir,
            )
            self.assertEqual(
                target,
                LaunchTarget(
                    mode="needs_clone_confirmation",
                    suggested_clone_dir=sandboxes_dir / "missing-repo",
                ),
            )

    def test_needs_clone_dir_when_sandboxes_dir_unset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()

            target = resolve_launch_target(
                "acme/missing-repo",
                packrat_repos={},
                projects_dir=projects_dir,
                sandboxes_dir=None,
            )
            self.assertEqual(target, LaunchTarget(mode="needs_clone_dir"))


class TestLaunchFeedbackConversation(unittest.TestCase):
    def test_launch_project_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            checkout = root / "repo"
            checkout.mkdir()
            _write_project(projects_dir, "proj-123", [checkout.as_uri()])

            recorded: list[list[str]] = []

            def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                _ = kwargs
                recorded.append(cmd)
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="conv-abc\n[Feedback acme/repo#42](conversation://conv-abc)\n",
                    stderr="",
                )

            url = "https://github.com/acme/repo/pull/42"
            res = launch_feedback_conversation(
                "acme/repo",
                42,
                url,
                runner=fake_runner,
                packrat_repos={"acme/repo": checkout},
                projects_dir=projects_dir,
                new_convo_bin="/usr/bin/new_convo",
            )
            self.assertEqual(res["status"], "launched")
            self.assertEqual(res["mode"], "project")
            self.assertEqual(res["project_id"], "proj-123")
            self.assertEqual(res["conversation_id"], "conv-abc")
            self.assertEqual(
                recorded,
                [
                    [
                        "/usr/bin/new_convo",
                        "--project",
                        "proj-123",
                        "--title",
                        "Feedback acme/repo#42",
                        "--",
                        build_feedback_prompt(url),
                    ]
                ],
            )

    def test_launch_create_workspace_mode_and_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            checkout = root / "repo"
            checkout.mkdir()

            called = False

            def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                nonlocal called
                _ = (cmd, kwargs)
                called = True
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            url = "https://github.com/acme/repo/pull/7"
            res = launch_feedback_conversation(
                "acme/repo",
                7,
                url,
                dry_run=True,
                runner=fake_runner,
                packrat_repos={"acme/repo": checkout},
                projects_dir=projects_dir,
                new_convo_bin="/usr/bin/new_convo",
            )
            self.assertFalse(called)
            self.assertEqual(res["status"], "dry_run")
            self.assertEqual(res["mode"], "create_workspace")
            self.assertEqual(
                res["command"],
                [
                    "/usr/bin/new_convo",
                    "--create-workspace",
                    "--workspace",
                    str(checkout),
                    "--title",
                    "Feedback acme/repo#7",
                    "--",
                    build_feedback_prompt(url),
                ],
            )

    def test_returns_needs_clone_confirmation_without_cloning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            sandboxes_dir = root / "sandboxes"
            sandboxes_dir.mkdir()

            called = False

            def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                nonlocal called
                _ = (cmd, kwargs)
                called = True
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            res = launch_feedback_conversation(
                "acme/new-repo",
                9,
                "https://github.com/acme/new-repo/pull/9",
                runner=fake_runner,
                packrat_repos={},
                projects_dir=projects_dir,
                sandboxes_dir=sandboxes_dir,
            )
            self.assertFalse(called)
            self.assertEqual(
                res,
                {
                    "status": "needs_clone_confirmation",
                    "repo": "acme/new-repo",
                    "suggested_clone_dir": str(sandboxes_dir / "new-repo"),
                },
            )

    def test_returns_needs_clone_dir_when_sandboxes_unset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()

            with mock.patch.dict(os.environ, {"JETSKI_SANDBOXES": ""}, clear=False):
                res = launch_feedback_conversation(
                    "acme/new-repo",
                    9,
                    "https://github.com/acme/new-repo/pull/9",
                    packrat_repos={},
                    projects_dir=projects_dir,
                )
            self.assertEqual(
                res,
                {"status": "needs_clone_dir", "repo": "acme/new-repo"},
            )

    def test_clone_dir_clones_and_launches_create_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            clone_dir = Path(td) / "cloned-repo"
            recorded: list[list[str]] = []

            def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                _ = kwargs
                recorded.append(cmd)
                if cmd[0] == "gh":
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="conv-xyz\n", stderr="")

            url = "https://github.com/acme/new-repo/pull/15"
            res = launch_feedback_conversation(
                "acme/new-repo",
                15,
                url,
                head_ref="fix/bug",
                clone_dir=clone_dir,
                runner=fake_runner,
                new_convo_bin="/usr/bin/new_convo",
            )
            self.assertEqual(res["status"], "launched")
            self.assertEqual(res["mode"], "create_workspace")
            self.assertEqual(res["conversation_id"], "conv-xyz")
            self.assertEqual(
                recorded,
                [
                    ["gh", "repo", "clone", "acme/new-repo", str(clone_dir)],
                    [
                        "/usr/bin/new_convo",
                        "--create-workspace",
                        "--workspace",
                        str(clone_dir),
                        "--title",
                        "Feedback acme/new-repo#15",
                        "--",
                        build_feedback_prompt(url),
                    ],
                ],
            )

    def test_cli_main_prints_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            clone_dir = Path(td) / "cli-clone"
            stdout_buf = io.StringIO()
            with (
                mock.patch("launch_feedback._default_new_convo_bin", return_value="new_convo"),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = main(
                    [
                        "--repo",
                        "acme/cli-repo",
                        "--pr",
                        "3",
                        "--url",
                        "https://github.com/acme/cli-repo/pull/3",
                        "--head-ref",
                        "feat/x",
                        "--create-clone-in",
                        str(clone_dir),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            data = json.loads(stdout_buf.getvalue())
            self.assertEqual(data["status"], "dry_run")
            self.assertEqual(data["mode"], "create_workspace")
            self.assertEqual(data["workspace_path"], str(clone_dir))


if __name__ == "__main__":
    unittest.main()
