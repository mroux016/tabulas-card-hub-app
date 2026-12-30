from __future__ import annotations
# ==============================================================================
# Core/health_checks.py - SYSTEM HEALTH API, STARTUP SWEEP & OPS ROUTE DISPATCH
# v0.29.0-beta.9 (contracts C1 / C2 / C3 routes / C4 live jobs / C7 routes)
# ==============================================================================
# Design invariants:
#   * Never prints, logs or returns secret VALUES - only `configured: yes/no` via
#     `Core.secret_vault.has_secret()` (no `.reveal()` anywhere in this module).
#   * Network probes (TCDB reachability, Tailscale) run OFF the request thread and are
#     cached for 15 minutes; TCDB is probed at most once per 15 min with a single short
#     HEAD request and is NEVER probed under pytest / `TABULAS_DISABLE_NETWORK_PROBES=1`.
#   * Every fix action writes a `HEALTH_FIX` master-log event.
#   * All paths resolve at call time from `Core.config` so `%TEMP%` test overrides apply.
# ==============================================================================

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

__version__ = "0.29.0-beta.9"

CATEGORIES = ["apis_vault", "storage_data", "models_indexes", "network_system"]
FULL_CACHE_TTL_S = 30.0
NETWORK_CACHE_TTL_S = 15 * 60.0
STALE_TMP_AGE_S = 10 * 60.0
BACKGROUND_CHECK_IDS = ("tcdb_reachability", "tailscale")

_LOCK = threading.RLock()
_FULL_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_NET_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_BG_INFLIGHT: set[str] = set()

# Injectable for tests (never shell out to real tools under pytest)
_subprocess_run: Callable[..., Any] = subprocess.run


# ------------------------------------------------------------------------------
# Small helpers
# ------------------------------------------------------------------------------
def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _cfg():
    import Core.config as _c

    return _c


def _cfg_path(name: str, default: Optional[Path] = None) -> Optional[Path]:
    val = getattr(_cfg(), name, None)
    if val is None:
        return default
    try:
        return Path(val)
    except Exception:
        return default


def network_probes_disabled() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    for env_k in ("TABULAS_DISABLE_NETWORK_PROBES", "TABULAS_DISABLE_HEALTH_NET_PROBES"):
        if str(os.environ.get(env_k) or "").strip().lower() in ("1", "true", "yes", "on"):
            return True
    return False


def _log_master(category: str, message: str, *, level: str = "INFO", extra: Optional[dict] = None) -> None:
    try:
        from Core.master_logger import log_master_event

        log_master_event(category, message, level=level, extra=extra, source="health")
    except Exception:
        pass


def _check(
    check_id: str,
    category: str,
    name: str,
    status: str,
    message: str,
    *,
    latency_ms: Optional[float] = None,
    fixable: bool = False,
    fix_label: str = "",
    **extra: Any,
) -> dict[str, Any]:
    out = {
        "id": check_id,
        "category": category,
        "name": name,
        "status": status if status in ("green", "yellow", "red", "disabled") else "yellow",
        "latency_ms": None if latency_ms is None else int(round(latency_ms)),
        "message": str(message or "")[:400],
        "fixable": bool(fixable),
        "fix_label": str(fix_label or ""),
        "last_checked": _now_iso(),
    }
    out.update(extra)
    return out


def _timed(fn: Callable[[], dict[str, Any]], check_id: str, category: str, name: str) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        res = fn()
    except Exception as exc:  # never let one probe kill the report
        res = _check(check_id, category, name, "red", f"Check failed: {type(exc).__name__}: {exc}")
    if res.get("latency_ms") is None:
        res["latency_ms"] = int(round((time.perf_counter() - t0) * 1000.0))
    return res


def _fmt_size(n_bytes: int) -> str:
    mb = n_bytes / (1024.0 * 1024.0)
    return f"{mb:,.1f} MB" if mb >= 1.0 else f"{n_bytes / 1024.0:,.1f} KB"


def _has_secret(key: str) -> bool:
    try:
        from Core.secret_vault import has_secret

        return bool(has_secret(key))
    except Exception:
        return False


# ------------------------------------------------------------------------------
# apis_vault
# ------------------------------------------------------------------------------
def check_ebay_oauth() -> dict[str, Any]:
    cid, cat, nm = "ebay_oauth", "apis_vault", "eBay OAuth (App + User token)"
    try:
        import Core.market_engine as _me

        status_fn = getattr(_me, "get_ebay_app_token_status", None)
    except Exception:
        status_fn = None
    if not callable(status_fn):
        return _check(cid, cat, nm, "yellow", "eBay hook unavailable", fixable=False)
    st = status_fn() or {}
    configured = bool(st.get("configured"))
    if not configured:
        return _check(cid, cat, nm, "yellow", "eBay client credentials not configured in vault", fixable=False)
    mismatch_fn = getattr(_me, "detect_ebay_keyset_mismatch", None)
    if callable(mismatch_fn):
        is_mismatch, mismatch_msg = mismatch_fn()
        if is_mismatch and mismatch_msg:
            return _check(cid, cat, nm, "yellow", str(mismatch_msg), fixable=False)
    err = st.get("error")
    if err and "-SBX-" in str(err):
        return _check(cid, cat, nm, "yellow", str(err)[:180], fixable=False)
    exp = st.get("expires_in_s")
    user_linked = bool(st.get("user_token_linked", st.get("user_token_present")))
    user_msg = (
        "User token: linked"
        if user_linked
        else "User token: not linked (optional — only needed for eBay Selling)"
    )
    if st.get("token_cached") and (exp is None or int(exp) > 300):
        app_part = (
            f"App token active (expires in {int(exp)}s — Browse API ready)"
            if exp is not None
            else "App token active (Browse API ready)"
        )
        msg = f"{app_part} • {user_msg}"
        return _check(cid, cat, nm, "green", msg, fixable=True, fix_label="Refresh OAuth token")
    if err:
        return _check(cid, cat, nm, "red", f"App token error: {str(err)[:160]}", fixable=True, fix_label="Refresh OAuth token")
    return _check(cid, cat, nm, "yellow", f"App token not cached / expiring • {user_msg}", fixable=True, fix_label="Refresh OAuth token")


def check_cardsight_api() -> dict[str, Any]:
    cid, cat, nm = "cardsight_api", "apis_vault", "CardSight AI API key"
    if _has_secret("CARDSIGHT_API_KEY"):
        return _check(cid, cat, nm, "green", "API key configured in vault")
    return _check(cid, cat, nm, "yellow", "API key not configured (CardSight fallback disabled)")


def check_comp_provider() -> dict[str, Any]:
    cid, cat, nm = "comp_provider", "apis_vault", "Comp sources / provider"
    try:
        from Core.comp_sources import load_comp_sources

        sources = load_comp_sources() or []
    except Exception as exc:
        return _check(cid, cat, nm, "yellow", f"Comp sources unavailable: {type(exc).__name__}")
    enabled = [s for s in sources if isinstance(s, dict) and s.get("enabled", True)]
    hedge = "CardHedge key configured" if _has_secret("CARDHEDGE_API_KEY") else "CardHedge key absent"
    if enabled:
        return _check(cid, cat, nm, "green", f"{len(enabled)} comp source(s) enabled; {hedge}")
    return _check(cid, cat, nm, "yellow", f"No comp sources enabled; {hedge}")


def check_collx() -> dict[str, Any]:
    return _check("collx", "apis_vault", "CollX", "disabled", "Integration not enabled (stub)")


def check_card_dealer_pro() -> dict[str, Any]:
    return _check("card_dealer_pro", "apis_vault", "Card Dealer Pro", "disabled", "Integration not enabled (stub)")


# ------------------------------------------------------------------------------
# storage_data
# ------------------------------------------------------------------------------
def check_master_checklist() -> dict[str, Any]:
    cid, cat, nm = "master_checklist", "storage_data", "Master Checklist CSV"
    p = _cfg_path("CHECKLIST_PATH")
    if p is not None and p.is_file() and p.stat().st_size > 0:
        return _check(cid, cat, nm, "green", f"{p} ({_fmt_size(p.stat().st_size)})", path=str(p))
    return _check(cid, cat, nm, "red", f"Missing or empty: {p}", path=str(p))


def check_inventory_csv() -> dict[str, Any]:
    cid, cat, nm = "inventory_csv", "storage_data", "Inventory CSV"
    p = _cfg_path("INVENTORY_FILE")
    if p is not None and p.is_file():
        return _check(cid, cat, nm, "green", f"{p} ({_fmt_size(p.stat().st_size)})", path=str(p))
    return _check(cid, cat, nm, "yellow", f"Not created yet: {p}", path=str(p))


def check_reference_library() -> dict[str, Any]:
    cid, cat, nm = "reference_library", "storage_data", "Reference Library"
    p = _cfg_path("REFERENCE_TEMPLATES_DIR")
    if p is not None and p.is_dir():
        n = 0
        for _ in p.iterdir():
            n += 1
            if n >= 5000:
                break
        return _check(cid, cat, nm, "green", f"{p} ({n:,}{'+' if n >= 5000 else ''} entries)", path=str(p))
    return _check(cid, cat, nm, "red", f"Not reachable: {p}", path=str(p))


def check_disk_space() -> dict[str, Any]:
    cid, cat, nm = "disk_space", "storage_data", "Disk space"
    roots: list[Path] = []
    for name in ("BASE_DIR", "SET_LIBRARY_ROOT"):
        rp = _cfg_path(name)
        if rp is not None and rp.exists():
            anchor = Path(rp.anchor or str(rp))
            if anchor not in roots:
                roots.append(anchor)
    parts, worst = [], "green"
    for r in roots:
        try:
            du = shutil.disk_usage(str(r))
            free_gb = du.free / (1024.0 ** 3)
            parts.append(f"{r}: {free_gb:,.1f} GB free")
            if free_gb < 5.0:
                worst = "red"
            elif free_gb < 20.0 and worst != "red":
                worst = "yellow"
        except Exception:
            continue
    if not parts:
        return _check(cid, cat, nm, "yellow", "Could not read disk usage")
    return _check(cid, cat, nm, worst, "; ".join(parts))


_DATA_DIR_NAMES = (
    "DATA_DIR",
    "INVENTORY_DIR",
    "CHECKLIST_DIR",
    "SET_CHECKLISTS_DIR",
    "SALES_HUB_DIR",
    "COLLECTION_DIR",
    "BOOKKEEPING_DIR",
    "CACHE_SYSTEM_DIR",
    "CACHE_CHECKLISTS_DIR",
    "LOGS_ROOT_DIR",
)


def _missing_data_dirs() -> list[Path]:
    out: list[Path] = []
    for name in _DATA_DIR_NAMES:
        p = _cfg_path(name)
        if p is not None and not p.exists() and p not in out:
            out.append(p)
    return out


def check_data_dirs() -> dict[str, Any]:
    cid, cat, nm = "data_dirs", "storage_data", "Data directories"
    missing = _missing_data_dirs()
    if not missing:
        return _check(cid, cat, nm, "green", f"All {len(_DATA_DIR_NAMES)} data directories present", fixable=False)
    return _check(
        cid, cat, nm, "yellow",
        f"{len(missing)} missing: " + ", ".join(str(p) for p in missing[:4]),
        fixable=True, fix_label="Create missing folders",
    )


def fix_data_dirs(_body: dict) -> dict[str, Any]:
    created, failed = [], []
    for p in _missing_data_dirs():
        try:
            p.mkdir(parents=True, exist_ok=True)  # non-destructive: mkdir only
            created.append(str(p))
        except Exception as exc:
            failed.append(f"{p}: {exc}")
    return {"action": "create_missing_dirs", "message": f"Created {len(created)} folder(s)", "result": {"created": created, "failed": failed}}


# ------------------------------------------------------------------------------
# models_indexes
# ------------------------------------------------------------------------------
def _models_dir() -> Path:
    p = _cfg_path("NEURAL_MODELS_DIR")
    if p is not None:
        return p
    base = _cfg_path("CACHE_LIBRARY_DIR") or Path(".")
    return base / "Models"


def check_model_dinov2() -> dict[str, Any]:
    p = _models_dir() / "dinov2_vits14.onnx"
    if p.is_file():
        return _check("model_dinov2", "models_indexes", "DINOv2 ONNX model", "green", f"{p.name} ({_fmt_size(p.stat().st_size)})", path=str(p))
    return _check("model_dinov2", "models_indexes", "DINOv2 ONNX model", "red", f"Missing: {p}", path=str(p))


def check_model_yolo_obb() -> dict[str, Any]:
    p = _models_dir() / "yolo26n_card_obb.onnx"
    if p.is_file():
        return _check("model_yolo_obb", "models_indexes", "YOLO OBB card detector", "green", f"{p.name} ({_fmt_size(p.stat().st_size)})", path=str(p))
    return _check("model_yolo_obb", "models_indexes", "YOLO OBB card detector", "yellow", f"Missing (classic splitter fallback): {p}", path=str(p))


def _active_pointer_check(check_id: str, name: str, rel: tuple[str, ...], fix_label: str) -> dict[str, Any]:
    sys_dir = _cfg_path("CACHE_SYSTEM_DIR") or Path(".")
    p = sys_dir.joinpath(*rel)
    if p.is_file():
        info = ""
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig") or "{}")
            gen = data.get("generation") or data.get("active_generation") or data.get("gen")
            info = f" (generation {gen})" if gen is not None else ""
        except Exception:
            info = " (pointer unreadable)"
        return _check(check_id, "models_indexes", name, "green", f"{p.name}{info}", fixable=True, fix_label=fix_label, path=str(p))
    return _check(check_id, "models_indexes", name, "yellow", f"No active pointer yet: {p}", fixable=True, fix_label=fix_label, path=str(p))


def check_catalog_index() -> dict[str, Any]:
    return _active_pointer_check("catalog_index", "Catalog mmap index", ("Catalog", "catalog_active.json"), "Reload catalog index")


def check_prototype_index() -> dict[str, Any]:
    return _active_pointer_check("prototype_index", "Prototype composite index", ("Prototypes", "prototypes_active.json"), "Reload prototype index")


def fix_catalog_index(_body: dict) -> dict[str, Any]:
    try:
        from Core.catalog_mmap import close_all_catalog_readers

        close_all_catalog_readers()
        return {"action": "reload_catalog_index", "message": "Catalog readers closed; next access reopens the active generation", "result": {"reloaded": True}}
    except Exception as exc:
        return {"action": "reload_catalog_index", "message": f"Reload unavailable: {type(exc).__name__}", "result": {"reloaded": False}, "ok": False}


def fix_prototype_index(_body: dict) -> dict[str, Any]:
    try:
        from Core.prototype_composites import clear_prototype_memory_cache

        clear_prototype_memory_cache()
        return {"action": "reload_prototype_index", "message": "Prototype memory cache cleared; next access reloads", "result": {"reloaded": True}}
    except Exception as exc:
        return {"action": "reload_prototype_index", "message": f"Reload unavailable: {type(exc).__name__}", "result": {"reloaded": False}, "ok": False}


# ------------------------------------------------------------------------------
# network_system
# ------------------------------------------------------------------------------
def check_wireproxy() -> dict[str, Any]:
    cid, cat, nm = "wireproxy", "network_system", "WireProxy (scraper egress)"
    proxy_dir = Path(str(getattr(_cfg(), "PROXY_DIR", "") or (Path(str(getattr(_cfg(), "BASE_DIR", "."))) / "Proxy")))
    exe = proxy_dir / "wireproxy.exe"
    confs = [c for c in (proxy_dir / "wg0.conf", proxy_dir / "wg1.conf") if c.is_file()]
    try:
        pool = list((_cfg().load_scraper_settings() or {}).get("scraper_proxy_pool") or [])
    except Exception:
        pool = []
    loop = []
    for p in pool:
        m = re.match(r"^(?:\w+://)?(127\.0\.0\.1|localhost):(\d+)", str(p).strip())
        if m:
            loop.append((m.group(1), int(m.group(2))))
    if not exe.is_file() and not loop:
        return _check(cid, cat, nm, "disabled", "Not installed / no localhost proxies configured")
    if not loop:
        return _check(cid, cat, nm, "disabled", f"Installed ({len(confs)} conf) but no localhost proxies in scraper pool")
    up = 0
    for host, port in loop:
        try:
            with socket.create_connection((host, port), timeout=0.3):
                up += 1
        except Exception:
            pass
    status = "green" if up == len(loop) else ("yellow" if up else "red")
    return _check(cid, cat, nm, status, f"{up}/{len(loop)} localhost proxy listener(s) up; exe={'yes' if exe.is_file() else 'no'}, conf={len(confs)}")


def get_tailscale_ipv4(timeout_s: float = 2.0) -> dict[str, Any]:
    """Runs `tailscale status --json` (2s timeout, fail-soft). Returns `{ok, ipv4, online, error}`."""
    exe = shutil.which("tailscale") or (r"C:\Program Files\Tailscale\tailscale.exe" if os.name == "nt" else "")
    if not exe or (os.path.isabs(exe) and not os.path.exists(exe)):
        return {"ok": False, "ipv4": None, "online": False, "error": "tailscale CLI not found"}
    try:
        kwargs: dict[str, Any] = {"capture_output": True, "text": True, "timeout": float(timeout_s)}
        if os.name == "nt":
            kwargs["creationflags"] = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        proc = _subprocess_run([exe, "status", "--json"], **kwargs)
        data = json.loads(proc.stdout or "{}")
        self_node = data.get("Self") or {}
        ips = [str(ip) for ip in (self_node.get("TailscaleIPs") or data.get("TailscaleIPs") or [])]
        v4 = next((ip for ip in ips if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip)), None)
        backend_state = str(data.get("BackendState") or "").strip()
        online = bool(self_node.get("Online", bool(v4))) and backend_state == "Running"
        return {
            "ok": bool(v4),
            "ipv4": v4,
            "online": online,
            "backend_state": backend_state,
            "error": None if v4 else (backend_state or "no IPv4 assigned"),
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "ipv4": None, "online": False, "error": "timeout"}
    except Exception as exc:
        return {"ok": False, "ipv4": None, "online": False, "error": type(exc).__name__}


def check_tailscale() -> dict[str, Any]:
    cid, cat, nm = "tailscale", "network_system", "Tailscale"
    if network_probes_disabled() and _subprocess_run is subprocess.run:
        return _check(cid, cat, nm, "disabled", "Network probes disabled (test/offline mode)", ipv4=None)
    ts = get_tailscale_ipv4()
    b_state = str(ts.get("backend_state") or "").strip()
    if ts.get("ok") and b_state in ("Running", ""):
        state_lbl = "online" if ts.get("online") else "idle"
        return _check(cid, cat, nm, "green", f"IPv4 {ts['ipv4']} ({state_lbl})", ipv4=ts["ipv4"])
    if ts.get("error") == "tailscale CLI not found":
        return _check(cid, cat, nm, "disabled", "Tailscale CLI not installed", ipv4=None)
    if b_state in ("Stopped", "NeedsLogin", "NoState", "Starting"):
        return _check(cid, cat, nm, "disabled", f"Tailscale {b_state.lower()} (inactive)", ipv4=ts.get("ipv4"))
    err_low = str(ts.get("error") or "").lower()
    if "not running" in err_low or "stopped" in err_low or "needslogin" in err_low or "timeout" in err_low:
        return _check(cid, cat, nm, "disabled", f"Tailscale inactive ({ts.get('error')})", ipv4=None)
    return _check(cid, cat, nm, "yellow", f"Unavailable: {ts.get('error')}", ipv4=None)


def check_tcdb_reachability() -> dict[str, Any]:
    cid, cat, nm = "tcdb_reachability", "network_system", "TCDB reachability"
    if network_probes_disabled():
        return _check(cid, cat, nm, "disabled", "Network probes disabled (test/offline mode)")
    import requests  # local import: never loaded by tests that disable probes

    t0 = time.perf_counter()
    try:
        resp = requests.head("https://www.tcdb.com/", timeout=4.0, allow_redirects=False,
                             headers={"User-Agent": "TabulasCardHub-HealthCheck/1.0"})
        code = int(resp.status_code)
        lat = (time.perf_counter() - t0) * 1000.0
        hdrs_low = {str(k).lower(): str(v) for k, v in (getattr(resp, "headers", None) or {}).items()}
        is_cf = "cloudflare" in hdrs_low.get("server", "").lower() or bool(hdrs_low.get("cf-ray"))
        if code == 429:
            return _check(cid, cat, nm, "yellow", "HTTP 429 (rate-limited)", latency_ms=lat)
        if code == 403 and is_cf:
            return _check(cid, cat, nm, "green", "Reachable (Cloudflare-protected; HTTP 403 on passive HEAD)", latency_ms=lat)
        if code == 503 and is_cf:
            return _check(cid, cat, nm, "yellow", "HTTP 503 (Cloudflare challenge)", latency_ms=lat)
        if code < 400:
            return _check(cid, cat, nm, "green", f"HTTP {code}", latency_ms=lat)
        return _check(cid, cat, nm, "red", f"HTTP {code}", latency_ms=lat)
    except Exception as exc:
        return _check(cid, cat, nm, "red", f"Unreachable: {type(exc).__name__}", latency_ms=(time.perf_counter() - t0) * 1000.0)


def check_memory_ram_vram() -> dict[str, Any]:
    cid, cat, nm = "memory_ram_vram", "network_system", "Memory (RAM / VRAM)"
    try:
        import psutil

        vm = psutil.virtual_memory()
        pct = float(vm.percent)
        msg = f"RAM {pct:.0f}% used ({vm.available / (1024.0 ** 3):,.1f} GB free)"
    except Exception:
        return _check(cid, cat, nm, "yellow", "psutil unavailable")
    status = "red" if pct >= 95 else ("yellow" if pct >= 85 else "green")
    return _check(cid, cat, nm, status, msg)


def _iter_stale_tmp_candidates(now_ep: Optional[float] = None) -> list[Path]:
    now_v = float(now_ep if now_ep is not None else time.time())
    out: list[Path] = []
    for name in ("CACHE_SYSTEM_DIR", "CACHE_CHECKLISTS_DIR"):
        root = _cfg_path(name)
        if root is None or not root.is_dir():
            continue
        n_seen = 0
        for p in root.rglob("*.tmp"):
            n_seen += 1
            if n_seen > 20000:
                break
            try:
                if not p.is_file() or (now_v - p.stat().st_mtime) < STALE_TMP_AGE_S:
                    continue
                m = re.search(r"\.(\d+)\.\d+\.tmp$", p.name)  # `<name>.<pid>.<tid>.tmp` from atomic writers
                if m and _pid_alive(int(m.group(1))):
                    continue
                out.append(p)
            except Exception:
                continue
    lock_dir = _cfg_path("DOWNLOADED_FILES_DIR")
    if lock_dir is not None:
        lk = lock_dir / "pyautogui.lock"
        try:
            if lk.is_file() and (now_v - lk.stat().st_mtime) >= STALE_TMP_AGE_S:
                out.append(lk)
        except Exception:
            pass
    return out


def _pid_alive(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return pid == os.getpid()
    try:
        import cli as _cli

        return bool(_cli._is_pid_running(pid))
    except Exception:
        try:
            import psutil

            return bool(psutil.pid_exists(pid))
        except Exception:
            return True  # unknown -> keep file (safe)


def check_stale_temp_files() -> dict[str, Any]:
    cands = _iter_stale_tmp_candidates()
    if not cands:
        return _check("stale_temp_files", "network_system", "Stale temp files", "green", "No orphaned *.tmp / stale pyautogui.lock")
    return _check("stale_temp_files", "network_system", "Stale temp files", "yellow", f"{len(cands)} orphaned file(s) older than 10 min",
                  fixable=True, fix_label="Clean stale temp files")


def clean_stale_temp_files() -> dict[str, Any]:
    removed, skipped = [], []
    for p in _iter_stale_tmp_candidates():
        try:
            p.unlink()
            removed.append(str(p))
        except Exception as exc:
            skipped.append(f"{p}: {type(exc).__name__}")
    return {"removed": removed, "skipped": skipped}


def fix_stale_temp_files(_body: dict) -> dict[str, Any]:
    res = clean_stale_temp_files()
    return {"action": "clean_stale_temp", "message": f"Removed {len(res['removed'])} stale file(s)", "result": res}


def _list_stuck_slots() -> list[dict[str, Any]]:
    try:
        import cli as _cli
    except Exception:
        return []
    stuck = []
    lanes = list(getattr(_cli, "PROCESS_LANES", {}).keys())
    for lane in lanes:
        try:
            sf = _cli.get_lane_state_file(lane)
            if not sf.is_file():
                continue
            st = json.loads(sf.read_text(encoding="utf-8-sig") or "{}")
            if str(st.get("status") or "").upper() not in ("STARTING", "RUNNING", "PAUSED"):
                continue
            pid = int(st.get("pid") or 0)
            upd = float(st.get("updated_epoch") or st.get("start_epoch") or 0.0)
            if pid > 0 and not _cli._is_pid_running(pid) and (time.time() - upd) > 60.0:
                stuck.append({"slot": lane, "pid": pid, "job_type": str(st.get("job_type") or ""), "state_file": str(sf)})
        except Exception:
            continue
    return stuck


def check_job_slots() -> dict[str, Any]:
    stuck = _list_stuck_slots()
    if not stuck:
        return _check("job_slots", "network_system", "Worker slots", "green", "No stuck slots (state/PID consistent)")
    return _check("job_slots", "network_system", "Worker slots", "yellow",
                  f"{len(stuck)} stuck slot(s): " + ", ".join(s["slot"] for s in stuck),
                  fixable=True, fix_label="Reset stuck slot", stuck_slots=stuck)


def fix_job_slots(body: dict) -> dict[str, Any]:
    from Core.job_checkpoints import atomic_write_json

    want = str((body or {}).get("slot") or "").strip()
    reset, skipped = [], []
    for s in _list_stuck_slots():
        if want and s["slot"] != want:
            skipped.append(s["slot"])
            continue
        try:
            sf = Path(s["state_file"])
            st = json.loads(sf.read_text(encoding="utf-8-sig") or "{}")
            st["status"] = "INTERRUPTED"
            st["pid"] = 0
            st["current_item"] = "Reset by Health Check (worker PID dead)."
            st["paused_at_epoch"] = None
            st["updated_epoch"] = time.time()
            atomic_write_json(sf, st)
            try:
                import cli as _cli

                _cli.get_lane_pause_file(s["slot"]).unlink(missing_ok=True)
            except Exception:
                pass
            reset.append(s["slot"])
        except Exception as exc:
            skipped.append(f"{s['slot']}: {type(exc).__name__}")
    return {"action": "reset_stuck_slot", "message": f"Reset {len(reset)} stuck slot(s)", "result": {"reset": reset, "skipped": skipped}}


def fix_ebay_oauth(_body: dict) -> dict[str, Any]:
    try:
        import Core.market_engine as _me

        refresh_fn = getattr(_me, "refresh_ebay_oauth_tokens", None) or getattr(_me, "refresh_ebay_app_token", None)
    except Exception:
        refresh_fn = None
    if not callable(refresh_fn):
        return {"action": "refresh_ebay_token", "message": "eBay hook unavailable", "result": {}, "ok": False}
    res = refresh_fn() or {}
    exp = res.get("expires_in_s")
    user_linked = bool(res.get("user_token_linked", False))
    user_err = str(res.get("user_token_error"))[:200] if res.get("user_token_error") else None
    safe = {
        "ok": bool(res.get("ok")),
        "expires_in_s": exp,
        "user_token_linked": user_linked,
        "user_token_refreshed": bool(res.get("user_token_refreshed", False)),
        "user_token_error": user_err,
        "error": (str(res.get("error"))[:200] if res.get("error") else None),
    }
    with _LOCK:
        _NET_CACHE.pop("ebay_oauth", None)
    if safe["ok"]:
        user_msg = (
            "User token: linked"
            if user_linked
            else "User token: not linked (optional — only needed for eBay Selling)"
        )
        app_part = (
            f"App token active (expires in {int(exp)}s — Browse API ready)"
            if exp is not None
            else "App token active (Browse API ready)"
        )
        msg = f"{app_part} • {user_msg}"
        if user_err:
            msg = f"{msg} • User refresh note: {user_err}"
    else:
        msg = f"Refresh failed: {safe['error']}"
    return {"action": "refresh_ebay_token", "message": msg, "result": safe, "ok": safe["ok"]}


# ------------------------------------------------------------------------------
# Registry
# ------------------------------------------------------------------------------
CHECKS: list[tuple[str, str, str, Callable[[], dict[str, Any]], Optional[Callable[[dict], dict[str, Any]]]]] = [
    ("ebay_oauth", "apis_vault", "eBay OAuth (App + User token)", check_ebay_oauth, fix_ebay_oauth),
    ("cardsight_api", "apis_vault", "CardSight AI API key", check_cardsight_api, None),
    ("comp_provider", "apis_vault", "Comp sources / provider", check_comp_provider, None),
    ("collx", "apis_vault", "CollX", check_collx, None),
    ("card_dealer_pro", "apis_vault", "Card Dealer Pro", check_card_dealer_pro, None),
    ("master_checklist", "storage_data", "Master Checklist CSV", check_master_checklist, None),
    ("inventory_csv", "storage_data", "Inventory CSV", check_inventory_csv, None),
    ("reference_library", "storage_data", "Reference Library", check_reference_library, None),
    ("disk_space", "storage_data", "Disk space", check_disk_space, None),
    ("data_dirs", "storage_data", "Data directories", check_data_dirs, fix_data_dirs),
    ("model_dinov2", "models_indexes", "DINOv2 ONNX model", check_model_dinov2, None),
    ("model_yolo_obb", "models_indexes", "YOLO OBB card detector", check_model_yolo_obb, None),
    ("catalog_index", "models_indexes", "Catalog mmap index", check_catalog_index, fix_catalog_index),
    ("prototype_index", "models_indexes", "Prototype composite index", check_prototype_index, fix_prototype_index),
    ("wireproxy", "network_system", "WireProxy (scraper egress)", check_wireproxy, None),
    ("tcdb_reachability", "network_system", "TCDB reachability", check_tcdb_reachability, None),
    ("tailscale", "network_system", "Tailscale", check_tailscale, None),
    ("memory_ram_vram", "network_system", "Memory (RAM / VRAM)", check_memory_ram_vram, None),
    ("stale_temp_files", "network_system", "Stale temp files", check_stale_temp_files, fix_stale_temp_files),
    ("job_slots", "network_system", "Worker slots", check_job_slots, fix_job_slots),
]
CHECK_IDS = [c[0] for c in CHECKS]
_CHECK_BY_ID = {c[0]: c for c in CHECKS}


def _run_one(check_id: str) -> dict[str, Any]:
    cid, cat, nm, fn, _fix = _CHECK_BY_ID[check_id]
    return _timed(fn, cid, cat, nm)


def _refresh_background_check(check_id: str) -> None:
    try:
        res = _run_one(check_id)
        with _LOCK:
            _NET_CACHE[check_id] = (time.time(), res)
    finally:
        with _LOCK:
            _BG_INFLIGHT.discard(check_id)


def _get_background_check(check_id: str, *, allow_spawn: bool = True) -> dict[str, Any]:
    """Returns a cached network probe (15-min TTL); never blocks - spawns a refresh thread when stale."""
    with _LOCK:
        hit = _NET_CACHE.get(check_id)
        fresh = hit is not None and (time.time() - hit[0]) < NETWORK_CACHE_TTL_S
        if not fresh and allow_spawn and check_id not in _BG_INFLIGHT:
            _BG_INFLIGHT.add(check_id)
            threading.Thread(target=_refresh_background_check, args=(check_id,), name=f"health-{check_id}", daemon=True).start()
    if hit is not None:
        return dict(hit[1])
    cid, cat, nm, _fn, _fix = _CHECK_BY_ID[check_id]
    return _check(cid, cat, nm, "disabled", "Checking in background...")


def summarize(checks: list[dict[str, Any]]) -> tuple[str, dict[str, int]]:
    summary = {"green": 0, "yellow": 0, "red": 0, "disabled": 0}
    for c in checks:
        summary[c.get("status", "yellow")] = summary.get(c.get("status", "yellow"), 0) + 1
    overall = "red" if summary["red"] else ("yellow" if summary["yellow"] else "green")
    return overall, summary


def _app_mode() -> str:
    try:
        return "sandbox" if bool(getattr(_cfg(), "SANDBOX_ACTIVE_AT_IMPORT", False)) else str(_cfg().get_app_mode())
    except Exception:
        return "prod"


_FULL_REFRESH_IN_FLIGHT = False


def _refresh_full_health_sync() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    for cid in CHECK_IDS:
        if cid in BACKGROUND_CHECK_IDS:
            if network_probes_disabled() and (cid == "tcdb_reachability" or _subprocess_run is subprocess.run):
                checks.append(_run_one(cid))
            else:
                checks.append(_get_background_check(cid))
        else:
            checks.append(_run_one(cid))
    overall, summary = summarize(checks)
    payload = {
        "ok": True,
        "overall": overall,
        "app_mode": _app_mode(),
        "generated_at": _now_iso(),
        "summary": summary,
        "categories": list(CATEGORIES),
        "checks": checks,
    }
    with _LOCK:
        _FULL_CACHE["ts"] = time.time()
        _FULL_CACHE["data"] = payload
    return payload


def run_full_health(force: bool = False) -> dict[str, Any]:
    """C1 payload. 30 s in-memory cache with non-blocking stale-while-revalidate refresh."""
    global _FULL_REFRESH_IN_FLIGHT
    with _LOCK:
        cached = _FULL_CACHE.get("data")
        age = time.time() - float(_FULL_CACHE.get("ts") or 0.0)
        if not force and cached is not None:
            if age < FULL_CACHE_TTL_S:
                return dict(cached)
            if not _FULL_REFRESH_IN_FLIGHT:
                _FULL_REFRESH_IN_FLIGHT = True

                def _bg_refresh() -> None:
                    global _FULL_REFRESH_IN_FLIGHT
                    try:
                        _refresh_full_health_sync()
                    except Exception:
                        pass
                    finally:
                        with _LOCK:
                            _FULL_REFRESH_IN_FLIGHT = False

                threading.Thread(target=_bg_refresh, name="tabulas-health-swr", daemon=True).start()
            return dict(cached)
    payload = _refresh_full_health_sync()
    return dict(payload)


def get_cached_health_summary() -> Optional[dict[str, Any]]:
    """Non-blocking summary for the launch pre-flight table (None until the first sweep finishes)."""
    with _LOCK:
        data = _FULL_CACHE.get("data")
    if not data:
        return None
    return {"overall": data.get("overall"), "summary": dict(data.get("summary") or {}), "generated_at": data.get("generated_at")}


def run_fix(check_id: str, body: Optional[dict] = None) -> tuple[int, dict[str, Any]]:
    """C2 dispatcher -> (http_status, payload)."""
    cid = str(check_id or "").strip()
    if cid not in _CHECK_BY_ID:
        return 404, {"ok": False, "error": "unknown_check", "message": f"Unknown health check: {cid}"}
    _id, _cat, _nm, _fn, fix_fn = _CHECK_BY_ID[cid]
    if fix_fn is None:
        return 409, {"ok": False, "error": "not_fixable", "message": f"Health check '{cid}' has no automatic fix"}
    try:
        res = fix_fn(dict(body or {})) or {}
    except Exception as exc:
        res = {"action": f"fix_{cid}", "message": f"Fix failed: {type(exc).__name__}: {exc}", "result": {}, "ok": False}
    ok = bool(res.get("ok", True))
    _log_master(
        "HEALTH_FIX",
        f"{cid}: {res.get('message', '')}",
        level="INFO" if ok else "WARN",
        extra={"check_id": cid, "action": res.get("action"), "ok": ok, "result": res.get("result")},
    )
    if cid in BACKGROUND_CHECK_IDS:
        with _LOCK:
            _NET_CACHE.pop(cid, None)
        refreshed = _get_background_check(cid)
    else:
        refreshed = _run_one(cid)
    with _LOCK:
        _FULL_CACHE["ts"] = 0.0
    return 200, {
        "ok": ok,
        "check_id": cid,
        "action": str(res.get("action") or f"fix_{cid}"),
        "message": str(res.get("message") or ""),
        "result": res.get("result") or {},
        "check": refreshed,
    }


_STARTUP_SWEEP_STARTED = threading.Event()


def run_startup_sweep() -> dict[str, Any]:
    """Cleans orphaned temp files, refreshes network probes once, primes the full-health cache."""
    out: dict[str, Any] = {"cleaned": {}, "overall": None}
    bg_rid = ""
    try:
        from Core.maintenance_scheduler import register_background_task, finish_background_task

        bg_rid = register_background_task(
            task_id="startup_health_sweep",
            job_type="health_sweep",
            title="Startup Health Sweep",
            icon="🩺",
            trigger="background",
            detail="Running startup temp cleanup & health checks...",
        )
    except Exception:
        bg_rid = ""
    try:
        try:
            res = clean_stale_temp_files()
            out["cleaned"] = res
            if res.get("removed"):
                _log_master("HEALTH_FIX", f"stale_temp_files: startup sweep removed {len(res['removed'])} file(s)",
                            extra={"check_id": "stale_temp_files", "action": "clean_stale_temp", "result": res})
        except Exception:
            pass
        for cid in BACKGROUND_CHECK_IDS:
            with _LOCK:
                _BG_INFLIGHT.add(cid)
            _refresh_background_check(cid)
        try:
            out["overall"] = run_full_health(force=True).get("overall")
        except Exception:
            pass
        if bg_rid:
            try:
                finish_background_task(bg_rid, status="COMPLETED", detail=f"Startup health sweep finished (overall={out.get('overall')})")
            except Exception:
                pass
    except Exception as exc:
        if bg_rid:
            try:
                finish_background_task(bg_rid, status="FAILED", error_msg=str(exc))
            except Exception:
                pass
        raise
    return out


def start_startup_health_sweep() -> bool:
    """Spawns the startup sweep once per process in a daemon thread (never blocks startup)."""
    if _STARTUP_SWEEP_STARTED.is_set():
        return False
    _STARTUP_SWEEP_STARTED.set()
    threading.Thread(target=run_startup_sweep, name="tabulas-health-sweep", daemon=True).start()
    return True


def reset_caches() -> None:
    with _LOCK:
        _FULL_CACHE["ts"] = 0.0
        _FULL_CACHE["data"] = None
        _NET_CACHE.clear()
        _BG_INFLIGHT.clear()


# ==============================================================================
# C4 — UNIFIED LIVE JOBS
# ==============================================================================
_PROGRESS_TRACKER = None


def _tracker():
    global _PROGRESS_TRACKER
    if _PROGRESS_TRACKER is None:
        from Core.job_checkpoints import JobProgressTracker

        _PROGRESS_TRACKER = JobProgressTracker()
    return _PROGRESS_TRACKER


def build_live_jobs(cli_mod: Any = None) -> dict[str, Any]:
    import sys as _sys
    import json as _json
    from Core.job_checkpoints import build_queued_job, build_unified_job, sort_live_jobs

    if cli_mod is None:
        import cli as cli_mod  # type: ignore[no-redef]
    jobs: list[dict[str, Any]] = []
    try:
        all_states = cli_mod.get_all_lanes_state() or {}
    except Exception:
        all_states = {}
    for lane, st in all_states.items():
        workers = st.get("parallel_workers") if isinstance(st.get("parallel_workers"), list) else [st]
        for w in workers or [st]:
            if not isinstance(w, dict):
                continue
            raw = str(w.get("status") or "IDLE").upper()
            if raw == "IDLE":
                continue
            w_lane = str(w.get("lane") or lane)
            logs = None
            if raw in ("STARTING", "RUNNING", "PAUSED"):
                try:
                    logs = cli_mod.get_active_job_logs(max_lines=50, lane=w_lane)
                except Exception:
                    logs = None
            job = build_unified_job(w, lane=w_lane, recent_logs=logs)
            jobs.append(_tracker().apply(job))
        for q in st.get("queued_jobs") or []:
            if isinstance(q, dict):
                jobs.append(build_queued_job(q, lane=lane))

    # Merge registered background tasks (_BG_TASKS)
    seen_job_ids: set[str] = {str(j.get("job_id") or "") for j in jobs}
    bg_active: list[dict[str, Any]] = []
    recent_bg: list[dict[str, Any]] = []
    try:
        from Core.maintenance_scheduler import get_active_background_tasks, get_recent_background_tasks

        bg_active = list(get_active_background_tasks(include_recent_seconds=0.0) or [])
        recent_bg = list(get_recent_background_tasks(recent_seconds=1800.0) or [])
        for bg in bg_active + recent_bg[:10]:
            if not isinstance(bg, dict):
                continue
            rid = str(bg.get("run_id") or bg.get("task_id") or "")
            if not rid or rid in seen_job_ids:
                continue
            seen_job_ids.add(rid)
            st_raw = str(bg.get("status") or "RUNNING").strip().upper()
            st_norm = {
                "STARTING": "running",
                "RUNNING": "running",
                "COMPLETED": "completed",
                "FAILED": "failed",
                "DEFERRED": "completed",
            }.get(st_raw, st_raw.lower())
            cur_v = int(bg.get("current") or 0)
            tot_v = max(1, int(bg.get("total") or 1))
            pct_v = float(bg.get("percent") or (100.0 if st_norm == "completed" else 0.0))
            logs_list = [str(x) for x in (bg.get("logs") or [])[-50:]]
            jobs.append({
                "job_id": rid,
                "lane": rid,
                "job_type": str(bg.get("job_type") or bg.get("task_id") or "background"),
                "title": str(bg.get("title") or bg.get("process_name") or rid),
                "icon": str(bg.get("job_icon") or "🛠️"),
                "status": st_norm,
                "stage": str(bg.get("detail") or ""),
                "completed": cur_v,
                "total": tot_v,
                "percent": round(pct_v, 1),
                "elapsed_seconds": int(bg.get("elapsed_seconds") or 0),
                "updated_at": str(bg.get("updated_at") or ""),
                "is_background": True,
                "source": "background",
                "recent_logs": logs_list,
            })
    except Exception:
        pass

    # Merge inline active tasks from launch_tabulas_hub / __main__
    try:
        hub_mod = None
        for m_name in ("launch_tabulas_hub", "__main__"):
            m_cand = _sys.modules.get(m_name)
            if m_cand is not None and hasattr(m_cand, "_get_active_inline_tasks"):
                hub_mod = m_cand
                break
        if hub_mod is not None:
            for it in hub_mod._get_active_inline_tasks() or []:
                if not isinstance(it, dict):
                    continue
                tid = str(it.get("task_id") or "")
                if not tid or tid in seen_job_ids:
                    continue
                seen_job_ids.add(tid)
                st_raw = str(it.get("status") or "RUNNING").strip().upper()
                st_norm = "running" if st_raw in ("STARTING", "RUNNING") else ("failed" if st_raw == "FAILED" else "completed")
                cur_v = int(it.get("current") or 0)
                tot_v = max(1, int(it.get("total") or 1))
                pct_v = float(it.get("percent") or 0.0)
                jobs.append({
                    "job_id": tid,
                    "lane": tid,
                    "job_type": str(it.get("job_type") or "inline_task"),
                    "title": str(it.get("title") or tid),
                    "icon": str(it.get("icon") or "⚙️"),
                    "status": st_norm,
                    "stage": str(it.get("current_item") or it.get("detail") or ""),
                    "completed": cur_v,
                    "total": tot_v,
                    "percent": round(pct_v, 1),
                    "elapsed_seconds": int(it.get("elapsed_seconds") or 0),
                    "updated_at": str(it.get("updated_at") or ""),
                    "is_background": True,
                    "source": "inline",
                    "recent_logs": [str(x) for x in (it.get("logs") or [])[-50:]],
                })
    except Exception:
        pass

    # Merge active Commit Phase-2 manifests (including deferred Sales Strategy recalculation)
    try:
        import Core.config as _cfg

        sys_dir = _cfg.resolve_sandbox_read_path(Path(_cfg.get_live_base_dir()) / "Cache" / "System")
        if sys_dir.is_dir():
            for mp in sorted(sys_dir.glob("commit_phase2_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
                try:
                    m_data = _json.loads(mp.read_text(encoding="utf-8-sig"))
                except Exception:
                    continue
                if not isinstance(m_data, dict):
                    continue
                m_st = str(m_data.get("status") or "").strip().lower()
                if m_st not in ("pending", "running"):
                    continue
                jid = mp.stem
                if jid in seen_job_ids:
                    continue
                seen_job_ids.add(jid)
                batches_cnt = len(m_data.get("batches") or [])
                stage_s = str(m_data.get("stage") or ("Archiving committed batches" if m_st == "running" else "Queued Phase-2 commit"))
                jobs.append({
                    "job_id": jid,
                    "lane": jid,
                    "job_type": "commit_phase2",
                    "title": f"Commit Phase 2 ({batches_cnt} batch{'es' if batches_cnt != 1 else ''})",
                    "icon": "📦",
                    "status": "running" if m_st == "running" else "queued",
                    "stage": stage_s,
                    "completed": 1 if m_st == "running" else 0,
                    "total": 2,
                    "percent": 50.0 if m_st == "running" else 0.0,
                    "elapsed_seconds": max(0, int(time.time() - mp.stat().st_mtime)),
                    "updated_at": str(m_data.get("created_at") or ""),
                    "is_background": True,
                    "source": "phase2_commit",
                    "recent_logs": [stage_s],
                })
    except Exception:
        pass

    ordered = sort_live_jobs(jobs, max_terminal=10)
    active_id = next((j["job_id"] for j in ordered if j.get("status") == "running"), None)
    rev_src = "|".join(
        f"{j['job_id']}:{j['status']}:{j['completed']}:{j['total']}:{j.get('stage')}:{len(j.get('recent_logs') or [])}:{j.get('updated_at')}"
        for j in ordered
    )
    return {
        "ok": True,
        "revision": hashlib.sha1(rev_src.encode("utf-8")).hexdigest()[:16],
        "active_job_id": active_id,
        "jobs": ordered,
        "background_tasks": bg_active,
        "recent_background_tasks": recent_bg,
    }


def resolve_job_lane(payload: dict, cli_mod: Any = None) -> str:
    """Accepts `{lane}` (legacy) or `{job_id}`; returns the lane to act on (default `slot_1`)."""
    lane = str((payload or {}).get("lane") or "").strip()
    if lane:
        return lane
    jid = str((payload or {}).get("job_id") or "").strip()
    if jid:
        from Core.job_checkpoints import parse_live_job_id

        cand = parse_live_job_id(jid).get("lane") or ""
        if cand:
            return cand
    return "slot_1"


def get_job_for_lane(lane: str, cli_mod: Any = None) -> Optional[dict[str, Any]]:
    from Core.job_checkpoints import build_unified_job

    if cli_mod is None:
        import cli as cli_mod  # type: ignore[no-redef]
    try:
        st = cli_mod.get_active_job_state(lane=lane)
    except Exception:
        return None
    logs = None
    try:
        logs = cli_mod.get_active_job_logs(max_lines=50, lane=lane)
    except Exception:
        pass
    return _tracker().apply(build_unified_job(st, lane=lane, recent_logs=logs))


def any_prod_job_running(cli_mod: Any = None) -> bool:
    try:
        if cli_mod is None:
            import cli as cli_mod  # type: ignore[no-redef]
        for st in (cli_mod.get_all_lanes_state() or {}).values():
            for w in (st.get("parallel_workers") or [st]):
                if isinstance(w, dict) and str(w.get("status") or "").upper() in ("STARTING", "RUNNING", "PAUSED"):
                    return True
    except Exception:
        return False
    return False


# ==============================================================================
# C3 — SANDBOX STATUS / TOGGLE
# ==============================================================================
def sandbox_status(cli_mod: Any = None, cached_lanes: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    c = _cfg()
    desired = str(c.get_app_mode())
    active = bool(getattr(c, "SANDBOX_ACTIVE_AT_IMPORT", False))
    sb_root = c._resolve_sandbox_data_dir() if hasattr(c, "_resolve_sandbox_data_dir") else Path(getattr(c, "SANDBOX_DATA_DIR"))
    code_env = str(c.get_code_env()) if hasattr(c, "get_code_env") else "prod"
    data_mode = str(c.get_data_mode()) if hasattr(c, "get_data_mode") else ("sandbox" if active else "prod")
    overlay = bool(c.is_dev_sandbox_overlay()) if hasattr(c, "is_dev_sandbox_overlay") else False
    app_dir = Path(getattr(c, "APP_DIR", "."))
    prod_app_dir = Path(getattr(c, "PROD_APP_DIR", app_dir))
    dev_sb_app_dir = Path(getattr(c, "DEV_SANDBOX_APP_DIR", app_dir))
    inv_file = str(c.get_live_inventory_file()) if hasattr(c, "get_live_inventory_file") else str(getattr(c, "INVENTORY_FILE", ""))
    in_scans = str(c.get_live_input_path()) if hasattr(c, "get_live_input_path") else str(getattr(c, "INPUT_PATH", ""))
    batches_d = str(c.get_live_batches_dir()) if hasattr(c, "get_live_batches_dir") else str(getattr(c, "BATCHES_DIR", ""))
    if active:
        prod_running = False
    elif isinstance(cached_lanes, dict):
        lanes_map = cached_lanes.get("lanes") if isinstance(cached_lanes.get("lanes"), dict) else cached_lanes
        prod_running = any(
            (isinstance(st, dict) and str(st.get("status") or "").upper() == "RUNNING")
            or any(
                isinstance(pw, dict) and str(pw.get("status") or "").upper() == "RUNNING"
                for pw in ((st.get("parallel_workers") or []) if isinstance(st, dict) else [])
            )
            for st in (lanes_map or {}).values()
        )
    else:
        prod_running = any_prod_job_running(cli_mod)
    return {
        "ok": True,
        "app_mode": "sandbox" if active else "prod",
        "desired_app_mode": desired,
        "code_env": code_env,
        "data_mode": data_mode,
        "dev_sandbox_overlay": overlay,
        "app_dir": str(app_dir),
        "prod_app_dir": str(prod_app_dir),
        "dev_sandbox_app_dir": str(dev_sb_app_dir),
        "can_switch_dev": bool((dev_sb_app_dir / "launch_tabulas_hub.py").is_file()),
        "can_switch_prod": bool((prod_app_dir / "launch_tabulas_hub.py").is_file()),
        "sandbox_active": active,
        "sandbox_root": str(sb_root),
        "incoming_scans_dir": in_scans,
        "batches_dir": batches_d,
        "inventory_file": inv_file,
        "seeded": bool(c.is_sandbox_seeded(sb_root)),
        "prod_job_running": prod_running,
        "restart_required": (desired == "sandbox") != active,
        "env_override": str(os.environ.get("APP_MODE") or "").strip().lower() or None,
    }


def sandbox_toggle(payload: dict, cli_mod: Any = None) -> tuple[int, dict[str, Any]]:
    c = _cfg()
    enabled = bool((payload or {}).get("enabled"))
    confirm = bool((payload or {}).get("confirm"))
    active = bool(getattr(c, "SANDBOX_ACTIVE_AT_IMPORT", False))
    if enabled and not active and not confirm and any_prod_job_running(cli_mod):
        return 409, {
            "ok": False,
            "error": "prod_job_running",
            "requires_confirm": True,
            "message": "A production job is running. Re-send with confirm=true to switch to Sandbox after restart.",
        }
    mode = c.persist_app_mode("sandbox" if enabled else "prod")
    sb_root = c._resolve_sandbox_data_dir() if hasattr(c, "_resolve_sandbox_data_dir") else Path(getattr(c, "SANDBOX_DATA_DIR"))
    seed_res: dict[str, Any] = {}
    if enabled:
        seed_res = c.seed_sandbox_data(sb_root)
    _log_master("SANDBOX", f"App mode set to {mode} (restart required)", extra={"enabled": enabled, "seeded_created": seed_res.get("created", [])})
    env_ovr = str(os.environ.get("APP_MODE") or "").strip().lower()
    msg = f"{'Sandbox' if enabled else 'Production'} mode saved. Restart the hub to apply."
    if env_ovr in ("prod", "sandbox") and env_ovr != mode:
        msg += f" Note: APP_MODE={env_ovr} environment variable overrides the saved flag."
    return 200, {
        "ok": True,
        "app_mode": mode,
        "sandbox_active": active,
        "sandbox_root": str(sb_root),
        "seeded": bool(c.is_sandbox_seeded(sb_root)),
        "restart_required": (mode == "sandbox") != active,
        "message": msg,
    }


# ==============================================================================
# C7 — ACTIVE MARKET SUPPLY ROUTES (thin wrappers over Worker 3 hooks)
# ==============================================================================
def _market_unavailable(detail: str = "") -> tuple[int, dict[str, Any]]:
    return 501, {"ok": False, "error": "market_hook_unavailable", "message": f"Active market hooks unavailable{(': ' + detail) if detail else ''}"}


def market_active_supply(query: dict) -> tuple[int, dict[str, Any]]:
    sku = str((query.get("sku") or [""])[0] if isinstance(query.get("sku"), list) else query.get("sku") or "").strip()
    force_raw = query.get("force") or ["0"]
    force = str(force_raw[0] if isinstance(force_raw, list) else force_raw).strip().lower() in ("1", "true", "yes")
    if not sku:
        return 400, {"ok": False, "error": "missing_sku", "message": "sku query parameter is required"}
    try:
        import Core.valuation_engine as _ve

        fn = getattr(_ve, "build_active_market_pricing")
    except (ImportError, AttributeError) as exc:
        return _market_unavailable(type(exc).__name__)
    res = fn(sku, force=force) or {}
    body = dict(res) if isinstance(res, dict) else {"result": res}
    body.setdefault("sku", sku)
    body["ok"] = bool(body.get("ok", True))
    return 200, body


def market_active_supply_refresh(payload: dict) -> tuple[int, dict[str, Any]]:
    try:
        import Core.valuation_engine as _ve

        fn = getattr(_ve, "refresh_active_market_batch")
    except (ImportError, AttributeError) as exc:
        return _market_unavailable(type(exc).__name__)
    pl = payload or {}
    kwargs: dict[str, Any] = {}
    if isinstance(pl.get("skus"), list):
        kwargs["skus"] = [str(s) for s in pl["skus"]]
    for k, caster in (("limit", int), ("min_value", float), ("stale_days", int)):
        if pl.get(k) is not None:
            try:
                kwargs[k] = caster(pl[k])
            except Exception:
                return 400, {"ok": False, "error": "invalid_parameter", "message": f"{k} must be numeric"}
    bg_rid = ""
    try:
        from Core.maintenance_scheduler import register_background_task, finish_background_task

        bg_rid = register_background_task(
            task_id="market_active_supply_refresh",
            job_type="market_active_supply",
            title="Refresh Active Market Supply",
            icon="📈",
            trigger="manual",
            detail="Refreshing active market supply & pricing...",
        )
    except Exception:
        bg_rid = ""
    try:
        res = fn(**kwargs) or {}
        if bg_rid:
            try:
                finish_background_task(bg_rid, status="COMPLETED", detail="Active market supply refreshed")
            except Exception:
                pass
    except Exception as exc:
        if bg_rid:
            try:
                finish_background_task(bg_rid, status="FAILED", error_msg=str(exc))
            except Exception:
                pass
        raise
    body = dict(res) if isinstance(res, dict) else {"result": res}
    body["ok"] = bool(body.get("ok", True))
    return 200, body


# ==============================================================================
# Route dispatcher used by launch_tabulas_hub.py (returns (status, body) or None)
# ==============================================================================
def handle_ops_http_request(method: str, route: str, query: dict, payload: dict) -> Optional[tuple[int, dict[str, Any]]]:
    m = str(method or "GET").upper()
    r = str(route or "")
    q = query or {}
    if m == "GET" and r == "/api/health/full":
        f_raw = q.get("force") or ["0"]
        force = str(f_raw[0] if isinstance(f_raw, list) else f_raw).strip().lower() in ("1", "true", "yes")
        return 200, run_full_health(force=force)
    if m == "POST" and r.startswith("/api/health/fix/"):
        return run_fix(r[len("/api/health/fix/"):].strip("/"), payload or {})
    if m == "GET" and r == "/api/jobs/live":
        return 200, build_live_jobs()
    if m == "GET" and r == "/api/sandbox/status":
        return 200, sandbox_status()
    if m == "POST" and r == "/api/sandbox/toggle":
        return sandbox_toggle(payload or {})
    if m == "GET" and r == "/api/market/active-supply":
        return market_active_supply(q)
    if m == "POST" and r == "/api/market/active-supply/refresh":
        return market_active_supply_refresh(payload or {})
    return None


__all__ = [
    "CATEGORIES",
    "CHECK_IDS",
    "any_prod_job_running",
    "build_live_jobs",
    "clean_stale_temp_files",
    "get_cached_health_summary",
    "get_job_for_lane",
    "get_tailscale_ipv4",
    "handle_ops_http_request",
    "market_active_supply",
    "market_active_supply_refresh",
    "network_probes_disabled",
    "reset_caches",
    "resolve_job_lane",
    "run_fix",
    "run_full_health",
    "run_startup_sweep",
    "sandbox_status",
    "sandbox_toggle",
    "start_startup_health_sweep",
    "summarize",
]
