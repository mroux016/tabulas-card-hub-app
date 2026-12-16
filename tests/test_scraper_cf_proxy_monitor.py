from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class _MockResponse:
    def __init__(
        self,
        status_code: int = 200,
        text: str = "",
        content: bytes = b"",
        headers: dict | None = None,
    ):
        self.status_code = status_code
        self.text = text
        self.content = content if content else text.encode("utf-8")
        default_ct = "image/jpeg" if content else "text/html; charset=utf-8"
        self.headers = headers if headers is not None else {"Content-Type": default_ct}


class _FakeDriver:
    def __init__(
        self,
        title: str = "TCDB",
        page_source: str | None = None,
        cookies: list[dict] | None = None,
        ua: str = "Mozilla/5.0 MonitorTestUA",
    ):
        self.window_handles = ["h1"]
        self.title = title
        self.page_source = (
            page_source
            if page_source is not None
            else ("<html><body>" + ("ok" * 100) + "</body></html>")
        )
        self._cookies = cookies if cookies is not None else [{"name": "cf_clearance", "value": "cf_tok_ok"}]
        self._ua = ua

        class _SW:
            def window(self, _h):
                pass

        self.switch_to = _SW()

    def get_cookies(self):
        return list(self._cookies)

    def execute_script(self, script: str):
        if "readyState" in script:
            return "complete"
        return self._ua


class _FakeSession:
    def __init__(self, handler=None):
        self.cookies: dict[str, str] = {}
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self._handler = handler
        self.calls: list[dict] = []

    def get(self, url: str, headers=None, cookies=None, timeout=15):
        self.calls.append({
            "url": url,
            "headers": dict(headers or {}),
            "cookies": dict(cookies or {}),
            "proxies": dict(self.proxies),
        })
        if self._handler is not None:
            return self._handler(url, self)
        return _MockResponse(200, content=b"\xff\xd8\xff\xe0" + b"0" * 600)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CARDS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(tmp_path / "SetLibrary"))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(tmp_path / "Archive"))

    import Core.config as cfg
    import Core.proxy_manager as pm
    import Core.rate_learner as rl
    import Core.scraper_engine as se

    proxy_dir = tmp_path / "Proxy"
    logs_dir = tmp_path / "Logs"
    proxy_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    settings_file = logs_dir / "scraper_settings.json"
    learner_file = logs_dir / "adaptive_rate_learner.json"

    monkeypatch.setattr(cfg, "PROXY_DIR", str(proxy_dir))
    monkeypatch.setattr(cfg, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cfg, "SCRAPER_SETTINGS_FILE", settings_file)
    monkeypatch.setattr(se, "ensure_directories", lambda: None)
    monkeypatch.setattr(se, "cleanup_orphaned_drivers", lambda: None)
    monkeypatch.setattr(rl, "RATE_LEARNER_STATE_FILE", learner_file)
    monkeypatch.setattr(rl, "_SINGLETON_LEARNER", rl.AdaptiveRateLearner(state_file=learner_file))
    monkeypatch.setattr(rl.AdaptiveRateLearner, "wait_before_request", lambda _self, _ep: 0.0)

    se.reset_proxy_pool_state()
    se.set_log_callback(None)
    se.set_progress_callback(None)
    se.set_stop_check_callback(None)
    se.set_pause_check_callback(None)
    se.set_pause_state_callback(None)

    yield {
        "root": tmp_path,
        "proxy_dir": proxy_dir,
        "logs_dir": logs_dir,
        "cfg": cfg,
        "pm": pm,
        "se": se,
    }

    se.reset_proxy_pool_state()
    se.set_log_callback(None)
    se.set_progress_callback(None)
    se.set_stop_check_callback(None)
    se.set_pause_check_callback(None)
    se.set_pause_state_callback(None)


def test_resolve_proxy_profile_label_variants_and_discovery_metadata(isolated_env):
    pm = isolated_env["pm"]
    proxy_dir: Path = isolated_env["proxy_dir"]

    # 1. Direct / empty
    direct = pm.resolve_proxy_profile_label("")
    assert direct["id"] == "direct"
    assert direct["name"] == "Direct (No Proxy)"
    assert direct["proxy_url"] == ""
    assert direct["host_port"] == ""
    assert direct["conf_name"] == ""
    assert direct["wg_config"] == ""
    assert direct["is_direct"] is True
    assert pm.format_proxy_profile_display(direct) == "Direct (No Proxy)"

    # 2. Discovered wireproxy configs (conf stem + wg_config stem, and conf stem only)
    (proxy_dir / "wp1.conf").write_text(
        "WGConfig = wg_ca_tor.conf\n\n[http]\nBindAddress = 127.0.0.1:8881\n",
        encoding="utf-8",
    )
    (proxy_dir / "wp2.conf").write_text(
        "[http]\nBindAddress = 127.0.0.1:8882\n",
        encoding="utf-8",
    )
    disc = pm.discover_wireproxy_configs(proxy_dir)
    assert disc["configs"]["http://127.0.0.1:8881"]["profile_id"] == "wp1"
    assert disc["configs"]["http://127.0.0.1:8881"]["profile_name"] == "wp1 (wg_ca_tor)"
    assert disc["profiles"]["http://127.0.0.1:8882"]["id"] == "wp2"

    p1 = pm.resolve_proxy_profile_label("http://127.0.0.1:8881", configs=disc)
    assert p1["id"] == "wp1"
    assert p1["name"] == "wp1 (wg_ca_tor)"
    assert p1["host_port"] == "127.0.0.1:8881"
    assert p1["conf_name"] == "wp1.conf"
    assert p1["wg_config"] == "wg_ca_tor.conf"
    assert p1["is_direct"] is False
    assert pm.format_proxy_profile_display(p1) == "wp1 (wg_ca_tor) (127.0.0.1:8881)"

    # Auto-discovery when configs=None on localhost proxy
    p2 = pm.resolve_proxy_profile_label("127.0.0.1:8882")
    assert p2["id"] == "wp2"
    assert p2["name"] == "wp2"
    assert p2["conf_name"] == "wp2.conf"
    assert p2["wg_config"] == ""
    assert pm.format_proxy_profile_display(p2) == "wp2 (127.0.0.1:8882)"

    # 3. Generic host:port remote proxy without wireproxy config
    remote = pm.resolve_proxy_profile_label("http://user:pass@proxy.example.net:8443")
    assert remote["id"] == "proxy.example.net:8443"
    assert remote["name"] == "proxy.example.net:8443"
    assert remote["host_port"] == "proxy.example.net:8443"
    assert remote["conf_name"] == ""
    assert remote["is_direct"] is False
    assert pm.format_proxy_profile_display(remote) == "proxy.example.net:8443"

    # 4. ensure_proxies_ready attaches profile metadata without breaking existing fields
    with mock.patch.object(
        pm,
        "validate_proxy",
        side_effect=lambda u, timeout=6.0: {"proxy": u, "ok": True, "ip": "198.51.100.5", "loc": "CA", "colo": "YYZ", "latency_ms": 9, "error": ""},
    ):
        ready = pm.ensure_proxies_ready(["http://127.0.0.1:8881", "http://127.0.0.1:8882"], proxy_dir=proxy_dir)
    assert ready["healthy_proxies"] == ["http://127.0.0.1:8881", "http://127.0.0.1:8882"]
    assert ready["results"][0]["profile_id"] == "wp1"
    assert ready["results"][0]["profile_name"] == "wp1 (wg_ca_tor)"
    assert ready["profiles"]["http://127.0.0.1:8882"]["id"] == "wp2"


def test_startup_active_proxy_profile_logging_and_monitor_meta(isolated_env):
    se = isolated_env["se"]
    proxy_dir: Path = isolated_env["proxy_dir"]
    (proxy_dir / "wp_us.conf").write_text(
        "WGConfig = mullvad_us_nyc.conf\n[http]\nBindAddress = 127.0.0.1:8881\n",
        encoding="utf-8",
    )

    class _OkSB:
        def __init__(self, **_kw):
            self.driver = _FakeDriver()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def uc_open_with_reconnect(self, _u, _t):
            pass

        def sleep(self, _s):
            pass

    # Named wireproxy profile startup
    logs: list[str] = []
    se.set_log_callback(logs.append)
    fake_pm = {
        "healthy_proxies": ["http://127.0.0.1:8881"],
        "results": [{"proxy": "http://127.0.0.1:8881", "ok": True, "ip": "198.51.100.1", "loc": "US", "colo": "EWR", "latency_ms": 11, "error": ""}],
        "relaunched": False,
    }
    sess = _FakeSession()
    with mock.patch.object(se, "SB", _OkSB), \
         mock.patch.object(se, "ensure_proxies_ready", return_value=fake_pm), \
         mock.patch.object(se.time, "sleep", lambda _s: None):
        out = se.connect_session(existing_session=sess, proxy_pool=["http://127.0.0.1:8881"], max_attempts=1, require_image_probe=True)

    assert out is sess
    assert any("[Proxy] Active profile: wp_us (mullvad_us_nyc) (127.0.0.1:8881)" in ln for ln in logs)
    meta = se.get_live_scraper_monitor_meta()
    assert meta["proxy_profile"] == "wp_us (mullvad_us_nyc) (127.0.0.1:8881)"
    assert meta["proxy_profile_id"] == "wp_us"
    assert meta["proxy_profile_name"] == "wp_us (mullvad_us_nyc)"
    assert meta["proxy_url"] == "http://127.0.0.1:8881"
    assert meta["proxy_switch_count"] == 0
    assert meta["cloudflare_captcha_needed"] is False
    assert meta["cloudflare_captcha_ts"] == 0.0
    assert getattr(sess, "_proxy_profile_name", "") == "wp_us (mullvad_us_nyc) (127.0.0.1:8881)"

    # Direct (No Proxy) startup
    se.reset_proxy_pool_state()
    logs.clear()
    sess_direct = _FakeSession()
    with mock.patch.object(se, "SB", _OkSB), mock.patch.object(se.time, "sleep", lambda _s: None):
        se.connect_session(existing_session=sess_direct, proxy_pool=[], max_attempts=1, require_image_probe=False)
    assert any("[Proxy] Active profile: Direct (No Proxy)" in ln for ln in logs)
    meta_direct = se.get_live_scraper_monitor_meta()
    assert meta_direct["proxy_profile"] == "Direct (No Proxy)"
    assert meta_direct["proxy_profile_id"] == "direct"
    assert meta_direct["proxy_is_direct"] is True


def test_proxy_switch_logging_and_hardblock_403_warning_tags(isolated_env):
    se = isolated_env["se"]
    proxy_dir: Path = isolated_env["proxy_dir"]
    (proxy_dir / "wp1.conf").write_text("WGConfig = wg_alpha.conf\n[http]\nBindAddress = 127.0.0.1:8881\n", encoding="utf-8")
    (proxy_dir / "wp2.conf").write_text("WGConfig = wg_beta.conf\n[http]\nBindAddress = 127.0.0.1:8882\n", encoding="utf-8")

    fake_pm = {
        "healthy_proxies": ["http://127.0.0.1:8881", "http://127.0.0.1:8882"],
        "results": [
            {"proxy": "http://127.0.0.1:8881", "ok": True, "ip": "198.51.100.1", "loc": "CA", "colo": "YYZ", "latency_ms": 10, "error": ""},
            {"proxy": "http://127.0.0.1:8882", "ok": True, "ip": "198.51.100.2", "loc": "US", "colo": "ORD", "latency_ms": 12, "error": ""},
        ],
        "relaunched": False,
    }

    class _OkSB:
        def __init__(self, **_kw):
            self.driver = _FakeDriver()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def uc_open_with_reconnect(self, _u, _t):
            pass

        def sleep(self, _s):
            pass

    probe_calls = {"n": 0}

    def _probe_handler(_url, _s):
        probe_calls["n"] += 1
        if probe_calls["n"] == 1:
            return _MockResponse(403, text="Forbidden")
        return _MockResponse(200, content=b"\xff\xd8\xff\xe0" + b"0" * 600)

    logs: list[str] = []
    se.set_log_callback(logs.append)
    sess = _FakeSession(handler=_probe_handler)

    with mock.patch.object(se, "SB", _OkSB), \
         mock.patch.object(se, "ensure_proxies_ready", return_value=fake_pm), \
         mock.patch.object(se.time, "sleep", lambda _s: None):
        se.connect_session(
            existing_session=sess,
            proxy_pool=["http://127.0.0.1:8881", "http://127.0.0.1:8882"],
            max_attempts=1,
            require_image_probe=True,
        )

    assert any("[Proxy] Active profile: wp1 (wg_alpha) (127.0.0.1:8881)" in ln for ln in logs)
    assert any(
        "[Proxy] [HARDBLOCK] Profile 'wp1 (wg_alpha) (127.0.0.1:8881)'" in ln
        and "consider swapping this profile" in ln
        for ln in logs
    )
    assert any(
        "[Proxy] Switched profile: wp1 (wg_alpha) (127.0.0.1:8881) -> wp2 (wg_beta) (127.0.0.1:8882)" in ln
        for ln in logs
    )
    meta = se.get_live_scraper_monitor_meta()
    assert meta["proxy_profile_id"] == "wp2"
    assert meta["proxy_switch_count"] == 1
    assert meta["cloudflare_captcha_needed"] is False


def test_cloudflare_manual_pause_emits_action_required_and_clears_on_recovery_and_resume(isolated_env):
    se = isolated_env["se"]
    proxy_dir: Path = isolated_env["proxy_dir"]
    (proxy_dir / "wp1.conf").write_text("WGConfig = wg_east.conf\n[http]\nBindAddress = 127.0.0.1:8881\n", encoding="utf-8")

    # Case A: Exhausting proxies on Cloudflare WAF hardblock emits [CLOUDFLARE_ACTION_REQUIRED] and sets alert state
    class _HardBlockSB:
        def __init__(self, **_kw):
            self.driver = _FakeDriver(
                title="Attention Required! | Cloudflare",
                page_source='<html><body><div id="cf-error-details">Sorry, you have been blocked</div></body></html>',
                cookies=[],
            )

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def uc_open_with_reconnect(self, _u, _t):
            pass

        def sleep(self, _s):
            pass

    fake_pm = {
        "healthy_proxies": ["http://127.0.0.1:8881"],
        "results": [{"proxy": "http://127.0.0.1:8881", "ok": True, "ip": "198.51.100.1", "loc": "US", "colo": "IAD", "latency_ms": 10, "error": ""}],
        "relaunched": False,
    }
    logs: list[str] = []
    se.set_log_callback(logs.append)

    with mock.patch.object(se, "SB", _HardBlockSB), \
         mock.patch.object(se, "ensure_proxies_ready", return_value=fake_pm), \
         mock.patch.object(se.time, "sleep", lambda _s: None):
        with pytest.raises(se.CloudflareEdgeBlockPaused):
            se.connect_session(
                existing_session=_FakeSession(),
                proxy_pool=["http://127.0.0.1:8881"],
                max_attempts=1,
                require_image_probe=True,
                include_direct_in_rotation=False,
            )

    assert any("[Proxy] [HARDBLOCK] Profile 'wp1 (wg_east) (127.0.0.1:8881)'" in ln for ln in logs)
    assert any(
        "[CLOUDFLARE_ACTION_REQUIRED]" in ln and "profile=wp1 (wg_east) (127.0.0.1:8881)" in ln
        for ln in logs
    )
    meta_blocked = se.get_live_scraper_monitor_meta()
    assert meta_blocked["cloudflare_captcha_needed"] is True
    assert meta_blocked["cloudflare_captcha_ts"] > 0.0
    assert "hard-blocked" in meta_blocked["cloudflare_captcha_reason"].lower()

    # Case B: Clean session recovery clears cloudflare_captcha_needed automatically
    isolated_env["pm"].clear_proxy_quarantine("http://127.0.0.1:8881")
    class _HealthySB:
        def __init__(self, **_kw):
            self.driver = _FakeDriver()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def uc_open_with_reconnect(self, _u, _t):
            pass

        def sleep(self, _s):
            pass

    with mock.patch.object(se, "SB", _HealthySB), \
         mock.patch.object(se, "ensure_proxies_ready", return_value=fake_pm), \
         mock.patch.object(se.time, "sleep", lambda _s: None):
        se.connect_session(
            existing_session=_FakeSession(),
            proxy_pool=["http://127.0.0.1:8881"],
            max_attempts=1,
            require_image_probe=True,
        )

    meta_recovered = se.get_live_scraper_monitor_meta()
    assert meta_recovered["cloudflare_captcha_needed"] is False
    assert meta_recovered["cloudflare_captcha_ts"] == 0.0
    assert meta_recovered["cloudflare_captcha_reason"] == ""

    # Case C: wait_if_paused resume clears cloudflare_captcha_needed cleanly
    se.mark_cloudflare_action_required(reason="Manual Turnstile check required", proxy_profile="wp1 (wg_east) (127.0.0.1:8881)")
    assert se.get_cloudflare_alert_state()["cloudflare_captcha_needed"] is True

    paused_flag = {"paused": True}
    se.set_pause_check_callback(lambda: paused_flag["paused"])

    def _unpause():
        time.sleep(0.08)
        paused_flag["paused"] = False

    t = threading.Thread(target=_unpause, daemon=True)
    t.start()
    resumed = se.wait_if_paused(poll_interval=0.02)
    t.join(timeout=2.0)

    assert resumed is True
    assert se.get_cloudflare_alert_state()["cloudflare_captcha_needed"] is False
    assert se.get_cloudflare_alert_state()["cloudflare_captcha_ts"] == 0.0


def test_circuit_breaker_emits_cooldown_hardblock_and_cloudflare_action_required(isolated_env):
    se = isolated_env["se"]
    proxy_dir: Path = isolated_env["proxy_dir"]
    (proxy_dir / "wp3.conf").write_text("WGConfig = wg_west.conf\n[http]\nBindAddress = 127.0.0.1:8883\n", encoding="utf-8")

    logs: list[str] = []
    se.set_log_callback(logs.append)

    sess = _FakeSession()
    se._apply_proxy_to_session(sess, "http://127.0.0.1:8883")
    se.set_active_proxy_profile("http://127.0.0.1:8883", reason="image run")

    cb = se.CloudflareImageCircuitBreaker(
        cooldown_schedule=(60.0,),
        stop_poll_interval=0.05,
        sleep_fn=lambda _s: None,
        reauth_fn=lambda **_kw: sess,
    )

    # 1st 403 -> triggers single reauth + HARDBLOCK profile warning
    assert cb.handle_block(403, "https://www.tcdb.com/Images/Large/1Fr.jpg", sess) == "retry"
    assert any("[Proxy] [HARDBLOCK] Profile 'wp3 (wg_west) (127.0.0.1:8883)'" in ln for ln in logs)

    # 2nd 403 -> triggers COOLDOWN profile warning
    assert cb.handle_block(403, "https://www.tcdb.com/Images/Large/1Fr.jpg", sess) == "retry"
    assert any("[Proxy] [COOLDOWN] Profile 'wp3 (wg_west) (127.0.0.1:8883)'" in ln for ln in logs)

    # 3rd 403 -> exhausts cooldowns, emits [CLOUDFLARE_ACTION_REQUIRED] and raises CloudflareEdgeBlockPaused
    with pytest.raises(se.CloudflareEdgeBlockPaused):
        cb.handle_block(403, "https://www.tcdb.com/Images/Large/1Fr.jpg", sess)

    assert any(
        "[CLOUDFLARE_ACTION_REQUIRED]" in ln and "profile=wp3 (wg_west) (127.0.0.1:8883)" in ln
        for ln in logs
    )
    meta = se.get_live_scraper_monitor_meta()
    assert meta["cloudflare_captcha_needed"] is True
    assert meta["cloudflare_captcha_ts"] > 0.0

    # record_success clears alert cleanly
    cb.record_success()
    assert se.get_cloudflare_alert_state()["cloudflare_captcha_needed"] is False

    # reset_proxy_pool_state resets profile, switch count, and alert state
    se.set_active_proxy_profile("http://127.0.0.1:8883", is_switch=True, reason="manual test")
    se.mark_cloudflare_action_required(reason="test", emit_log=False)
    se.reset_proxy_pool_state()
    reset_meta = se.get_live_scraper_monitor_meta()
    assert reset_meta["proxy_profile"] == "Direct (No Proxy)"
    assert reset_meta["proxy_switch_count"] == 0
    assert reset_meta["cloudflare_captcha_needed"] is False
    assert reset_meta["cloudflare_captcha_ts"] == 0.0
    assert reset_meta["cloudflare_alert_id"] == ""


def test_cloudflare_alert_timestamp_and_id_immutable_until_cleared(isolated_env):
    se = isolated_env["se"]
    logs: list[str] = []
    se.set_log_callback(logs.append)

    fake_now = {"t": 1700005000.25}
    with mock.patch.object(se.time, "time", side_effect=lambda: fake_now["t"]):
        first = se.mark_cloudflare_action_required(
            reason="Initial Cloudflare Turnstile",
            proxy_profile="wp1 (wg_ca) (127.0.0.1:8881)",
        )
        assert first["cloudflare_captcha_needed"] is True
        ts1 = first["cloudflare_captcha_ts"]
        id1 = first["cloudflare_alert_id"]
        assert ts1 == 1700005000.25
        assert id1.startswith("cf_")
        assert sum("[CLOUDFLARE_ACTION_REQUIRED]" in ln for ln in logs) == 1

        # Subsequent calls while already active must NOT overwrite timestamp/alert_id or spam logs
        fake_now["t"] = 1700005045.75
        second = se.mark_cloudflare_action_required(
            reason="Repeated poll/heartbeat while paused",
            proxy_profile="wp1 (wg_ca) (127.0.0.1:8881)",
        )
        assert second["cloudflare_captcha_needed"] is True
        assert second["cloudflare_captcha_ts"] == ts1
        assert second["cloudflare_alert_id"] == id1
        assert sum("[CLOUDFLARE_ACTION_REQUIRED]" in ln for ln in logs) == 1

        meta_live = se.get_live_scraper_monitor_meta()
        assert meta_live["cloudflare_captcha_ts"] == ts1
        assert meta_live["cloudflare_alert_id"] == id1

        # Clearing resets all alert fields
        cleared = se.clear_cloudflare_action_required()
        assert cleared["cloudflare_captcha_needed"] is False
        assert cleared["cloudflare_captcha_ts"] == 0.0
        assert cleared["cloudflare_alert_id"] == ""

        # Re-triggering a genuinely new Cloudflare event produces a new timestamp and alert_id
        fake_now["t"] = 1700005120.50
        third = se.mark_cloudflare_action_required(
            reason="New Cloudflare challenge after resume",
            proxy_profile="wp2 (wg_us) (127.0.0.1:8882)",
        )
        assert third["cloudflare_captcha_needed"] is True
        assert third["cloudflare_captcha_ts"] == 1700005120.50
        assert third["cloudflare_captcha_ts"] > ts1
        assert third["cloudflare_alert_id"] != id1
        assert sum("[CLOUDFLARE_ACTION_REQUIRED]" in ln for ln in logs) == 2
