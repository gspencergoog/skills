"""Shared networking, configuration, and request-security helpers for review dashboards.

This module uses Python standard library modules only and is kept byte-identical
between `pr-review/scripts/dashboard_net.py` and
`pr-feedback-handler/scripts/dashboard_net.py` so each skill remains standalone.
"""

from __future__ import annotations

import argparse
import http.server
import ipaddress
import json
import os
import secrets
import signal
import socket
import sys
import tempfile
import threading
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TextIO

if TYPE_CHECKING:
    from typing import Self

DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 0
DEFAULT_ADVERTISE_MODE: Literal["hostname", "ip"] = "hostname"
MAX_BODY_BYTES = 10_485_760  # 10 MiB
SUPPORTED_CONFIG_VERSION = 1

_KNOWN_CONFIG_KEYS = frozenset(
    {
        "version",
        "host",
        "port",
        "advertise_host",
        "advertise_mode",
        "auth",
        "browser",
    }
)
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::"})
_REMOTE_ENV_KEYS = (
    "JETSKI_HUB",
    "JETSKI_REMOTE",
    "CLOUDTOP_ENVIRONMENT",
    "CODESPACES",
    "GITPOD_WORKSPACE_ID",
    "REMOTE_CONTAINERS",
    "DEVPOD",
)
_SSH_ENV_KEYS = ("SSH_CLIENT", "SSH_TTY", "SSH_CONNECTION")


class ConfigError(ValueError):
    """Raised when CLI, env, or config.json contains invalid network settings."""


@dataclass(frozen=True)
class DashboardNetworkConfig:
    """Resolved networking and security configuration for a dashboard server."""

    bind_host: str = DEFAULT_BIND_HOST
    port: int = DEFAULT_PORT
    advertise_host: str | None = None
    advertise_mode: Literal["hostname", "ip"] = DEFAULT_ADVERTISE_MODE
    require_auth: bool = True
    open_browser: bool | None = None
    config_source: Path | None = None


@dataclass(frozen=True)
class PageAuthResult:
    """Decision returned by RequestGuard for GET / and GET /index.html."""

    status: Literal[200, 303, 403]
    headers: tuple[tuple[str, str], ...] = ()
    error: str | None = None


def add_network_args(parser: argparse.ArgumentParser) -> None:
    """Register shared LAN binding, auth, and URL output flags on `parser`."""
    parser.add_argument(
        "--host",
        default=None,
        help="Address or hostname to bind (default: 127.0.0.1; env: REVIEW_DASHBOARD_HOST).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port to bind; 0 picks a random free port (env: REVIEW_DASHBOARD_PORT).",
    )
    parser.add_argument(
        "--advertise-host",
        default=None,
        help="Hostname or IP to advertise in the printed URL (env: REVIEW_DASHBOARD_ADVERTISE_HOST).",
    )
    parser.add_argument(
        "--advertise-mode",
        choices=("hostname", "ip"),
        default=None,
        help="Preferred auto-detected URL form for wildcard binds (env: REVIEW_DASHBOARD_ADVERTISE_MODE).",
    )
    parser.add_argument(
        "--auth",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Require capability-URL cookie auth on non-loopback binds (default: enabled; --no-auth disables).",
    )
    parser.add_argument(
        "--browser",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Open local browser automatically (--no-browser disables; default: auto).",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to dashboard JSON config file (env: REVIEW_DASHBOARD_CONFIG).",
    )
    parser.add_argument(
        "--url-file",
        default=None,
        help="Path to write the active dashboard URL (created mode 0600, deleted on exit).",
    )


def _strip_brackets(host: str) -> str:
    stripped = host.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        return stripped[1:-1]
    return stripped


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(_strip_brackets(host))
    except ValueError:
        return None


def _normalize_host_value(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        msg = f"{field_name} must be a non-empty string"
        raise ConfigError(msg)
    if any(ch.isspace() for ch in cleaned) or "://" in cleaned or "/" in cleaned:
        msg = f"{field_name} must be a bare hostname or IP without scheme, path, or whitespace: {value!r}"
        raise ConfigError(msg)
    ip_obj = _parse_ip(cleaned)
    if ip_obj is not None:
        return str(ip_obj)
    if ":" in cleaned or "[" in cleaned or "]" in cleaned:
        msg = f"{field_name} must not include a port or invalid brackets: {value!r}"
        raise ConfigError(msg)
    return cleaned


def _validate_port(value: object, source: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"Invalid port in {source}: expected integer 0..65535, got {value!r}"
        raise ConfigError(msg)
    if value < 0 or value > 65535:
        msg = f"Invalid port in {source}: {value} is outside 0..65535"
        raise ConfigError(msg)
    return value


def _parse_env_port(raw: str) -> int:
    try:
        port = int(raw.strip())
    except ValueError as exc:
        msg = f"Invalid REVIEW_DASHBOARD_PORT={raw!r}: expected integer 0..65535"
        raise ConfigError(msg) from exc
    return _validate_port(port, "REVIEW_DASHBOARD_PORT")


def _parse_env_bool(raw: str, name: str) -> bool:
    lowered = raw.strip().lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    msg = f"Invalid {name}={raw!r}: expected one of true/false/1/0/yes/no/on/off"
    raise ConfigError(msg)


def _validate_bool(value: object, field_name: str, source: str) -> bool:
    if not isinstance(value, bool):
        msg = f"Invalid {field_name} in {source}: expected boolean, got {value!r}"
        raise ConfigError(msg)
    return value


def _validate_advertise_mode(value: object, source: str) -> Literal["hostname", "ip"]:
    if value == "hostname":
        return "hostname"
    if value == "ip":
        return "ip"
    msg = f"Invalid advertise_mode in {source}: expected 'hostname' or 'ip', got {value!r}"
    raise ConfigError(msg)


def _default_config_path(env: Mapping[str, str]) -> Path:
    xdg = (env.get("XDG_CONFIG_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "review-dashboards" / "config.json"


def _load_config_file(
    explicit_path: str | None,
    env: Mapping[str, str],
    stderr: TextIO,
) -> tuple[dict[str, Any], Path | None]:
    env_path = (env.get("REVIEW_DASHBOARD_CONFIG") or "").strip() or None
    chosen_raw = explicit_path or env_path
    is_explicit = chosen_raw is not None
    path = Path(chosen_raw).expanduser() if chosen_raw else _default_config_path(env)

    if not path.exists():
        if is_explicit:
            msg = f"Config file not found: {path}"
            raise ConfigError(msg)
        return {}, None

    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, ValueError) as exc:
        msg = f"Failed to load config file {path}: {exc}"
        raise ConfigError(msg) from exc

    if not isinstance(data, dict):
        msg = f"Invalid config file {path}: top-level JSON value must be an object"
        raise ConfigError(msg)

    _validate_config_object(data, path, stderr)
    return data, path


def _validate_config_object(data: dict[str, Any], path: Path, stderr: TextIO) -> None:
    if "version" in data:
        ver = data["version"]
        if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
            msg = f"Invalid version in {path}: expected positive integer, got {ver!r}"
            raise ConfigError(msg)
        if ver > SUPPORTED_CONFIG_VERSION:
            msg = (
                f"Unsupported config version {ver} in {path} "
                f"(max supported: {SUPPORTED_CONFIG_VERSION})"
            )
            raise ConfigError(msg)

    unknown = sorted(set(data.keys()) - _KNOWN_CONFIG_KEYS)
    if unknown:
        print(
            f"Warning: ignoring unknown keys in {path}: {', '.join(unknown)}",
            file=stderr,
        )


def _resolve_host(
    args: argparse.Namespace,
    env: Mapping[str, str],
    cfg: Mapping[str, Any],
    cfg_label: str,
) -> str:
    cli_host = getattr(args, "host", None)
    if cli_host is not None:
        return _normalize_host_value(str(cli_host), "--host")
    env_host = (env.get("REVIEW_DASHBOARD_HOST") or "").strip()
    if env_host:
        return _normalize_host_value(env_host, "REVIEW_DASHBOARD_HOST")
    if "host" in cfg and cfg["host"] is not None:
        if not isinstance(cfg["host"], str):
            msg = f"Invalid host in {cfg_label}: expected string, got {cfg['host']!r}"
            raise ConfigError(msg)
        return _normalize_host_value(cfg["host"], f"{cfg_label}.host")
    return DEFAULT_BIND_HOST


def _resolve_port(
    args: argparse.Namespace,
    env: Mapping[str, str],
    cfg: Mapping[str, Any],
    cfg_label: str,
) -> int:
    cli_port = getattr(args, "port", None)
    if cli_port is not None:
        return _validate_port(cli_port, "--port")
    env_port = (env.get("REVIEW_DASHBOARD_PORT") or "").strip()
    if env_port:
        return _parse_env_port(env_port)
    if "port" in cfg and cfg["port"] is not None:
        return _validate_port(cfg["port"], f"{cfg_label}.port")
    return DEFAULT_PORT


def _resolve_advertise_host(
    args: argparse.Namespace,
    env: Mapping[str, str],
    cfg: Mapping[str, Any],
    cfg_label: str,
) -> str | None:
    cli_val = getattr(args, "advertise_host", None)
    if cli_val is not None:
        return _normalize_host_value(str(cli_val), "--advertise-host")
    env_val = (env.get("REVIEW_DASHBOARD_ADVERTISE_HOST") or "").strip()
    if env_val:
        return _normalize_host_value(env_val, "REVIEW_DASHBOARD_ADVERTISE_HOST")
    if "advertise_host" in cfg and cfg["advertise_host"] is not None:
        if not isinstance(cfg["advertise_host"], str):
            msg = (
                f"Invalid advertise_host in {cfg_label}: "
                f"expected string or null, got {cfg['advertise_host']!r}"
            )
            raise ConfigError(msg)
        return _normalize_host_value(
            cfg["advertise_host"], f"{cfg_label}.advertise_host"
        )
    return None


def _resolve_advertise_mode(
    args: argparse.Namespace,
    env: Mapping[str, str],
    cfg: Mapping[str, Any],
    cfg_label: str,
) -> Literal["hostname", "ip"]:
    cli_val = getattr(args, "advertise_mode", None)
    if cli_val is not None:
        return _validate_advertise_mode(cli_val, "--advertise-mode")
    env_val = (env.get("REVIEW_DASHBOARD_ADVERTISE_MODE") or "").strip().lower()
    if env_val:
        return _validate_advertise_mode(env_val, "REVIEW_DASHBOARD_ADVERTISE_MODE")
    if "advertise_mode" in cfg and cfg["advertise_mode"] is not None:
        return _validate_advertise_mode(
            cfg["advertise_mode"], f"{cfg_label}.advertise_mode"
        )
    return DEFAULT_ADVERTISE_MODE


def _resolve_bool_setting(
    cli_val: bool | None,
    env: Mapping[str, str],
    env_key: str,
    cfg: Mapping[str, Any],
    cfg_key: str,
    cfg_label: str,
    default: bool | None,
) -> bool | None:
    if cli_val is not None:
        return cli_val
    env_val = (env.get(env_key) or "").strip()
    if env_val:
        return _parse_env_bool(env_val, env_key)
    if cfg_key in cfg and cfg[cfg_key] is not None:
        return _validate_bool(cfg[cfg_key], cfg_key, cfg_label)
    return default


def resolve_network_config(
    args: argparse.Namespace,
    env: Mapping[str, str] | None = None,
    stderr: TextIO | None = None,
) -> DashboardNetworkConfig:
    """Resolve network configuration with precedence CLI > env > config > defaults."""
    resolved_env = os.environ if env is None else env
    err_stream = sys.stderr if stderr is None else stderr

    cfg, cfg_path = _load_config_file(
        getattr(args, "config", None), resolved_env, err_stream
    )
    cfg_label = str(cfg_path) if cfg_path is not None else "config.json"

    bind_host = _resolve_host(args, resolved_env, cfg, cfg_label)
    port = _resolve_port(args, resolved_env, cfg, cfg_label)
    advertise_host = _resolve_advertise_host(args, resolved_env, cfg, cfg_label)
    advertise_mode = _resolve_advertise_mode(args, resolved_env, cfg, cfg_label)
    require_auth = _resolve_bool_setting(
        getattr(args, "auth", None),
        resolved_env,
        "REVIEW_DASHBOARD_AUTH",
        cfg,
        "auth",
        cfg_label,
        True,
    )
    open_browser = _resolve_bool_setting(
        getattr(args, "browser", None),
        resolved_env,
        "REVIEW_DASHBOARD_BROWSER",
        cfg,
        "browser",
        cfg_label,
        None,
    )

    return DashboardNetworkConfig(
        bind_host=bind_host,
        port=port,
        advertise_host=advertise_host,
        advertise_mode=advertise_mode,
        require_auth=bool(require_auth),
        open_browser=open_browser,
        config_source=cfg_path,
    )


def is_loopback_host(host: str) -> bool:
    """Return True if `host` refers to localhost or a loopback IP address."""
    cleaned = _strip_brackets(host).lower()
    if cleaned in ("localhost", "127.0.0.1", "::1"):
        return True
    ip_obj = _parse_ip(cleaned)
    return ip_obj is not None and ip_obj.is_loopback


def is_remote_or_headless(
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> bool:
    """Return True when running over SSH, in a remote container, or without a display."""
    resolved_env = os.environ if env is None else env
    resolved_platform = sys.platform if platform is None else platform

    if any(k in resolved_env for k in _SSH_ENV_KEYS):
        return True
    if any(resolved_env.get(k) for k in _REMOTE_ENV_KEYS):
        return True
    if (
        resolved_platform.startswith("linux")
        and not resolved_env.get("DISPLAY")
        and not resolved_env.get("WAYLAND_DISPLAY")
    ):
        return True
    return resolved_env.get("CI") == "true" or resolved_env.get("HEADLESS") == "true"


def _probe_outbound_ip(family: socket.AddressFamily) -> str | None:
    target = ("2001:db8::1", 1) if family == socket.AF_INET6 else ("192.0.2.1", 1)
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.connect(target)
            addr = sock.getsockname()[0]
    except OSError:
        return None
    ip_obj = _parse_ip(addr)
    if ip_obj is None or ip_obj.is_loopback or ip_obj.is_unspecified:
        return None
    return str(ip_obj)


def _detect_local_hostname(platform: str | None = None) -> str | None:
    resolved_platform = sys.platform if platform is None else platform
    try:
        short_name = (socket.gethostname() or "").strip()
    except OSError:
        short_name = ""
    try:
        fqdn = (socket.getfqdn() or "").strip()
    except OSError:
        fqdn = ""

    if fqdn and fqdn.lower() != "localhost" and not fqdn.startswith("127."):
        return fqdn
    if short_name and short_name.lower() != "localhost":
        if resolved_platform == "darwin" and "." not in short_name:
            return f"{short_name}.local"
        return short_name
    return None


def _detect_wildcard_ip(
    bound_family: socket.AddressFamily,
    ipv6_only: bool,
) -> str | None:
    if bound_family == socket.AF_INET6:
        ipv6_addr = _probe_outbound_ip(socket.AF_INET6)
        if ipv6_addr is not None:
            return ipv6_addr
        if not ipv6_only:
            return _probe_outbound_ip(socket.AF_INET)
        return None
    return _probe_outbound_ip(socket.AF_INET)


def _dedupe_hosts(candidates: tuple[str | None, ...]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate:
            continue
        key = candidate.lower()
        if key not in seen:
            seen.add(key)
            ordered.append(candidate)
    return ordered


def _loopback_for_family(bound_family: socket.AddressFamily) -> str:
    return "::1" if bound_family == socket.AF_INET6 else "127.0.0.1"


def resolve_advertise_hosts(
    config: DashboardNetworkConfig,
    bound_family: socket.AddressFamily,
    ipv6_only: bool = False,
    stderr: TextIO | None = None,
    platform: str | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Determine `(primary_host, alternate_hosts)` matching the bound socket family."""
    err_stream = sys.stderr if stderr is None else stderr

    if is_loopback_host(config.bind_host):
        return _loopback_for_family(bound_family), ()

    if config.bind_host not in _WILDCARD_HOSTS:
        ordered = _dedupe_hosts((config.advertise_host, config.bind_host))
        return ordered[0], tuple(ordered[1:])

    lan_ip = _detect_wildcard_ip(bound_family, ipv6_only)
    hostname = _detect_local_hostname(platform)
    auto_pair = (
        (hostname, lan_ip)
        if config.advertise_mode == "hostname"
        else (lan_ip, hostname)
    )
    ordered = _dedupe_hosts((config.advertise_host, *auto_pair))

    if not ordered:
        fallback = _loopback_for_family(bound_family)
        print(
            f"Warning: could not detect a LAN IP or hostname; falling back to {fallback}.",
            file=err_stream,
        )
        return fallback, ()

    return ordered[0], tuple(ordered[1:])


def _format_url_host(host: str) -> str:
    ip_obj = _parse_ip(host)
    if isinstance(ip_obj, ipaddress.IPv6Address):
        return f"[{ip_obj}]"
    return _strip_brackets(host)


def build_dashboard_url(host: str, port: int, token: str | None = None) -> str:
    """Build an HTTP dashboard URL, bracketing IPv6 literals and appending ?token=."""
    base = f"http://{_format_url_host(host)}:{port}/"
    if token:
        return f"{base}?token={urllib.parse.quote(token, safe='')}"
    return base


def _local_host_aliases() -> list[str]:
    aliases: list[str] = []
    try:
        raw_name = (socket.gethostname() or "").strip()
    except OSError:
        raw_name = ""
    if raw_name:
        aliases.append(raw_name)
        short_name = raw_name.split(".", 1)[0]
        if short_name and short_name != raw_name:
            aliases.append(short_name)
    return aliases


def build_allowed_hosts(
    config: DashboardNetworkConfig,
    primary_host: str,
    alternates: tuple[str, ...],
) -> frozenset[str]:
    """Build the lowercase allowlist of acceptable Host and Origin hostnames."""
    hosts: set[str] = {"127.0.0.1", "localhost", "::1"}
    if not is_loopback_host(config.bind_host):
        candidates = [primary_host, *alternates, *_local_host_aliases()]
        if config.bind_host not in _WILDCARD_HOSTS:
            candidates.append(config.bind_host)
        if config.advertise_host:
            candidates.append(config.advertise_host)
        for item in candidates:
            normalized = _strip_brackets(item).lower()
            if normalized:
                hosts.add(normalized)
    return frozenset(hosts)


def parse_cookie_header(cookie_header: str) -> dict[str, str]:
    """Parse a raw Cookie header by splitting on ';' and '=' once per pair."""
    cookies: dict[str, str] = {}
    if not cookie_header:
        return cookies
    for segment in cookie_header.split(";"):
        if "=" not in segment:
            continue
        name, value = segment.split("=", 1)
        key = name.strip()
        if key:
            cookies[key] = value.strip()
    return cookies


def _parse_authority(
    raw_value: str,
    *,
    expect_scheme: bool,
) -> tuple[str, int | None] | None:
    text = raw_value.strip()
    if not text or any(ch.isspace() for ch in text):
        return None
    target = text if expect_scheme else f"http://{text}"
    try:
        parsed = urllib.parse.urlsplit(target)
        port = parsed.port
    except ValueError:
        return None
    if expect_scheme and parsed.scheme not in ("http", "https"):
        return None
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        return None
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return None
    return hostname, port


class RequestGuard:
    """Enforces Host, Origin, X-Review-Token, and capability-URL cookie checks."""

    def __init__(
        self,
        allowed_hosts: frozenset[str],
        server_port: int,
        review_token: str,
        require_session_gate: bool,
        stderr: TextIO | None = None,
    ) -> None:
        if not review_token:
            msg = "RequestGuard requires a non-empty review_token"
            raise ValueError(msg)
        self._lock = threading.Lock()
        self._allowed_hosts: set[str] = {
            _strip_brackets(h).lower() for h in allowed_hosts
        }
        self.server_port = server_port
        self.review_token = review_token
        self.require_session_gate = require_session_gate
        self._stderr = stderr

    @property
    def allowed_hosts(self) -> frozenset[str]:
        """Return a snapshot of currently allowed Host/Origin hostnames."""
        with self._lock:
            return frozenset(self._allowed_hosts)

    def cookie_name(self) -> str:
        """Return the port-scoped session cookie name."""
        return f"review_dashboard_session_{self.server_port}"

    def _log_rejection(self, message: str) -> None:
        stream = sys.stderr if self._stderr is None else self._stderr
        print(f"Warning: {message}", file=stream, flush=True)

    def _has_valid_query_token(self, path_with_query: str) -> bool:
        query = urllib.parse.urlsplit(path_with_query).query
        token_vals = urllib.parse.parse_qs(query, keep_blank_values=True).get(
            "token", []
        )
        return bool(token_vals) and secrets.compare_digest(
            token_vals[0], self.review_token
        )

    def _is_host_allowed(self, hostname: str) -> bool:
        with self._lock:
            return hostname in self._allowed_hosts

    def _bind_proxy_host(self, hostname: str) -> None:
        with self._lock:
            self._allowed_hosts.add(hostname)

    def validate_host_and_origin(
        self,
        host_header: str,
        origin_header: str,
        *,
        path_with_query: str = "",
    ) -> tuple[int, str] | None:
        """Return `(403, reason)` on invalid Host or Origin, or `None` when allowed."""
        parsed_host_name: str | None = None
        if host_header:
            parsed_host = _parse_authority(host_header, expect_scheme=False)
            if parsed_host is None:
                self._log_rejection(f"rejected malformed Host header {host_header!r}")
                return 403, "Forbidden Host header"
            parsed_host_name = parsed_host[0]
            if (
                self.require_session_gate
                and path_with_query
                and self._has_valid_query_token(path_with_query)
            ):
                self._bind_proxy_host(parsed_host_name)
            if not self._is_host_allowed(parsed_host_name):
                self._log_rejection(
                    f"rejected Host header {host_header!r} "
                    f"(allowed: {sorted(self.allowed_hosts)})"
                )
                return 403, "Forbidden Host header"

        if origin_header:
            parsed_origin = _parse_authority(origin_header, expect_scheme=True)
            if (
                parsed_origin is None
                or not self._is_host_allowed(parsed_origin[0])
                or (
                    parsed_host_name is not None
                    and parsed_origin[0] != parsed_host_name
                )
            ):
                self._log_rejection(f"rejected Origin header {origin_header!r}")
                return 403, "Cross-origin request rejected"

        return None

    def _has_valid_cookie(self, cookie_header: str) -> bool:
        cookie_val = parse_cookie_header(cookie_header).get(self.cookie_name(), "")
        return bool(cookie_val) and secrets.compare_digest(
            cookie_val, self.review_token
        )

    def check_page_request(
        self, path_with_query: str, cookie_header: str
    ) -> PageAuthResult:
        """Validate GET / or GET /index.html and return headers owned by the guard."""
        no_store = (("Cache-Control", "no-store"),)
        if not self.require_session_gate:
            return PageAuthResult(status=200, headers=no_store)

        query = urllib.parse.urlsplit(path_with_query).query
        token_vals = urllib.parse.parse_qs(query, keep_blank_values=True).get(
            "token", []
        )
        if token_vals:
            provided = token_vals[0]
            if secrets.compare_digest(provided, self.review_token):
                cookie = (
                    f"{self.cookie_name()}={self.review_token}; "
                    "HttpOnly; SameSite=Lax; Path=/"
                )
                return PageAuthResult(
                    status=303,
                    headers=(
                        ("Location", "/"),
                        ("Set-Cookie", cookie),
                        ("Cache-Control", "no-store"),
                    ),
                )
            return PageAuthResult(
                status=403,
                headers=no_store,
                error="Invalid authentication token",
            )

        if self._has_valid_cookie(cookie_header):
            return PageAuthResult(status=200, headers=no_store)

        return PageAuthResult(
            status=403,
            headers=no_store,
            error="Authentication required; open the one-click dashboard URL with ?token=",
        )

    def check_api_request(
        self,
        token_header: str,
        cookie_header: str,
        require_header_token: bool = True,
    ) -> tuple[int, str] | None:
        """Validate session cookie (when gated) and X-Review-Token on API/SSE routes."""
        if self.require_session_gate and not self._has_valid_cookie(cookie_header):
            return 403, "Missing or invalid session cookie"
        if require_header_token and (
            not token_header
            or not secrets.compare_digest(token_header, self.review_token)
        ):
            return 403, "Missing or invalid X-Review-Token"
        return None


def _resolve_socket_family(bind_host: str, port: int) -> socket.AddressFamily:
    ip_obj = _parse_ip(bind_host)
    if isinstance(ip_obj, ipaddress.IPv6Address):
        return socket.AF_INET6
    if isinstance(ip_obj, ipaddress.IPv4Address) or bind_host == "":
        return socket.AF_INET
    infos = socket.getaddrinfo(bind_host, port, type=socket.SOCK_STREAM)
    if not infos:
        msg = f"Could not resolve bind host: {bind_host}"
        raise OSError(msg)
    return socket.AddressFamily(infos[0][0])


class DashboardHTTPServer(http.server.ThreadingHTTPServer):
    """ThreadingHTTPServer with IPv6 support and server-owned synchronization state."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, bind_host: str, port: int, handler_cls: type) -> None:
        normalized_bind = _strip_brackets(bind_host)
        family = _resolve_socket_family(normalized_bind, port)
        self.address_family = family
        self.bound_family = family
        self.request_guard: RequestGuard | None = None
        self.state_lock = threading.Lock()
        self.shutdown_event = threading.Event()
        self.exit_status = 0
        super().__init__((normalized_bind, port), handler_cls)
        self.ipv6_only = self._detect_ipv6_only()

    def _detect_ipv6_only(self) -> bool:
        if self.bound_family != socket.AF_INET6 or not hasattr(socket, "IPV6_V6ONLY"):
            return False
        try:
            return bool(self.socket.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY))
        except OSError:
            return True


def _write_secure_url_file(path: Path, url: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o600)
    try:
        os.chmod(str(path), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(url + "\n")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


@dataclass
class BoundDashboard:
    """Running dashboard handle owning server lifecycle and secure URL-file cleanup."""

    server: DashboardHTTPServer
    config: DashboardNetworkConfig
    primary_url: str
    alternate_urls: tuple[str, ...]
    url_file: Path | None
    should_open_browser: bool
    _serving_thread: threading.Thread | None = field(
        default=None, init=False, repr=False
    )
    _closed: bool = field(default=False, init=False, repr=False)

    def serve_until_shutdown(self, poll_interval: float = 0.5) -> int:
        """Serve HTTP requests in a daemon thread until shutdown_event, SIGINT, or SIGTERM."""
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._serving_thread = thread
        thread.start()

        prev_sigterm = None
        installed_sigterm = False
        if threading.current_thread() is threading.main_thread() and hasattr(
            signal, "SIGTERM"
        ):

            def _handle_sigterm(_signum: int, _frame: object) -> None:
                with self.server.state_lock:
                    if not self.server.shutdown_event.is_set():
                        self.server.exit_status = 1
                        self.server.shutdown_event.set()

            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
            installed_sigterm = True

        try:
            while not self.server.shutdown_event.wait(timeout=poll_interval):
                pass
        except KeyboardInterrupt:
            with self.server.state_lock:
                self.server.exit_status = 1
                self.server.shutdown_event.set()
        finally:
            if installed_sigterm:
                signal.signal(signal.SIGTERM, prev_sigterm)

        return self.server.exit_status

    def close(self) -> None:
        """Shut down the server (only if started), close its socket, and unlink url_file."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._serving_thread is not None:
                self.server.shutdown()
                self._serving_thread.join(timeout=2.0)
            self.server.server_close()
        finally:
            if self.url_file is not None:
                try:
                    self.url_file.unlink(missing_ok=True)
                except OSError:
                    pass

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def bind_dashboard_server(
    config: DashboardNetworkConfig,
    handler_cls: type,
    review_token: str,
    *,
    url_file: Path | None = None,
    env: Mapping[str, str] | None = None,
    stderr: TextIO | None = None,
    platform: str | None = None,
) -> BoundDashboard:
    """Bind `DashboardHTTPServer`, configure `RequestGuard`, and emit warnings/url_file."""
    err_stream = sys.stderr if stderr is None else stderr

    if config.config_source is not None:
        print(f"Loaded network config from: {config.config_source}", file=err_stream)

    server = DashboardHTTPServer(config.bind_host, config.port, handler_cls)
    try:
        actual_port = server.server_port
        primary_host, alternates = resolve_advertise_hosts(
            config,
            server.bound_family,
            ipv6_only=server.ipv6_only,
            stderr=err_stream,
            platform=platform,
        )
        loopback = is_loopback_host(config.bind_host)
        require_session_gate = (not loopback) and config.require_auth

        allowed_hosts = build_allowed_hosts(config, primary_host, alternates)
        server.request_guard = RequestGuard(
            allowed_hosts=allowed_hosts,
            server_port=actual_port,
            review_token=review_token,
            require_session_gate=require_session_gate,
            stderr=err_stream,
        )

        if not loopback and not config.require_auth:
            print(
                f"Warning: serving unauthenticated over non-loopback address "
                f"{config.bind_host}:{actual_port}; any host on the network can "
                "view diffs and submit decisions.",
                file=err_stream,
            )

        url_token = review_token if require_session_gate else None
        primary_url = build_dashboard_url(primary_host, actual_port, token=url_token)
        alternate_urls = tuple(
            build_dashboard_url(alt, actual_port, token=url_token) for alt in alternates
        )

        if url_file is not None:
            _write_secure_url_file(url_file, primary_url)

        if config.open_browser is not None:
            should_open = config.open_browser
        else:
            should_open = loopback and not is_remote_or_headless(
                env=env, platform=platform
            )

        return BoundDashboard(
            server=server,
            config=config,
            primary_url=primary_url,
            alternate_urls=alternate_urls,
            url_file=url_file,
            should_open_browser=should_open,
        )
    except BaseException:
        server.server_close()
        raise


def read_json_body(
    handler: http.server.BaseHTTPRequestHandler,
    max_bytes: int = MAX_BODY_BYTES,
) -> tuple[str | None, tuple[int, str] | None]:
    """Read and UTF-8 decode a bounded POST request body, returning `(body, error)`."""
    raw_len = handler.headers.get("Content-Length", "0")
    try:
        content_length = int(raw_len)
    except (TypeError, ValueError):
        return None, (400, "Invalid Content-Length header")
    if content_length < 0:
        return None, (400, "Negative Content-Length header")
    if content_length > max_bytes:
        return None, (413, f"Request body exceeds {max_bytes} byte limit")
    if content_length == 0:
        return "", None
    raw_bytes = handler.rfile.read(content_length)
    try:
        return raw_bytes.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, (400, "Request body is not valid UTF-8")


def atomic_write_json(path: Path, data: object) -> None:
    """Atomically write JSON to `path` via a temp file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
