"""Malaysian sticky proxy: config, per-dealer sessions, fail-closed launch, WAF."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import sticky_proxy
import unifi_proxy


IMPERVA_ERROR_16 = """
Access Denied, Error 16
dealer.unifi.com.my, 2026-12-25 03:03:33 UTC
This request was blocked by our security service
Your IP: 157.245.150.124
Incident ID: 854000290031743247-36157019028588401
""".strip()

STAFF_TIMEOUT = (
    'Page.wait_for_selector: Timeout 30000ms exceeded. Call log: '
    '- waiting for locator("#login-form_staffCode") to be visible'
)


def _unifi_env(**overrides):
    base = {
        "UNIFI_PROXY_ENABLED": "true",
        "UNIFI_PROXY_HOST": "my-res.example.net",
        "UNIFI_PROXY_PORT": "9000",
        "UNIFI_PROXY_USERNAME_TEMPLATE": "user-country-my-session-{session_id}-lifetime-20m",
        "UNIFI_PROXY_PASSWORD": "super-secret-unifi-pass",
        "UNIFI_PROXY_LIFETIME_MINUTES": "20",
        "UNIFI_PROXY_STATE_DIR": "",
    }
    base.update(overrides)
    return base


def _hsba_only_env(**overrides):
    base = {
        "UNIFI_PROXY_ENABLED": "true",
        "HSBA_PROXY_HOST": "hsba-res.example.net",
        "HSBA_PROXY_PORT": "8000",
        "HSBA_PROXY_USERNAME_TEMPLATE": "user-country-my-session-{session_id}-lifetime-20m",
        "HSBA_PROXY_PASSWORD": "hsba-shared-secret",
    }
    base.update(overrides)
    return base


def test_direct_mode_when_unifi_proxy_disabled():
    cfg = unifi_proxy.UnifiProxyConfig.from_env({"UNIFI_PROXY_ENABLED": "false"})
    assert cfg.enabled is False
    assert cfg.playwright_proxy("abc123abc123") is None
    health = unifi_proxy.verify_outbound_ip_country(cfg)
    assert health["ok"] is True
    assert health["skipped"] is True


def test_unset_enabled_keeps_direct_mode():
    cfg = unifi_proxy.UnifiProxyConfig.from_env({})
    assert cfg.enabled is False
    assert unifi_proxy.playwright_proxy_for_launch("dealer1", env={}) is None


def test_enabled_proxy_validates_and_hides_password():
    with pytest.raises(unifi_proxy.UnifiProxyConfigError, match="UNIFI_PROXY_PASSWORD"):
        unifi_proxy.UnifiProxyConfig.from_env(_unifi_env(UNIFI_PROXY_PASSWORD=""))

    cfg = unifi_proxy.UnifiProxyConfig.from_env(_unifi_env())
    assert "super-secret-unifi-pass" not in repr(cfg)
    pw_proxy = cfg.playwright_proxy("deadbeef0123")
    assert pw_proxy == {
        "server": "http://my-res.example.net:9000",
        "username": "user-country-my-session-deadbeef0123-lifetime-20m",
        "password": "super-secret-unifi-pass",
    }


def test_hsba_fallback_when_unifi_vars_unset():
    cfg = unifi_proxy.UnifiProxyConfig.from_env(_hsba_only_env())
    assert cfg.enabled is True
    assert cfg.host == "hsba-res.example.net"
    assert cfg.port == 8000
    assert cfg.password == "hsba-shared-secret"
    assert cfg.used_hsba_fallback is True
    proxy = cfg.playwright_proxy("aabbccddeeff")
    assert proxy["server"] == "http://hsba-res.example.net:8000"
    assert proxy["username"] == "user-country-my-session-aabbccddeeff-lifetime-20m"


def test_unifi_vars_override_hsba_independently():
    env = _hsba_only_env(
        UNIFI_PROXY_HOST="unifi-only.example.net",
        UNIFI_PROXY_PASSWORD="unifi-only-secret",
    )
    cfg = unifi_proxy.UnifiProxyConfig.from_env(env)
    assert cfg.host == "unifi-only.example.net"
    assert cfg.port == 8000
    assert cfg.password == "unifi-only-secret"


def test_fail_closed_when_enabled_without_any_proxy_config():
    with pytest.raises(unifi_proxy.UnifiProxyConfigError, match="direct IP"):
        unifi_proxy.UnifiProxyConfig.from_env({"UNIFI_PROXY_ENABLED": "true"})


def test_require_playwright_proxy_never_returns_none_when_enabled():
    cfg = unifi_proxy.UnifiProxyConfig.from_env(_unifi_env())
    with pytest.raises(unifi_proxy.UnifiProxyConfigError, match="direct droplet IP"):
        unifi_proxy.require_playwright_proxy(cfg, "")
    proxy = unifi_proxy.require_playwright_proxy(cfg, "abcdef012345")
    assert proxy is not None
    assert proxy["server"].startswith("http://")


def test_safe_dealer_key_sanitizes_filenames():
    assert unifi_proxy.safe_dealer_key("ACE261") == "ACE261"
    assert unifi_proxy.safe_dealer_key("../etc/passwd") == "___etc_passwd"
    assert unifi_proxy.safe_dealer_key("") == "shared"
    assert unifi_proxy.dealer_key_from_session_path("sessions/dealer_user_42.json") == "user_42"


def test_per_dealer_sticky_isolation_persistence_expiry_and_rotation(tmp_path):
    cfg = unifi_proxy.UnifiProxyConfig.from_env(
        _unifi_env(UNIFI_PROXY_STATE_DIR=str(tmp_path), UNIFI_PROXY_LIFETIME_MINUTES="20")
    )
    clock = {"now": 1_000.0}
    ids = iter(
        [
            "aaaaaaaaaaaa",
            "bbbbbbbbbbbb",
            "cccccccccccc",
            "dddddddddddd",
        ]
    )
    store = unifi_proxy.DealerStickyStore(
        cfg,
        state_dir=tmp_path,
        id_factory=lambda: next(ids),
        now_fn=lambda: clock["now"],
    )

    sid_a, rotated_a, _ = store.prepare_session("dealerA")
    sid_b, rotated_b, _ = store.prepare_session("dealerB")
    assert sid_a == "aaaaaaaaaaaa"
    assert sid_b == "bbbbbbbbbbbb"
    assert rotated_a is False and rotated_b is False
    assert (tmp_path / "dealerA.json").exists()
    assert (tmp_path / "dealerB.json").exists()

    sid_a2, rotated_a2, _ = store.prepare_session("dealerA")
    assert sid_a2 == sid_a
    assert rotated_a2 is False
    assert store.prepare_session("dealerB")[0] == "bbbbbbbbbbbb"

    store2 = unifi_proxy.DealerStickyStore(
        cfg,
        state_dir=tmp_path,
        id_factory=lambda: next(ids),
        now_fn=lambda: clock["now"],
    )
    assert store2.prepare_session("dealerA")[0] == "aaaaaaaaaaaa"

    clock["now"] = 1_000.0 + 20 * 60
    sid_expired, rotated_exp, reason = store.prepare_session("dealerA")
    assert rotated_exp is True
    assert reason == "ttl_elapsed"
    assert sid_expired == "cccccccccccc"

    rotated = store.rotate("dealerA", "imperva_error_16")
    assert rotated == "dddddddddddd"
    payload = json.loads((tmp_path / "dealerA.json").read_text(encoding="utf-8"))
    assert payload["session_id"] == "dddddddddddd"
    assert payload["last_rotate_reason"] == "imperva_error_16"
    assert "super-secret" not in (tmp_path / "dealerA.json").read_text(encoding="utf-8")


def test_state_file_json_uses_parent_dir(tmp_path):
    state_file = tmp_path / "legacy.json"
    env = _unifi_env(UNIFI_PROXY_STATE_FILE=str(state_file), UNIFI_PROXY_STATE_DIR="")
    cfg = unifi_proxy.UnifiProxyConfig.from_env(env)
    assert cfg.state_dir == tmp_path


@pytest.mark.parametrize(
    "kwargs,reason",
    [
        ({"text": IMPERVA_ERROR_16}, "imperva_error_16"),
        ({"text": "This request was blocked by our security service"}, "waf_or_block"),
        ({"text": "Access Denied, Error 16"}, "imperva_error_16"),
        ({"text": "Request unsuccessful. Incapsula incident ID: 123"}, "waf_or_block"),
        ({"url": "https://dealer.unifi.com.my/esales/no-devtool.html"}, "no_devtool"),
        ({"http_status": 403, "text": "Forbidden"}, "http_403"),
        ({"http_status": 405, "text": "Method Not Allowed"}, "http_405"),
        ({"http_status": 407, "text": "Proxy Authentication Required"}, "http_407"),
    ],
)
def test_imperva_and_http_blocks_are_classified(kwargs, reason):
    classified = unifi_proxy.classify_dealer_signal(**kwargs)
    assert classified is not None
    assert classified.reason == reason


def test_user_facing_error_hides_playwright_timeout_and_secrets():
    timeout = RuntimeError(STAFF_TIMEOUT)
    message = unifi_proxy.user_facing_error(timeout)
    assert "wait_for_selector" not in message
    assert "login-form_staffCode" not in message
    assert "Send OTP" in message

    blocked = unifi_proxy.UnifiRetryableBlockError("imperva_error_16", IMPERVA_ERROR_16)
    assert unifi_proxy.user_facing_error(blocked) == unifi_proxy.USER_BLOCK_MESSAGE

    cfg_err = unifi_proxy.UnifiProxyConfigError(
        "UNIFI_PROXY_ENABLED=true requires: UNIFI_PROXY_PASSWORD. "
        "Refusing to fall back to the droplet's direct IP."
    )
    assert unifi_proxy.user_facing_error(cfg_err) == unifi_proxy.USER_PROXY_CONFIG_MESSAGE

    redacted = unifi_proxy.redact_unifi(
        "proxy failed password=super-secret-unifi-pass",
        unifi_proxy.UnifiProxyConfig.from_env(_unifi_env()),
    )
    assert "super-secret-unifi-pass" not in redacted


def test_check_proxy_cli_skips_when_disabled(capsys):
    rc = unifi_proxy.check_proxy_cli({"UNIFI_PROXY_ENABLED": "false"})
    assert rc == 0
    out = capsys.readouterr().out
    assert "proxy_enabled=false" in out


def test_check_proxy_cli_fail_closed_on_missing_config(capsys):
    rc = unifi_proxy.check_proxy_cli({"UNIFI_PROXY_ENABLED": "true"})
    assert rc == 1
    out = capsys.readouterr().out
    assert "invalid proxy" in out
    assert "direct IP" in out


def test_check_proxy_cli_prints_country_and_ip_without_password(monkeypatch, capsys, tmp_path):
    env = _unifi_env(UNIFI_PROXY_STATE_DIR=str(tmp_path))

    def fake_verify(cfg, session_id=None, expected_country="MY", http_get=None):
        return {
            "ok": True,
            "country": "MY",
            "ip": "115.134.10.20",
            "session_id_masked": "abcd...ef",
        }

    monkeypatch.setattr(unifi_proxy, "verify_outbound_ip_country", fake_verify)
    rc = unifi_proxy.check_proxy_cli(env)
    assert rc == 0
    out = capsys.readouterr().out
    assert "country=MY" in out
    assert "ip=115.134.10.20" in out
    assert "super-secret-unifi-pass" not in out


def test_launch_browser_passes_playwright_proxy_and_does_not_log_password(
    monkeypatch, tmp_path, capsys
):
    import login_manager

    env = _unifi_env(UNIFI_PROXY_STATE_DIR=str(tmp_path))
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    monkeypatch.setattr(
        unifi_proxy,
        "verify_outbound_ip_country",
        lambda *a, **k: {"ok": True, "country": "MY", "ip": "115.134.10.20"},
    )
    unifi_proxy._verified_sessions.clear()

    captured = {}

    class FakeContext:
        async def add_init_script(self, *_a, **_k):
            return None

        async def route(self, *_a, **_k):
            return None

        async def new_page(self):
            page = MagicMock()
            page.set_default_timeout = MagicMock()
            page.set_default_navigation_timeout = MagicMock()
            page.on = MagicMock()
            return page

    class FakeBrowser:
        async def new_context(self, **kwargs):
            captured["context_kwargs"] = kwargs
            return FakeContext()

    class FakeChromium:
        async def launch(self, **kwargs):
            captured["launch_kwargs"] = kwargs
            return FakeBrowser()

    class FakePW:
        chromium = FakeChromium()

        async def stop(self):
            return None

    async def fake_start():
        return FakePW()

    monkeypatch.setattr(login_manager, "async_playwright", lambda: SimpleNamespace(start=fake_start))

    class FakeStealth:
        async def apply_stealth_async(self, _context):
            return None

    monkeypatch.setattr(login_manager, "Stealth", FakeStealth)

    pw, browser, context, page = asyncio.run(
        login_manager._launch_browser_safe("dealerA")
    )
    proxy = captured["context_kwargs"]["proxy"]
    assert proxy["server"] == "http://my-res.example.net:9000"
    assert proxy["username"].startswith("user-country-my-session-")
    assert proxy["password"] == "super-secret-unifi-pass"
    logs = capsys.readouterr().out
    assert "super-secret-unifi-pass" not in logs
    assert "dealer=dealerA" in logs


def test_launch_browser_fail_closed_when_enabled_without_config(monkeypatch):
    import login_manager

    monkeypatch.setenv("UNIFI_PROXY_ENABLED", "true")
    for key in (
        "UNIFI_PROXY_HOST",
        "UNIFI_PROXY_PORT",
        "UNIFI_PROXY_USERNAME_TEMPLATE",
        "UNIFI_PROXY_PASSWORD",
        "HSBA_PROXY_HOST",
        "HSBA_PROXY_PORT",
        "HSBA_PROXY_USERNAME_TEMPLATE",
        "HSBA_PROXY_PASSWORD",
    ):
        monkeypatch.delenv(key, raising=False)

    with pytest.raises(RuntimeError, match="Malaysian proxy is enabled"):
        asyncio.run(login_manager._launch_browser_safe("dealerA"))


def test_launch_browser_direct_when_proxy_disabled(monkeypatch):
    import login_manager

    monkeypatch.setenv("UNIFI_PROXY_ENABLED", "false")
    captured = {}

    class FakeContext:
        async def add_init_script(self, *_a, **_k):
            return None

        async def route(self, *_a, **_k):
            return None

        async def new_page(self):
            page = MagicMock()
            page.set_default_timeout = MagicMock()
            page.set_default_navigation_timeout = MagicMock()
            page.on = MagicMock()
            return page

    class FakeBrowser:
        async def new_context(self, **kwargs):
            captured["context_kwargs"] = kwargs
            return FakeContext()

    class FakeChromium:
        async def launch(self, **kwargs):
            return FakeBrowser()

    class FakePW:
        chromium = FakeChromium()

    async def fake_start():
        return FakePW()

    monkeypatch.setattr(login_manager, "async_playwright", lambda: SimpleNamespace(start=fake_start))

    class FakeStealth:
        async def apply_stealth_async(self, _context):
            return None

    monkeypatch.setattr(login_manager, "Stealth", FakeStealth)
    asyncio.run(login_manager._launch_browser_safe("dealerA"))
    assert "proxy" not in captured["context_kwargs"]


def test_health_browser_source_does_not_attach_unifi_proxy():
    source = Path(__file__).resolve().parent.parent.joinpath("api_server.py").read_text()
    start = source.index("def health_browser")
    chunk = source[start : start + 800]
    assert "unifi_proxy" not in chunk
    assert "proxy=" not in chunk
    assert "example.com" in chunk


def test_open_and_request_otp_detects_imperva_before_waiting(monkeypatch):
    import dealer_web_login

    class FakePage:
        url = "https://dealer.unifi.com.my/esales/login"
        frames = []

        async def goto(self, *_a, **_k):
            return SimpleNamespace(status=403)

        async def title(self):
            return "Access Denied"

        async def inner_text(self, _sel):
            return IMPERVA_ERROR_16

        def locator(self, _sel):
            loc = MagicMock()
            loc.count = AsyncMock(return_value=0)
            return loc

        async def wait_for_selector(self, *_a, **_k):
            raise AssertionError("must not wait 30s on a block page")

    with pytest.raises(dealer_web_login.PortalBlockedError) as err:
        asyncio.run(
            dealer_web_login.open_and_request_otp(
                FakePage(), "ACE261", "pw", "SMS"
            )
        )
    assert err.value.reason in {"http_403", "imperva_error_16", "waf_or_block"}
    assert "wait_for_selector" not in str(err.value)


def test_start_web_login_rotates_and_retries_once_before_otp(monkeypatch, tmp_path):
    import dealer_web_login
    import login_manager

    env = _unifi_env(UNIFI_PROXY_STATE_DIR=str(tmp_path))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(unifi_proxy, "proxy_enabled", lambda env=None: True)

    launches = {"n": 0}
    rotates = []

    async def fake_launch(dealer_key=None, **_kwargs):
        launches["n"] += 1
        return ("pw", "browser", "context", f"page-{launches['n']}")

    async def fake_otp(page, staff_code, password, channel="Email"):
        if page == "page-1":
            raise dealer_web_login.PortalBlockedError("imperva_error_16")
        return None

    async def fake_teardown(*_a, **_k):
        return None

    def fake_rotate(dealer_key, reason, env=None):
        rotates.append((dealer_key, reason))
        return "rotated"

    monkeypatch.setattr(login_manager, "_launch_browser_safe", fake_launch)
    monkeypatch.setattr(dealer_web_login, "open_and_request_otp", fake_otp)
    monkeypatch.setattr(dealer_web_login, "safe_teardown", fake_teardown)
    monkeypatch.setattr(unifi_proxy, "rotate_dealer_session", fake_rotate)

    result = asyncio.run(
        dealer_web_login.start_web_login("ACE261", "pw", "SMS", dealer_key="user42")
    )
    assert result[3] == "page-2"
    assert launches["n"] == 2
    assert rotates == [("user42", "imperva_error_16")]


def test_start_web_login_returns_clean_error_after_retry(monkeypatch):
    import dealer_web_login
    import login_manager

    monkeypatch.setattr(unifi_proxy, "proxy_enabled", lambda env=None: True)

    async def fake_launch(dealer_key=None, **_kwargs):
        return ("pw", "browser", "context", "page")

    async def fake_otp(*_a, **_k):
        raise dealer_web_login.PortalBlockedError("imperva_error_16")

    async def fake_teardown(*_a, **_k):
        return None

    monkeypatch.setattr(login_manager, "_launch_browser_safe", fake_launch)
    monkeypatch.setattr(dealer_web_login, "open_and_request_otp", fake_otp)
    monkeypatch.setattr(dealer_web_login, "safe_teardown", fake_teardown)
    monkeypatch.setattr(unifi_proxy, "rotate_dealer_session", lambda *a, **k: "x")

    with pytest.raises(RuntimeError, match="TM blocked") as err:
        asyncio.run(dealer_web_login.start_web_login("ACE261", "pw", "SMS"))
    assert "wait_for_selector" not in str(err.value)
    assert STAFF_TIMEOUT not in str(err.value)


def test_login_form_root_finds_staff_code_in_iframe():
    import dealer_web_login

    class FakeFrame:
        async def locator_count(self):
            return 1

        def locator(self, _sel):
            loc = MagicMock()
            loc.count = AsyncMock(return_value=1)
            return loc

    class FakePage:
        frames = []

        def locator(self, _sel):
            loc = MagicMock()
            loc.count = AsyncMock(return_value=0)
            return loc

    page = FakePage()
    frame = FakeFrame()
    page.frames = [page, frame]
    root = asyncio.run(dealer_web_login.login_form_root(page))
    assert root is frame


def test_session_id_is_12_char_hex():
    sid = sticky_proxy.generate_session_id()
    assert len(sid) == 12
    int(sid, 16)
