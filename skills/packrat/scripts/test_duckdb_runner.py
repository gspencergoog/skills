#!/usr/bin/env python3
"""Unit tests for shared `duckdb_runner.py`."""

from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

import duckdb_runner


class TestDuckDbRunner(unittest.TestCase):
    def test_resolve_bin_prefers_explicit_then_env(self) -> None:
        self.assertEqual(duckdb_runner.resolve_bin(" /custom/duckdb "), "/custom/duckdb")
        with mock.patch.dict(os.environ, {"DUCKDB_BIN": "/env/duckdb"}, clear=False):
            self.assertEqual(duckdb_runner.resolve_bin(), "/env/duckdb")

    def test_run_duckdb_passes_no_agent_and_no_stdin(self) -> None:
        fake = subprocess.CompletedProcess(args=[], returncode=0, stdout="[]", stderr="")
        with mock.patch.object(duckdb_runner.subprocess, "run", return_value=fake) as m:
            res = duckdb_runner.run_duckdb(
                Path("/tmp/init.sql"), "-json", "SELECT 1", duckdb_bin="/bin/duckdb"
            )
        self.assertIs(res, fake)
        argv = m.call_args.args[0]
        self.assertIn("-no-agent", argv)
        self.assertIn("-no-stdin", argv)
        self.assertIn("-dark-mode", argv)
        self.assertEqual(argv[0], "/bin/duckdb")

    def test_parse_duckdb_json_picks_last_statement(self) -> None:
        raw = '[{"a": 1}]\n[{"b": 2}, {"b": 3}]\n'
        self.assertEqual(duckdb_runner.parse_duckdb_json(raw), [{"b": 2}, {"b": 3}])
        self.assertEqual(duckdb_runner.parse_duckdb_json("   "), [])

    def test_wrap_untrusted_rows_uses_unified_source_ref_priority(self) -> None:
        rows = [
            {"repo_full_name": "octo/repo", "title": "hello", "number": 42},
            {"repo": "octo/other", "body": "world"},
        ]
        wrapped = duckdb_runner.wrap_untrusted_rows(rows)
        self.assertIn('source="octo/repo"', wrapped[0]["title"])
        self.assertEqual(wrapped[0]["number"], 42)
        self.assertIn('source="octo/other"', wrapped[1]["body"])

    def test_render_table_formats(self) -> None:
        rows = [{"k": "a", "v": "b|c"}]
        self.assertIn('"k": "a"', duckdb_runner.render_table(rows, "json"))
        self.assertEqual(duckdb_runner.render_table(rows, "csv"), "k,v\na,b|c\n")
        self.assertIn("b\\|c", duckdb_runner.render_table(rows, "markdown"))
        self.assertIn("+---+-----+", duckdb_runner.render_table(rows, "box"))
        self.assertEqual(duckdb_runner.render_table([], "box"), "")


if __name__ == "__main__":
    unittest.main()
