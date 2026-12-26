"""
unifi_proxy.py - Malaysian sticky-session residential proxy for the Unifi
dealer portal (dealer.unifi.com.my).

Follows the SOAX sticky pattern used by unifi-scraper: UNIFI_PROXY_* env
vars, optional HSBA_PROXY_* fallback, fail-closed when enabled, and no
silent fallback to the droplet Singapore IP.

Sticky state is per dealer (BizzFlow user_key, else staff_code). Send OTP
and later portal launches for that dealer reuse the same Malaysian IP
while the sticky lifetime is valid.

Only Playwright browser traffic to the dealer portal uses this proxy.
Gmail OTP readers and /health/browser stay on the droplet connection.

Never logs or persists proxy passwords.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from sticky_proxy import (
    CONNECT_TIMEOUT_SECONDS,
    REQUEST_TIMEOUT_SECONDS,
    ProxyHealthError,
    env_first,
    env_password,
    generate_session_id,
    is_proxy_or_network_error,
    mask_session_id,
    parse_bool,
    playwright_proxy_dict,
    read_json_locked,
    redact_secrets,
    render_username,
    requests_proxies_dict,
    verify_outbound_ip_country as _verify_outbound_ip_country,
    with_state_lock,
)

DEFAULT_LIFETIME_MINUTES = 20
DEFAULT_STATE_DIR = Path("sessions/unifi_proxy")
SHARED_DEALER_KEY = "shared"

WAF_BLOCK_RE = re.compile(
    r"access denied|error\s*16|blocked by our security service|incident id|"
    r"incapsula|imperva|_incapsula_resource|request unsuccessful|"
    r"the requested url was rejected|attention required|"
    r"cf-browser-verification",
    re.I,
)

ANTI_BOT_RE = re.compile(r"no-devtool|disable-devtool", re.I)

HTTP_BLOCK_STATUSES = frozenset({403, 405, 407, 429})

PROXY_TIMEOUT_TEXT_RE = re.compile(
    r"err_proxy|err_tunnel|err_timed_out|net::err_|timed?\s*out|timeout",
    re.I,
)

USER_BLOCK_MESSAGE = (
    "TM blocked the dealer portal connection. "
    "Wait a minute, then click Send OTP again."
)
USER_PROXY_CONFIG_MESSAGE = (
    "The Malaysian proxy is enabled but is not configured. Contact support."
)
USER_PROXY_SETUP_MESSAGE = (
    "The Malaysian proxy could not start. Contact support."
)
USER_LOGIN_PAGE_MESSAGE = (
    "Could not open the Unifi dealer login page. Try Send OTP again."
)

_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9_-]")
_verified_sessions: set[str] = set()


class UnifiRetryableBlockError(RuntimeError):
    """Retryable WAF/block, HTTP 403/405/407/429, or proxy/network drop."""

    def __init__(self, reason: str, message: str, http_status: int | None = None):
        self.reason = reason
        self.http_status = http_status
        super().__init__(message)


class UnifiProxyHealthError(ProxyHealthError):
    """Outbound proxy IP check failed or did not resolve to MY."""


class UnifiProxyConfigError(ValueError):
    """UNIFI_PROXY_ENABLED=true but required proxy settings are missing."""


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    return parse_bool(raw, default=default, name="UNIFI_PROXY_ENABLED")


def safe_dealer_key(dealer_key: str | None) -> str:
    """Filesystem-safe sticky-state key. Empty input uses the shared default."""
    raw = str(dealer_key or "").strip() or SHARED_DEALER_KEY
    cleaned = _SAFE_KEY_RE.sub("_", raw)[:64]
    return cleaned or SHARED_DEALER_KEY


def dealer_key_from_session_path(session_path: str | None) -> str:
    """Read the BizzFlow user key from sessions/dealer_<key>.json."""
    if not session_path:
        return SHARED_DEALER_KEY
    stem = Path(session_path).stem
    if stem.startswith("dealer_"):
        return safe_dealer_key(stem[len("dealer_"):])
    return safe_dealer_key(stem)


def resolve_state_dir(src: dict[str, str] | None = None) -> Path:
    env = dict(os.environ if src is None else src)
    dir_raw = (env.get("UNIFI_PROXY_STATE_DIR") or "").strip()
    if dir_raw:
        return Path(dir_raw)
    file_raw = (env.get("UNIFI_PROXY_STATE_FILE") or "").strip()
    if file_raw:
        path = Path(file_raw)
        if path.suffix.lower() == ".json":
            return path.parent if str(path.parent) not in ("", ".") else DEFAULT_STATE_DIR
        return path
    return DEFAULT_STATE_DIR


@dataclass(frozen=True)
class UnifiProxyConfig:
    enabled: bool = False
    host: str = ""
    port: int = 0
    username_template: str = ""
    password: str = field(default="", repr=False)
    state_dir: Path = DEFAULT_STATE_DIR
    lifetime_minutes: int = DEFAULT_LIFETIME_MINUTES
    connect_timeout_s: float = CONNECT_TIMEOUT_SECONDS
    request_timeout_s: float = REQUEST_TIMEOUT_SECONDS
    used_hsba_fallback: bool = False

    @property
    def lifetime_seconds(self) -> float:
        return float(self.lifetime_minutes) * 60.0

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "UnifiProxyConfig":
        src = dict(os.environ if env is None else env)
        enabled = _parse_bool(src.get("UNIFI_PROXY_ENABLED"), default=False)

        unifi_host = (src.get("UNIFI_PROXY_HOST") or "").strip()
        unifi_port = (src.get("UNIFI_PROXY_PORT") or "").strip()
        unifi_template = (src.get("UNIFI_PROXY_USERNAME_TEMPLATE") or "").strip()
        unifi_password = src.get("UNIFI_PROXY_PASSWORD") or ""

        host = env_first(src, "UNIFI_PROXY_HOST", "HSBA_PROXY_HOST")
        port_raw = env_first(src, "UNIFI_PROXY_PORT", "HSBA_PROXY_PORT")
        username_template = env_first(
            src, "UNIFI_PROXY_USERNAME_TEMPLATE", "HSBA_PROXY_USERNAME_TEMPLATE"
        )
        password = env_password(src, "UNIFI_PROXY_PASSWORD", "HSBA_PROXY_PASSWORD")
        used_fallback = bool(
            enabled
            and (
                (not unifi_host and host)
                or (not unifi_port and port_raw)
                or (not unifi_template and username_template)
                or (not unifi_password and password)
            )
        )

        try:
            port = int(port_raw) if port_raw else 0
        except ValueError as exc:
            raise UnifiProxyConfigError(
                "UNIFI_PROXY_PORT (or HSBA_PROXY_PORT) must be an integer. "
                "Refusing to fall back to the droplet's direct IP."
            ) from exc

        lifetime_raw = (src.get("UNIFI_PROXY_LIFETIME_MINUTES") or "").strip()
        try:
            lifetime = int(lifetime_raw) if lifetime_raw else DEFAULT_LIFETIME_MINUTES
        except ValueError as exc:
            raise UnifiProxyConfigError(
                "UNIFI_PROXY_LIFETIME_MINUTES must be an integer >= 1"
            ) from exc
        if lifetime < 1:
            raise ValueError("UNIFI_PROXY_LIFETIME_MINUTES must be >= 1")

        if enabled:
            missing = []
            if not host:
                missing.append("UNIFI_PROXY_HOST (or HSBA_PROXY_HOST)")
            if not (1 <= port <= 65535):
                missing.append("UNIFI_PROXY_PORT (or HSBA_PROXY_PORT)")
            if not username_template:
                missing.append(
                    "UNIFI_PROXY_USERNAME_TEMPLATE (or HSBA_PROXY_USERNAME_TEMPLATE)"
                )
            if not password:
                missing.append("UNIFI_PROXY_PASSWORD (or HSBA_PROXY_PASSWORD)")
            if missing:
                raise UnifiProxyConfigError(
                    "UNIFI_PROXY_ENABLED=true requires: "
                    + ", ".join(missing)
                    + ". Refusing to fall back to the droplet's direct IP."
                )

        return cls(
            enabled=enabled,
            host=host,
            port=port,
            username_template=username_template,
            password=password,
            state_dir=resolve_state_dir(src),
            lifetime_minutes=lifetime,
            used_hsba_fallback=used_fallback,
        )

    def render_username(self, session_id: str) -> str:
        return render_username(self.username_template, session_id)

    def playwright_proxy(self, session_id: str) -> dict[str, str] | None:
        if not self.enabled:
            return None
        if not session_id:
            raise UnifiProxyConfigError(
                "UNIFI_PROXY_ENABLED=true but sticky session_id is empty; "
                "refusing to launch Chromium on the direct droplet IP."
            )
        return playwright_proxy_dict(
            self.host, self.port, self.render_username(session_id), self.password
        )

    def requests_proxies(self, session_id: str) -> dict[str, str] | None:
        if not self.enabled:
            return None
        return requests_proxies_dict(
            self.host, self.port, self.render_username(session_id), self.password
        )

    def secret_values(self) -> list[str | None]:
        return [
            self.password,
            os.environ.get("UNIFI_PROXY_PASSWORD"),
            os.environ.get("HSBA_PROXY_PASSWORD"),
        ]


def redact_unifi(text: str, config: UnifiProxyConfig | None = None) -> str:
    secrets: list[str | None] = []
    if config is not None:
        secrets.extend(config.secret_values())
    else:
        secrets.extend(
            [
                os.environ.get("UNIFI_PROXY_PASSWORD"),
                os.environ.get("HSBA_PROXY_PASSWORD"),
            ]
        )
    return redact_secrets(text, secrets)


def classify_dealer_signal(
    text: str = "",
    url: str = "",
    http_status: int | None = None,
    exc: BaseException | None = None,
) -> UnifiRetryableBlockError | None:
    """Return a retryable block if the page, status, URL, or error is a WAF signal."""
    haystack = " ".join(part for part in (text, url, str(exc) if exc else "") if part)
    status = http_status

    if status == 407 or (exc is not None and re.search(r"\b407\b", str(exc))):
        return UnifiRetryableBlockError(
            "http_407",
            f"Proxy authentication failed (HTTP 407): {haystack[:300]}",
            http_status=407,
        )
    if status in HTTP_BLOCK_STATUSES:
        return UnifiRetryableBlockError(
            f"http_{status}",
            f"Dealer portal returned HTTP {status}: {haystack[:300]}",
            http_status=status,
        )

    url_l = (url or "").lower()
    if "chrome-error://" in url_l or "chromewebdata" in url_l:
        return UnifiRetryableBlockError(
            "chrome_error",
            f"Browser landed on a chrome-error page ({url})",
        )
    if ANTI_BOT_RE.search(url or "") or ANTI_BOT_RE.search(text or ""):
        return UnifiRetryableBlockError(
            "no_devtool",
            f"Anti-bot / no-devtool redirect ({url or haystack[:200]})",
        )
    if WAF_BLOCK_RE.search(haystack):
        reason = "waf_or_block"
        if re.search(r"error\s*16", haystack, re.I):
            reason = "imperva_error_16"
        return UnifiRetryableBlockError(reason, haystack[:400] or "WAF/block page")

    if exc is not None and is_proxy_or_network_error(exc):
        return UnifiRetryableBlockError("proxy_or_network_error", str(exc))
    if PROXY_TIMEOUT_TEXT_RE.search(haystack) and WAF_BLOCK_RE.search(haystack):
        return UnifiRetryableBlockError("proxy_or_network_error", haystack[:300])
    return None


def user_facing_error(exc: BaseException) -> str:
    """Plain Order Entry text. Never leak a Playwright locator timeout."""
    if isinstance(exc, UnifiProxyConfigError):
        return USER_PROXY_CONFIG_MESSAGE
    if isinstance(exc, UnifiProxyHealthError):
        return USER_PROXY_SETUP_MESSAGE
    if isinstance(exc, UnifiRetryableBlockError):
        return USER_BLOCK_MESSAGE
    text = str(exc) or ""
    low = text.lower()
    if "login-form_staffcode" in low or "wait_for_selector" in low:
        return USER_LOGIN_PAGE_MESSAGE
    if classify_dealer_signal(text=text, exc=exc) is not None:
        return USER_BLOCK_MESSAGE
    if isinstance(exc, (UnifiProxyConfigError, ValueError)) and "unifi_proxy" in low:
        return USER_PROXY_CONFIG_MESSAGE
    return redact_unifi(text) if text else USER_LOGIN_PAGE_MESSAGE


class DealerStickyStore:
    """Per-dealer sticky session_id files with locked read-modify-write."""

    def __init__(
        self,
        config: UnifiProxyConfig,
        state_dir: Path | None = None,
        id_factory: Callable[[], str] = generate_session_id,
        now_fn: Callable[[], float] = time.time,
    ):
        self.config = config
        self.state_dir = Path(state_dir) if state_dir is not None else Path(config.state_dir)
        self._id_factory = id_factory
        self._now = now_fn

    def state_path(self, dealer_key: str | None) -> Path:
        return self.state_dir / f"{safe_dealer_key(dealer_key)}.json"

    def _read_unlocked(self, path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _write_unlocked(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def prepare_session(self, dealer_key: str | None) -> tuple[str, bool, str | None]:
        if not self.config.enabled:
            return ("", False, None)
        path = self.state_path(dealer_key)
        with with_state_lock(path):
            data = self._read_unlocked(path)
            session_id = str(data.get("session_id") or "")
            started_at = float(data.get("started_at") or 0.0)
            now = self._now()
            if session_id and started_at and (now - started_at) < self.config.lifetime_seconds:
                return (session_id, False, None)
            reason = "ttl_elapsed" if session_id else None
            new_id = self._id_factory()
            while session_id and new_id == session_id:
                new_id = self._id_factory()
            self._write_unlocked(
                path,
                {
                    "session_id": new_id,
                    "started_at": now,
                    "dealer_key": safe_dealer_key(dealer_key),
                    "last_rotate_reason": reason,
                },
            )
            return (new_id, bool(reason), reason)

    def rotate(self, dealer_key: str | None, reason: str) -> str:
        path = self.state_path(dealer_key)
        with with_state_lock(path):
            data = self._read_unlocked(path)
            old_id = str(data.get("session_id") or "")
            new_id = self._id_factory()
            while old_id and new_id == old_id:
                new_id = self._id_factory()
            self._write_unlocked(
                path,
                {
                    "session_id": new_id,
                    "started_at": self._now(),
                    "dealer_key": safe_dealer_key(dealer_key),
                    "last_rotate_reason": reason,
                },
            )
            return new_id

    def current_session_id(self, dealer_key: str | None) -> str:
        data = read_json_locked(self.state_path(dealer_key)) or {}
        return str(data.get("session_id") or "")


def verify_outbound_ip_country(
    config: UnifiProxyConfig,
    session_id: str | None = None,
    expected_country: str = "MY",
    http_get: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    sid = session_id or generate_session_id()
    proxies = config.requests_proxies(sid) if config.enabled else None
    return _verify_outbound_ip_country(
        enabled=config.enabled,
        requests_proxies=proxies,
        password=config.password,
        session_id=sid,
        expected_country=expected_country,
        connect_timeout_s=config.connect_timeout_s,
        request_timeout_s=config.request_timeout_s,
        http_get=http_get,
        health_error_cls=UnifiProxyHealthError,
    )


def require_playwright_proxy(config: UnifiProxyConfig, session_id: str) -> dict[str, str] | None:
    """Fail closed: enabled proxy must produce a Playwright dict, never None."""
    proxy = config.playwright_proxy(session_id)
    if config.enabled and not proxy:
        raise UnifiProxyConfigError(
            "UNIFI_PROXY_ENABLED=true but Playwright proxy settings are missing; "
            "refusing to fall back to the droplet's direct IP."
        )
    return proxy


def playwright_proxy_for_launch(
    dealer_key: str | None = None,
    env: dict[str, str] | None = None,
    *,
    verify_ip: bool = True,
    http_get: Callable[..., Any] | None = None,
) -> dict[str, str] | None:
    """Resolve the Playwright proxy for one dealer launch. Fail closed if enabled."""
    cfg = UnifiProxyConfig.from_env(env)
    if not cfg.enabled:
        return None
    store = DealerStickyStore(cfg)
    session_id, rotated, reason = store.prepare_session(dealer_key)
    proxy = require_playwright_proxy(cfg, session_id)
    if verify_ip:
        cache_key = f"{safe_dealer_key(dealer_key)}:{session_id}"
        if cache_key not in _verified_sessions:
            info = verify_outbound_ip_country(cfg, session_id=session_id, http_get=http_get)
            _verified_sessions.add(cache_key)
        else:
            info = {"country": "MY", "ip": "cached"}
        print(
            f"[unifi-proxy] enabled dealer={safe_dealer_key(dealer_key)} "
            f"session_id={mask_session_id(session_id)} "
            f"country={info.get('country')} ip={info.get('ip')} "
            f"rotated={str(rotated).lower()} reason={reason or 'none'} "
            f"hsba_fallback={str(cfg.used_hsba_fallback).lower()}",
            flush=True,
        )
    else:
        print(
            f"[unifi-proxy] enabled dealer={safe_dealer_key(dealer_key)} "
            f"session_id={mask_session_id(session_id)} "
            f"rotated={str(rotated).lower()} reason={reason or 'none'}",
            flush=True,
        )
    return proxy


def rotate_dealer_session(
    dealer_key: str | None,
    reason: str,
    env: dict[str, str] | None = None,
) -> str | None:
    cfg = UnifiProxyConfig.from_env(env)
    if not cfg.enabled:
        return None
    store = DealerStickyStore(cfg)
    new_id = store.rotate(dealer_key, reason)
    print(
        f"[unifi-proxy] rotated sticky session dealer={safe_dealer_key(dealer_key)} "
        f"reason={reason} session_id={mask_session_id(new_id)}",
        flush=True,
    )
    return new_id


def proxy_enabled(env: dict[str, str] | None = None) -> bool:
    try:
        return UnifiProxyConfig.from_env(env).enabled
    except (ValueError, UnifiProxyConfigError):
        # Enabled flag is on but config is bad: treat as enabled so callers
        # fail closed instead of launching on the droplet IP.
        src = dict(os.environ if env is None else env)
        try:
            return _parse_bool(src.get("UNIFI_PROXY_ENABLED"), default=False)
        except ValueError:
            return True


def check_proxy_cli(env: dict[str, str] | None = None) -> int:
    """Standalone MY outbound-IP check. Used by `python unifi_proxy.py --check-proxy`."""
    try:
        cfg = UnifiProxyConfig.from_env(env)
    except (ValueError, UnifiProxyConfigError) as exc:
        print(f"[unifi-proxy] invalid proxy configuration: {exc}", flush=True)
        return 1

    if not cfg.enabled:
        print(
            "[unifi-proxy] proxy health check OK: proxy_enabled=false skipped=true "
            "(UNIFI_PROXY_ENABLED=false; dealer traffic stays on the direct connection)",
            flush=True,
        )
        return 0

    store = DealerStickyStore(cfg)
    try:
        sid, rotated, reason = store.prepare_session(SHARED_DEALER_KEY)
        info = verify_outbound_ip_country(cfg, session_id=sid)
        print(
            f"[unifi-proxy] proxy health check OK: proxy_enabled=true "
            f"country={info.get('country')} ip={info.get('ip')} "
            f"session_id={info.get('session_id_masked', mask_session_id(sid))} "
            f"rotated={str(rotated).lower()} reason={reason or 'none'} "
            f"hsba_fallback={str(cfg.used_hsba_fallback).lower()}",
            flush=True,
        )
        return 0
    except UnifiProxyHealthError as exc:
        print(f"[unifi-proxy] proxy health check FAILED: {redact_unifi(str(exc), cfg)}", flush=True)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Unifi dealer Malaysian sticky proxy")
    parser.add_argument(
        "--check-proxy",
        action="store_true",
        help="Verify proxy config and print the resolved country and exit IP",
    )
    args = parser.parse_args(argv)
    if args.check_proxy:
        return check_proxy_cli()
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
