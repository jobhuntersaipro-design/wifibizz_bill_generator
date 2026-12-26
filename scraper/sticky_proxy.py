"""
sticky_proxy.py - Shared Malaysian sticky-session residential proxy helpers.

Holds config parsing, session-id rendering, Playwright / requests proxy
builders, MY outbound-IP checks, error classification, secret redaction,
and atomic locked JSON state files.

Never logs or persists proxy passwords.
"""

from __future__ import annotations

import json
import os
import random
import re
import secrets
import tempfile
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import requests

CONNECT_TIMEOUT_SECONDS = 10.0
REQUEST_TIMEOUT_SECONDS = 30.0
REQUEST_TIMEOUT_MS = int(REQUEST_TIMEOUT_SECONDS * 1000)

# Public IP-country endpoints queried through the proxy during health checks.
IP_CHECK_ENDPOINTS = (
    "https://ipapi.co/json/",
    "https://ipinfo.io/json",
    "http://ip-api.com/json/?fields=status,countryCode,query,isp",
)

PROXY_NETWORK_ERROR_RE = re.compile(
    r"err_proxy|err_tunnel|err_timed_out|err_connection|err_network|err_name_not_resolved|"
    r"timeout|timed out|proxyerror|connectionerror|econnreset|econnrefused|epipe|"
    r"\b407\b|chrome-error://|chromewebdata",
    re.I,
)


class ProxyHealthError(RuntimeError):
    """Outbound proxy IP check failed or did not resolve to the expected country."""


def parse_bool(raw: str | None, default: bool = False, *, name: str = "value") -> bool:
    if raw is None or not str(raw).strip():
        return default
    val = str(raw).strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean value for {name}: {raw!r}")


def parse_jitter_ms(
    raw: str | None,
    default: tuple[int, int] = (3000, 8000),
    *,
    name: str = "JITTER_MS",
) -> tuple[int, int]:
    if raw is None or not str(raw).strip():
        return default
    text = str(raw).strip()
    if "-" in text:
        parts = [p.strip() for p in text.split("-", 1)]
        lo, hi = int(parts[0]), int(parts[1])
    else:
        lo = hi = int(text)
    if lo < 0 or hi < lo:
        raise ValueError(f"Invalid {name} range: {raw!r}")
    return (lo, hi)


def generate_session_id() -> str:
    """12-character hex sticky-session id (SOAX / residential providers)."""
    return secrets.token_hex(6)


def mask_session_id(session_id: str | None) -> str:
    if not session_id:
        return "none"
    if len(session_id) <= 6:
        return "***"
    return f"{session_id[:4]}...{session_id[-2:]}"


def redact_secrets(text: str, secret_values: list[str | None]) -> str:
    out = text or ""
    for val in secret_values:
        if not val:
            continue
        for variant in {val, quote(val, safe="")}:
            if variant:
                out = out.replace(variant, "[REDACTED]")
    return out


def env_first(src: dict[str, str], *keys: str) -> str:
    """Return the first non-empty env value among keys (override, then fallback)."""
    for key in keys:
        raw = src.get(key)
        if raw is None:
            continue
        if str(raw).strip():
            return str(raw).strip()
    return ""


def env_password(src: dict[str, str], *keys: str) -> str:
    """Like env_first, but passwords keep internal spaces."""
    for key in keys:
        raw = src.get(key)
        if raw:
            return raw
    return ""


def render_username(username_template: str, session_id: str) -> str:
    if "{session_id}" in username_template:
        return username_template.format(session_id=session_id)
    return username_template


def playwright_proxy_dict(
    host: str,
    port: int,
    username: str,
    password: str,
) -> dict[str, str]:
    return {
        "server": f"http://{host}:{port}",
        "username": username,
        "password": password,
    }


def requests_proxies_dict(
    host: str,
    port: int,
    username: str,
    password: str,
) -> dict[str, str]:
    user = quote(username, safe="")
    pw = quote(password, safe="")
    proxy_url = f"http://{user}:{pw}@{host}:{port}"
    return {"http": proxy_url, "https": proxy_url}


def sample_jitter_seconds(
    jitter_min_ms: int,
    jitter_max_ms: int,
    rng: random.Random | None = None,
) -> float:
    if jitter_max_ms <= 0:
        return 0.0
    gen = rng or random
    return gen.uniform(jitter_min_ms, jitter_max_ms) / 1000.0


def is_proxy_or_network_error(exc: BaseException) -> bool:
    name = exc.__class__.__name__.lower()
    msg = str(exc)
    if "timeout" in name or "proxy" in name or "connection" in name:
        return True
    return bool(PROXY_NETWORK_ERROR_RE.search(msg))


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON via temp file + os.replace, holding an exclusive lock."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        with open(lock_path, "a+", encoding="utf-8") as lock_fh:
            _flock_exclusive(lock_fh)
            try:
                os.replace(tmp_path, path)
            finally:
                _flock_unlock(lock_fh)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_json_locked(path: Path) -> dict[str, Any] | None:
    path = Path(path)
    if not path.exists():
        return None
    lock_path = path.with_name(path.name + ".lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lock_fh:
            _flock_exclusive(lock_fh)
            try:
                if not path.exists():
                    return None
                return json.loads(path.read_text(encoding="utf-8"))
            finally:
                _flock_unlock(lock_fh)
    except Exception:
        return None


def with_state_lock(path: Path):
    """Exclusive lock for a read-modify-write on one sticky-state file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    return _StateLock(lock_path)


class _StateLock:
    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._fh = None

    def __enter__(self):
        self._fh = open(self.lock_path, "a+", encoding="utf-8")
        _flock_exclusive(self._fh)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._fh is not None:
            try:
                _flock_unlock(self._fh)
            finally:
                self._fh.close()
                self._fh = None
        return False


def _flock_exclusive(fh) -> None:
    try:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    except (ImportError, OSError, AttributeError):
        pass


def _flock_unlock(fh) -> None:
    try:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except (ImportError, OSError, AttributeError):
        pass


def verify_outbound_ip_country(
    *,
    enabled: bool,
    requests_proxies: dict[str, str] | None,
    password: str = "",
    session_id: str | None = None,
    expected_country: str = "MY",
    connect_timeout_s: float = CONNECT_TIMEOUT_SECONDS,
    request_timeout_s: float = REQUEST_TIMEOUT_SECONDS,
    http_get: Callable[..., Any] | None = None,
    health_error_cls: type[Exception] = ProxyHealthError,
) -> dict[str, Any]:
    """Verify outbound IP resolves to expected_country (MY) when proxy is on."""
    if not enabled:
        return {
            "ok": True,
            "proxy_enabled": False,
            "skipped": True,
            "country": None,
            "ip": None,
        }

    sid = session_id or generate_session_id()
    getter = http_get or requests.get
    timeout = (connect_timeout_s, request_timeout_s)
    last_err: str | None = None

    for endpoint in IP_CHECK_ENDPOINTS:
        try:
            resp = getter(endpoint, proxies=requests_proxies, timeout=timeout)
            if resp.status_code != 200:
                last_err = f"{endpoint} returned HTTP {resp.status_code}"
                continue
            data = resp.json()
            country = (
                data.get("country_code")
                or data.get("countryCode")
                or data.get("country")
                or ""
            ).strip().upper()
            ip = (data.get("ip") or data.get("query") or "").strip()
            isp = (data.get("org") or data.get("isp") or "").strip()
            if not country:
                last_err = f"{endpoint} returned no country field"
                continue
            ok = country == expected_country.upper()
            result = {
                "ok": ok,
                "proxy_enabled": True,
                "skipped": False,
                "country": country,
                "ip": ip,
                "isp": isp,
                "session_id_masked": mask_session_id(sid),
                "endpoint": endpoint,
            }
            if not ok:
                raise health_error_cls(
                    f"Outbound proxy IP country is {country!r} "
                    f"(expected {expected_country!r}, ip={ip})"
                )
            return result
        except health_error_cls:
            raise
        except Exception as exc:
            last_err = redact_secrets(str(exc), [password])

    raise health_error_cls(
        f"Could not verify outbound proxy IP country via any check endpoint: {last_err}"
    )
