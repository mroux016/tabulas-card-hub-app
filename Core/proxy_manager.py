from __future__ import annotations

from datetime import datetime
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

import requests

import Core.config as cfg

_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_SPAWNED_WIREPROXY_PIDS: set[int] = set()
_PIDS_LOCK = threading.Lock()
_LOCALHOST_HOSTS = {"127.0.0.1", "localhost", "::1"}
_TRACE_URL = "https://1.1.1.1/cdn-cgi/trace"

PROXY_QUARANTINE_COOLDOWNS_S: tuple[int, ...] = (900, 1800, 3600)  # 15m -> 30m -> 60m
PROXY_QUARANTINE_STRIKE_DECAY_S: float = 6 * 3600.0
_QUARANTINE_LOCK = threading.RLock()

DIRECT_PROXY_ID = "direct"
CAPABILITY_WEB = "web"
CAPABILITY_IMAGES = "images"
_TCDB_WEB_PROBE_URL = "https://www.tcdb.com/"
_TCDB_IMAGE_PROBE_URL = "https://www.tcdb.com/Images/Large/Baseball/449438/449438-26204101Fr.jpg"
_CAPABILITY_PROBE_TTL_S = 90.0
_CAPABILITY_PROBE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CAPABILITY_PROBE_LOCK = threading.Lock()


def is_direct_proxy(proxy_url: str) -> bool:
    """Returns True when `proxy_url` represents the built-in Direct (No Proxy) slot."""
    return str(proxy_url or "").strip().lower() in ("", "direct", "direct://")


def canonical_proxy_key(proxy_url: str) -> str:
    """Returns `'direct'` for Direct (No Proxy) or the normalized proxy URL."""
    if is_direct_proxy(proxy_url):
        return DIRECT_PROXY_ID
    return normalize_proxy_url(proxy_url)


def clear_capability_probe_cache() -> None:
    """Clears the in-memory TCDB capability probe TTL cache."""
    with _CAPABILITY_PROBE_LOCK:
        _CAPABILITY_PROBE_CACHE.clear()


def load_proxy_rotation_settings(settings_file: Optional[Path] = None) -> dict[str, Any]:
    """
    Loads scraper proxy settings (`scraper_proxy_pool`, `include_direct_in_rotation`)
    with safe defaults (`include_direct_in_rotation=True`).
    """
    base = dict(cfg.load_scraper_settings(settings_file=settings_file) or {})
    base.setdefault("scraper_proxy_pool", [])
    raw_inc = base.get("include_direct_in_rotation", True)
    base["include_direct_in_rotation"] = bool(raw_inc) if raw_inc is not None else True
    return base


def save_proxy_rotation_settings(payload: dict, settings_file: Optional[Path] = None) -> dict[str, Any]:
    """Atomically persists `scraper_proxy_pool` and `include_direct_in_rotation` (routed to Sandbox_Data in sandbox mode)."""
    raw_target = Path(settings_file) if settings_file is not None else Path(cfg.SCRAPER_SETTINGS_FILE)
    target = cfg.resolve_sandbox_write_path(raw_target)
    current = load_proxy_rotation_settings(settings_file=target)
    if isinstance(payload, dict):
        if "scraper_proxy_pool" in payload:
            current["scraper_proxy_pool"] = cfg.normalize_proxy_pool(payload.get("scraper_proxy_pool"))
        if "include_direct_in_rotation" in payload:
            current["include_direct_in_rotation"] = bool(payload.get("include_direct_in_rotation"))
    target.parent.mkdir(parents=True, exist_ok=True)
    cfg.atomic_write_text(target, json.dumps(current, indent=2), encoding="utf-8")
    return current


def normalize_proxy_url(proxy_url: str) -> str:
    """Normalizes a proxy URL string, defaulting scheme to `http://` when omitted."""
    raw = str(proxy_url or "").strip().rstrip("/")
    if not raw or raw.lower() in ("direct", "direct://"):
        return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    return raw


def _parse_proxy_host_port(proxy_url: str) -> tuple[str, int, str]:
    norm = normalize_proxy_url(proxy_url)
    if not norm:
        return ("", 0, "http")
    parsed = urlparse(norm)
    host = str(parsed.hostname or "").strip()
    port = int(parsed.port or 0)
    scheme = (parsed.scheme or "http").lower()
    return (host, port, scheme)


def is_localhost_proxy(proxy_url: str) -> bool:
    """Returns True when `proxy_url` targets a loopback interface (`127.0.0.1`, `localhost`, `::1`)."""
    host, _, _ = _parse_proxy_host_port(proxy_url)
    return host.lower() in _LOCALHOST_HOSTS


def _tcp_port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    if not host or port <= 0:
        return False
    try:
        with socket.create_connection((host, int(port)), timeout=float(timeout)):
            return True
    except Exception:
        return False


def _build_proxy_profile_dict(
    proxy_url: str = "",
    conf_path: str = "",
    wg_config: str = "",
) -> dict:
    """Builds a normalized proxy profile metadata dict from URL and optional wireproxy config details."""
    norm_url = normalize_proxy_url(proxy_url)
    if not norm_url:
        return {
            "id": "direct",
            "name": "Direct (No Proxy)",
            "proxy_url": "",
            "host_port": "",
            "conf_name": "",
            "wg_config": "",
            "is_direct": True,
        }

    host, port, _ = _parse_proxy_host_port(norm_url)
    host_port = f"{host}:{port}" if (host and port > 0) else (host or norm_url)
    conf_s = str(conf_path or "").strip()
    conf_name = Path(conf_s).name if conf_s else ""
    conf_stem = Path(conf_s).stem if conf_s else ""
    wg_clean = str(wg_config or "").strip()
    wg_stem = Path(wg_clean).stem if wg_clean else ""

    if conf_stem and wg_stem:
        profile_id = conf_stem
        profile_name = conf_stem if wg_stem.lower() == conf_stem.lower() else f"{conf_stem} ({wg_stem})"
    elif conf_stem:
        profile_id = conf_stem
        profile_name = conf_stem
    elif wg_stem:
        profile_id = wg_stem
        profile_name = wg_stem
    else:
        profile_id = host_port
        profile_name = host_port

    return {
        "id": profile_id,
        "name": profile_name,
        "proxy_url": norm_url,
        "host_port": host_port,
        "conf_name": conf_name,
        "wg_config": wg_clean,
        "is_direct": False,
    }


def format_proxy_profile_display(profile: Optional[dict]) -> str:
    """Formats a resolved proxy profile dict into a concise human-readable display string."""
    if not isinstance(profile, dict) or profile.get("is_direct"):
        return "Direct (No Proxy)"
    name = str(profile.get("name") or "").strip()
    hp = str(profile.get("host_port") or "").strip()
    if name and hp and hp not in name:
        return f"{name} ({hp})"
    return name or hp or "Direct (No Proxy)"


def resolve_proxy_profile_label(
    proxy_url: str = "",
    configs: Optional[dict] = None,
    proxy_dir: Optional[str | Path] = None,
) -> dict:
    """
    Derives a human-readable proxy profile label/ID from `proxy_url` and discovered
    wireproxy configs (`wp*.conf` / `WGConfig` stem, `host:port`, or `"Direct (No Proxy)"`
    when empty).
    """
    norm_url = normalize_proxy_url(proxy_url)
    if not norm_url:
        return _build_proxy_profile_dict("")

    cfg_map: dict = {}
    if configs is None:
        if is_localhost_proxy(norm_url) or proxy_dir is not None:
            try:
                cfg_map = discover_wireproxy_configs(proxy_dir=proxy_dir).get("configs", {}) or {}
            except Exception:
                cfg_map = {}
    elif isinstance(configs, dict):
        if isinstance(configs.get("configs"), dict):
            cfg_map = configs["configs"]
        else:
            cfg_map = configs

    matched_entry = cfg_map.get(norm_url) or cfg_map.get(str(proxy_url or "").strip())
    if matched_entry is None and cfg_map:
        host, port, _ = _parse_proxy_host_port(norm_url)
        target_hp = (host.lower(), port) if (host and port > 0) else None
        if target_hp is not None:
            for k_url, entry in cfg_map.items():
                kh, kp, _ = _parse_proxy_host_port(str(k_url or ""))
                if (kh.lower(), kp) == target_hp:
                    matched_entry = entry
                    break
                if isinstance(entry, dict) and entry.get("bind_address"):
                    bh, bp, _ = _parse_proxy_host_port(str(entry.get("bind_address") or ""))
                    if (bh.lower(), bp) == target_hp:
                        matched_entry = entry
                        break

    conf_path = ""
    wg_config = ""
    if isinstance(matched_entry, dict):
        conf_path = str(matched_entry.get("conf_path") or matched_entry.get("conf_name") or "").strip()
        wg_config = str(matched_entry.get("wg_config") or "").strip()
    elif isinstance(matched_entry, str):
        conf_path = matched_entry.strip()

    return _build_proxy_profile_dict(norm_url, conf_path=conf_path, wg_config=wg_config)


def discover_wireproxy_configs(proxy_dir: Optional[str | Path] = None) -> dict:
    """
    Dynamically scans `proxy_dir` (defaults to `Core.config.PROXY_DIR`) for `wireproxy.exe`
    and all `wp*.conf` files, parsing each file's `BindAddress` and `WGConfig` target into
    `http(s)/socks5://<host>:<port> -> conf_path`.
    """
    pdir = Path(proxy_dir) if proxy_dir is not None else Path(cfg.PROXY_DIR)
    if proxy_dir is None and (not pdir.is_dir() or (not (pdir / "wireproxy.exe").is_file() and not any(pdir.glob("wp*.conf")))):
        for cand_root in (cfg.get_live_base_dir(), Path(cfg.BASE_DIR)):
            cand_pdir = Path(cand_root) / "Proxy"
            if cand_pdir.is_dir() and ((cand_pdir / "wireproxy.exe").is_file() or any(cand_pdir.glob("wp*.conf"))):
                pdir = cand_pdir
                break
    exe_path = pdir / "wireproxy.exe"
    proxies: dict[str, str] = {}
    configs: dict[str, dict] = {}
    profiles: dict[str, dict] = {}

    if pdir.is_dir():
        for conf_path in sorted(pdir.glob("wp*.conf")):
            if not conf_path.is_file():
                continue
            try:
                text = conf_path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue

            current_section = ""
            wg_config = ""
            entries: list[tuple[str, str]] = []
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or line.startswith(";"):
                    continue
                if line.startswith("[") and line.endswith("]"):
                    current_section = line[1:-1].strip().lower()
                    continue
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key_low = key.strip().lower()
                val_clean = val.split("#", 1)[0].split(";", 1)[0].strip().strip('"').strip("'")
                if key_low == "wgconfig":
                    wg_config = val_clean
                elif key_low == "bindaddress" and val_clean:
                    scheme = "socks5" if "socks" in current_section else "http"
                    entries.append((scheme, val_clean))

            for scheme, bind_addr in entries:
                proxy_url = normalize_proxy_url(f"{scheme}://{bind_addr}")
                if not proxy_url:
                    continue
                prof = _build_proxy_profile_dict(proxy_url, conf_path=str(conf_path), wg_config=wg_config)
                proxies[proxy_url] = str(conf_path)
                profiles[proxy_url] = prof
                configs[proxy_url] = {
                    "proxy_url": proxy_url,
                    "conf_path": str(conf_path),
                    "conf_name": prof["conf_name"],
                    "bind_address": bind_addr,
                    "wg_config": wg_config,
                    "scheme": scheme,
                    "profile_id": prof["id"],
                    "profile_name": prof["name"],
                    "profile": prof,
                }

    return {
        "proxy_dir": str(pdir),
        "exe_path": str(exe_path) if exe_path.is_file() else "",
        "proxies": proxies,
        "configs": configs,
        "profiles": profiles,
    }


def kill_wireproxy_processes() -> bool:
    """
    Cleanly terminates running `wireproxy.exe` instances on Windows (via `taskkill /F /IM wireproxy.exe`
    with `CREATE_NO_WINDOW`) and any tracked spawned PIDs.
    """
    ok = True
    is_win = sys.platform.startswith("win")
    if is_win:
        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "wireproxy.exe"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
                timeout=10,
                check=False,
            )
        except Exception:
            ok = False

    with _PIDS_LOCK:
        pids = list(_SPAWNED_WIREPROXY_PIDS)
        _SPAWNED_WIREPROXY_PIDS.clear()

    if not is_win:
        for pid in pids:
            try:
                os.kill(int(pid), signal.SIGTERM)
            except Exception:
                pass
    return ok


def launch_wireproxy_config(
    exe_path: str | Path,
    conf_path: str | Path,
    proxy_dir: str | Path,
) -> dict:
    """
    Validates `conf_path` syntax (`wireproxy.exe -c <conf> -n`) and starts `wireproxy.exe -c <conf>`
    detached in the background with `CREATE_NO_WINDOW` and `cwd=proxy_dir`.
    """
    exe_s = str(exe_path or "").strip()
    conf_s = str(conf_path or "").strip()
    cwd_s = str(proxy_dir or Path(conf_s).parent)
    if not exe_s or not conf_s:
        return {"ok": False, "pid": None, "conf_path": conf_s, "error": "Missing wireproxy executable or config path"}

    is_win = sys.platform.startswith("win")
    check_flags = _CREATE_NO_WINDOW if is_win else 0
    spawn_flags = (_CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP) if is_win else 0

    try:
        chk = subprocess.run(
            [exe_s, "-c", conf_s, "-n"],
            cwd=cwd_s,
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=check_flags,
            check=False,
        )
        if int(getattr(chk, "returncode", 0) or 0) != 0:
            err_msg = (chk.stderr or chk.stdout or f"exit code {chk.returncode}").strip()
            return {
                "ok": False,
                "pid": None,
                "conf_path": conf_s,
                "error": f"Config syntax check failed: {err_msg.splitlines()[0]}",
            }
    except Exception as e:
        return {
            "ok": False,
            "pid": None,
            "conf_path": conf_s,
            "error": f"Config syntax check error: {str(e).splitlines()[0]}",
        }

    try:
        proc = subprocess.Popen(
            [exe_s, "-c", conf_s],
            cwd=cwd_s,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            creationflags=spawn_flags,
        )
        pid = getattr(proc, "pid", None)
        if pid is not None:
            with _PIDS_LOCK:
                _SPAWNED_WIREPROXY_PIDS.add(int(pid))
        return {"ok": True, "pid": pid, "conf_path": conf_s, "error": ""}
    except Exception as e:
        return {
            "ok": False,
            "pid": None,
            "conf_path": conf_s,
            "error": f"Failed to start wireproxy: {str(e).splitlines()[0]}",
        }


def validate_proxy(proxy_url: str, timeout: float = 6.0) -> dict:
    """
    Performs a quick TCP reachability check (skipped for Direct) followed by a lightweight
    `https://1.1.1.1/cdn-cgi/trace` request. Returns `{proxy, ok, ip, colo, loc, latency_ms, error, is_direct}`.
    """
    t0 = time.time()
    if is_direct_proxy(proxy_url):
        try:
            resp = requests.get(_TRACE_URL, timeout=float(timeout or 6.0))
            elapsed_ms = int((time.time() - t0) * 1000)
            code = int(getattr(resp, "status_code", 0) or 0)
            if code != 200:
                return {
                    "proxy": "",
                    "ok": False,
                    "ip": "",
                    "colo": "",
                    "loc": "",
                    "latency_ms": elapsed_ms,
                    "error": f"Trace HTTP {code}",
                    "is_direct": True,
                }
            kv: dict[str, str] = {}
            for line in str(getattr(resp, "text", "") or "").splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    kv[k.strip()] = v.strip()
            ip = kv.get("ip", "")
            colo = kv.get("colo", "")
            loc = kv.get("loc", "")
            if not ip:
                return {
                    "proxy": "",
                    "ok": False,
                    "ip": "",
                    "colo": colo,
                    "loc": loc,
                    "latency_ms": elapsed_ms,
                    "error": "Trace response missing ip",
                    "is_direct": True,
                }
            return {
                "proxy": "",
                "ok": True,
                "ip": ip,
                "colo": colo,
                "loc": loc,
                "latency_ms": elapsed_ms,
                "error": "",
                "is_direct": True,
            }
        except Exception as e:
            elapsed_ms = int((time.time() - t0) * 1000)
            err_line = (str(e) or type(e).__name__).splitlines()[0]
            return {
                "proxy": "",
                "ok": False,
                "ip": "",
                "colo": "",
                "loc": "",
                "latency_ms": elapsed_ms,
                "error": err_line,
                "is_direct": True,
            }

    norm_url = normalize_proxy_url(proxy_url)
    host, port, _ = _parse_proxy_host_port(norm_url)
    if not norm_url or not host or port <= 0:
        return {
            "proxy": norm_url or str(proxy_url or ""),
            "ok": False,
            "ip": "",
            "colo": "",
            "loc": "",
            "latency_ms": 0,
            "error": "Invalid proxy URL",
            "is_direct": False,
        }

    if not _tcp_port_open(host, port, timeout=min(2.0, max(0.3, float(timeout or 6.0)))):
        elapsed_ms = int((time.time() - t0) * 1000)
        return {
            "proxy": norm_url,
            "ok": False,
            "ip": "",
            "colo": "",
            "loc": "",
            "latency_ms": elapsed_ms,
            "error": f"TCP port unreachable ({host}:{port})",
            "is_direct": False,
        }

    try:
        resp = requests.get(
            _TRACE_URL,
            proxies={"http": norm_url, "https": norm_url},
            timeout=float(timeout or 6.0),
        )
        elapsed_ms = int((time.time() - t0) * 1000)
        code = int(getattr(resp, "status_code", 0) or 0)
        if code != 200:
            return {
                "proxy": norm_url,
                "ok": False,
                "ip": "",
                "colo": "",
                "loc": "",
                "latency_ms": elapsed_ms,
                "error": f"Trace HTTP {code}",
                "is_direct": False,
            }

        kv = {}
        for line in str(getattr(resp, "text", "") or "").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
        ip = kv.get("ip", "")
        colo = kv.get("colo", "")
        loc = kv.get("loc", "")
        if not ip:
            return {
                "proxy": norm_url,
                "ok": False,
                "ip": "",
                "colo": colo,
                "loc": loc,
                "latency_ms": elapsed_ms,
                "error": "Trace response missing ip",
                "is_direct": False,
            }
        return {
            "proxy": norm_url,
            "ok": True,
            "ip": ip,
            "colo": colo,
            "loc": loc,
            "latency_ms": elapsed_ms,
            "error": "",
            "is_direct": False,
        }
    except Exception as e:
        elapsed_ms = int((time.time() - t0) * 1000)
        err_line = (str(e) or type(e).__name__).splitlines()[0]
        return {
            "proxy": norm_url,
            "ok": False,
            "ip": "",
            "colo": "",
            "loc": "",
            "latency_ms": elapsed_ms,
            "error": err_line,
            "is_direct": False,
        }


def probe_tcdb_capabilities(
    proxy_url: str,
    *,
    timeout: float = 5.0,
    force_refresh: bool = False,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """
    Lightweight TCDB capability probe checking both `web` (HTML/checklist reachability)
    and `images` (`/Images/Large/` access) with a short timeout and 90s TTL cache.
    """
    now_ts = float(now if now is not None else time.time())
    ckey = canonical_proxy_key(proxy_url)
    if not force_refresh:
        with _CAPABILITY_PROBE_LOCK:
            cached = _CAPABILITY_PROBE_CACHE.get(ckey)
            if cached is not None and (now_ts - cached[0]) < _CAPABILITY_PROBE_TTL_S:
                out_c = dict(cached[1])
                out_c["cached"] = True
                return out_c

    eff_timeout = min(5.0, max(1.0, float(timeout or 5.0)))
    req_proxies = {} if is_direct_proxy(proxy_url) else {"http": normalize_proxy_url(proxy_url), "https": normalize_proxy_url(proxy_url)}
    base_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": _TCDB_WEB_PROBE_URL,
    }
    hardblock_markers = (
        "sorry, you have been blocked",
        "attention required",
        "you have been blocked",
        "access denied",
        "error 1020",
    )
    soft_cf_markers = (
        "just a moment",
        "cf-browser-verification",
        "challenge-platform",
    )

    web_ok = False
    web_code = 0
    web_err = ""
    try:
        r_web = requests.get(
            _TCDB_WEB_PROBE_URL,
            proxies=req_proxies or None,
            headers=base_headers,
            timeout=eff_timeout,
        )
        web_code = int(getattr(r_web, "status_code", 0) or 0)
        body_low = str(getattr(r_web, "text", "") or "")[:2000].lower()
        is_hard = any(m in body_low for m in hardblock_markers)
        is_soft = any(m in body_low for m in soft_cf_markers)
        if web_code == 200 and not is_hard:
            web_ok = True
        elif web_code == 403 and is_soft and not is_hard:
            web_ok = True
        else:
            web_err = f"Web HTTP {web_code}" + (" (CF hardblock)" if is_hard else "")
    except Exception as exc:
        web_err = (str(exc) or type(exc).__name__).splitlines()[0]

    images_ok = False
    img_code = 0
    img_err = ""
    img_headers = {
        **base_headers,
        "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        "Sec-Fetch-Dest": "image",
        "Sec-Fetch-Mode": "no-cors",
        "Sec-Fetch-Site": "same-origin",
    }
    try:
        r_img = requests.get(
            _TCDB_IMAGE_PROBE_URL,
            proxies=req_proxies or None,
            headers=img_headers,
            timeout=eff_timeout,
        )
        img_code = int(getattr(r_img, "status_code", 0) or 0)
        ct = str((getattr(r_img, "headers", None) or {}).get("Content-Type", "")).lower()
        img_body_low = str(getattr(r_img, "text", "") or "")[:1200].lower()
        is_cf_img = any(m in img_body_low for m in (hardblock_markers + soft_cf_markers))
        if img_code == 404:
            images_ok = True
        elif img_code == 200 and ("image" in ct or not is_cf_img):
            images_ok = True
        else:
            img_err = f"Images HTTP {img_code}" + (" (CF block)" if (img_code == 403 or is_cf_img) else "")
    except Exception as exc:
        img_err = (str(exc) or type(exc).__name__).splitlines()[0]

    res_obj = {
        "web_ok": web_ok,
        "images_ok": images_ok,
        "web_status_code": web_code,
        "images_status_code": img_code,
        "web_error": web_err,
        "images_error": img_err,
        "checked_at": now_ts,
        "cached": False,
    }
    with _CAPABILITY_PROBE_LOCK:
        _CAPABILITY_PROBE_CACHE[ckey] = (now_ts, dict(res_obj))
    return res_obj


def _dedupe_pool(configured_pool: Iterable[str] | str | None) -> list[str]:
    if configured_pool is None:
        return []
    raw_items = (
        re.split(r"[\r\n,;]+", configured_pool)
        if isinstance(configured_pool, str)
        else list(configured_pool)
    )
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        norm = normalize_proxy_url(str(item or ""))
        if not norm or norm in seen:
            continue
        seen.add(norm)
        out.append(norm)
    return out


def _match_configs_for_proxies(local_proxies: list[str], discovered_proxies: dict[str, str]) -> dict[str, str]:
    """Matches configured localhost proxy URLs to discovered `wp*.conf` paths by URL or host:port."""
    matched: dict[str, str] = {}
    by_host_port: dict[tuple[str, int], str] = {}
    for d_url, d_conf in discovered_proxies.items():
        h, p, _ = _parse_proxy_host_port(d_url)
        if h and p > 0:
            by_host_port[(h.lower(), p)] = d_conf

    for lp in local_proxies:
        if lp in discovered_proxies:
            matched[lp] = discovered_proxies[lp]
            continue
        h, p, _ = _parse_proxy_host_port(lp)
        hp_key = (h.lower(), p)
        if hp_key in by_host_port:
            matched[lp] = by_host_port[hp_key]

    return matched


def _attach_profile_metadata(results: list[dict], pool: list[str], configs: Optional[dict] = None) -> dict[str, dict]:
    """Attaches resolved profile metadata (`profile_id`, `profile_name`, `profile`, `is_direct`) onto each result dict."""
    profiles_map: dict[str, dict] = {}
    for p in pool:
        key = canonical_proxy_key(p)
        profiles_map[p] = resolve_proxy_profile_label("" if key == DIRECT_PROXY_ID else p, configs=configs)
    for res in results:
        raw_p = str(res.get("proxy") or "").strip()
        is_dir = bool(res.get("is_direct")) or is_direct_proxy(raw_p)
        lookup_url = "" if is_dir else raw_p
        prof = profiles_map.get(lookup_url) or resolve_proxy_profile_label(lookup_url, configs=configs)
        profiles_map[lookup_url] = prof
        res["profile_id"] = prof["id"]
        res["profile_name"] = prof["name"]
        res["profile"] = prof
        res["is_direct"] = bool(prof.get("is_direct", is_dir))
    return profiles_map


def get_proxy_quarantine_path(quarantine_file: Optional[str | Path] = None) -> Path:
    """Resolves `Cache/System/proxy_quarantine.json` honoring sandbox & test overrides."""
    if quarantine_file is not None:
        return Path(quarantine_file)
    live_base = Path(cfg.get_live_base_dir())
    raw_p = live_base / "Cache" / "System" / "proxy_quarantine.json"
    return cfg.resolve_sandbox_write_path(raw_p)


def format_cooldown_eta(remaining_seconds: int, now: Optional[float] = None) -> str:
    """Formats a remaining cooldown duration with wall-clock ETA."""
    rem = max(0, int(remaining_seconds or 0))
    now_ts = float(now if now is not None else time.time())
    eta_dt = datetime.fromtimestamp(now_ts + rem)
    mins, secs = divmod(rem, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        dur_s = f"{hrs}h {mins}m {secs}s"
    elif mins > 0:
        dur_s = f"{mins}m {secs}s"
    else:
        dur_s = f"{secs}s"
    return f"{dur_s} (ETA {eta_dt.strftime('%H:%M:%S')})"


def _normalize_capability_quarantine_entry(key: str, raw_ent: dict[str, Any]) -> dict[str, Any]:
    """Normalizes legacy v1 or v2 capability-scoped quarantine entries."""
    is_dir = key == DIRECT_PROXY_ID or bool(raw_ent.get("is_direct"))
    out: dict[str, Any] = {
        "proxy_url": "" if is_dir else key,
        "profile_key": key,
        "is_direct": is_dir,
        "profile_id": str(raw_ent.get("profile_id") or (DIRECT_PROXY_ID if is_dir else "")),
        "profile_name": str(raw_ent.get("profile_name") or ("Direct (No Proxy)" if is_dir else "")),
        "capabilities": {},
    }
    raw_caps = raw_ent.get("capabilities")
    if isinstance(raw_caps, dict):
        for cap_name in (CAPABILITY_WEB, CAPABILITY_IMAGES):
            c_ent = raw_caps.get(cap_name)
            if isinstance(c_ent, dict):
                out["capabilities"][cap_name] = {
                    "strikes": max(0, int(c_ent.get("strikes") or 0)),
                    "cooldown_seconds": max(0, int(c_ent.get("cooldown_seconds") or 0)),
                    "quarantined_at": float(c_ent.get("quarantined_at") or 0.0),
                    "quarantined_until": float(c_ent.get("quarantined_until") or 0.0),
                    "reason": str(c_ent.get("reason") or ""),
                }
    elif float(raw_ent.get("quarantined_until") or 0.0) > 0.0 or int(raw_ent.get("strikes") or 0) > 0:
        legacy_cap = {
            "strikes": max(0, int(raw_ent.get("strikes") or 0)),
            "cooldown_seconds": max(0, int(raw_ent.get("cooldown_seconds") or 0)),
            "quarantined_at": float(raw_ent.get("quarantined_at") or 0.0),
            "quarantined_until": float(raw_ent.get("quarantined_until") or 0.0),
            "reason": str(raw_ent.get("reason") or ""),
        }
        out["capabilities"][CAPABILITY_WEB] = dict(legacy_cap)
        out["capabilities"][CAPABILITY_IMAGES] = dict(legacy_cap)
    return out


def load_proxy_quarantine(
    quarantine_file: Optional[str | Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Loads persisted capability-scoped proxy WAF quarantine state safely under lock."""
    _ = now
    target = get_proxy_quarantine_path(quarantine_file)
    lock_p = target.with_suffix(".json.lock")
    with _QUARANTINE_LOCK, cfg.interprocess_file_lock(lock_p):
        if target.exists():
            try:
                raw = json.loads(target.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    profs = raw.get("profiles") if isinstance(raw.get("profiles"), dict) else {}
                    clean_profs: dict[str, dict[str, Any]] = {}
                    for k, v in profs.items():
                        ck = canonical_proxy_key(str(k or ""))
                        if ck and isinstance(v, dict):
                            clean_profs[ck] = _normalize_capability_quarantine_entry(ck, v)
                    return {
                        "schema_version": 2,
                        "updated_at": float(raw.get("updated_at") or 0.0),
                        "profiles": clean_profs,
                    }
            except Exception:
                pass
    return {"schema_version": 2, "updated_at": 0.0, "profiles": {}}


def save_proxy_quarantine(
    state: dict[str, Any],
    quarantine_file: Optional[str | Path] = None,
) -> Path:
    """Atomically persists `Cache/System/proxy_quarantine.json` via `.tmp` + `os.replace`."""
    target = get_proxy_quarantine_path(quarantine_file)
    lock_p = target.with_suffix(".json.lock")
    payload = {
        "schema_version": 2,
        "updated_at": float(state.get("updated_at") or time.time()),
        "profiles": dict(state.get("profiles") or {}),
    }
    with _QUARANTINE_LOCK, cfg.interprocess_file_lock(lock_p):
        target.parent.mkdir(parents=True, exist_ok=True)
        cfg.atomic_write_text(target, json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return target


def get_proxy_quarantine_info(
    proxy_url: str,
    *,
    capability: Optional[str] = None,
    state: Optional[dict[str, Any]] = None,
    quarantine_file: Optional[str | Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Returns per-proxy capability-scoped quarantine status and remaining cooldown seconds."""
    ckey = canonical_proxy_key(proxy_url)
    is_dir = ckey == DIRECT_PROXY_ID
    disp_url = "" if is_dir else ckey
    now_ts = float(now if now is not None else time.time())
    st = state if isinstance(state, dict) else load_proxy_quarantine(quarantine_file=quarantine_file, now=now_ts)
    ent = (st.get("profiles") or {}).get(ckey)
    caps = (ent.get("capabilities") or {}) if isinstance(ent, dict) else {}

    def _cap_snap(cap_name: str) -> dict[str, Any]:
        c = caps.get(cap_name)
        if not isinstance(c, dict):
            return {"quarantined": False, "remaining_seconds": 0, "strikes": 0, "cooldown_seconds": 0, "quarantined_at": 0.0, "quarantined_until": 0.0, "reason": ""}
        qu = float(c.get("quarantined_until") or 0.0)
        rem = max(0, int(math.ceil(qu - now_ts))) if qu > now_ts else 0
        return {
            "quarantined": rem > 0,
            "remaining_seconds": rem,
            "strikes": max(0, int(c.get("strikes") or 0)),
            "cooldown_seconds": max(0, int(c.get("cooldown_seconds") or 0)),
            "quarantined_at": float(c.get("quarantined_at") or 0.0),
            "quarantined_until": qu,
            "reason": str(c.get("reason") or ""),
        }

    w_snap = _cap_snap(CAPABILITY_WEB)
    i_snap = _cap_snap(CAPABILITY_IMAGES)

    cap_filter = str(capability or "").strip().lower()
    if cap_filter == CAPABILITY_WEB:
        sel_snap = w_snap
    elif cap_filter == CAPABILITY_IMAGES:
        # Web quarantine also blocks images
        if w_snap["quarantined"] and (not i_snap["quarantined"] or w_snap["quarantined_until"] >= i_snap["quarantined_until"]):
            sel_snap = w_snap
        else:
            sel_snap = i_snap
    else:
        active_caps = [s for s in (w_snap, i_snap) if s["quarantined"]]
        if active_caps:
            sel_snap = max(active_caps, key=lambda s: s["remaining_seconds"])
        else:
            sel_snap = max((w_snap, i_snap), key=lambda s: (s["strikes"], s["quarantined_until"]))

    return {
        "proxy_url": disp_url,
        "profile_key": ckey,
        "is_direct": is_dir,
        "quarantined": bool(sel_snap["quarantined"]),
        "remaining_seconds": int(sel_snap["remaining_seconds"]),
        "strikes": int(sel_snap["strikes"]),
        "cooldown_seconds": int(sel_snap["cooldown_seconds"]),
        "quarantined_at": float(sel_snap["quarantined_at"]),
        "quarantined_until": float(sel_snap["quarantined_until"]),
        "reason": str(sel_snap["reason"]),
        "web_quarantined": bool(w_snap["quarantined"]),
        "images_quarantined": bool(i_snap["quarantined"] or w_snap["quarantined"]),
        "web_quarantine_remaining_s": int(w_snap["remaining_seconds"]),
        "images_quarantine_remaining_s": int(max(i_snap["remaining_seconds"], w_snap["remaining_seconds"])),
        "web_strikes": int(w_snap["strikes"]),
        "images_strikes": int(i_snap["strikes"]),
        "web_quarantined_until": float(w_snap["quarantined_until"]),
        "images_quarantined_until": float(max(i_snap["quarantined_until"], w_snap["quarantined_until"])),
        "web_reason": str(w_snap["reason"]),
        "images_reason": str(i_snap["reason"] or w_snap["reason"]),
    }


def quarantine_proxy_profile(
    proxy_url: str,
    reason: str = "Cloudflare WAF hardblock",
    *,
    capability: str = "both",
    quarantine_file: Optional[str | Path] = None,
    now: Optional[float] = None,
    configs: Optional[dict] = None,
    proxy_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """
    Quarantines a proxy profile (including `'direct'`) for `capability` (`'images'` or `'both'`)
    on Cloudflare WAF `[HARDBLOCK]` / `403_cf_block` with escalating cooldowns (`15m` -> `30m` -> `60m`).
    """
    ckey = canonical_proxy_key(proxy_url)
    is_dir = ckey == DIRECT_PROXY_ID
    disp_url = "" if is_dir else ckey
    now_ts = float(now if now is not None else time.time())
    cap_norm = str(capability or "both").strip().lower()
    target_caps = (CAPABILITY_IMAGES,) if cap_norm == CAPABILITY_IMAGES else (CAPABILITY_WEB, CAPABILITY_IMAGES)

    target = get_proxy_quarantine_path(quarantine_file)
    lock_p = target.with_suffix(".json.lock")
    with _QUARANTINE_LOCK, cfg.interprocess_file_lock(lock_p):
        st = load_proxy_quarantine(quarantine_file=target, now=now_ts)
        profs = st.setdefault("profiles", {})
        prev_ent = profs.get(ckey) if isinstance(profs.get(ckey), dict) else {}
        prev_caps = prev_ent.get("capabilities") if isinstance(prev_ent.get("capabilities"), dict) else {}
        new_caps = {k: dict(v) for k, v in prev_caps.items() if isinstance(v, dict)}

        prof_meta = resolve_proxy_profile_label(disp_url, configs=configs, proxy_dir=proxy_dir)
        for cap_name in target_caps:
            prev_c = new_caps.get(cap_name)
            if isinstance(prev_c, dict):
                prev_until = float(prev_c.get("quarantined_until") or 0.0)
                if (now_ts - prev_until) <= PROXY_QUARANTINE_STRIKE_DECAY_S:
                    strikes = max(1, int(prev_c.get("strikes") or 0) + 1)
                else:
                    strikes = 1
            else:
                strikes = 1
            cd_idx = min(strikes - 1, len(PROXY_QUARANTINE_COOLDOWNS_S) - 1)
            cooldown_s = int(PROXY_QUARANTINE_COOLDOWNS_S[cd_idx])
            new_caps[cap_name] = {
                "strikes": strikes,
                "cooldown_seconds": cooldown_s,
                "quarantined_at": now_ts,
                "quarantined_until": now_ts + float(cooldown_s),
                "reason": str(reason or "Cloudflare WAF hardblock").strip(),
            }

        profs[ckey] = {
            "proxy_url": disp_url,
            "profile_key": ckey,
            "is_direct": is_dir,
            "profile_id": prof_meta["id"],
            "profile_name": prof_meta["name"],
            "capabilities": new_caps,
        }
        st["updated_at"] = now_ts
        save_proxy_quarantine(st, quarantine_file=target)

    info = get_proxy_quarantine_info(
        disp_url,
        capability=(CAPABILITY_IMAGES if cap_norm == CAPABILITY_IMAGES else None),
        state=st,
        now=now_ts,
    )
    info["capability"] = cap_norm
    info["profile_id"] = prof_meta["id"]
    info["profile_name"] = prof_meta["name"]
    info["capabilities"] = new_caps
    return info


def clear_proxy_quarantine(
    proxy_url: Optional[str] = None,
    *,
    capability: Optional[str] = None,
    quarantine_file: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Clears quarantine state for `proxy_url` (or all proxies when `proxy_url` is None)."""
    target = get_proxy_quarantine_path(quarantine_file)
    lock_p = target.with_suffix(".json.lock")
    cap_norm = str(capability or "").strip().lower()
    with _QUARANTINE_LOCK, cfg.interprocess_file_lock(lock_p):
        st = load_proxy_quarantine(quarantine_file=target)
        profs = st.setdefault("profiles", {})
        if proxy_url is None:
            if cap_norm in (CAPABILITY_WEB, CAPABILITY_IMAGES):
                for ent in profs.values():
                    if isinstance(ent, dict) and isinstance(ent.get("capabilities"), dict):
                        ent["capabilities"].pop(cap_norm, None)
            else:
                st["profiles"] = {}
        else:
            ckey = canonical_proxy_key(proxy_url)
            if cap_norm in (CAPABILITY_WEB, CAPABILITY_IMAGES) and isinstance(profs.get(ckey), dict):
                caps = profs[ckey].get("capabilities")
                if isinstance(caps, dict):
                    caps.pop(cap_norm, None)
                if not caps:
                    profs.pop(ckey, None)
            else:
                profs.pop(ckey, None)
        st["updated_at"] = time.time()
        save_proxy_quarantine(st, quarantine_file=target)
        return st


def record_proxy_healthy_success(
    proxy_url: str,
    *,
    capability: str = "both",
    quarantine_file: Optional[str | Path] = None,
    now: Optional[float] = None,
) -> None:
    """Resets expired strike history after a proxy proves healthy on TCDB."""
    ckey = canonical_proxy_key(proxy_url)
    now_ts = float(now if now is not None else time.time())
    cap_norm = str(capability or "both").strip().lower()
    target_caps = (CAPABILITY_WEB,) if cap_norm == CAPABILITY_WEB else ((CAPABILITY_IMAGES,) if cap_norm == CAPABILITY_IMAGES else (CAPABILITY_WEB, CAPABILITY_IMAGES))
    target = get_proxy_quarantine_path(quarantine_file)
    lock_p = target.with_suffix(".json.lock")
    with _QUARANTINE_LOCK, cfg.interprocess_file_lock(lock_p):
        st = load_proxy_quarantine(quarantine_file=target, now=now_ts)
        profs = st.get("profiles") or {}
        ent = profs.get(ckey)
        if isinstance(ent, dict) and isinstance(ent.get("capabilities"), dict):
            changed = False
            for c_name in target_caps:
                c_ent = ent["capabilities"].get(c_name)
                if isinstance(c_ent, dict) and float(c_ent.get("quarantined_until") or 0.0) <= now_ts:
                    ent["capabilities"].pop(c_name, None)
                    changed = True
            if not ent["capabilities"]:
                profs.pop(ckey, None)
                changed = True
            if changed:
                st["updated_at"] = now_ts
                save_proxy_quarantine(st, quarantine_file=target)


def select_best_available_proxy(
    configured_pool: Iterable[str] | str | None,
    *,
    preferred_index: int = 0,
    quarantine_file: Optional[str | Path] = None,
    now: Optional[float] = None,
    health_scores: Optional[dict[str, float]] = None,
    require_images: bool = True,
    include_direct: bool = False,
    capability_status: Optional[dict[str, dict[str, Any]]] = None,
    prefer_proxies_over_direct: bool = True,
) -> dict[str, Any]:
    """
    Partitions `configured_pool` (plus `Direct` when `include_direct=True`) by capability
    (`require_images=True` -> needs `web` + `images`; `False` -> needs `web` only),
    skipping quarantined or capability-failed profiles and preferring healthy proxies over Direct.
    """
    pool = _dedupe_pool(configured_pool)
    candidates = list(pool)
    if include_direct:
        candidates.append("")

    now_ts = float(now if now is not None else time.time())
    st = load_proxy_quarantine(quarantine_file=quarantine_file, now=now_ts)
    req_cap = CAPABILITY_IMAGES if require_images else CAPABILITY_WEB
    q_map: dict[str, dict[str, Any]] = {}
    available_indexed: list[tuple[int, str, dict[str, Any]]] = []
    quarantined_list: list[dict[str, Any]] = []
    ineligible_list: list[dict[str, Any]] = []

    with _CAPABILITY_PROBE_LOCK:
        cached_caps_snap = dict(_CAPABILITY_PROBE_CACHE)

    for idx, p_url in enumerate(candidates):
        ckey = canonical_proxy_key(p_url)
        info = get_proxy_quarantine_info(p_url, capability=req_cap, state=st, now=now_ts)
        q_map[ckey] = info
        if not is_direct_proxy(p_url):
            q_map[p_url] = info

        is_q = bool(info["web_quarantined"] or (require_images and info["images_quarantined"]))
        if is_q:
            q_item = dict(info)
            if require_images and info["web_quarantined"] and info["images_quarantined"]:
                q_item["quarantined_until"] = max(info["web_quarantined_until"], info["images_quarantined_until"])
                q_item["remaining_seconds"] = max(1, int(math.ceil(q_item["quarantined_until"] - now_ts)))
            elif require_images:
                q_item["quarantined_until"] = info["images_quarantined_until"]
                q_item["remaining_seconds"] = info["images_quarantine_remaining_s"]
            else:
                q_item["quarantined_until"] = info["web_quarantined_until"]
                q_item["remaining_seconds"] = info["web_quarantine_remaining_s"]
            quarantined_list.append(q_item)
            continue

        cap_st: Optional[dict[str, Any]] = None
        if isinstance(capability_status, dict):
            cap_st = capability_status.get(ckey) or capability_status.get(p_url)
        if cap_st is None:
            c_hit = cached_caps_snap.get(ckey)
            if c_hit is not None and (now_ts - c_hit[0]) < _CAPABILITY_PROBE_TTL_S:
                cap_st = c_hit[1]
        if isinstance(cap_st, dict):
            if cap_st.get("web_ok") is False or (require_images and cap_st.get("images_ok") is False):
                ineligible_list.append({
                    "proxy_url": "" if is_direct_proxy(p_url) else p_url,
                    "profile_key": ckey,
                    "is_direct": is_direct_proxy(p_url),
                    "web_ok": bool(cap_st.get("web_ok", False)),
                    "images_ok": bool(cap_st.get("images_ok", False)),
                    "reason": cap_st.get("images_error") or cap_st.get("web_error") or "capability_failed",
                })
                continue

        available_indexed.append((idx, p_url, info))

    if available_indexed:
        n_cand = max(1, len(candidates))
        pref = int(preferred_index or 0) % n_cand
        scores = health_scores or {}

        def _rank_key(item: tuple[int, str, dict[str, Any]]) -> tuple[int, int, float, int]:
            idx, p_url, info = item
            is_dir_rank = 1 if (prefer_proxies_over_direct and is_direct_proxy(p_url)) else 0
            q_until = float(info.get("images_quarantined_until" if require_images else "web_quarantined_until") or 0.0)
            strikes_val = int(info.get("images_strikes" if require_images else "web_strikes") or 0)
            recent_strikes = (
                strikes_val
                if q_until > 0.0 and (now_ts - q_until) <= PROXY_QUARANTINE_STRIKE_DECAY_S
                else 0
            )
            penalty = float(scores.get(canonical_proxy_key(p_url), scores.get(p_url, 0.0)) or 0.0)
            rr_dist = (idx - pref) % n_cand
            return (is_dir_rank, recent_strikes, penalty, rr_dist)

        available_indexed.sort(key=_rank_key)
        ranked = [item[1] for item in available_indexed]
        sel_p = ranked[0]
        return {
            "has_selection": True,
            "selected_proxy": sel_p,
            "selected_key": canonical_proxy_key(sel_p),
            "selected_is_direct": is_direct_proxy(sel_p),
            "available_proxies": ranked,
            "quarantined_proxies": quarantined_list,
            "ineligible_proxies": ineligible_list,
            "required_capability": req_cap,
            "include_direct": bool(include_direct),
            "all_quarantined": False,
            "all_unavailable": False,
            "min_cooldown_remaining_s": 0,
            "next_available_at": 0.0,
            "cooldown_eta_str": "",
            "quarantine_map": q_map,
        }

    if candidates and quarantined_list:
        soonest_until = min(float(q["quarantined_until"]) for q in quarantined_list)
        min_rem = max(1, int(math.ceil(soonest_until - now_ts)))
        return {
            "has_selection": False,
            "selected_proxy": "",
            "selected_key": "",
            "selected_is_direct": False,
            "available_proxies": [],
            "quarantined_proxies": quarantined_list,
            "ineligible_proxies": ineligible_list,
            "required_capability": req_cap,
            "include_direct": bool(include_direct),
            "all_quarantined": True,
            "all_unavailable": True,
            "min_cooldown_remaining_s": min_rem,
            "next_available_at": soonest_until,
            "cooldown_eta_str": format_cooldown_eta(min_rem, now=now_ts),
            "quarantine_map": q_map,
        }

    return {
        "has_selection": False,
        "selected_proxy": "",
        "selected_key": "",
        "selected_is_direct": False,
        "available_proxies": [],
        "quarantined_proxies": [],
        "ineligible_proxies": ineligible_list,
        "required_capability": req_cap,
        "include_direct": bool(include_direct),
        "all_quarantined": False,
        "all_unavailable": bool(candidates),
        "min_cooldown_remaining_s": 0,
        "next_available_at": 0.0,
        "cooldown_eta_str": "",
        "quarantine_map": q_map,
    }


def _attach_quarantine_metadata(
    results: list[dict],
    pool: list[str],
    quarantine_file: Optional[str | Path] = None,
    now: Optional[float] = None,
    *,
    include_direct: bool = False,
) -> tuple[dict[str, dict[str, Any]], bool, int]:
    """Attaches per-proxy capability-scoped quarantine state & remaining cooldown seconds."""
    now_ts = float(now if now is not None else time.time())
    st = load_proxy_quarantine(quarantine_file=quarantine_file, now=now_ts)
    targets = list(pool) + ([""] if include_direct else [])
    q_map: dict[str, dict[str, Any]] = {}
    for p in targets:
        ck = canonical_proxy_key(p)
        info = get_proxy_quarantine_info(p, state=st, now=now_ts)
        q_map[ck] = info
        if p:
            q_map[p] = info
    for res in results:
        raw_p = str(res.get("proxy") or "").strip()
        is_dir = bool(res.get("is_direct")) or is_direct_proxy(raw_p)
        ck = DIRECT_PROXY_ID if is_dir else normalize_proxy_url(raw_p)
        info = q_map.get(ck) or get_proxy_quarantine_info("" if is_dir else raw_p, state=st, now=now_ts)
        q_map[ck] = info
        if raw_p and not is_dir:
            q_map[raw_p] = info
        res["is_direct"] = is_dir
        res["quarantined"] = bool(info["quarantined"])
        res["quarantine_remaining_seconds"] = int(info["remaining_seconds"])
        res["quarantine_strikes"] = int(info["strikes"])
        res["quarantine_until"] = float(info["quarantined_until"])
        res["quarantine_reason"] = str(info["reason"])
        res["web_quarantined"] = bool(info["web_quarantined"])
        res["images_quarantined"] = bool(info["images_quarantined"])
        res["web_quarantine_remaining_s"] = int(info["web_quarantine_remaining_s"])
        res["images_quarantine_remaining_s"] = int(info["images_quarantine_remaining_s"])
        res["web_ok"] = bool(res.get("ok")) and bool(res.get("web_ok", True)) and not bool(info["web_quarantined"])
        res["images_ok"] = bool(res.get("ok")) and bool(res.get("images_ok", True)) and not bool(info["images_quarantined"]) and not bool(info["web_quarantined"])
    target_keys = [canonical_proxy_key(t) for t in targets]
    active_rems = [int(q_map[k]["remaining_seconds"]) for k in target_keys if q_map.get(k, {}).get("quarantined")]
    all_q = bool(target_keys) and all(bool(q_map.get(k, {}).get("quarantined")) for k in target_keys)
    min_rem = min(active_rems) if all_q and active_rems else 0
    return q_map, all_q, min_rem


def ensure_proxies_ready(
    configured_pool: Iterable[str] | str | None,
    proxy_dir: Optional[str | Path] = None,
    force_relaunch: bool = False,
    validate_timeout: float = 6.0,
    startup_wait_s: float = 5.0,
) -> dict:
    """
    Ensures configured localhost `wireproxy` proxies are running and healthy.
    Returns `{healthy_proxies: [...], results: [...], relaunched: bool, profiles: {...}}` so callers
    route traffic only through verified-working proxies and have profile metadata available.
    """
    pool = _dedupe_pool(configured_pool)
    local_proxies = [p for p in pool if is_localhost_proxy(p)]
    if not local_proxies:
        profiles_map = _attach_profile_metadata([], pool, configs={})
        q_map, all_q, min_rem = _attach_quarantine_metadata([], pool)
        return {
            "healthy_proxies": list(pool),
            "results": [],
            "relaunched": False,
            "profiles": profiles_map,
            "quarantine": q_map,
            "all_quarantined": all_q,
            "min_cooldown_remaining_s": min_rem,
        }

    disc = discover_wireproxy_configs(proxy_dir=proxy_dir)
    disc_configs = disc.get("configs", {})
    results: list[dict] = []
    relaunched = False

    if not force_relaunch:
        results = [validate_proxy(p, timeout=validate_timeout) for p in local_proxies]
        if all(r.get("ok") for r in results):
            profiles_map = _attach_profile_metadata(results, pool, configs=disc_configs)
            q_map, all_q, min_rem = _attach_quarantine_metadata(results, pool)
            return {
                "healthy_proxies": list(pool),
                "results": results,
                "relaunched": False,
                "profiles": profiles_map,
                "quarantine": q_map,
                "all_quarantined": all_q,
                "min_cooldown_remaining_s": min_rem,
            }

    healthy_local = {r["proxy"] for r in results if r.get("ok")}
    unhealthy_local = [p for p in local_proxies if p not in healthy_local]
    should_kill = bool(force_relaunch or not healthy_local)

    exe_path = disc.get("exe_path", "")
    all_matched = _match_configs_for_proxies(local_proxies, disc.get("proxies", {}))

    if should_kill:
        to_launch = all_matched
    else:
        healthy_confs = {all_matched[p] for p in healthy_local if p in all_matched}
        to_launch = {
            p: c
            for p, c in all_matched.items()
            if p in unhealthy_local and c not in healthy_confs
        }

    if exe_path and to_launch:
        if should_kill:
            kill_wireproxy_processes()
            time.sleep(0.25)
        launched_urls: list[str] = []
        seen_confs: set[str] = set()
        for p_url, conf_path in to_launch.items():
            if conf_path in seen_confs:
                launched_urls.append(p_url)
                continue
            seen_confs.add(conf_path)
            launch_res = launch_wireproxy_config(exe_path, conf_path, disc["proxy_dir"])
            if launch_res.get("ok"):
                launched_urls.append(p_url)
        relaunched = True

        deadline = time.time() + max(0.0, float(startup_wait_s or 5.0))
        wait_urls = launched_urls or (local_proxies if should_kill else [])
        targets = [_parse_proxy_host_port(u)[:2] for u in wait_urls]
        while targets and time.time() < deadline:
            if all(_tcp_port_open(h, port, timeout=0.4) for h, port in targets if h and port > 0):
                break
            time.sleep(0.25)

    results = [validate_proxy(p, timeout=validate_timeout) for p in local_proxies]
    profiles_map = _attach_profile_metadata(results, pool, configs=disc_configs)
    q_map, all_q, min_rem = _attach_quarantine_metadata(results, pool)
    ok_map = {r["proxy"]: bool(r.get("ok")) for r in results}
    healthy_proxies = [p for p in pool if (not is_localhost_proxy(p)) or ok_map.get(p, False)]
    inc_dir = bool(load_proxy_rotation_settings().get("include_direct_in_rotation", True))
    return {
        "healthy_proxies": healthy_proxies,
        "results": results,
        "relaunched": relaunched,
        "profiles": profiles_map,
        "quarantine": q_map,
        "all_quarantined": all_q,
        "min_cooldown_remaining_s": min_rem,
        "include_direct_in_rotation": inc_dir,
    }


def get_proxies_status(
    configured_pool: Iterable[str] | str | None,
    timeout: float = 6.0,
    proxy_dir: Optional[str | Path] = None,
    *,
    include_direct: Optional[bool] = None,
    check_capabilities: bool = True,
    force_capability_refresh: bool = False,
) -> dict:
    """
    Validates every proxy in `configured_pool` (plus `Direct (No Proxy)` when enabled)
    without killing or launching processes, probing both TCDB `web` and `images` capabilities.
    """
    pool = _dedupe_pool(configured_pool)
    eff_include_direct = (
        bool(load_proxy_rotation_settings().get("include_direct_in_rotation", True))
        if include_direct is None
        else bool(include_direct)
    )
    targets = list(pool) + ([""] if eff_include_direct else [])
    disc_configs = discover_wireproxy_configs(proxy_dir=proxy_dir).get("configs", {}) if any(is_localhost_proxy(p) for p in pool) else {}
    results = [validate_proxy(p, timeout=timeout) for p in targets]

    if check_capabilities:
        cap_timeout = min(5.0, max(1.0, float(timeout or 5.0)))
        for res in results:
            if res.get("ok"):
                caps = probe_tcdb_capabilities(
                    res.get("proxy", ""),
                    timeout=cap_timeout,
                    force_refresh=force_capability_refresh,
                )
                res["web_ok"] = bool(caps.get("web_ok", False))
                res["images_ok"] = bool(caps.get("images_ok", False))
                res["web_status_code"] = int(caps.get("web_status_code") or 0)
                res["images_status_code"] = int(caps.get("images_status_code") or 0)
                res["web_error"] = str(caps.get("web_error") or "")
                res["images_error"] = str(caps.get("images_error") or "")
            else:
                res["web_ok"] = False
                res["images_ok"] = False

    profiles_map = _attach_profile_metadata(results, targets, configs=disc_configs)
    q_map, all_q, min_rem = _attach_quarantine_metadata(results, pool, include_direct=eff_include_direct)
    healthy = [r["proxy"] for r in results if r.get("ok") and not r.get("is_direct")]
    target_keys = [canonical_proxy_key(t) for t in targets]
    all_web_q = bool(target_keys) and all(bool(q_map.get(k, {}).get("web_quarantined")) for k in target_keys)
    all_img_q = bool(target_keys) and all(bool(q_map.get(k, {}).get("images_quarantined")) for k in target_keys)
    return {
        "healthy_proxies": healthy,
        "results": results,
        "profiles": profiles_map,
        "quarantine": q_map,
        "all_quarantined": all_q,
        "all_web_quarantined": all_web_q,
        "all_images_quarantined": all_img_q,
        "min_cooldown_remaining_s": min_rem,
        "include_direct_in_rotation": eff_include_direct,
    }
