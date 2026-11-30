"""Unit tests for dashboard_net.py (shared across pr-review and pr-feedback-handler)."""

from __future__ import annotations

import argparse
import http.server
import io
import json
import os
import signal
import socket
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import dashboard_net as dn


class _DummyHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


def _make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    dn.add_network_args(parser)
    return parser


class TestConfigResolution(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_config_precedence_cli_env_file_default(self) -> None:
        cfg_dir = self.tmp_path / "review-dashboards"
        cfg_dir.mkdir(parents=True)
        cfg_file = cfg_dir / "config.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "host": "0.0.0.0",
                    "port": 8421,
                    "advertise_host": "filebox.local",
                    "advertise_mode": "ip",
                    "auth": False,
                    "browser": False,
                }
            ),
            encoding="utf-8",
        )
        base_env = {"XDG_CONFIG_HOME": str(self.tmp_path)}
        parser = _make_parser()

        # Config file wins over built-in defaults
        cfg = dn.resolve_network_config(parser.parse_args([]), env=base_env)
        self.assertEqual(cfg.bind_host, "0.0.0.0")
        self.assertEqual(cfg.port, 8421)
        self.assertEqual(cfg.advertise_host, "filebox.local")
        self.assertEqual(cfg.advertise_mode, "ip")
        self.assertFalse(cfg.require_auth)
        self.assertFalse(cfg.open_browser)
        self.assertEqual(cfg.config_source, cfg_file)

        # Env vars win over config file
        env_override = {
            **base_env,
            "REVIEW_DASHBOARD_HOST": "192.168.1.50",
            "REVIEW_DASHBOARD_PORT": "9001",
            "REVIEW_DASHBOARD_ADVERTISE_HOST": "envbox.local",
            "REVIEW_DASHBOARD_ADVERTISE_MODE": "hostname",
            "REVIEW_DASHBOARD_AUTH": "true",
            "REVIEW_DASHBOARD_BROWSER": "1",
        }
        cfg_env = dn.resolve_network_config(parser.parse_args([]), env=env_override)
        self.assertEqual(cfg_env.bind_host, "192.168.1.50")
        self.assertEqual(cfg_env.port, 9001)
        self.assertEqual(cfg_env.advertise_host, "envbox.local")
        self.assertEqual(cfg_env.advertise_mode, "hostname")
        self.assertTrue(cfg_env.require_auth)
        self.assertTrue(cfg_env.open_browser)

        # CLI flags win over env vars and config file
        cli_args = parser.parse_args(
            [
                "--host",
                "127.0.0.1",
                "--port",
                "7777",
                "--advertise-host",
                "clibox.local",
                "--advertise-mode",
                "ip",
                "--no-auth",
                "--no-browser",
            ]
        )
        cfg_cli = dn.resolve_network_config(cli_args, env=env_override)
        self.assertEqual(cfg_cli.bind_host, "127.0.0.1")
        self.assertEqual(cfg_cli.port, 7777)
        self.assertEqual(cfg_cli.advertise_host, "clibox.local")
        self.assertEqual(cfg_cli.advertise_mode, "ip")
        self.assertFalse(cfg_cli.require_auth)
        self.assertFalse(cfg_cli.open_browser)

        # Defaults when no config file exists
        empty_env = {"XDG_CONFIG_HOME": str(self.tmp_path / "missing")}
        cfg_def = dn.resolve_network_config(parser.parse_args([]), env=empty_env)
        self.assertEqual(cfg_def.bind_host, "127.0.0.1")
        self.assertEqual(cfg_def.port, 0)
        self.assertIsNone(cfg_def.advertise_host)
        self.assertEqual(cfg_def.advertise_mode, "hostname")
        self.assertTrue(cfg_def.require_auth)
        self.assertIsNone(cfg_def.open_browser)
        self.assertIsNone(cfg_def.config_source)

    def test_config_rejects_bad_version_bool_port_non_dict_and_bad_env_bool(
        self,
    ) -> None:
        parser = _make_parser()
        bad_payloads = [
            "[]",
            "{bad json",
            json.dumps({"version": 2}),
            json.dumps({"version": True}),
            json.dumps({"version": 0}),
            json.dumps({"port": True}),
            json.dumps({"port": -1}),
            json.dumps({"port": 70000}),
            json.dumps({"auth": "yes"}),
            json.dumps({"browser": "no"}),
            json.dumps({"advertise_mode": "fqdn"}),
            json.dumps({"host": 123}),
        ]
        for idx, payload in enumerate(bad_payloads):
            cfg_file = self.tmp_path / f"bad_{idx}.json"
            cfg_file.write_text(payload, encoding="utf-8")
            with self.subTest(payload=payload), self.assertRaises(dn.ConfigError):
                dn.resolve_network_config(
                    parser.parse_args(["--config", str(cfg_file)]),
                    env={},
                )

        # Missing explicit --config fails fast
        with self.assertRaises(dn.ConfigError):
            dn.resolve_network_config(
                parser.parse_args(["--config", str(self.tmp_path / "absent.json")]),
                env={},
            )

        # Invalid env boolean and env port fail fast
        with self.assertRaises(dn.ConfigError):
            dn.resolve_network_config(
                parser.parse_args([]),
                env={
                    "XDG_CONFIG_HOME": str(self.tmp_path),
                    "REVIEW_DASHBOARD_AUTH": "maybe",
                },
            )
        with self.assertRaises(dn.ConfigError):
            dn.resolve_network_config(
                parser.parse_args([]),
                env={
                    "XDG_CONFIG_HOME": str(self.tmp_path),
                    "REVIEW_DASHBOARD_PORT": "abc",
                },
            )

    def test_config_warns_on_unknown_keys(self) -> None:
        cfg_file = self.tmp_path / "unknown.json"
        cfg_file.write_text(
            json.dumps({"version": 1, "host": "0.0.0.0", "future_flag": True}),
            encoding="utf-8",
        )
        parser = _make_parser()
        stderr_buf = io.StringIO()
        cfg = dn.resolve_network_config(
            parser.parse_args(["--config", str(cfg_file)]),
            env={},
            stderr=stderr_buf,
        )
        self.assertEqual(cfg.bind_host, "0.0.0.0")
        self.assertIn("future_flag", stderr_buf.getvalue())

    def test_advertise_host_rejects_port_and_normalizes_ipv6(self) -> None:
        parser = _make_parser()
        env = {"XDG_CONFIG_HOME": str(self.tmp_path / "none")}
        for bad in (
            "devbox.local:8421",
            "http://devbox.local",
            "devbox.local/path",
            "dev box",
            "[bad-host]",
        ):
            with self.subTest(advertise_host=bad), self.assertRaises(dn.ConfigError):
                dn.resolve_network_config(
                    parser.parse_args(["--advertise-host", bad]),
                    env=env,
                )

        cfg_bracketed = dn.resolve_network_config(
            parser.parse_args(["--advertise-host", "[2001:db8::1]"]),
            env=env,
        )
        self.assertEqual(cfg_bracketed.advertise_host, "2001:db8::1")
        self.assertEqual(
            dn.build_dashboard_url(cfg_bracketed.advertise_host or "", 8421),
            "http://[2001:db8::1]:8421/",
        )


class TestAdvertiseAndRemoteDetection(unittest.TestCase):
    def test_family_aware_advertise_hosts_ipv4_ipv6_and_offline_fallback(self) -> None:
        # Loopback matches bound socket family
        loop_cfg = dn.DashboardNetworkConfig(bind_host="localhost")
        self.assertEqual(
            dn.resolve_advertise_hosts(loop_cfg, socket.AF_INET), ("127.0.0.1", ())
        )
        self.assertEqual(
            dn.resolve_advertise_hosts(loop_cfg, socket.AF_INET6), ("::1", ())
        )

        # Wildcard 0.0.0.0 never returns 0.0.0.0; honors advertise_mode
        wild_v4 = dn.DashboardNetworkConfig(
            bind_host="0.0.0.0", advertise_mode="hostname"
        )
        with (
            patch.object(dn, "_probe_outbound_ip", return_value="192.168.1.42"),
            patch.object(dn, "_detect_local_hostname", return_value="devbox.lan"),
        ):
            primary, alts = dn.resolve_advertise_hosts(wild_v4, socket.AF_INET)
            self.assertEqual(primary, "devbox.lan")
            self.assertEqual(alts, ("192.168.1.42",))

        wild_ip_mode = dn.DashboardNetworkConfig(
            bind_host="0.0.0.0", advertise_mode="ip"
        )
        with (
            patch.object(dn, "_probe_outbound_ip", return_value="192.168.1.42"),
            patch.object(dn, "_detect_local_hostname", return_value="devbox.lan"),
        ):
            primary, alts = dn.resolve_advertise_hosts(wild_ip_mode, socket.AF_INET)
            self.assertEqual(primary, "192.168.1.42")
            self.assertEqual(alts, ("devbox.lan",))

        # IPv6-only :: probes AF_INET6 only (does not fall back to IPv4)
        wild_v6 = dn.DashboardNetworkConfig(bind_host="::", advertise_mode="ip")
        with (
            patch.object(dn, "_probe_outbound_ip", side_effect=[None]) as probe_mock,
            patch.object(dn, "_detect_local_hostname", return_value=None),
        ):
            stderr_buf = io.StringIO()
            primary, alts = dn.resolve_advertise_hosts(
                wild_v6, socket.AF_INET6, ipv6_only=True, stderr=stderr_buf
            )
            probe_mock.assert_called_once_with(socket.AF_INET6)
            self.assertEqual(primary, "::1")
            self.assertEqual(alts, ())
            self.assertIn("falling back", stderr_buf.getvalue())

        # Offline IPv4 wildcard falls back to 127.0.0.1 with stderr warning
        with (
            patch.object(dn, "_probe_outbound_ip", return_value=None),
            patch.object(dn, "_detect_local_hostname", return_value=None),
        ):
            stderr_buf = io.StringIO()
            primary, alts = dn.resolve_advertise_hosts(
                wild_v4, socket.AF_INET, stderr=stderr_buf
            )
            self.assertEqual(primary, "127.0.0.1")
            self.assertEqual(alts, ())
            self.assertIn("falling back", stderr_buf.getvalue())

    def test_is_remote_or_headless_respects_runtime_patches(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(sys, "platform", "darwin"),
        ):
            self.assertFalse(dn.is_remote_or_headless())
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(sys, "platform", "linux"),
        ):
            self.assertTrue(dn.is_remote_or_headless())
        with (
            patch.dict(os.environ, {"SSH_CONNECTION": "1 2 3 4"}, clear=True),
            patch.object(sys, "platform", "darwin"),
        ):
            self.assertTrue(dn.is_remote_or_headless())


class TestRequestGuard(unittest.TestCase):
    def test_request_guard_fails_closed_on_empty_token(self) -> None:
        with self.assertRaises(ValueError):
            dn.RequestGuard(
                allowed_hosts=frozenset({"127.0.0.1"}),
                server_port=8421,
                review_token="",
                require_session_gate=True,
            )

    def test_request_guard_host_origin_rejects_bad_port_userinfo_and_paths(
        self,
    ) -> None:
        stderr_buf = io.StringIO()
        guard = dn.RequestGuard(
            allowed_hosts=frozenset({"127.0.0.1", "localhost", "::1", "devbox.local"}),
            server_port=8421,
            review_token="secret-tok",
            require_session_gate=True,
            stderr=stderr_buf,
        )
        # Valid IPv4, hostname, bracketed IPv6, forwarded ports, and HTTPS proxy Origin
        self.assertIsNone(
            guard.validate_host_and_origin(
                "devbox.local:8421", "http://devbox.local:8421"
            )
        )
        self.assertIsNone(
            guard.validate_host_and_origin("[::1]:8421", "http://[::1]:8421")
        )
        self.assertIsNone(
            guard.validate_host_and_origin("localhost:8080", "http://localhost:8080")
        )
        self.assertIsNone(
            guard.validate_host_and_origin("devbox.local", "https://devbox.local")
        )

        # Malformed ports, userinfo, paths, and foreign hosts return 403
        bad_hosts = [
            "127.0.0.1:notaport",
            "127.0.0.1:99999",
            "evil.com@127.0.0.1:8421",
            "127.0.0.1:8421/evil",
            "attacker.example:8421",
        ]
        for bad_host in bad_hosts:
            with self.subTest(host=bad_host):
                err = guard.validate_host_and_origin(bad_host, "")
                self.assertIsNotNone(err)
                assert err is not None
                self.assertEqual(err[0], 403)
        self.assertIn("rejected Host header", stderr_buf.getvalue())

        bad_origins = [
            "null",
            "ftp://devbox.local:8421",
            "http://evil@devbox.local:8421",
            "http://devbox.local:8421/path",
            "http://devbox.local:notaport",
            "http://localhost:8421",
            "https://attacker.example",
        ]
        for bad_origin in bad_origins:
            with self.subTest(origin=bad_origin):
                err = guard.validate_host_and_origin("devbox.local:8421", bad_origin)
                self.assertIsNotNone(err)
                assert err is not None
                self.assertEqual(err[0], 403)

    def test_proxy_host_bound_only_with_valid_capability_token(self) -> None:
        stderr_buf = io.StringIO()
        guard = dn.RequestGuard(
            allowed_hosts=frozenset({"127.0.0.1", "localhost", "::1", "devbox.local"}),
            server_port=8421,
            review_token="secret-proxy-tok",
            require_session_gate=True,
            stderr=stderr_buf,
        )
        proxy_host = "b2607f8b0.proxy.example.com"

        # Without token or with wrong token, unknown proxy host is rejected
        self.assertIsNotNone(
            guard.validate_host_and_origin(proxy_host, "", path_with_query="/")
        )
        self.assertIsNotNone(
            guard.validate_host_and_origin(
                proxy_host, "", path_with_query="/?token=wrong"
            )
        )
        self.assertNotIn(proxy_host, guard.allowed_hosts)

        # Valid capability URL binds the proxy hostname dynamically
        self.assertIsNone(
            guard.validate_host_and_origin(
                proxy_host, "", path_with_query="/?token=secret-proxy-tok"
            )
        )
        self.assertIn(proxy_host, guard.allowed_hosts)

        # Subsequent GET / and HTTPS POST with matching Origin succeed
        self.assertIsNone(
            guard.validate_host_and_origin(proxy_host, f"https://{proxy_host}")
        )
        # Unrelated foreign hosts remain rejected
        self.assertIsNotNone(
            guard.validate_host_and_origin("evil.example", "https://evil.example")
        )

        # Non-gated (--no-auth / loopback) never binds foreign hosts via ?token=
        no_gate = dn.RequestGuard(
            allowed_hosts=frozenset({"127.0.0.1", "localhost", "::1"}),
            server_port=8421,
            review_token="secret-proxy-tok",
            require_session_gate=False,
            stderr=io.StringIO(),
        )
        self.assertIsNotNone(
            no_gate.validate_host_and_origin(
                proxy_host, "", path_with_query="/?token=secret-proxy-tok"
            )
        )

    def test_allowed_hosts_includes_short_hostname(self) -> None:
        cfg = dn.DashboardNetworkConfig(bind_host="0.0.0.0", port=8421)
        with patch.object(
            dn.socket, "gethostname", return_value="workstation.corp.example"
        ):
            allowed = dn.build_allowed_hosts(
                cfg, "workstation.corp.example", ("192.168.1.10",)
            )
        self.assertIn("workstation.corp.example", allowed)
        self.assertIn("workstation", allowed)
        self.assertIn("192.168.1.10", allowed)

    def test_cookie_parser_handles_malformed_sibling_cookie(self) -> None:
        raw = "bad[name]=1; review_dashboard_session_8421=tok123; other=a=b"
        parsed = dn.parse_cookie_header(raw)
        self.assertEqual(parsed["review_dashboard_session_8421"], "tok123")
        self.assertEqual(parsed["other"], "a=b")

    def test_capability_url_303_sets_samesite_lax_port_scoped_cookie(self) -> None:
        guard = dn.RequestGuard(
            allowed_hosts=frozenset({"devbox.local"}),
            server_port=8421,
            review_token="secret-xyz",
            require_session_gate=True,
        )
        self.assertEqual(guard.cookie_name(), "review_dashboard_session_8421")

        # Unauthenticated GET / -> 403
        res_unauth = guard.check_page_request("/", "")
        self.assertEqual(res_unauth.status, 403)

        # Wrong ?token= -> 403
        res_wrong = guard.check_page_request("/?token=wrong", "")
        self.assertEqual(res_wrong.status, 403)

        # Valid ?token= -> 303 + HttpOnly; SameSite=Lax; Path=/ + Cache-Control: no-store
        res_ok = guard.check_page_request("/?token=secret-xyz", "")
        self.assertEqual(res_ok.status, 303)
        headers = dict(res_ok.headers)
        self.assertEqual(headers["Location"], "/")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("review_dashboard_session_8421=secret-xyz", headers["Set-Cookie"])
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Lax", headers["Set-Cookie"])
        self.assertNotIn("SameSite=Strict", headers["Set-Cookie"])

        # Follow-up GET / with cookie -> 200
        cookie_hdr = "bad[x]=1; review_dashboard_session_8421=secret-xyz"
        res_page = guard.check_page_request("/", cookie_hdr)
        self.assertEqual(res_page.status, 200)

        # API route requires both cookie and X-Review-Token; SSE requires cookie only
        self.assertIsNotNone(guard.check_api_request("secret-xyz", ""))
        self.assertIsNotNone(guard.check_api_request("", cookie_hdr))
        self.assertIsNone(guard.check_api_request("secret-xyz", cookie_hdr))
        self.assertIsNone(
            guard.check_api_request("", cookie_hdr, require_header_token=False)
        )


class TestBoundDashboardAndIO(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_bound_dashboard_writes_0600_url_file_and_cleans_up(self) -> None:
        url_file = self.tmp_path / "dashboard_url.txt"
        cfg = dn.DashboardNetworkConfig(bind_host="127.0.0.1", port=0)
        stderr_buf = io.StringIO()

        with dn.bind_dashboard_server(
            cfg,
            _DummyHandler,
            "tok-123",
            url_file=url_file,
            env={},
            stderr=stderr_buf,
        ) as bound:
            self.assertTrue(url_file.is_file())
            mode = stat.S_IMODE(url_file.stat().st_mode)
            self.assertEqual(mode, 0o600)
            self.assertEqual(
                url_file.read_text(encoding="utf-8").strip(), bound.primary_url
            )
            self.assertTrue(bound.primary_url.startswith("http://127.0.0.1:"))

        # Context manager exit without calling serve_until_shutdown() must not deadlock
        # and must unlink url_file.
        self.assertFalse(url_file.exists())

    def test_bound_dashboard_serve_until_shutdown_handles_sigterm(self) -> None:
        url_file = self.tmp_path / "sigterm_url.txt"
        cfg = dn.DashboardNetworkConfig(bind_host="127.0.0.1", port=0)
        with dn.bind_dashboard_server(
            cfg, _DummyHandler, "tok-sig", url_file=url_file, env={}
        ) as bound:
            timer = threading.Timer(0.1, lambda: os.kill(os.getpid(), signal.SIGTERM))
            timer.start()
            try:
                rc = bound.serve_until_shutdown(poll_interval=0.05)
            finally:
                timer.cancel()
            self.assertEqual(rc, 1)
        self.assertFalse(url_file.exists())

    def test_read_json_body_400_and_413(self) -> None:
        class _FakeHandler:
            def __init__(self, headers: dict[str, str], payload: bytes) -> None:
                self.headers = headers
                self.rfile = io.BytesIO(payload)

        body, err = dn.read_json_body(_FakeHandler({"Content-Length": "abc"}, b""))
        self.assertIsNone(body)
        self.assertEqual(err[0], 400)  # type: ignore[index]

        body, err = dn.read_json_body(_FakeHandler({"Content-Length": "-5"}, b""))
        self.assertIsNone(body)
        self.assertEqual(err[0], 400)  # type: ignore[index]

        body, err = dn.read_json_body(
            _FakeHandler({"Content-Length": "100"}, b"x" * 100), max_bytes=10
        )
        self.assertIsNone(body)
        self.assertEqual(err[0], 413)  # type: ignore[index]

        body, err = dn.read_json_body(
            _FakeHandler({"Content-Length": "2"}, b"\xff\xfe")
        )
        self.assertIsNone(body)
        self.assertEqual(err[0], 400)  # type: ignore[index]

        body, err = dn.read_json_body(
            _FakeHandler({"Content-Length": "9"}, b'{"a": 1}\n')
        )
        self.assertIsNone(err)
        self.assertEqual(body, '{"a": 1}\n')

    def test_atomic_write_json(self) -> None:
        target = self.tmp_path / "nested" / "decisions.json"
        dn.atomic_write_json(target, {"verdict": "APPROVE", "count": 2})
        self.assertTrue(target.is_file())
        self.assertEqual(
            json.loads(target.read_text(encoding="utf-8")),
            {"verdict": "APPROVE", "count": 2},
        )
        leftovers = [p for p in target.parent.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_parity_with_sibling_skill(self) -> None:
        ours = Path(__file__).resolve().parent / "dashboard_net.py"
        skill_dir = ours.parent.parent
        sibling_name = (
            "pr-feedback-handler" if skill_dir.name == "pr-review" else "pr-review"
        )
        sibling = skill_dir.parent / sibling_name / "scripts" / "dashboard_net.py"
        if not sibling.is_file():
            self.skipTest(f"Sibling skill module not present: {sibling}")
        self.assertEqual(
            ours.read_bytes(),
            sibling.read_bytes(),
            f"{ours} and {sibling} must remain byte-identical",
        )


if __name__ == "__main__":
    unittest.main()
