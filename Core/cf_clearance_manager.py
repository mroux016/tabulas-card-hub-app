"""
Unified App-Wide Cloudflare Clearance Manager (`Core/cf_clearance_manager.py`).

Features:
- Domain normalization (`tcdb.com`, `130point.com`, generic host fallback).
- Domain-scoped cookie persistence (`Cache/System/cf_cookies_<slug>.json`).
- Serialized single-browser queue across threads AND processes via
  `interprocess_file_lock(CACHE_SYSTEM_DIR / "cf_clearance.lock", timeout=180.0)`.
- Fresh-cookie reuse across queued waiters so multiple workers hitting CF at once
  only trigger ONE manual browser prompt.
- Cross-process active banner state (`Cache/System/cf_clearance_state.json`) mirrored
  to `Core.scraper_engine.mark_cloudflare_action_required()` / `clear_cloudflare_action_required()`.
- Session skip flag (`skip_cf_domain` / `POST /api/cf/skip`) with configurable cooldown
  (default 3600s) that immediately unblocks waiting workers and clears matching banners.
- Strict pytest/isolated-test safety: never opens a real Stealth Browser when
  `PYTEST_CURRENT_TEST` or `TABULAS_TEST_VAULT_DIR` is set unless an explicit
  `browser_launcher` callable is passed.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlparse

import Core.config as _cfg

_THREAD_LOCK = threading.RLock()
_STATE_LOCK = threading.Lock()
_WAITING_COUNT_LOCAL = 0
_SKIP_STATE_LOCAL: dict[str, float] = {}
_ACTIVE_STATE_LOCAL: dict[str, Any] = {}
_CF_SEQ = 0

_KNOWN_DOMAINS: dict[str, tuple[str, str, str]] = {
    "tcdb": ("tcdb.com", "tcdb", "https://www.tcdb.com/"),
    "130point": ("130point.com", "130point", "https://130point.com/sales/"),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_iso_epoch(ts_str: str) -> float:
    raw = str(ts_str or "").strip()
    if not raw:
        return 0.0
    try:
        norm = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    except Exception:
        return 0.0


def _cache_system_dir() -> Path:
    d = Path(_cfg.CACHE_SYSTEM_DIR)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return d


def _state_file_path() -> Path:
    return _cache_system_dir() / "cf_clearance_state.json"


def _lock_file_path() -> Path:
    return _cache_system_dir() / "cf_clearance.lock"


def normalize_cf_domain(url_or_domain: str) -> tuple[str, str, str]:
    """
    Returns `(domain, slug, clearance_url)`:
      - `tcdb.com` / `www.tcdb.com` / `https://www.tcdb.com/...` -> `("tcdb.com", "tcdb", "https://www.tcdb.com/")`
      - `130point.com` / `back.130point.com` / `https://130point.com/sales/` -> `("130point.com", "130point", "https://130point.com/sales/")`
      - generic host fallback -> `("<host>", "<slug>", "https://<host>/")`
    """
    raw = str(url_or_domain or "").strip()
    if not raw:
        return ("tcdb.com", "tcdb", "https://www.tcdb.com/")
    low = raw.lower()
    if low in ("tcdb", "tcdb.com", "www.tcdb.com"):
        return _KNOWN_DOMAINS["tcdb"]
    if low in ("130point", "130point.com", "www.130point.com", "back.130point.com"):
        return _KNOWN_DOMAINS["130point"]

    parsed_host = ""
    if "://" in raw:
        try:
            parsed_host = (urlparse(raw).hostname or "").strip().lower()
        except Exception:
            parsed_host = ""
    else:
        cand = raw.split("/", 1)[0].split("?", 1)[0].strip().lower()
        if ":" in cand:
            cand = cand.split(":", 1)[0].strip()
        parsed_host = cand

    host = parsed_host or low
    if host.startswith("www."):
        host = host[4:]

    if host == "tcdb.com" or host.endswith(".tcdb.com"):
        return _KNOWN_DOMAINS["tcdb"]
    if host == "130point.com" or host.endswith(".130point.com"):
        return _KNOWN_DOMAINS["130point"]

    base_slug = re.sub(r"[^a-z0-9]+", "_", host.split(".")[0] if "." in host else host).strip("_")
    slug = base_slug or "generic"
    return (host, slug, f"https://{host}/")


def get_cf_cookie_path(domain_or_url: str, cookie_path: Optional[Path | str] = None) -> Path:
    if cookie_path is not None:
        return Path(cookie_path)
    _, slug, _ = normalize_cf_domain(domain_or_url)
    return _cache_system_dir() / f"cf_cookies_{slug}.json"


def _read_state_file() -> dict[str, Any]:
    sf = _state_file_path()
    if not sf.is_file():
        return {"active": False, "waiting_count": 0, "skipped_domains": {}}
    try:
        raw = json.loads(sf.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            raw.setdefault("active", False)
            raw.setdefault("waiting_count", 0)
            if not isinstance(raw.get("skipped_domains"), dict):
                raw["skipped_domains"] = {}
            return raw
    except Exception:
        pass
    return {"active": False, "waiting_count": 0, "skipped_domains": {}}


def _write_state_file(data: dict[str, Any]) -> None:
    sf = _state_file_path()
    try:
        target = _cfg.resolve_sandbox_write_path(sf) if hasattr(_cfg, "resolve_sandbox_write_path") else sf
        _cfg.atomic_write_text(target, json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _sync_update_state(mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    with _STATE_LOCK:
        st = _read_state_file()
        mutator(st)
        _write_state_file(st)
        return dict(st)


def load_cf_cookies(domain_or_url: str, cookie_path: Optional[Path | str] = None) -> dict[str, Any]:
    domain, slug, _ = normalize_cf_domain(domain_or_url)
    path = get_cf_cookie_path(domain_or_url, cookie_path=cookie_path)
    empty = {
        "domain": domain,
        "domain_slug": slug,
        "cookies": {},
        "user_agent": "",
        "saved_at_utc": "",
        "saved_at_epoch": 0.0,
        "has_cf_clearance": False,
        "cookie_path": str(path),
    }
    if not path.is_file():
        return empty
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            return empty
        cookies = raw.get("cookies") if isinstance(raw.get("cookies"), dict) else {}
        clean_c = {str(k): str(v) for k, v in cookies.items() if str(k).strip() and v is not None}
        ua = str(raw.get("user_agent") or "").strip()
        saved_at = str(raw.get("saved_at_utc") or "").strip()
        saved_ep = float(raw.get("saved_at_epoch") or 0.0) or _parse_iso_epoch(saved_at)
        if saved_ep <= 0.0:
            try:
                saved_ep = float(path.stat().st_mtime)
            except OSError:
                saved_ep = 0.0
        return {
            "domain": domain,
            "domain_slug": slug,
            "cookies": clean_c,
            "user_agent": ua,
            "saved_at_utc": saved_at,
            "saved_at_epoch": saved_ep,
            "has_cf_clearance": bool(clean_c.get("cf_clearance")),
            "cookie_path": str(path),
        }
    except Exception:
        return empty


def save_cf_cookies(
    domain_or_url: str,
    cookies: Mapping[str, Any],
    user_agent: str = "",
    *,
    cookie_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    domain, slug, _ = normalize_cf_domain(domain_or_url)
    path = get_cf_cookie_path(domain_or_url, cookie_path=cookie_path)
    clean_c = {str(k): str(v) for k, v in (cookies or {}).items() if str(k).strip() and v is not None}
    now_iso = _utc_now_iso()
    now_ep = time.time()
    payload = {
        "domain": domain,
        "domain_slug": slug,
        "cookies": clean_c,
        "user_agent": str(user_agent or "").strip(),
        "saved_at_utc": now_iso,
        "saved_at_epoch": now_ep,
    }
    target = _cfg.resolve_sandbox_write_path(path) if hasattr(_cfg, "resolve_sandbox_write_path") else path
    target.parent.mkdir(parents=True, exist_ok=True)
    _cfg.atomic_write_text(target, json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    # Clear skip flag if fresh cf_clearance was explicitly saved
    if clean_c.get("cf_clearance"):
        with _STATE_LOCK:
            _SKIP_STATE_LOCAL.pop(slug, None)
            st = _read_state_file()
            skips = st.get("skipped_domains")
            if isinstance(skips, dict) and slug in skips:
                skips.pop(slug, None)
                _write_state_file(st)
    return {
        "ok": True,
        "domain": domain,
        "domain_slug": slug,
        "has_cf_clearance": bool(clean_c.get("cf_clearance")),
        "saved_at_utc": now_iso,
        "saved_at_epoch": now_ep,
        "path": str(target),
        "cookie_path": str(target),
    }


def is_cf_challenge_response(
    resp_or_html: Any,
    status_code: int = 0,
    headers: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Detects Cloudflare challenge pages from a requests/curl_cffi response or raw HTML snippet."""
    eff_status = int(status_code or 0)
    eff_hdrs: Mapping[str, Any] = headers or {}
    text_sample = ""

    if isinstance(resp_or_html, str):
        text_sample = resp_or_html[:4000]
    elif resp_or_html is not None:
        if eff_status == 0:
            try:
                eff_status = int(getattr(resp_or_html, "status_code", 0) or 0)
            except Exception:
                eff_status = 0
        if not eff_hdrs:
            raw_h = getattr(resp_or_html, "headers", None)
            if isinstance(raw_h, Mapping):
                eff_hdrs = raw_h
        try:
            text_sample = str(getattr(resp_or_html, "text", "") or "")[:4000]
        except Exception:
            text_sample = ""

    try:
        for hk, hv in eff_hdrs.items():
            if str(hk).strip().lower() == "cf-mitigated" and "challenge" in str(hv).strip().lower():
                return True
    except Exception:
        pass

    txt_low = text_sample.lower()
    cf_markers = (
        "just a moment",
        "attention required",
        "challenge-platform",
        "cf-browser-verification",
        "cf-turnstile",
        "verify you are human",
        "enable javascript and cookies",
    )
    if any(tok in txt_low for tok in cf_markers):
        return True
    if eff_status == 403 and any(hk.lower() == "cf-ray" for hk in (str(k) for k in eff_hdrs.keys())):
        return True
    return eff_status == 403 and isinstance(resp_or_html, object) and not isinstance(resp_or_html, str) and not text_sample.strip()


def is_domain_skipped(domain_or_url: str, *, now_epoch: Optional[float] = None) -> bool:
    _, slug, _ = normalize_cf_domain(domain_or_url)
    now_ts = float(now_epoch) if now_epoch is not None else time.time()
    with _STATE_LOCK:
        local_until = float(_SKIP_STATE_LOCAL.get(slug) or 0.0)
        if local_until > now_ts:
            return True
        st = _read_state_file()
        skips = st.get("skipped_domains") if isinstance(st.get("skipped_domains"), dict) else {}
        file_until = float(skips.get(slug) or 0.0)
        if file_until > now_ts:
            _SKIP_STATE_LOCAL[slug] = file_until
            return True
        if local_until > 0.0:
            _SKIP_STATE_LOCAL.pop(slug, None)
    return False


def _mirror_alert_mark(reason: str, domain: str) -> None:
    try:
        from Core.scraper_engine import mark_cloudflare_action_required

        mark_cloudflare_action_required(reason=reason, proxy_profile=domain)
    except Exception:
        pass


def _mirror_alert_clear() -> None:
    try:
        from Core.scraper_engine import clear_cloudflare_action_required

        clear_cloudflare_action_required()
    except Exception:
        pass


def _is_isolated_no_browser_mode() -> bool:
    return bool(
        str(os.environ.get("PYTEST_CURRENT_TEST") or "").strip()
        or str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip()
    )


def get_cf_status(*, now_epoch: Optional[float] = None) -> dict[str, Any]:
    now_ts = float(now_epoch) if now_epoch is not None else time.time()
    with _STATE_LOCK:
        st = _read_state_file()
        skips = st.get("skipped_domains") if isinstance(st.get("skipped_domains"), dict) else {}
        merged_skips = dict(skips)
        for k, v in _SKIP_STATE_LOCAL.items():
            if float(v or 0.0) > float(merged_skips.get(k) or 0.0):
                merged_skips[k] = float(v)
        active = bool(st.get("active", False))
        active_domain = str(st.get("domain") or "")
        active_slug = str(st.get("domain_slug") or "")
        active_url = str(st.get("url") or "")
        active_lane = str(st.get("lane") or "")
        active_reason = str(st.get("reason") or "")
        active_alert_id = str(st.get("alert_id") or "")
        started_at = float(st.get("started_at") or 0.0)
        waiting_count = max(0, int(st.get("waiting_count") or 0), int(_WAITING_COUNT_LOCAL))

    domains_info: dict[str, dict[str, Any]] = {}
    for slug, (dom, _, _) in _KNOWN_DOMAINS.items():
        ck = load_cf_cookies(dom)
        skip_until = float(merged_skips.get(slug) or 0.0)
        skipped_now = skip_until > now_ts
        domains_info[slug] = {
            "domain": dom,
            "has_cf_clearance": bool(ck.get("has_cf_clearance")),
            "saved_at_utc": str(ck.get("saved_at_utc") or ""),
            "skipped_session": bool(skipped_now),
            "skip_until": round(skip_until, 3) if skipped_now else 0.0,
            "cookie_path": str(ck.get("cookie_path") or ""),
        }

    if active_slug and active_slug not in domains_info:
        ck_x = load_cf_cookies(active_domain or active_slug)
        skip_until_x = float(merged_skips.get(active_slug) or 0.0)
        skipped_x = skip_until_x > now_ts
        domains_info[active_slug] = {
            "domain": active_domain or active_slug,
            "has_cf_clearance": bool(ck_x.get("has_cf_clearance")),
            "saved_at_utc": str(ck_x.get("saved_at_utc") or ""),
            "skipped_session": bool(skipped_x),
            "skip_until": round(skip_until_x, 3) if skipped_x else 0.0,
            "cookie_path": str(ck_x.get("cookie_path") or ""),
        }

    return {
        "ok": True,
        "success": True,
        "active": active,
        "domain": active_domain if active else "",
        "domain_slug": active_slug if active else "",
        "url": active_url if active else "",
        "lane": active_lane if active else "",
        "reason": active_reason if active else "",
        "alert_id": active_alert_id if active else "",
        "started_at": round(started_at, 3) if active else 0.0,
        "waiting_count": waiting_count,
        "domains": domains_info,
    }


def skip_cf_domain(domain: str = "", cooldown_seconds: int = 3600) -> dict[str, Any]:
    """Marks a domain (or the currently active CF domain if omitted) skipped for the session."""
    st_now = _read_state_file()
    eff_input = str(domain or "").strip() or str(st_now.get("domain") or st_now.get("domain_slug") or "tcdb.com")
    norm_domain, slug, _ = normalize_cf_domain(eff_input)
    cd_s = max(1, int(cooldown_seconds if cooldown_seconds is not None else 3600))
    skip_until = time.time() + float(cd_s)

    cleared_banner = False

    def _mutate(st: dict[str, Any]) -> None:
        nonlocal cleared_banner
        skips = st.get("skipped_domains")
        if not isinstance(skips, dict):
            skips = {}
            st["skipped_domains"] = skips
        skips[slug] = skip_until
        if bool(st.get("active")) and str(st.get("domain_slug") or "") in ("", slug):
            st["active"] = False
            st["domain"] = ""
            st["domain_slug"] = ""
            st["url"] = ""
            st["lane"] = ""
            st["reason"] = ""
            st["alert_id"] = ""
            st["started_at"] = 0.0
            cleared_banner = True

    with _STATE_LOCK:
        _SKIP_STATE_LOCAL[slug] = skip_until
    _sync_update_state(_mutate)
    if cleared_banner:
        _mirror_alert_clear()

    return {
        "ok": True,
        "success": True,
        "domain": norm_domain,
        "domain_slug": slug,
        "skipped": True,
        "skip_until": round(skip_until, 3),
        "status": get_cf_status(),
    }


def _default_stealth_browser_launcher(
    domain: str,
    slug: str,
    url: str,
    timeout_seconds: int,
    stop_event: threading.Event,
    cookie_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Opens SeleniumBase UC Stealth Browser for manual Cloudflare clearance on `url`."""
    try:
        from seleniumbase import SB
        from Core.scraper_engine import build_stealth_browser_chromium_args
    except Exception as exc:
        return {"ok": False, "error": f"Stealth browser unavailable: {exc}"}

    chrome_args = build_stealth_browser_chromium_args()
    profile_dir = _cache_system_dir() / f"sb_profile_{slug}"
    profile_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(10, int(timeout_seconds))
    try:
        with SB(uc=True, headless=False, user_data_dir=str(profile_dir), chromium_arg=chrome_args) as sb:
            sb.open(url)
            captured: dict[str, str] = {}
            ua_val = ""
            while time.monotonic() < deadline and not stop_event.is_set():
                try:
                    raw_cookies = sb.driver.get_cookies() or []
                    c_map = {str(c.get("name")): str(c.get("value")) for c in raw_cookies if c.get("name")}
                    if c_map.get("cf_clearance"):
                        captured = c_map
                        try:
                            ua_val = str(sb.driver.execute_script("return navigator.userAgent;") or "")
                        except Exception:
                            ua_val = ""
                        break
                except Exception:
                    pass
                stop_event.wait(0.5)
            if stop_event.is_set():
                return {"ok": False, "skipped": True, "error": "Cloudflare wait cancelled or skipped."}
            if not captured.get("cf_clearance"):
                return {"ok": False, "error": f"Timed out waiting for {domain} cf_clearance cookie."}
            saved = save_cf_cookies(domain, captured, ua_val, cookie_path=cookie_path)
            return {
                "ok": True,
                "cookies": captured,
                "user_agent": ua_val,
                "saved_at_utc": saved.get("saved_at_utc", ""),
                "path": saved.get("path", ""),
            }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def request_cf_clearance(
    domain_or_url: str,
    *,
    lane: str = "",
    reason: str = "",
    target_url: str = "",
    timeout_seconds: int = 180,
    browser_launcher: Optional[Callable[..., dict[str, Any]]] = None,
    stop_check: Optional[Callable[[], bool]] = None,
    existing_saved_at_utc: str = "",
    cookie_path: Optional[Path | str] = None,
    force_prompt: bool = False,
) -> dict[str, Any]:
    """
    Serialized app-wide Cloudflare clearance gate:
      1. If domain is already skipped for this session -> returns immediately (`skipped=True`).
      2. Acquires thread lock + cross-process lock (`cf_clearance.lock`).
      3. Re-checks skip flag and checks whether another worker already saved a FRESH
         `cf_clearance` cookie while we were waiting -> reuses immediately without prompting.
      4. Updates shared state (`active=True`, `waiting_count`, etc.) + mirrors alert.
      5. Launches `browser_launcher` (or Stealth Browser in live mode; strictly suppressed in pytest/test vault mode).
      6. Polls every 0.5s for fresh cookie capture, skip flag, `stop_check`, or timeout.
      7. Clears active state cleanly on exit.
    """
    global _WAITING_COUNT_LOCAL, _CF_SEQ

    domain, slug, default_url = normalize_cf_domain(domain_or_url)
    eff_url = str(target_url or "").strip() or default_url
    eff_reason = str(reason or f"Cloudflare verification required for {domain}").strip()
    wait_started_at = time.time()
    pre_ck = load_cf_cookies(domain, cookie_path=cookie_path)
    baseline_saved_utc = str(existing_saved_at_utc or pre_ck.get("saved_at_utc") or "")
    baseline_saved_ep = float(pre_ck.get("saved_at_epoch") or 0.0)

    if is_domain_skipped(domain):
        return {
            "ok": False,
            "cleared": False,
            "skipped": True,
            "reused": False,
            "domain": domain,
            "domain_slug": slug,
            "url": eff_url,
            "cookies": {},
            "user_agent": "",
            "error": f"{domain} Cloudflare clearance skipped for this session.",
        }

    def _inc_wait(delta: int) -> None:
        global _WAITING_COUNT_LOCAL
        with _STATE_LOCK:
            _WAITING_COUNT_LOCAL = max(0, _WAITING_COUNT_LOCAL + delta)
            st = _read_state_file()
            cur_w = max(0, int(st.get("waiting_count") or 0) + delta)
            st["waiting_count"] = max(cur_w, _WAITING_COUNT_LOCAL) if delta > 0 else cur_w
            _write_state_file(st)

    _inc_wait(1)
    entered_lock = False
    try:
        with _THREAD_LOCK:
            with _cfg.interprocess_file_lock(_lock_file_path(), timeout=max(10.0, float(timeout_seconds))):
                entered_lock = True
                if is_domain_skipped(domain):
                    return {
                        "ok": False,
                        "cleared": False,
                        "skipped": True,
                        "reused": False,
                        "domain": domain,
                        "domain_slug": slug,
                        "url": eff_url,
                        "cookies": {},
                        "user_agent": "",
                        "error": f"{domain} Cloudflare clearance skipped for this session.",
                    }

                # Check if a fresh cookie was captured while this caller was queued
                cur_ck = load_cf_cookies(domain, cookie_path=cookie_path)
                cur_saved_utc = str(cur_ck.get("saved_at_utc") or "")
                cur_saved_ep = float(cur_ck.get("saved_at_epoch") or 0.0)
                if not force_prompt and cur_ck.get("has_cf_clearance"):
                    is_newer_by_utc = bool(cur_saved_utc and cur_saved_utc != baseline_saved_utc)
                    is_newer_by_ep = bool(cur_saved_ep > max(baseline_saved_ep + 0.001, wait_started_at - 0.5))
                    if is_newer_by_utc or is_newer_by_ep:
                        return {
                            "ok": True,
                            "cleared": True,
                            "skipped": False,
                            "reused": True,
                            "domain": domain,
                            "domain_slug": slug,
                            "url": eff_url,
                            "cookies": dict(cur_ck.get("cookies") or {}),
                            "user_agent": str(cur_ck.get("user_agent") or ""),
                            "saved_at_utc": cur_saved_utc,
                            "error": None,
                        }

                # Suppress real browser in pytest / isolated test vault mode unless injected
                if browser_launcher is None and _is_isolated_no_browser_mode():
                    return {
                        "ok": False,
                        "cleared": False,
                        "skipped": False,
                        "reused": False,
                        "test_mode_no_browser": True,
                        "domain": domain,
                        "domain_slug": slug,
                        "url": eff_url,
                        "cookies": {},
                        "user_agent": "",
                        "error": "Stealth browser disabled in isolated test mode.",
                    }

                with _STATE_LOCK:
                    _CF_SEQ += 1
                    alert_id = f"cf_{slug}_{int(time.time() * 1000)}_{_CF_SEQ}"
                now_start = time.time()

                def _set_active(st: dict[str, Any]) -> None:
                    st["active"] = True
                    st["domain"] = domain
                    st["domain_slug"] = slug
                    st["url"] = eff_url
                    st["lane"] = str(lane or "")
                    st["reason"] = eff_reason
                    st["alert_id"] = alert_id
                    st["started_at"] = now_start

                _sync_update_state(_set_active)
                _mirror_alert_mark(eff_reason, domain)

                stop_ev = threading.Event()
                launcher_res: dict[str, Any] = {}
                launcher_done = threading.Event()

                def _run_launcher() -> None:
                    nonlocal launcher_res
                    try:
                        if browser_launcher is not None:
                            try:
                                out = browser_launcher(
                                    domain=domain,
                                    slug=slug,
                                    url=eff_url,
                                    timeout_seconds=int(timeout_seconds),
                                    stop_event=stop_ev,
                                    cookie_path=cookie_path,
                                )
                            except TypeError:
                                out = browser_launcher(eff_url, timeout_seconds)
                        else:
                            out = _default_stealth_browser_launcher(
                                domain, slug, eff_url, int(timeout_seconds), stop_ev, cookie_path=cookie_path
                            )
                        launcher_res = dict(out) if isinstance(out, dict) else {"ok": bool(out)}
                    except Exception as exc:
                        launcher_res = {"ok": False, "error": str(exc)}
                    finally:
                        launcher_done.set()

                t_br = threading.Thread(target=_run_launcher, name=f"cf-clearance-{slug}", daemon=True)
                t_br.start()

                deadline = time.monotonic() + max(1.0, float(timeout_seconds))
                try:
                    while time.monotonic() < deadline:
                        if is_domain_skipped(domain):
                            stop_ev.set()
                            return {
                                "ok": False,
                                "cleared": False,
                                "skipped": True,
                                "reused": False,
                                "domain": domain,
                                "domain_slug": slug,
                                "url": eff_url,
                                "cookies": {},
                                "user_agent": "",
                                "error": f"{domain} Cloudflare clearance skipped for this session.",
                            }
                        if callable(stop_check):
                            try:
                                if stop_check():
                                    stop_ev.set()
                                    return {
                                        "ok": False,
                                        "cleared": False,
                                        "skipped": False,
                                        "stopped": True,
                                        "reused": False,
                                        "domain": domain,
                                        "domain_slug": slug,
                                        "url": eff_url,
                                        "cookies": {},
                                        "user_agent": "",
                                        "error": "Stopped by user.",
                                    }
                            except Exception:
                                pass
                        if launcher_done.is_set():
                            break
                        # Also check if cookie was written externally while waiting
                        polled_ck = load_cf_cookies(domain, cookie_path=cookie_path)
                        if polled_ck.get("has_cf_clearance"):
                            p_utc = str(polled_ck.get("saved_at_utc") or "")
                            p_ep = float(polled_ck.get("saved_at_epoch") or 0.0)
                            if (p_utc and p_utc != baseline_saved_utc) or (p_ep > max(baseline_saved_ep + 0.001, now_start - 0.1)):
                                stop_ev.set()
                                return {
                                    "ok": True,
                                    "cleared": True,
                                    "skipped": False,
                                    "reused": False,
                                    "domain": domain,
                                    "domain_slug": slug,
                                    "url": eff_url,
                                    "cookies": dict(polled_ck.get("cookies") or {}),
                                    "user_agent": str(polled_ck.get("user_agent") or ""),
                                    "saved_at_utc": p_utc,
                                    "error": None,
                                }
                        launcher_done.wait(0.5)

                    if not launcher_done.is_set():
                        stop_ev.set()
                        return {
                            "ok": False,
                            "cleared": False,
                            "skipped": False,
                            "reused": False,
                            "domain": domain,
                            "domain_slug": slug,
                            "url": eff_url,
                            "cookies": {},
                            "user_agent": "",
                            "error": f"Timed out waiting for {domain} Cloudflare clearance.",
                        }

                    # Persist cookies if the launcher returned them directly without saving
                    l_cookies = launcher_res.get("cookies") if isinstance(launcher_res.get("cookies"), dict) else {}
                    l_ua = str(launcher_res.get("user_agent") or "")
                    if launcher_res.get("ok") and l_cookies.get("cf_clearance"):
                        latest_ck = load_cf_cookies(domain, cookie_path=cookie_path)
                        if not latest_ck.get("has_cf_clearance") or str(latest_ck.get("saved_at_utc") or "") == baseline_saved_utc:
                            saved = save_cf_cookies(domain, l_cookies, l_ua, cookie_path=cookie_path)
                            saved_utc = str(saved.get("saved_at_utc") or "")
                        else:
                            saved_utc = str(latest_ck.get("saved_at_utc") or "")
                        return {
                            "ok": True,
                            "cleared": True,
                            "skipped": False,
                            "reused": False,
                            "domain": domain,
                            "domain_slug": slug,
                            "url": eff_url,
                            "cookies": dict(l_cookies),
                            "user_agent": l_ua,
                            "saved_at_utc": saved_utc,
                            "error": None,
                        }

                    final_ck = load_cf_cookies(domain, cookie_path=cookie_path)
                    if launcher_res.get("ok") and final_ck.get("has_cf_clearance"):
                        return {
                            "ok": True,
                            "cleared": True,
                            "skipped": False,
                            "reused": False,
                            "domain": domain,
                            "domain_slug": slug,
                            "url": eff_url,
                            "cookies": dict(final_ck.get("cookies") or {}),
                            "user_agent": str(final_ck.get("user_agent") or ""),
                            "saved_at_utc": str(final_ck.get("saved_at_utc") or ""),
                            "error": None,
                        }

                    return {
                        "ok": False,
                        "cleared": False,
                        "skipped": bool(launcher_res.get("skipped", False)),
                        "reused": False,
                        "domain": domain,
                        "domain_slug": slug,
                        "url": eff_url,
                        "cookies": {},
                        "user_agent": "",
                        "error": str(launcher_res.get("error") or f"Cloudflare clearance failed for {domain}."),
                    }
                finally:
                    def _clear_active(st: dict[str, Any]) -> None:
                        if str(st.get("alert_id") or "") == alert_id:
                            st["active"] = False
                            st["domain"] = ""
                            st["domain_slug"] = ""
                            st["url"] = ""
                            st["lane"] = ""
                            st["reason"] = ""
                            st["alert_id"] = ""
                            st["started_at"] = 0.0

                    _sync_update_state(_clear_active)
                    _mirror_alert_clear()
    finally:
        _inc_wait(-1)
        _ = entered_lock


def reset_cf_state_for_tests() -> None:
    """Clears local & disk CF clearance queue/skip/banner state (used by pytest)."""
    global _WAITING_COUNT_LOCAL, _CF_SEQ
    with _STATE_LOCK:
        _WAITING_COUNT_LOCAL = 0
        _SKIP_STATE_LOCAL.clear()
        _ACTIVE_STATE_LOCAL.clear()
        _CF_SEQ = 0
        try:
            sf = _state_file_path()
            if sf.is_file():
                sf.unlink()
        except Exception:
            pass
    _mirror_alert_clear()
