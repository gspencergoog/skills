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
    build_review_prompt,
    launch_feedback_conversation,
    launch_review_conversation,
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

    def test_matches_project_with_git_folder_resource(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            cheats_dir = root / "code" / "cheats"
            skills_dir = root / "code" / "skills"
            cheats_dir.mkdir(parents=True)
            skills_dir.mkdir(parents=True)

            payload: dict[str, Any] = {
                "id": "cheats-proj",
                "name": "cheats",
                "projectResources": {
                    "resources": [
                        {
                            "gitFolder": {
                                "folderUri": cheats_dir.as_uri(),
                                "defaultBranch": "main",
                            }
                        },
                        {"gitFolder": {"folderUri": skills_dir.as_uri()}},
                    ],
                },
            }
            (projects_dir / "cheats-proj.json").write_text(
                json.dumps(payload),
                encoding="utf-8",
            )

            target = resolve_launch_target(
                "gspencergoog/skills",
                packrat_repos={"gspencergoog/skills": skills_dir},
                projects_dir=projects_dir,
                sandboxes_dir=None,
            )
            self.assertEqual(
                target,
                LaunchTarget(
                    mode="project",
                    project_id="cheats-proj",
                    workspace_path=skills_dir,
                ),
            )

    def test_skips_malformed_git_folder_entries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            checkout = root / "code" / "skills"
            checkout.mkdir(parents=True)

            payload: dict[str, Any] = {
                "id": "mixed-proj",
                "name": "mixed",
                "projectResources": {
                    "resources": [
                        "not-a-dict",
                        {"gitFolder": "not-a-dict"},
                        {"gitFolder": {"defaultBranch": "main"}},
                        {"gitFolder": {"folderUri": 123}},
                        {"folderUri": checkout.as_uri()},
                    ],
                },
            }
            (projects_dir / "mixed-proj.json").write_text(
                json.dumps(payload),
                encoding="utf-8",
            )

            target = resolve_launch_target(
                "gspencergoog/skills",
                packrat_repos={"gspencergoog/skills": checkout},
                projects_dir=projects_dir,
                sandboxes_dir=None,
            )
            self.assertEqual(
                target,
                LaunchTarget(
                    mode="project",
                    project_id="mixed-proj",
                    workspace_path=checkout,
                ),
            )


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


class TestLaunchReviewConversation(unittest.TestCase):
    def test_launch_review_matches_existing_project(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            checkout = root / "skills"
            checkout.mkdir()
            payload = {
                "id": "cheats-proj",
                "name": "cheats",
                "projectResources": {
                    "resources": [{"gitFolder": {"folderUri": checkout.as_uri()}}],
                },
            }
            (projects_dir / "cheats-proj.json").write_text(json.dumps(payload), encoding="utf-8")

            recorded: list[list[str]] = []

            def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                _ = kwargs
                recorded.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="conv-rev-1\n", stderr="")

            url = "https://github.com/gspencergoog/skills/pull/6"
            res = launch_review_conversation(
                "gspencergoog/skills",
                6,
                url,
                runner=fake_runner,
                packrat_repos={"gspencergoog/skills": checkout},
                projects_dir=projects_dir,
                new_convo_bin="/usr/bin/new_convo",
            )
            self.assertEqual(res["status"], "launched")
            self.assertEqual(res["mode"], "project")
            self.assertEqual(res["project_id"], "cheats-proj")
            self.assertEqual(res["conversation_id"], "conv-rev-1")
            self.assertEqual(
                recorded,
                [
                    [
                        "/usr/bin/new_convo",
                        "--project",
                        "cheats-proj",
                        "--title",
                        "Review gspencergoog/skills#6",
                        "--",
                        f"/pr-review {url}",
                    ]
                ],
            )

    def test_launch_review_creates_workspace_for_unattached_local_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            checkout = root / "standalone"
            checkout.mkdir()

            url = "https://github.com/acme/standalone/pull/12"
            res = launch_review_conversation(
                "acme/standalone",
                12,
                url,
                dry_run=True,
                packrat_repos={"acme/standalone": checkout},
                projects_dir=projects_dir,
                new_convo_bin="/usr/bin/new_convo",
            )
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
                    "Review acme/standalone#12",
                    "--",
                    build_review_prompt(url),
                ],
            )

    def test_launch_review_uses_outside_of_project_when_no_local_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()
            sandboxes_dir = root / "sandboxes"
            sandboxes_dir.mkdir()

            url = "https://github.com/czakdesign/website/pull/2"
            res = launch_review_conversation(
                "czakdesign/website",
                2,
                url,
                dry_run=True,
                packrat_repos={},
                projects_dir=projects_dir,
                sandboxes_dir=sandboxes_dir,
                new_convo_bin="/usr/bin/new_convo",
            )
            self.assertEqual(res["status"], "dry_run")
            self.assertEqual(res["mode"], "project")
            self.assertEqual(res["project_id"], "outside-of-project")
            self.assertIsNone(res["workspace_path"])
            self.assertEqual(
                res["command"],
                [
                    "/usr/bin/new_convo",
                    "--project",
                    "outside-of-project",
                    "--title",
                    "Review czakdesign/website#2",
                    "--",
                    f"/pr-review {url}",
                ],
            )

    def test_launch_review_falls_back_to_agentapi_when_new_convo_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()

            recorded_cmds: list[list[str]] = []
            recorded_envs: list[dict[str, str] | None] = []

            def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                recorded_cmds.append(cmd)
                recorded_envs.append(kwargs.get("env"))
                stdout = json.dumps(
                    {"response": {"newConversation": {"conversationId": "conv-agentapi-9"}}}
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

            url = "https://github.com/acme/ext/pull/5"
            with (
                mock.patch("launch_feedback._default_new_convo_bin", return_value=None),
                mock.patch.dict(
                    os.environ,
                    {"ANTIGRAVITY_SOURCE_METADATA": "secret-meta"},
                    clear=False,
                ),
            ):
                res = launch_review_conversation(
                    "acme/ext",
                    5,
                    url,
                    runner=fake_runner,
                    packrat_repos={},
                    projects_dir=projects_dir,
                    sandboxes_dir=None,
                    agentapi_argv=("/usr/bin/agentapi", "new-conversation"),
                )
            self.assertEqual(res["status"], "launched")
            self.assertEqual(res["mode"], "agentapi_fallback")
            self.assertEqual(res["conversation_id"], "conv-agentapi-9")
            self.assertEqual(
                recorded_cmds,
                [
                    [
                        "/usr/bin/agentapi",
                        "new-conversation",
                        "--title=Review acme/ext#5",
                        "--",
                        f"/pr-review {url}",
                    ]
                ],
            )
            self.assertIsNotNone(recorded_envs[0])
            self.assertNotIn("ANTIGRAVITY_SOURCE_METADATA", recorded_envs[0] or {})

    def test_launch_review_falls_back_to_agentapi_when_new_convo_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            projects_dir = root / "projects"
            projects_dir.mkdir()

            recorded_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                _ = kwargs
                recorded_cmds.append(cmd)
                if cmd[0] == "/usr/bin/new_convo":
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no jetski")
                stdout = json.dumps(
                    {"response": {"newConversation": {"conversationId": "conv-fallback-2"}}}
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

            url = "https://github.com/acme/ext/pull/8"
            res = launch_review_conversation(
                "acme/ext",
                8,
                url,
                runner=fake_runner,
                packrat_repos={},
                projects_dir=projects_dir,
                sandboxes_dir=None,
                new_convo_bin="/usr/bin/new_convo",
                agentapi_argv=("/opt/exe", "agentapi", "new-conversation"),
            )
            self.assertEqual(res["status"], "launched")
            self.assertEqual(res["mode"], "agentapi_fallback")
            self.assertEqual(res["conversation_id"], "conv-fallback-2")
            self.assertEqual(len(recorded_cmds), 2)
            self.assertEqual(recorded_cmds[0][0], "/usr/bin/new_convo")
            self.assertEqual(
                recorded_cmds[1],
                [
                    "/opt/exe",
                    "agentapi",
                    "new-conversation",
                    "--title=Review acme/ext#8",
                    "--",
                    f"/pr-review {url}",
                ],
            )

    def test_cli_main_review_mode_dispatches_and_ignores_head_ref(self) -> None:
        stdout_buf = io.StringIO()
        url = "https://github.com/acme/ext/pull/19"
        with (
            mock.patch("launch_feedback._default_new_convo_bin", return_value="new_convo"),
            mock.patch("launch_feedback.load_packrat_repos", return_value={}),
            mock.patch.dict(os.environ, {"JETSKI_SANDBOXES": ""}, clear=False),
            contextlib.redirect_stdout(stdout_buf),
        ):
            rc = main(
                [
                    "--mode",
                    "review",
                    "--repo",
                    "acme/ext",
                    "--pr",
                    "19",
                    "--url",
                    url,
                    "--head-ref",
                    "secret-branch-name",
                    "--dry-run",
                ]
            )
        self.assertEqual(rc, 0)
        data = json.loads(stdout_buf.getvalue())
        self.assertEqual(data["status"], "dry_run")
        self.assertEqual(data["project_id"], "outside-of-project")
        self.assertEqual(data["command"][-1], f"/pr-review {url}")
        self.assertNotIn("secret-branch-name", " ".join(data["command"]))

    def test_cli_main_review_mode_rejects_create_clone_in(self) -> None:
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf), self.assertRaises(SystemExit) as ctx:
            main(
                [
                    "--mode",
                    "review",
                    "--repo",
                    "acme/ext",
                    "--pr",
                    "19",
                    "--url",
                    "https://github.com/acme/ext/pull/19",
                    "--create-clone-in",
                    "/tmp/nope",
                ]
            )
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--create-clone-in cannot be used with --mode review", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
