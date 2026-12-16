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


def normalize_proxy_url(proxy_url: str) -> str:
    """Normalizes a proxy URL string, defaulting scheme to `http://` when omitted."""
    raw = str(proxy_url or "").strip().rstrip("/")
    if not raw:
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
    Performs a quick TCP reachability check followed by a lightweight `https://1.1.1.1/cdn-cgi/trace`
    request through `proxy_url`. Returns `{proxy, ok, ip, colo, loc, latency_ms, error}`.
    """
    norm_url = normalize_proxy_url(proxy_url)
    host, port, _ = _parse_proxy_host_port(norm_url)
    t0 = time.time()
    if not norm_url or not host or port <= 0:
        return {
            "proxy": norm_url or str(proxy_url or ""),
            "ok": False,
            "ip": "",
            "colo": "",
            "loc": "",
            "latency_ms": 0,
            "error": "Invalid proxy URL",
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
                "proxy": norm_url,
                "ok": False,
                "ip": "",
                "colo": colo,
                "loc": loc,
                "latency_ms": elapsed_ms,
                "error": "Trace response missing ip",
            }
        return {
            "proxy": norm_url,
            "ok": True,
            "ip": ip,
            "colo": colo,
            "loc": loc,
            "latency_ms": elapsed_ms,
            "error": "",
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
        }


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
    """Attaches resolved profile metadata (`profile_id`, `profile_name`, `profile`) onto each result dict."""
    profiles_map: dict[str, dict] = {}
    for p in pool:
        profiles_map[p] = resolve_proxy_profile_label(p, configs=configs)
    for res in results:
        p_url = str(res.get("proxy") or "").strip()
        prof = profiles_map.get(p_url) or resolve_proxy_profile_label(p_url, configs=configs)
        if p_url:
            profiles_map[p_url] = prof
        res["profile_id"] = prof["id"]
        res["profile_name"] = prof["name"]
        res["profile"] = prof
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


def load_proxy_quarantine(
    quarantine_file: Optional[str | Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Loads persisted proxy WAF quarantine state safely under lock."""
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
                        norm_k = normalize_proxy_url(str(k or ""))
                        if norm_k and isinstance(v, dict):
                            clean_profs[norm_k] = dict(v)
                    return {
                        "schema_version": 1,
                        "updated_at": float(raw.get("updated_at") or 0.0),
                        "profiles": clean_profs,
                    }
            except Exception:
                pass
    return {"schema_version": 1, "updated_at": 0.0, "profiles": {}}


def save_proxy_quarantine(
    state: dict[str, Any],
    quarantine_file: Optional[str | Path] = None,
) -> Path:
    """Atomically persists `Cache/System/proxy_quarantine.json` via `.tmp` + `os.replace`."""
    target = get_proxy_quarantine_path(quarantine_file)
    lock_p = target.with_suffix(".json.lock")
    payload = {
        "schema_version": 1,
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
    state: Optional[dict[str, Any]] = None,
    quarantine_file: Optional[str | Path] = None,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Returns per-proxy quarantine status and remaining cooldown seconds."""
    norm_url = normalize_proxy_url(proxy_url)
    now_ts = float(now if now is not None else time.time())
    if not norm_url:
        return {
            "proxy_url": "",
            "quarantined": False,
            "remaining_seconds": 0,
            "strikes": 0,
            "cooldown_seconds": 0,
            "quarantined_at": 0.0,
            "quarantined_until": 0.0,
            "reason": "",
        }
    st = state if isinstance(state, dict) else load_proxy_quarantine(quarantine_file=quarantine_file, now=now_ts)
    ent = (st.get("profiles") or {}).get(norm_url)
    if not isinstance(ent, dict):
        return {
            "proxy_url": norm_url,
            "quarantined": False,
            "remaining_seconds": 0,
            "strikes": 0,
            "cooldown_seconds": 0,
            "quarantined_at": 0.0,
            "quarantined_until": 0.0,
            "reason": "",
        }
    q_until = float(ent.get("quarantined_until") or 0.0)
    q_at = float(ent.get("quarantined_at") or 0.0)
    strikes = max(0, int(ent.get("strikes") or 0))
    cd_s = max(0, int(ent.get("cooldown_seconds") or 0))
    reason = str(ent.get("reason") or "")
    rem = max(0, int(math.ceil(q_until - now_ts))) if q_until > now_ts else 0
    is_active = rem > 0
    return {
        "proxy_url": norm_url,
        "quarantined": is_active,
        "remaining_seconds": rem,
        "strikes": strikes,
        "cooldown_seconds": cd_s,
        "quarantined_at": q_at,
        "quarantined_until": q_until,
        "reason": reason,
    }


def quarantine_proxy_profile(
    proxy_url: str,
    reason: str = "Cloudflare WAF hardblock",
    *,
    quarantine_file: Optional[str | Path] = None,
    now: Optional[float] = None,
    configs: Optional[dict] = None,
    proxy_dir: Optional[str | Path] = None,
) -> dict[str, Any]:
    """
    Quarantines a proxy profile on Cloudflare WAF `[HARDBLOCK]` / `403_cf_block`
    with escalating cooldowns (`15m` -> `30m` -> `60m`) persisted atomically.
    """
    norm_url = normalize_proxy_url(proxy_url)
    now_ts = float(now if now is not None else time.time())
    if not norm_url:
        return {
            "proxy_url": "",
            "quarantined": False,
            "remaining_seconds": 0,
            "strikes": 0,
            "cooldown_seconds": 0,
            "quarantined_at": 0.0,
            "quarantined_until": 0.0,
            "reason": "",
        }
    target = get_proxy_quarantine_path(quarantine_file)
    lock_p = target.with_suffix(".json.lock")
    with _QUARANTINE_LOCK, cfg.interprocess_file_lock(lock_p):
        st = load_proxy_quarantine(quarantine_file=target, now=now_ts)
        profs = st.setdefault("profiles", {})
        prev = profs.get(norm_url)
        if isinstance(prev, dict):
            prev_until = float(prev.get("quarantined_until") or 0.0)
            if (now_ts - prev_until) <= PROXY_QUARANTINE_STRIKE_DECAY_S:
                strikes = max(1, int(prev.get("strikes") or 0) + 1)
            else:
                strikes = 1
        else:
            strikes = 1

        cd_idx = min(strikes - 1, len(PROXY_QUARANTINE_COOLDOWNS_S) - 1)
        cooldown_s = int(PROXY_QUARANTINE_COOLDOWNS_S[cd_idx])
        prof_meta = resolve_proxy_profile_label(norm_url, configs=configs, proxy_dir=proxy_dir)
        entry = {
            "proxy_url": norm_url,
            "profile_id": prof_meta["id"],
            "profile_name": prof_meta["name"],
            "strikes": strikes,
            "cooldown_seconds": cooldown_s,
            "quarantined_at": now_ts,
            "quarantined_until": now_ts + float(cooldown_s),
            "reason": str(reason or "Cloudflare WAF hardblock").strip(),
        }
        profs[norm_url] = entry
        st["updated_at"] = now_ts
        save_proxy_quarantine(st, quarantine_file=target)
    return {**entry, "quarantined": True, "remaining_seconds": cooldown_s}


def clear_proxy_quarantine(
    proxy_url: Optional[str] = None,
    *,
    quarantine_file: Optional[str | Path] = None,
) -> dict[str, Any]:
    """Clears quarantine state for `proxy_url` (or all proxies when `proxy_url` is None)."""
    target = get_proxy_quarantine_path(quarantine_file)
    lock_p = target.with_suffix(".json.lock")
    with _QUARANTINE_LOCK, cfg.interprocess_file_lock(lock_p):
        st = load_proxy_quarantine(quarantine_file=target)
        if proxy_url is None:
            st["profiles"] = {}
        else:
            norm_url = normalize_proxy_url(proxy_url)
            st.setdefault("profiles", {}).pop(norm_url, None)
        st["updated_at"] = time.time()
        save_proxy_quarantine(st, quarantine_file=target)
        return st


def record_proxy_healthy_success(
    proxy_url: str,
    *,
    quarantine_file: Optional[str | Path] = None,
    now: Optional[float] = None,
) -> None:
    """Resets expired strike history after a proxy proves healthy on TCDB."""
    norm_url = normalize_proxy_url(proxy_url)
    if not norm_url:
        return
    now_ts = float(now if now is not None else time.time())
    target = get_proxy_quarantine_path(quarantine_file)
    lock_p = target.with_suffix(".json.lock")
    with _QUARANTINE_LOCK, cfg.interprocess_file_lock(lock_p):
        st = load_proxy_quarantine(quarantine_file=target, now=now_ts)
        profs = st.get("profiles") or {}
        ent = profs.get(norm_url)
        if isinstance(ent, dict) and float(ent.get("quarantined_until") or 0.0) <= now_ts:
            profs.pop(norm_url, None)
            st["updated_at"] = now_ts
            save_proxy_quarantine(st, quarantine_file=target)


def select_best_available_proxy(
    configured_pool: Iterable[str] | str | None,
    *,
    preferred_index: int = 0,
    quarantine_file: Optional[str | Path] = None,
    now: Optional[float] = None,
    health_scores: Optional[dict[str, float]] = None,
) -> dict[str, Any]:
    """
    Partitions `configured_pool` into non-quarantined vs quarantined profiles,
    routing to the healthiest non-quarantined profile first, or returning
    `all_quarantined=True` with the earliest cooldown ETA if all are quarantined.
    """
    pool = _dedupe_pool(configured_pool)
    now_ts = float(now if now is not None else time.time())
    st = load_proxy_quarantine(quarantine_file=quarantine_file, now=now_ts)
    q_map: dict[str, dict[str, Any]] = {}
    available_indexed: list[tuple[int, str, dict[str, Any]]] = []
    quarantined_list: list[dict[str, Any]] = []

    for idx, p_url in enumerate(pool):
        info = get_proxy_quarantine_info(p_url, state=st, now=now_ts)
        q_map[p_url] = info
        if info["quarantined"]:
            quarantined_list.append(info)
        else:
            available_indexed.append((idx, p_url, info))

    if available_indexed:
        n_pool = max(1, len(pool))
        pref = int(preferred_index or 0) % n_pool
        scores = health_scores or {}

        def _rank_key(item: tuple[int, str, dict[str, Any]]) -> tuple[int, float, int]:
            idx, p_url, info = item
            ent = (st.get("profiles") or {}).get(p_url) or {}
            q_until = float(ent.get("quarantined_until") or 0.0)
            recent_strikes = (
                int(info.get("strikes") or 0)
                if q_until > 0.0 and (now_ts - q_until) <= PROXY_QUARANTINE_STRIKE_DECAY_S
                else 0
            )
            penalty = float(scores.get(p_url, 0.0) or 0.0)
            rr_dist = (idx - pref) % n_pool
            return (recent_strikes, penalty, rr_dist)

        available_indexed.sort(key=_rank_key)
        ranked = [item[1] for item in available_indexed]
        return {
            "selected_proxy": ranked[0],
            "available_proxies": ranked,
            "quarantined_proxies": quarantined_list,
            "all_quarantined": False,
            "min_cooldown_remaining_s": 0,
            "next_available_at": 0.0,
            "cooldown_eta_str": "",
            "quarantine_map": q_map,
        }

    if pool and quarantined_list:
        soonest_until = min(float(q["quarantined_until"]) for q in quarantined_list)
        min_rem = max(1, int(math.ceil(soonest_until - now_ts)))
        return {
            "selected_proxy": "",
            "available_proxies": [],
            "quarantined_proxies": quarantined_list,
            "all_quarantined": True,
            "min_cooldown_remaining_s": min_rem,
            "next_available_at": soonest_until,
            "cooldown_eta_str": format_cooldown_eta(min_rem, now=now_ts),
            "quarantine_map": q_map,
        }

    return {
        "selected_proxy": "",
        "available_proxies": [],
        "quarantined_proxies": [],
        "all_quarantined": False,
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
) -> tuple[dict[str, dict[str, Any]], bool, int]:
    """Attaches per-proxy quarantine state & remaining cooldown seconds to status results."""
    now_ts = float(now if now is not None else time.time())
    st = load_proxy_quarantine(quarantine_file=quarantine_file, now=now_ts)
    q_map: dict[str, dict[str, Any]] = {}
    for p in pool:
        q_map[p] = get_proxy_quarantine_info(p, state=st, now=now_ts)
    for res in results:
        p_url = normalize_proxy_url(str(res.get("proxy") or ""))
        info = q_map.get(p_url) or get_proxy_quarantine_info(p_url, state=st, now=now_ts)
        if p_url:
            q_map[p_url] = info
        res["quarantined"] = bool(info["quarantined"])
        res["quarantine_remaining_seconds"] = int(info["remaining_seconds"])
        res["quarantine_strikes"] = int(info["strikes"])
        res["quarantine_until"] = float(info["quarantined_until"])
        res["quarantine_reason"] = str(info["reason"])
    active_rems = [int(v["remaining_seconds"]) for v in q_map.values() if v.get("quarantined")]
    all_q = bool(pool) and all(bool(q_map.get(p, {}).get("quarantined")) for p in pool)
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
    return {
        "healthy_proxies": healthy_proxies,
        "results": results,
        "relaunched": relaunched,
        "profiles": profiles_map,
        "quarantine": q_map,
        "all_quarantined": all_q,
        "min_cooldown_remaining_s": min_rem,
    }


def get_proxies_status(
    configured_pool: Iterable[str] | str | None,
    timeout: float = 6.0,
    proxy_dir: Optional[str | Path] = None,
) -> dict:
    """Validates every proxy in `configured_pool` without killing or launching processes."""
    pool = _dedupe_pool(configured_pool)
    disc_configs = discover_wireproxy_configs(proxy_dir=proxy_dir).get("configs", {}) if any(is_localhost_proxy(p) for p in pool) else {}
    results = [validate_proxy(p, timeout=timeout) for p in pool]
    profiles_map = _attach_profile_metadata(results, pool, configs=disc_configs)
    q_map, all_q, min_rem = _attach_quarantine_metadata(results, pool)
    healthy = [r["proxy"] for r in results if r.get("ok")]
    return {
        "healthy_proxies": healthy,
        "results": results,
        "profiles": profiles_map,
        "quarantine": q_map,
        "all_quarantined": all_q,
        "min_cooldown_remaining_s": min_rem,
    }
