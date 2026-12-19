from __future__ import annotations

"""
Core/memory_manager.py — Dev Tools RAM/VRAM Telemetry, Cache Purge Engine & Graceful Shutdown Manager.

Provides:
  - `get_memory_stats(server_context=None) -> dict`
  - `purge_memory(mode="images_and_gpu", clear_disk_temp=False, server_context=None) -> dict`
  - `shutdown_all_resources(server_context=None, reason="shutdown", exit_process=False) -> dict`
  - `register_graceful_shutdown_hooks(server_context_provider=None) -> dict`

STRICT PROCESS SAFETY INVARIANT:
  - NEVER terminates global `python.exe`, `msedgedriver.exe`, or `chromedriver.exe` processes.
  - ONLY inspects or terminates child worker PIDs recorded in THIS Hub instance's
    `LOGS_DIR` / `CACHE_SYSTEM_DIR` slot JSONs (`job_state_slot_*.json` / `slot_*.json`),
    explicitly registered child PIDs (`register_child_pid`), or direct child processes of
    `server_pid` whose command line belongs to this Hub (`cli.py` / `commit_pipeline`).
"""

import atexit
from collections import Counter
import ctypes
from datetime import datetime
import errno
import gc
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import stat
import sys
import threading
import time
import traceback
import tracemalloc
from typing import Any, Callable, Optional

import cv2

import Core.config as _cfg
import Core.database as _db

try:
    import psutil as _psutil
except Exception:
    _psutil = None

__version__ = "0.25.0"

VALID_PURGE_MODES = ("images_and_gpu", "full_cold")
ACTIVE_WORKER_STATUSES = {"RUNNING", "PAUSED", "STARTING", "QUEUED"}
IDLE_WORKER_STATUSES = {"IDLE", "COMPLETED", "DONE", "STOPPED", "FAILED", "CANCELLED", "ERROR", ""}

_TRACKED_LOCK = threading.Lock()
_TRACKED_CHILD_PIDS: set[int] = set()
_TRACKED_FRONTEND_PID: Optional[int] = None

_SHUTDOWN_LOCK = threading.RLock()
_SHUTDOWN_COMPLETED: bool = False
_LAST_SHUTDOWN_LOG_PATH: Optional[Path] = None
_HOOKS_LOCK = threading.Lock()
_ATEXIT_REGISTERED: bool = False
_REGISTERED_SIGNALS: set[int] = set()
_SERVER_CONTEXT_PROVIDER: Optional[Callable[[], dict[str, Any]]] = None

_STATS_CACHE_LOCK = threading.Lock()
_STATS_CACHE_TS: float = 0.0
_STATS_CACHE_KEY: Optional[tuple[int, str]] = None
_STATS_CACHE_DATA: Optional[dict[str, Any]] = None
DEFAULT_MEMORY_STATS_TTL_SECONDS: float = 2.5


def is_benign_socket_disconnect(exc: Optional[BaseException]) -> bool:
    """
    Returns `True` when `exc` represents a benign client-side socket disconnect / aborted pipe
    (e.g. browser refresh, polling cancellation, or client closing during server shutdown).
    """
    if exc is None or not isinstance(exc, BaseException):
        return False

    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    for _ in range(4):
        if cur is None or id(cur) in seen:
            break
        seen.add(id(cur))
        if isinstance(cur, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return True
        if isinstance(cur, OSError):
            winerr = getattr(cur, "winerror", None)
            if winerr in (10053, 10054, 10038):
                return True
            err_no = getattr(cur, "errno", None)
            if err_no in (errno.EPIPE, errno.ECONNRESET, errno.ECONNABORTED, errno.EBADF):
                return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)
    return False


def invalidate_memory_stats_cache() -> None:
    """Invalidates the short-lived `get_memory_stats` TTL cache."""
    global _STATS_CACHE_TS, _STATS_CACHE_KEY, _STATS_CACHE_DATA
    with _STATS_CACHE_LOCK:
        _STATS_CACHE_TS = 0.0
        _STATS_CACHE_KEY = None
        _STATS_CACHE_DATA = None


# ==============================================================================
# 1. DYNAMIC RUNTIME PATHS & CHILD PID TRACKING
# ==============================================================================
def _resolve_runtime_paths() -> dict[str, Path]:
    """Resolves active 3-drive paths dynamically so env overrides & pytest monkeypatches apply."""
    cfg_base = Path(_cfg.get_live_base_dir())
    cache_dir = _cfg.resolve_sandbox_write_path(
        Path(getattr(_db, "CACHE_DIR", getattr(_cfg, "CACHE_DIR", cfg_base / "Cache")))
    )
    if cfg_base != _cfg._INITIAL_BASE_DIR and cache_dir == _cfg._INITIAL_BASE_DIR / "Cache":
        cache_dir = _cfg.resolve_sandbox_write_path(cfg_base / "Cache")

    cache_system_dir = Path(getattr(_cfg, "CACHE_SYSTEM_DIR", cache_dir / "System"))
    if (
        cache_dir != _cfg._INITIAL_BASE_DIR / "Cache"
        and cache_system_dir == _cfg._INITIAL_BASE_DIR / "Cache" / "System"
    ):
        cache_system_dir = cache_dir / "System"

    logs_dir = Path(getattr(_db, "LOGS_DIR", getattr(_cfg, "LOGS_DIR", cache_system_dir)))
    if cfg_base != _cfg._INITIAL_BASE_DIR and logs_dir in (
        _cfg._INITIAL_BASE_DIR / "Cache" / "System",
        _cfg._INITIAL_BASE_DIR / "Logs",
    ):
        logs_dir = cache_system_dir if (cfg_base / "Cache").exists() or not (cfg_base / "Logs").exists() else (cfg_base / "Logs")

    init_dlr = _cfg._INITIAL_BASE_DIR / "Logs" / "Logs"
    cfg_dlr = Path(getattr(_cfg, "DAILY_LOGS_ROOT", cfg_base / "Logs" / "Logs"))
    if cfg_dlr != init_dlr:
        daily_logs_root = cfg_dlr
    else:
        daily_logs_root = cfg_base / "Logs" / "Logs"

    return {
        "base_dir": cfg_base,
        "cache_dir": cache_dir,
        "cache_system_dir": cache_system_dir,
        "logs_dir": logs_dir,
        "daily_logs_root": daily_logs_root,
    }


def register_child_pid(pid: int) -> None:
    """Registers a spawned Hub worker PID for telemetry & clean shutdown tracking."""
    pid_i = int(pid or 0)
    if pid_i > 0 and pid_i != os.getpid():
        with _TRACKED_LOCK:
            _TRACKED_CHILD_PIDS.add(pid_i)


def unregister_child_pid(pid: int) -> None:
    pid_i = int(pid or 0)
    with _TRACKED_LOCK:
        _TRACKED_CHILD_PIDS.discard(pid_i)


def register_frontend_pid(pid: Optional[int]) -> None:
    """Registers an optional direct desktop window PID (e.g. Edge `--app` child)."""
    global _TRACKED_FRONTEND_PID
    pid_i = int(pid or 0)
    with _TRACKED_LOCK:
        _TRACKED_FRONTEND_PID = pid_i if pid_i > 0 else None


def reset_shutdown_state_for_tests() -> None:
    """Resets the idempotent shutdown guard & stats TTL cache strictly for isolated unit tests."""
    global _SHUTDOWN_COMPLETED, _LAST_SHUTDOWN_LOG_PATH
    with _SHUTDOWN_LOCK:
        _SHUTDOWN_COMPLETED = False
        _LAST_SHUTDOWN_LOG_PATH = None
    invalidate_memory_stats_cache()


# ==============================================================================
# 2. WIN32 / PSUTIL PROCESS MEMORY & WORKING SET HELPERS
# ==============================================================================
def _get_process_memory_win32(pid: int) -> Optional[tuple[float, float]]:
    """
    Queries `(rss_mb, private_mb)` on Windows via `GetProcessMemoryInfo` (`psapi.dll` /
    `K32GetProcessMemoryInfo` in `kernel32.dll`) using `PROCESS_MEMORY_COUNTERS_EX`.
    Zero external package dependencies and zero subprocess calls.
    """
    if os.name != "nt":
        return None
    try:
        from ctypes import wintypes

        class _PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        PROCESS_VM_READ = 0x0010

        get_cur_proc = kernel32.GetCurrentProcess
        get_cur_proc.argtypes = []
        get_cur_proc.restype = wintypes.HANDLE

        open_proc = kernel32.OpenProcess
        open_proc.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_proc.restype = wintypes.HANDLE

        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        if int(pid) == os.getpid():
            h_proc = get_cur_proc()
            must_close = False
        else:
            h_proc = open_proc(
                PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ,
                False,
                int(pid),
            )
            if not h_proc:
                h_proc = open_proc(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h_proc:
                return None
            must_close = True

        try:
            pmc = _PROCESS_MEMORY_COUNTERS_EX()
            pmc.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS_EX)
            ok = 0
            if hasattr(kernel32, "K32GetProcessMemoryInfo"):
                k32_mem = kernel32.K32GetProcessMemoryInfo
                k32_mem.argtypes = [
                    wintypes.HANDLE,
                    ctypes.POINTER(_PROCESS_MEMORY_COUNTERS_EX),
                    wintypes.DWORD,
                ]
                k32_mem.restype = wintypes.BOOL
                ok = k32_mem(h_proc, ctypes.byref(pmc), pmc.cb)
            else:
                psapi = ctypes.WinDLL("psapi", use_last_error=True)
                ps_mem = psapi.GetProcessMemoryInfo
                ps_mem.argtypes = [
                    wintypes.HANDLE,
                    ctypes.POINTER(_PROCESS_MEMORY_COUNTERS_EX),
                    wintypes.DWORD,
                ]
                ps_mem.restype = wintypes.BOOL
                ok = ps_mem(h_proc, ctypes.byref(pmc), pmc.cb)
            if not ok:
                return None
            rss_mb = round(float(pmc.WorkingSetSize) / (1024.0 * 1024.0), 2)
            priv_bytes = int(pmc.PrivateUsage or pmc.PagefileUsage or pmc.WorkingSetSize)
            priv_mb = round(float(priv_bytes) / (1024.0 * 1024.0), 2)
            return rss_mb, priv_mb
        finally:
            if must_close and h_proc:
                close_handle(h_proc)
    except Exception:
        return None


def _get_process_memory_mb(pid: int) -> tuple[float, float]:
    """Returns `(rss_mb, private_mb)` for `pid` using `psutil` if installed, else Win32 `psapi`."""
    pid_i = int(pid or 0)
    if pid_i <= 0:
        return 0.0, 0.0

    if _psutil is not None:
        try:
            proc = _psutil.Process(pid_i)
            mi = proc.memory_info()
            rss_mb = round(float(getattr(mi, "rss", 0) or 0) / (1024.0 * 1024.0), 2)
            priv_raw = getattr(mi, "private", None)
            if priv_raw is None:
                try:
                    mfi = proc.memory_full_info()
                    priv_raw = getattr(mfi, "uss", None)
                except Exception:
                    priv_raw = None
            if priv_raw is not None:
                priv_mb = round(float(priv_raw) / (1024.0 * 1024.0), 2)
                return rss_mb, priv_mb
            w32_fb = _get_process_memory_win32(pid_i)
            if w32_fb is not None:
                return rss_mb, w32_fb[1]
            return rss_mb, rss_mb
        except Exception:
            pass

    w32 = _get_process_memory_win32(pid_i)
    if w32 is not None:
        return w32
    return 0.0, 0.0


def _trim_current_process_working_set() -> bool:
    """Trims the current process's Win32 Working Set after `gc.collect()`."""
    if os.name != "nt":
        return False
    trimmed = False
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_cur_proc = kernel32.GetCurrentProcess
        get_cur_proc.argtypes = []
        get_cur_proc.restype = wintypes.HANDLE
        h_proc = get_cur_proc()

        set_ws = kernel32.SetProcessWorkingSetSize
        set_ws.argtypes = [
            wintypes.HANDLE,
            ctypes.c_size_t,
            ctypes.c_size_t,
        ]
        set_ws.restype = wintypes.BOOL
        minus_one = ctypes.c_size_t(-1)
        if set_ws(h_proc, minus_one, minus_one):
            trimmed = True

        if hasattr(kernel32, "K32EmptyWorkingSet"):
            empty_ws = kernel32.K32EmptyWorkingSet
            empty_ws.argtypes = [wintypes.HANDLE]
            empty_ws.restype = wintypes.BOOL
            if empty_ws(h_proc):
                trimmed = True
        else:
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            if hasattr(psapi, "EmptyWorkingSet"):
                empty_ws = psapi.EmptyWorkingSet
                empty_ws.argtypes = [wintypes.HANDLE]
                empty_ws.restype = wintypes.BOOL
                if empty_ws(h_proc):
                    trimmed = True
    except Exception:
        pass
    return trimmed


def _is_pid_alive(pid: int) -> bool:
    pid_i = int(pid or 0)
    if pid_i <= 0:
        return False
    if _psutil is not None:
        try:
            p = _psutil.Process(pid_i)
            return p.is_running() and p.status() != getattr(_psutil, "STATUS_ZOMBIE", "zombie")
        except Exception:
            return False
    try:
        return bool(_cfg._is_lock_holder_pid_alive(pid_i))
    except Exception:
        return False


def _get_current_process_ancestors() -> set[int]:
    """Returns `{os.getpid(), ppid, grandparent_pid, ...}` so we NEVER touch our own parent tree."""
    ancestors: set[int] = {os.getpid()}
    try:
        ppid = os.getppid()
        if ppid > 0:
            ancestors.add(ppid)
    except Exception:
        pass
    if _psutil is not None:
        try:
            cur = _psutil.Process(os.getpid())
            for par in cur.parents():
                ancestors.add(int(par.pid))
        except Exception:
            pass
    return ancestors


# ==============================================================================
# 3. HUB-OWNED WORKER & FRONTEND PROCESS DISCOVERY (STRICT SANDBOX ISOLATION)
# ==============================================================================
def _is_verified_hub_worker_pid(pid: int, server_pid: int, base_dir: Path, from_slot_file: bool) -> bool:
    """
    Verifies that `pid` is a genuine child worker belonging to THIS Hub instance and NOT
    an ancestor, external application, or another Tabulas Hub instance on a different `BASE_DIR`.
    """
    pid_i = int(pid or 0)
    if pid_i <= 0 or pid_i == os.getpid() or pid_i == server_pid:
        return False
    if pid_i in _get_current_process_ancestors():
        return False
    if not _is_pid_alive(pid_i):
        return False

    with _TRACKED_LOCK:
        explicitly_tracked = pid_i in _TRACKED_CHILD_PIDS

    if _psutil is None:
        return bool(from_slot_file or explicitly_tracked)

    try:
        proc = _psutil.Process(pid_i)
        p_name = str(proc.name() or "").lower()
        # Never touch browser drivers or unrelated non-Python system executables
        if any(drv in p_name for drv in ("msedgedriver", "chromedriver", "geckodriver", "explorer", "svchost")):
            return False

        cmdline_list = proc.cmdline() or []
        cmdline_low = " ".join(str(x) for x in cmdline_list).lower()

        # Guard against touching the live C:\Tabulas Card Hub\App instance when running inside %TEMP%
        try:
            base_res = str(base_dir.resolve()).lower()
        except Exception:
            base_res = str(base_dir).lower()
        prod_app_low = r"c:\tabulas card hub"
        if prod_app_low not in base_res:
            # Running in an isolated sandbox/worktree: reject if worker explicitly targets C:\Tabulas Card Hub\App
            try:
                p_cwd = str(proc.cwd() or "").lower()
                if prod_app_low in p_cwd and base_res not in p_cwd and not explicitly_tracked and proc.ppid() != server_pid:
                    return False
            except Exception:
                pass

        if explicitly_tracked or from_slot_file:
            return "python" in p_name or "py" in p_name

        # Direct child of server_pid: must reference Hub worker entrypoints
        if proc.ppid() == server_pid:
            if any(tok in cmdline_low for tok in ("cli.py", "commit_pipeline", "core.commit_pipeline")):
                return True
        return False
    except Exception:
        return False


def _discover_hub_workers(server_pid: int, paths: dict[str, Path]) -> list[dict[str, Any]]:
    """
    Discovers live Hub worker subprocesses strictly from this Hub's `logs_dir` / `cache_system_dir`
    slot files (`job_state_slot_*.json`, `slot_*.json`, `commit_phase2_*.json`) and verified
    direct child processes of `server_pid`.
    """
    state_dirs: list[Path] = []
    seen_d: set[str] = set()
    for cand_d in (paths["logs_dir"], paths["cache_system_dir"]):
        try:
            dk = str(cand_d.resolve()).lower()
        except Exception:
            dk = str(cand_d).lower()
        if dk not in seen_d and cand_d.is_dir():
            seen_d.add(dk)
            state_dirs.append(cand_d)

    workers_by_pid: dict[int, dict[str, Any]] = {}

    # 1. Inspect slot_1..slot_8 JSONs and Phase 2 commit manifests
    slot_files: list[tuple[str, Path]] = []
    for sd in state_dirs:
        for idx in range(1, 9):
            for fn in (f"job_state_slot_{idx}.json", f"slot_{idx}.json"):
                fp = sd / fn
                if fp.is_file():
                    slot_files.append((f"slot_{idx}", fp))
            try:
                for p_fp in sd.glob(f"job_state_slot_{idx}__p*.json"):
                    if p_fp.is_file():
                        slot_files.append((p_fp.stem.replace("job_state_", ""), p_fp))
            except Exception:
                pass
        leg_fp = sd / "job_state_ingest_inventory.json"
        if leg_fp.is_file():
            slot_files.append(("ingest_inventory", leg_fp))

    for slot_lbl, sf in slot_files:
        try:
            raw_txt = sf.read_text(encoding="utf-8-sig", errors="ignore").strip()
            if not raw_txt:
                continue
            st = json.loads(raw_txt)
        except Exception:
            continue
        if not isinstance(st, dict):
            continue

        pid_val = int(st.get("pid") or st.get("worker_pid") or 0)
        if not _is_verified_hub_worker_pid(pid_val, server_pid, paths["base_dir"], from_slot_file=True):
            continue

        status_up = str(st.get("status") or "IDLE").strip().upper()
        job_type = str(st.get("job_type") or "").strip()
        is_idle = status_up not in ACTIVE_WORKER_STATUSES
        rss_mb, priv_mb = _get_process_memory_mb(pid_val)

        existing = workers_by_pid.get(pid_val)
        # If multiple state files reference the same PID, active status takes precedence over idle
        if existing is not None and not existing["is_idle"] and is_idle:
            continue

        workers_by_pid[pid_val] = {
            "slot": str(st.get("lane") or slot_lbl),
            "pid": pid_val,
            "status": status_up or "IDLE",
            "is_idle": is_idle,
            "job_type": job_type,
            "rss_mb": rss_mb,
            "private_mb": priv_mb,
            "alive": True,
            "state_file": str(sf),
        }

    # 2. Explicitly tracked child PIDs
    with _TRACKED_LOCK:
        tracked_snapshot = list(_TRACKED_CHILD_PIDS)
    for t_pid in tracked_snapshot:
        if t_pid in workers_by_pid:
            continue
        if not _is_verified_hub_worker_pid(t_pid, server_pid, paths["base_dir"], from_slot_file=False):
            unregister_child_pid(t_pid)
            continue
        rss_mb, priv_mb = _get_process_memory_mb(t_pid)
        workers_by_pid[t_pid] = {
            "slot": "tracked_child",
            "pid": t_pid,
            "status": "IDLE",
            "is_idle": True,
            "job_type": "tracked_worker",
            "rss_mb": rss_mb,
            "private_mb": priv_mb,
            "alive": True,
            "state_file": "",
        }

    # 3. Direct child processes of `server_pid` running `cli.py` or `commit_pipeline`
    if _psutil is not None and _is_pid_alive(server_pid):
        try:
            srv_proc = _psutil.Process(server_pid)
            for ch in srv_proc.children(recursive=False):
                c_pid = int(ch.pid)
                if c_pid in workers_by_pid:
                    continue
                if not _is_verified_hub_worker_pid(c_pid, server_pid, paths["base_dir"], from_slot_file=False):
                    continue
                rss_mb, priv_mb = _get_process_memory_mb(c_pid)
                cmd_low = " ".join(str(x) for x in (ch.cmdline() or [])).lower()
                j_type = "commit_phase2" if "commit_pipeline" in cmd_low else "cli_worker"
                workers_by_pid[c_pid] = {
                    "slot": "child_worker",
                    "pid": c_pid,
                    "status": "RUNNING",
                    "is_idle": False,
                    "job_type": j_type,
                    "rss_mb": rss_mb,
                    "private_mb": priv_mb,
                    "alive": True,
                    "state_file": "",
                }
        except Exception:
            pass

    out = sorted(workers_by_pid.values(), key=lambda w: (str(w["slot"]), int(w["pid"])))
    for w in out:
        w.pop("state_file", None)
    return out


def _detect_frontend_process(server_pid: int, server_context: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """
    Detects a direct child desktop frontend process (e.g. `pywebview` WebView2 child or
    direct Edge `--app=http://127.0.0.1` child of `server_pid`) WITHOUT scanning unrelated
    system browsers.
    """
    ctx_pid = int((server_context or {}).get("frontend_pid") or 0)
    with _TRACKED_LOCK:
        tracked_f_pid = _TRACKED_FRONTEND_PID or 0

    for cand_pid, mode_lbl in ((ctx_pid, "tracked_window"), (tracked_f_pid, "tracked_window")):
        if cand_pid > 0 and _is_pid_alive(cand_pid):
            rss_mb, priv_mb = _get_process_memory_mb(cand_pid)
            return {
                "detected": True,
                "pid": cand_pid,
                "rss_mb": rss_mb,
                "private_mb": priv_mb,
                "mode": mode_lbl,
            }

    if _psutil is not None and _is_pid_alive(server_pid):
        try:
            srv_proc = _psutil.Process(server_pid)
            webview_children = []
            edge_app_cand = None
            for ch in srv_proc.children(recursive=True):
                cname = str(ch.name() or "").lower()
                if "msedgewebview2" in cname:
                    webview_children.append(ch)
                elif edge_app_cand is None and cname in ("msedge.exe", "msedge", "chrome.exe", "chrome"):
                    cmd_s = " ".join(str(x) for x in (ch.cmdline() or [])).lower()
                    if "--app=" in cmd_s and ("127.0.0.1" in cmd_s or "localhost" in cmd_s):
                        edge_app_cand = ch
            if webview_children:
                sum_rss = 0.0
                sum_priv = 0.0
                for wch in webview_children:
                    w_rss, w_priv = _get_process_memory_mb(wch.pid)
                    sum_rss += float(w_rss or 0.0)
                    sum_priv += float(w_priv or 0.0)
                return {
                    "detected": True,
                    "pid": int(webview_children[0].pid),
                    "rss_mb": round(sum_rss, 2),
                    "private_mb": round(sum_priv, 2),
                    "mode": "pywebview",
                }
            if edge_app_cand is not None:
                rss_mb, priv_mb = _get_process_memory_mb(edge_app_cand.pid)
                return {
                    "detected": True,
                    "pid": int(edge_app_cand.pid),
                    "rss_mb": rss_mb,
                    "private_mb": priv_mb,
                    "mode": "edge_app",
                }
        except Exception:
            pass

    webview_inproc = bool((server_context or {}).get("webview_active"))
    if not webview_inproc:
        for mod_name in ("launch_tabulas_hub", "__main__"):
            hub_mod = sys.modules.get(mod_name)
            if hub_mod is not None and getattr(hub_mod, "_ACTIVE_WEBVIEW_WINDOW", None) is not None:
                webview_inproc = True
                break
    if webview_inproc:
        return {
            "detected": True,
            "pid": server_pid,
            "rss_mb": 0.0,
            "private_mb": 0.0,
            "mode": "pywebview_inproc",
        }

    return {
        "detected": False,
        "pid": None,
        "rss_mb": 0.0,
        "private_mb": 0.0,
        "mode": "none",
    }


# ==============================================================================
# 4. FAST NON-BLOCKING GPU VRAM TELEMETRY (DXGI 1.4 + GRACEFUL FALLBACK)
# ==============================================================================
def _query_dxgi_live_vram_usage_mb(device_id: int) -> tuple[Optional[float], Optional[float]]:
    """
    Queries live `(used_vram_mb, budget_vram_mb)` for DXGI adapter `device_id` via
    `IDXGIAdapter3::QueryVideoMemoryInfo` (`dxgi.dll`, <1 ms, zero shell/subprocess calls).
    Returns `(None, None)` cleanly if unavailable.
    """
    if os.name != "nt":
        return None, None
    try:
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class _DXGI_QUERY_VIDEO_MEMORY_INFO(ctypes.Structure):
            _fields_ = [
                ("Budget", ctypes.c_uint64),
                ("CurrentUsage", ctypes.c_uint64),
                ("AvailableForReservation", ctypes.c_uint64),
                ("CurrentReservation", ctypes.c_uint64),
            ]

        dxgi = ctypes.WinDLL("dxgi", use_last_error=True)
        create_factory1 = dxgi.CreateDXGIFactory1
        create_factory1.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        create_factory1.restype = ctypes.c_long
        iid_factory1 = _GUID(
            0x770AAE78,
            0xF26F,
            0x4DBA,
            (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87),
        )
        iid_adapter3 = _GUID(
            0x645967A4,
            0x1392,
            0x4310,
            (ctypes.c_ubyte * 8)(0xA7, 0x98, 0x80, 0x53, 0xCE, 0x3E, 0x93, 0xFD),
        )

        factory_ptr = ctypes.c_void_p()
        if create_factory1(ctypes.byref(iid_factory1), ctypes.byref(factory_ptr)) != 0 or not factory_ptr.value:
            return None, None

        factory_vtbl = ctypes.cast(factory_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        enum_adapters1 = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)
        )(factory_vtbl[12])
        release_fn_t = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
        query_iface_t = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)
        )
        query_vmem_t = ctypes.WINFUNCTYPE(
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.POINTER(_DXGI_QUERY_VIDEO_MEMORY_INFO),
        )

        try:
            adapter_ptr = ctypes.c_void_p()
            if enum_adapters1(factory_ptr, int(max(0, device_id)), ctypes.byref(adapter_ptr)) != 0 or not adapter_ptr.value:
                return None, None
            try:
                a_vtbl = ctypes.cast(adapter_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
                qi = query_iface_t(a_vtbl[0])
                adapter3_ptr = ctypes.c_void_p()
                if qi(adapter_ptr, ctypes.byref(iid_adapter3), ctypes.byref(adapter3_ptr)) != 0 or not adapter3_ptr.value:
                    return None, None
                try:
                    a3_vtbl = ctypes.cast(adapter3_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
                    # IDXGIAdapter3::QueryVideoMemoryInfo is slot 14 (IUnknown:3 + IDXGIObject:4 + IDXGIAdapter:3 + IDXGIAdapter1:1 + IDXGIAdapter2:1 + RegisterHardwareContentProtectionTeardownStatusEvent:1 + Unregister:1 -> 14)
                    q_vmem = query_vmem_t(a3_vtbl[14])
                    info = _DXGI_QUERY_VIDEO_MEMORY_INFO()
                    # NodeIndex=0, DXGI_MEMORY_SEGMENT_GROUP_LOCAL=0
                    if q_vmem(adapter3_ptr, 0, 0, ctypes.byref(info)) == 0 and info.Budget > 0:
                        used_mb = round(float(info.CurrentUsage) / (1024.0 * 1024.0), 1)
                        budget_mb = round(float(info.Budget) / (1024.0 * 1024.0), 1)
                        return used_mb, budget_mb
                finally:
                    release_fn_t(
                        ctypes.cast(adapter3_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0][2]
                    )(adapter3_ptr)
            finally:
                release_fn_t(ctypes.cast(adapter_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0][2])(
                    adapter_ptr
                )
        finally:
            release_fn_t(factory_vtbl[2])(factory_ptr)
    except Exception:
        pass
    return None, None


def _get_gpu_stats_fast() -> dict[str, Any]:
    """Returns fast GPU & VRAM stats without spawning any external shells."""
    try:
        import Core.compute_backend as _cb

        adapters = _cb._probe_dxgi_adapters()
        if not adapters:
            return {
                "available": False,
                "name": None,
                "vendor": None,
                "adapter_type": None,
                "device_id": None,
                "total_vram_mb": None,
                "total_vram_gb": None,
                "used_vram_mb": None,
                "budget_vram_mb": None,
            }
        dev_id, best = _cb.resolve_target_gpu_device(adapters=adapters)
        ded_bytes = int(best.get("dedicated_vram_bytes") or 0)
        total_vram_mb = round(ded_bytes / (1024.0 * 1024.0), 1) if ded_bytes > 0 else round(float(best.get("vram_gb") or 0.0) * 1024.0, 1)
        used_mb, budget_mb = _query_dxgi_live_vram_usage_mb(dev_id)
        return {
            "available": True,
            "name": best.get("name"),
            "vendor": best.get("vendor"),
            "adapter_type": best.get("adapter_type"),
            "device_id": int(dev_id),
            "total_vram_mb": total_vram_mb,
            "total_vram_gb": float(best.get("vram_gb") or 0.0),
            "used_vram_mb": used_mb,
            "budget_vram_mb": budget_mb,
        }
    except Exception:
        return {
            "available": False,
            "name": None,
            "vendor": None,
            "adapter_type": None,
            "device_id": None,
            "total_vram_mb": None,
            "total_vram_gb": None,
            "used_vram_mb": None,
            "budget_vram_mb": None,
        }


# ==============================================================================
# 5. CACHE TELEMETRY & LIVE MEMORY STATS
# ==============================================================================
def _inspect_loaded_caches(server_context: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Inspects loaded RAM caches across Hub, Scope Filters, Neural Vision, Vision Grader & Compute."""
    hub_stats: dict[str, Any] = {}
    if isinstance(server_context, dict) and callable(server_context.get("get_hub_cache_stats")):
        try:
            res = server_context["get_hub_cache_stats"]()
            if isinstance(res, dict):
                hub_stats = res
        except Exception:
            hub_stats = {}
    elif "launch_tabulas_hub" in sys.modules:
        try:
            hm = sys.modules["launch_tabulas_hub"]
            chk_m = getattr(hm, "_CHK_MASTER_CACHE", {}) or {}
            chk_s = getattr(hm, "_CHK_SET_CACHE", {}) or {}
            inv_m = getattr(hm, "_INV_MEM_CACHE", {}) or {}
            dir_m = getattr(hm, "_DIR_MEM_CACHE", {}) or {}
            df_m = chk_m.get("df")
            hub_stats = {
                "master_checklist_rows": int(len(df_m)) if df_m is not None else 0,
                "set_checklist_cached_sets": len(chk_s) if isinstance(chk_s, dict) else 0,
                "inventory_cached_rows": len(inv_m.get("rows") or []) if isinstance(inv_m, dict) else 0,
                "directory_cached_rows": len(dir_m.get("rows") or []) if isinstance(dir_m, dict) else 0,
            }
        except Exception:
            hub_stats = {}

    scope_stats: dict[str, Any] = {"file_index_entries": 0, "df_index_entries": 0}
    sf_mod = sys.modules.get("Core.scope_filters")
    if sf_mod is not None:
        try:
            scope_stats = {
                "file_index_entries": len(getattr(sf_mod, "_FILE_INDEX_CACHE", {}) or {}),
                "df_index_entries": len(getattr(sf_mod, "_DF_INDEX_CACHE", {}) or {}),
            }
        except Exception:
            pass

    neural_stats: dict[str, Any] = {
        "embeddings_cached": 0,
        "set_matrices_cached": 0,
        "parallel_group_matrices_cached": 0,
        "onnx_session_loaded": False,
        "active_provider": None,
    }
    nv_mod = sys.modules.get("Core.neural_vision")
    if nv_mod is not None:
        try:
            mem_emb = getattr(nv_mod, "_MEM_EMBED_CACHE", None)
            emb_cnt = len((mem_emb or {}).get("embeddings") or {}) if isinstance(mem_emb, dict) else 0
            eng = getattr(nv_mod, "_SINGLETON_ENGINE", None)
            sess_loaded = bool(eng is not None and getattr(eng, "session", None) is not None)
            neural_stats = {
                "embeddings_cached": emb_cnt,
                "set_matrices_cached": len(getattr(nv_mod, "_SET_MATRIX_CACHE", {}) or {}),
                "parallel_group_matrices_cached": len(getattr(nv_mod, "_PAR_GROUP_MATRIX_CACHE", {}) or {}),
                "onnx_session_loaded": sess_loaded,
                "active_provider": getattr(eng, "active_provider", None) if sess_loaded else None,
            }
        except Exception:
            pass

    vg_stats: dict[str, Any] = {
        "module_loaded": False,
        "template_cache_loaded": False,
        "lazy_vec_entries": 0,
        "border_sig_entries": 0,
        "cand_ref_rgb_entries": 0,
        "back_exemplar_rgb_entries": 0,
        "proto_bank_entries": 0,
        "zeroshot_sessions": 0,
    }
    vg_mod = sys.modules.get("Core.vision_grader")
    if vg_mod is not None:
        try:
            vg_stats = {
                "module_loaded": True,
                "template_cache_loaded": getattr(vg_mod, "_MEM_TEMPLATE_CACHE", None) is not None,
                "lazy_vec_entries": len(getattr(vg_mod, "_LAZY_VEC_CACHE", {}) or {}),
                "border_sig_entries": len(getattr(vg_mod, "_LAZY_BORDER_SIG_CACHE", {}) or {}),
                "cand_ref_rgb_entries": len(getattr(vg_mod, "_CAND_REF_RGB_CACHE", {}) or {}),
                "back_exemplar_rgb_entries": len(getattr(vg_mod, "_BACK_EXEMPLAR_RGB_CACHE", {}) or {}),
                "proto_bank_entries": len(getattr(vg_mod, "_LAZY_PROTO_BANK_CACHE", {}) or {}),
                "zeroshot_sessions": len(getattr(vg_mod, "_SHARED_PATCH_EXTRACTORS", {}) or {}),
            }
        except Exception:
            pass

    cb_stats: dict[str, Any] = {
        "ocr_session_loaded": False,
        "ocr_provider": "CPUExecutionProvider",
        "opencl_active": False,
        "gpu_slot_claimed": False,
    }
    cb_mod = sys.modules.get("Core.compute_backend")
    if cb_mod is not None:
        try:
            cb_stats = {
                "ocr_session_loaded": getattr(cb_mod, "_CACHED_OCR_ENGINE", None) is not None,
                "ocr_provider": str(getattr(cb_mod, "_CACHED_OCR_PROVIDER", "CPUExecutionProvider")),
                "opencl_active": bool(getattr(cb_mod, "_OPENCL_ACTIVE_FOR_PROCESS", False)),
                "gpu_slot_claimed": bool(getattr(cb_mod, "_PROCESS_CLAIMED_GPU", False)),
            }
        except Exception:
            pass

    db_stats = {
        "master_checklist_tuple_cached": getattr(_db, "_CACHED_CHECKLIST_TUPLE", None) is not None,
    }

    rah_stats: dict[str, Any] = {}
    rah_mod = sys.modules.get("Core.review_api_helpers")
    if rah_mod is not None:
        try:
            rah_stats = {
                "set_cid_cache": len(getattr(rah_mod, "_SET_CHECKLIST_CID_CACHE", {}) or {}),
                "master_cid_cache": len(getattr(rah_mod, "_MASTER_CHECKLIST_CID_FILE_CACHE", {}) or {}),
                "guided_subset_opts_cache": len(getattr(rah_mod, "_GUIDED_SUBSET_OPTS_CACHE", {}) or {}),
                "checklist_ram_index_cache": len(getattr(rah_mod, "_CHECKLIST_RAM_INDEX_CACHE", {}) or {}),
            }
        except Exception:
            rah_stats = {}

    po_stats: dict[str, Any] = {}
    po_mod = sys.modules.get("Core.pack_odds_engine")
    if po_mod is not None:
        try:
            po_stats = {
                "store_cache_entries": len(getattr(po_mod, "_PACK_ODDS_STORE_CACHE", {}) or {}),
                "fuzzy_cache_entries": len(getattr(po_mod, "_PACK_ODDS_FUZZY_CACHE", {}) or {}),
            }
        except Exception:
            po_stats = {}

    return {
        "hub": hub_stats,
        "scope_filters": scope_stats,
        "neural_vision": neural_stats,
        "vision_grader": vg_stats,
        "compute_backend": cb_stats,
        "database": db_stats,
        "review_api_helpers": rah_stats,
        "pack_odds": po_stats,
    }


def _inspect_threads() -> dict[str, Any]:
    """Returns live Python thread counts and names for main-process diagnostics."""
    try:
        all_threads = list(threading.enumerate())
    except Exception:
        all_threads = []
    names = [str(getattr(t, "name", "") or "Thread") for t in all_threads]
    daemon_cnt = sum(1 for t in all_threads if getattr(t, "daemon", False))
    return {
        "count": len(all_threads),
        "daemon_count": daemon_cnt,
        "non_daemon_count": len(all_threads) - daemon_cnt,
        "names": names,
        "by_name": dict(Counter(names)),
    }


def _inspect_tracemalloc(limit: int = 15) -> dict[str, Any]:
    """Returns tracemalloc status and top allocators when tracing is enabled."""
    try:
        enabled = bool(tracemalloc.is_tracing())
    except Exception:
        enabled = False
    if not enabled:
        return {
            "enabled": False,
            "current_mb": 0.0,
            "peak_mb": 0.0,
            "top_allocators": [],
        }
    try:
        cur_b, peak_b = tracemalloc.get_traced_memory()
        snap = tracemalloc.take_snapshot()
        stats = snap.statistics("lineno")[: max(1, int(limit))]
        top_list = []
        for st in stats:
            frame = st.traceback[0] if st.traceback else None
            loc = f"{frame.filename}:{frame.lineno}" if frame is not None else "unknown"
            top_list.append({
                "location": loc,
                "size_mb": round(float(st.size) / (1024.0 * 1024.0), 3),
                "count": int(st.count),
            })
        return {
            "enabled": True,
            "current_mb": round(float(cur_b) / (1024.0 * 1024.0), 3),
            "peak_mb": round(float(peak_b) / (1024.0 * 1024.0), 3),
            "top_allocators": top_list,
        }
    except Exception:
        return {
            "enabled": True,
            "current_mb": 0.0,
            "peak_mb": 0.0,
            "top_allocators": [],
        }


def get_memory_stats(
    server_context: Optional[dict[str, Any]] = None,
    use_ttl_cache: bool = True,
    ttl_seconds: float = DEFAULT_MEMORY_STATS_TTL_SECONDS,
) -> dict[str, Any]:
    """
    Reports live RSS / Private Working Set RAM (MB) for the backend server, detected direct
    frontend window process, Hub worker subprocesses, in-memory cache counts, and GPU VRAM stats.
    Supports a fast 2.5s TTL cache (`use_ttl_cache=True`) invalidated automatically by `purge_memory`.
    """
    global _STATS_CACHE_TS, _STATS_CACHE_KEY, _STATS_CACHE_DATA

    rt = _resolve_runtime_paths()
    ctx = server_context if isinstance(server_context, dict) else {}
    server_pid = int(ctx.get("server_pid") or os.getpid())
    cache_key = (server_pid, str(rt["base_dir"]))
    eff_ttl = max(0.0, float(ttl_seconds or 0.0))

    if use_ttl_cache and eff_ttl > 0.0:
        now_mono = time.monotonic()
        with _STATS_CACHE_LOCK:
            if (
                _STATS_CACHE_DATA is not None
                and _STATS_CACHE_KEY == cache_key
                and (now_mono - _STATS_CACHE_TS) < eff_ttl
            ):
                return dict(_STATS_CACHE_DATA)

    b_rss, b_priv = _get_process_memory_mb(server_pid)
    backend_info = {
        "pid": server_pid,
        "rss_mb": b_rss,
        "private_mb": b_priv,
    }

    frontend_info = _detect_frontend_process(server_pid, server_context=ctx)
    workers = _discover_hub_workers(server_pid, rt)

    f_rss = float(frontend_info["rss_mb"]) if frontend_info.get("pid") not in (None, server_pid) else 0.0
    f_priv = float(frontend_info["private_mb"]) if frontend_info.get("pid") not in (None, server_pid) else 0.0
    w_rss = sum(float(w.get("rss_mb") or 0.0) for w in workers)
    w_priv = sum(float(w.get("private_mb") or 0.0) for w in workers)

    total_rss_mb = round(b_rss + f_rss + w_rss, 2)
    total_priv_mb = round(b_priv + f_priv + w_priv, 2)

    result = {
        "ok": True,
        "success": True,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "backend": backend_info,
        "frontend": frontend_info,
        "workers": workers,
        "active_worker_count": sum(1 for w in workers if not w.get("is_idle")),
        "idle_worker_count": sum(1 for w in workers if w.get("is_idle")),
        "total_rss_mb": total_rss_mb,
        "total_private_mb": total_priv_mb,
        "caches": _inspect_loaded_caches(server_context=ctx),
        "threads": _inspect_threads(),
        "tracemalloc": _inspect_tracemalloc(),
        "gpu": _get_gpu_stats_fast(),
    }

    with _STATS_CACHE_LOCK:
        _STATS_CACHE_TS = time.monotonic()
        _STATS_CACHE_KEY = cache_key
        _STATS_CACHE_DATA = dict(result)

    return result


# ==============================================================================
# 6. PROCESS TREE TERMINATION & IDLE WORKER RECYCLING
# ==============================================================================
def _terminate_pid_tree_safely(root_pid: int, timeout_sec: float = 1.5) -> list[int]:
    """
    Terminates `root_pid` and all of its descendant subprocesses cleanly:
      `terminate()` -> short wait (`timeout_sec`) -> `kill()` + Windows `taskkill /F /T /PID` fallback
      (timeout=3s) for both wrapper and child worker PIDs.
    NEVER calls global `taskkill /IM`.
    """
    pid_i = int(root_pid or 0)
    ancestors = _get_current_process_ancestors()
    if pid_i <= 0 or pid_i in ancestors:
        return []

    terminated_pids: list[int] = []
    still_alive = False
    if _psutil is not None:
        try:
            parent = _psutil.Process(pid_i)
        except Exception:
            unregister_child_pid(pid_i)
            return []

        procs = []
        try:
            procs.extend(parent.children(recursive=True))
        except Exception:
            pass
        procs.append(parent)

        # Terminate children first, then parent
        for p in procs:
            try:
                if int(p.pid) not in ancestors:
                    p.terminate()
                    terminated_pids.append(int(p.pid))
            except Exception:
                pass

        try:
            _gone, alive = _psutil.wait_procs(procs, timeout=max(0.1, float(timeout_sec)))
            for p in alive:
                try:
                    if int(p.pid) not in ancestors:
                        p.kill()
                except Exception:
                    pass
            if alive:
                _gone2, alive2 = _psutil.wait_procs(alive, timeout=0.5)
                still_alive = bool(alive2)
        except Exception:
            still_alive = True
    else:
        still_alive = True
        try:
            os.kill(pid_i, signal.SIGTERM)
            terminated_pids.append(pid_i)
        except Exception:
            pass

    if os.name == "nt" and (still_alive or _psutil is None):
        try:
            tk_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid_i)],
                capture_output=True,
                timeout=3,
                creationflags=tk_flags,
            )
            if pid_i not in terminated_pids:
                terminated_pids.append(pid_i)
        except Exception:
            pass

    unregister_child_pid(pid_i)
    return list(dict.fromkeys(terminated_pids))


def _clear_disk_scratch_dirs(cache_dir: Path) -> tuple[int, float]:
    """
    Cleans transient scratch files strictly inside `<CACHE_DIR>/Temp` and `<CACHE_DIR>/Splitter_Temp`
    (never touching `_previews` of uncommitted batches or any user media/CSVs).
    """
    removed_files = 0
    freed_bytes = 0

    def _on_rm_err(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            pass

    for sub_name in ("Temp", "Splitter_Temp"):
        scratch_dir = Path(cache_dir) / sub_name
        if not scratch_dir.is_dir():
            continue
        for child in list(scratch_dir.iterdir()):
            try:
                if child.is_file() or child.is_symlink():
                    sz = int(child.stat().st_size) if child.is_file() else 0
                    os.chmod(child, stat.S_IWRITE)
                    child.unlink(missing_ok=True)
                    removed_files += 1
                    freed_bytes += sz
                elif child.is_dir():
                    for f_in in child.rglob("*"):
                        if f_in.is_file():
                            try:
                                freed_bytes += int(f_in.stat().st_size)
                                removed_files += 1
                            except Exception:
                                pass
                    shutil.rmtree(str(child), onexc=_on_rm_err)
            except Exception:
                continue

    return removed_files, round(freed_bytes / (1024.0 * 1024.0), 3)


# ==============================================================================
# 7. PURGE MEMORY ENGINE (`images_and_gpu` & `full_cold`)
# ==============================================================================
def purge_memory(
    mode: str = "images_and_gpu",
    clear_disk_temp: bool = False,
    server_context: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Purges in-memory caches, releases GPU/ONNX sessions, recycles ONLY idle Hub workers,
    runs 2-pass `gc.collect()`, and trims the Win32 process working set:
      - `mode="images_and_gpu"`: clears image/embedding/template caches & ONNX/DirectML sessions.
      - `mode="full_cold"`: everything above PLUS drops `Master_Checklist`, `Set Directory`,
        `Inventory`, and `scope_filters` RAM caches.
    """
    clean_mode = str(mode or "images_and_gpu").strip().lower()
    if clean_mode not in VALID_PURGE_MODES:
        raise ValueError(f"Invalid purge mode '{clean_mode}'. Expected one of {VALID_PURGE_MODES}.")

    invalidate_memory_stats_cache()
    rt = _resolve_runtime_paths()
    ctx = server_context if isinstance(server_context, dict) else {}
    server_pid = int(ctx.get("server_pid") or os.getpid())

    b_rss_before, b_priv_before = _get_process_memory_mb(server_pid)
    workers_before = _discover_hub_workers(server_pid, rt)
    w_rss_before = sum(float(w.get("rss_mb") or 0.0) for w in workers_before)
    w_priv_before = sum(float(w.get("private_mb") or 0.0) for w in workers_before)
    before_rss_mb = round(b_rss_before + w_rss_before, 2)
    before_private_mb = round(b_priv_before + w_priv_before, 2)

    cleared_caches: list[str] = []

    # 1. Core.neural_vision: release ONNX/DirectML session & embedding matrices
    nv_mod = sys.modules.get("Core.neural_vision")
    if nv_mod is not None:
        try:
            eng = getattr(nv_mod, "_SINGLETON_ENGINE", None)
            if eng is not None:
                try:
                    eng.session = None
                except Exception:
                    pass
            if hasattr(nv_mod, "reset_neural_engine_cache"):
                nv_mod.reset_neural_engine_cache()
            cleared_caches.append("neural_vision")
        except Exception:
            pass

    # 2. Core.vision_grader: release image/template/border/zeroshot/ONNX caches
    vg_mod = sys.modules.get("Core.vision_grader")
    if vg_mod is not None:
        try:
            if hasattr(vg_mod, "_MEM_TEMPLATE_CACHE"):
                vg_mod._MEM_TEMPLATE_CACHE = None
            for dict_attr in (
                "_LAZY_VEC_CACHE",
                "_LAZY_BORDER_SIG_CACHE",
                "_CAND_REF_RGB_CACHE",
                "_SUBSET_FORMAT_CACHE",
                "_BACK_EXEMPLAR_RGB_CACHE",
                "_LAZY_PROTO_BANK_CACHE",
            ):
                d_obj = getattr(vg_mod, dict_attr, None)
                if hasattr(d_obj, "clear"):
                    d_obj.clear()
            for ext in list((getattr(vg_mod, "_SHARED_PATCH_EXTRACTORS", None) or {}).values()):
                try:
                    ext._session = None
                    if hasattr(ext, "_proj_cache"):
                        ext._proj_cache.clear()
                except Exception:
                    pass
            if hasattr(vg_mod, "clear_zeroshot_caches"):
                vg_mod.clear_zeroshot_caches()
            cleared_caches.append("vision_grader")
        except Exception:
            pass

    # 3. Core.parallel_inference: clear phrase/taxonomy tables
    pi_mod = sys.modules.get("Core.parallel_inference")
    if pi_mod is not None:
        try:
            for attr_n in ("_PHRASE_TABLE_CACHE", "_TAXONOMY_CACHE"):
                c_obj = getattr(pi_mod, attr_n, None)
                if hasattr(c_obj, "clear"):
                    c_obj.clear()
            cleared_caches.append("parallel_inference")
        except Exception:
            pass

    # 4. Core.compute_backend: release RapidOCR DirectML/ONNX session & GPU claim safely
    try:
        import Core.compute_backend as _cb

        with _cb._OCR_LOCK:
            _cb._CACHED_OCR_ENGINE = None
            _cb._CACHED_OCR_PROVIDER = "CPUExecutionProvider"
        if getattr(_cb, "_PROCESS_CLAIMED_GPU", False):
            claims_file = rt["logs_dir"] / "gpu_worker_claims.json"
            if claims_file.is_file():
                try:
                    with _cfg.interprocess_file_lock(claims_file.with_suffix(".json.lock")):
                        raw_c = json.loads(claims_file.read_text(encoding="utf-8-sig"))
                        if isinstance(raw_c, dict) and str(os.getpid()) in raw_c:
                            raw_c.pop(str(os.getpid()), None)
                            _cfg.atomic_write_text(claims_file, json.dumps(raw_c, indent=2), encoding="utf-8")
                except Exception:
                    pass
            _cb._PROCESS_CLAIMED_GPU = False
        cleared_caches.append("compute_backend_ocr")
    except Exception:
        pass

    # 5. OpenCV OpenCL finish / flush
    try:
        if cv2.ocl.haveOpenCL() and cv2.ocl.useOpenCL():
            cv2.ocl.finish()
            cleared_caches.append("opencv_opencl")
    except Exception:
        pass

    # 6. Recycle ONLY idle Hub worker subprocesses (NEVER active RUNNING/PAUSED workers!)
    recycled_idle_workers: list[int] = []
    for w in workers_before:
        if w.get("is_idle") and int(w.get("pid") or 0) > 0:
            w_pid = int(w["pid"])
            if _terminate_pid_tree_safely(w_pid, timeout_sec=1.2):
                recycled_idle_workers.append(w_pid)

    # 7. Optional disk scratch cleanup (`<CACHE_DIR>/Temp`, `<CACHE_DIR>/Splitter_Temp`)
    disk_temp_files = 0
    disk_temp_mb = 0.0
    if clear_disk_temp:
        disk_temp_files, disk_temp_mb = _clear_disk_scratch_dirs(rt["cache_dir"])
        cleared_caches.append("disk_temp")

    # 8. Full Cold Reset: drop Hub CSV DataFrames + scope_filters compiled index + DB checklist tuple
    if clean_mode == "full_cold":
        clear_hub_fn = ctx.get("clear_hub_caches")
        if callable(clear_hub_fn):
            try:
                clear_hub_fn("full_cold")
                cleared_caches.append("hub_caches")
            except Exception:
                pass
        elif "launch_tabulas_hub" in sys.modules:
            try:
                hm = sys.modules["launch_tabulas_hub"]
                lock = getattr(hm, "_MEM_CACHE_LOCK", None)
                if lock is not None:
                    with lock:
                        _reset_hub_module_caches(hm)
                else:
                    _reset_hub_module_caches(hm)
                cleared_caches.append("hub_caches")
            except Exception:
                pass

        try:
            from Core.scope_filters import clear_scope_filter_caches

            clear_scope_filter_caches()
            cleared_caches.append("scope_filters")
        except Exception:
            pass

        try:
            _db._CACHED_CHECKLIST_TUPLE = None
            _db._CACHED_CHECKLIST_MTIME = None
            if hasattr(_db, "_INV_COPY_COUNT_CACHE") and isinstance(_db._INV_COPY_COUNT_CACHE, dict):
                _db._INV_COPY_COUNT_CACHE["sig"] = None
                _db._INV_COPY_COUNT_CACHE["counts"] = {}
            cleared_caches.append("database_checklist")
        except Exception:
            pass

        rah_mod = sys.modules.get("Core.review_api_helpers")
        if rah_mod is not None:
            try:
                if hasattr(rah_mod, "clear_review_api_caches"):
                    rah_mod.clear_review_api_caches()
                else:
                    for lock_attr, cache_attrs in (
                        ("_MANIFEST_MEM_CACHE_LOCK", ("_MANIFEST_MEM_CACHE", "_ITEMS_META_MEM_CACHE")),
                        ("_INV_FAST_MEM_LOCK", ("_INV_FAST_MEM_CACHE",)),
                        ("_DIAG_FAST_MEM_LOCK", ("_DIAG_FAST_MEM_CACHE",)),
                        ("_INV_IMG_LOC_LOCK", ("_INV_IMG_LOC_CACHE",)),
                        ("_CHK_FAST_INDEX_LOCK", ("_CHK_FAST_INDEX_CACHE",)),
                    ):
                        lk_obj = getattr(rah_mod, lock_attr, None)
                        if lk_obj is not None:
                            with lk_obj:
                                for ca in cache_attrs:
                                    d_c = getattr(rah_mod, ca, None)
                                    if hasattr(d_c, "clear"):
                                        d_c.clear()
                cleared_caches.append("review_api_helpers")
            except Exception:
                pass

        for mod_name, fn_name, label in (
            ("Core.pack_odds_engine", "clear_pack_odds_cache", "pack_odds_engine"),
            ("Core.parallel_inference", "clear_parallel_inference_caches", "parallel_inference_caches"),
            ("Core.checklist_cleaner", "clear_canonical_set_lookup_cache", "checklist_cleaner_lookup"),
        ):
            m_obj = sys.modules.get(mod_name)
            if m_obj is not None and hasattr(m_obj, fn_name):
                try:
                    getattr(m_obj, fn_name)()
                    cleared_caches.append(label)
                except Exception:
                    pass

        bp_mod = sys.modules.get("Core.batch_processor")
        if bp_mod is not None and hasattr(bp_mod, "clear_worker_batch_scope_cache"):
            try:
                bp_mod.clear_worker_batch_scope_cache()
                cleared_caches.append("batch_processor_scope")
            except Exception:
                pass

    # 9. Two-pass GC + Win32 Working Set trim (report real private_mb delta, not EmptyWorkingSet RSS illusion)
    gc.collect()
    gc.collect()
    working_set_trimmed = _trim_current_process_working_set()

    b_rss_after, b_priv_after = _get_process_memory_mb(server_pid)
    workers_after = _discover_hub_workers(server_pid, rt)
    w_rss_after = sum(float(w.get("rss_mb") or 0.0) for w in workers_after)
    w_priv_after = sum(float(w.get("private_mb") or 0.0) for w in workers_after)
    after_rss_mb = round(b_rss_after + w_rss_after, 2)
    after_private_mb = round(b_priv_after + w_priv_after, 2)
    freed_rss_mb = round(before_rss_mb - after_rss_mb, 2)
    freed_private_mb = round(before_private_mb - after_private_mb, 2)
    backend_freed_private_mb = round(b_priv_before - b_priv_after, 2)

    invalidate_memory_stats_cache()
    fresh_stats = get_memory_stats(server_context=ctx, use_ttl_cache=False)

    return {
        "ok": True,
        "success": True,
        "mode": clean_mode,
        "clear_disk_temp": bool(clear_disk_temp),
        "before_ram_mb": before_private_mb,
        "after_ram_mb": after_private_mb,
        "freed_ram_mb": freed_private_mb,
        "before_private_mb": before_private_mb,
        "after_private_mb": after_private_mb,
        "freed_private_mb": freed_private_mb,
        "backend_before_ram_mb": b_priv_before,
        "backend_after_ram_mb": b_priv_after,
        "backend_before_private_mb": b_priv_before,
        "backend_after_private_mb": b_priv_after,
        "backend_freed_private_mb": backend_freed_private_mb,
        "before_rss_mb": before_rss_mb,
        "after_rss_mb": after_rss_mb,
        "freed_rss_mb": freed_rss_mb,
        "working_set_trimmed": working_set_trimmed,
        "recycled_idle_workers": recycled_idle_workers,
        "recycled_idle_worker_count": len(recycled_idle_workers),
        "cleared_caches": cleared_caches,
        "cleared_disk_temp_files": disk_temp_files,
        "cleared_disk_temp_mb": disk_temp_mb,
        "stats": fresh_stats,
    }


def _reset_hub_module_caches(hm: Any) -> None:
    chk_m = getattr(hm, "_CHK_MASTER_CACHE", None)
    if isinstance(chk_m, dict):
        chk_m["mtime"] = -1.0
        chk_m["df"] = None
        chk_m["known_sets"] = []
        chk_m["known_years"] = []
    chk_s = getattr(hm, "_CHK_SET_CACHE", None)
    if isinstance(chk_s, dict):
        chk_s.clear()
    inv_m = getattr(hm, "_INV_MEM_CACHE", None)
    if isinstance(inv_m, dict):
        inv_m["mtime"] = -1.0
        inv_m["rows"] = []
    dir_m = getattr(hm, "_DIR_MEM_CACHE", None)
    if isinstance(dir_m, dict):
        dir_m["mtime"] = -1.0
        dir_m["rows"] = []


# ==============================================================================
# 8. AUTOMATIC GRACEFUL SHUTDOWN MANAGER
# ==============================================================================
def _mark_slot_files_stopped(paths: dict[str, Path], terminated_pids: set[int], reason: str) -> None:
    """Marks slot JSON state files whose PID was terminated as `STOPPED` cleanly."""
    if not terminated_pids:
        return
    for sd in (paths["logs_dir"], paths["cache_system_dir"]):
        if not sd.is_dir():
            continue
        for sf in list(sd.glob("job_state_*.json")) + list(sd.glob("slot_*.json")):
            try:
                st = json.loads(sf.read_text(encoding="utf-8-sig"))
                if not isinstance(st, dict):
                    continue
                p_val = int(st.get("pid") or st.get("worker_pid") or 0)
                status_up = str(st.get("status") or "").strip().upper()
                if p_val in terminated_pids and status_up in ACTIVE_WORKER_STATUSES:
                    st["status"] = "STOPPED"
                    st["shutdown_reason"] = str(reason)
                    st["updated_epoch"] = time.time()
                    _cfg.atomic_write_text(sf, json.dumps(st, indent=2), encoding="utf-8")
            except Exception:
                continue


def _flush_logs_and_streams(closing_process: bool) -> None:
    """
    Safely flushes open logging handlers, `sys.stdout`, and `sys.stderr` WITHOUT closing
    `sys.stdout` or `sys.stderr`. Only invokes `logging.shutdown()` right before final
    process exit (`closing_process=True`) with `logging.raiseExceptions = False` so late
    daemon unwinding NEVER triggers `ValueError: I/O operation on closed file`.
    """
    try:
        for h_ref in list(getattr(logging, "_handlerList", [])):
            try:
                h = h_ref() if callable(h_ref) else h_ref
                if h is not None and hasattr(h, "flush"):
                    stream_obj = getattr(h, "stream", None)
                    if stream_obj is None or not getattr(stream_obj, "closed", False):
                        h.flush()
            except (ValueError, OSError):
                pass
            except Exception:
                pass
    except Exception:
        pass

    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not getattr(stream, "closed", False):
                stream.flush()
        except (ValueError, OSError):
            pass
        except Exception:
            pass

    if closing_process:
        try:
            logging.raiseExceptions = False
            logging.shutdown()
        except Exception:
            pass


def _open_shutdown_log_file(now_dt: datetime, fallback_daily_root: Path) -> tuple[Path, Optional[Any]]:
    """
    Opens `<DAILY_LOG_DIR>/<YYYYMMDD>_<HHMMSS>_system_shutdown.log` using a dedicated
    file handle independent of `sys.stdout` and `logging` handlers.
    """
    ymd = now_dt.strftime("%Y%m%d")
    hms = now_dt.strftime("%H%M%S")
    try:
        from Core.master_logger import get_daily_master_log_dir

        day_dir = get_daily_master_log_dir(now=now_dt)
    except Exception:
        day_dir = Path(fallback_daily_root) / ymd
        try:
            day_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    log_path = day_dir / f"{ymd}_{hms}_system_shutdown.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(log_path, "a", encoding="utf-8", errors="replace")
        return log_path, fh
    except Exception:
        return log_path, None


def _write_shutdown_log_line(fh: Optional[Any], message: str) -> None:
    """Writes a timestamped line directly to `fh` with immediate `flush()` + `os.fsync()`."""
    if fh is None:
        return
    try:
        now = datetime.now()
        ts = f"{now.strftime('%Y-%m-%d %H:%M:%S')}.{now.microsecond // 1000:03d}"
        fh.write(f"[{ts}] [PID:{os.getpid()}] {message}\n")
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    except Exception:
        pass


def shutdown_all_resources(
    server_context: Optional[dict[str, Any] | Callable[[], dict[str, Any]]] = None,
    reason: str = "shutdown",
    exit_process: bool = False,
) -> dict[str, Any]:
    """
    Idempotent graceful shutdown manager protected by `_SHUTDOWN_LOCK`:
      Step 0: Opens dedicated `<DAILY_LOG_DIR>/<YYYYMMDD>_<HHMMSS>_system_shutdown.log`
              (`flush() + os.fsync()` on every step) & mirrors start to `<YYYYMMDD>_master.log`.
      Step 1: Records before-RAM/VRAM snapshot & terminates ONLY Hub-owned child worker
              process trees (`slot_1..slot_8` + registered child PIDs — NEVER external python.exe).
      Step 2: Stops HTTP server (`stop_http_server`) BEFORE touching logging/streams.
      Step 3: Runs `purge_memory(mode="full_cold", server_context=ctx)` and logs freed RAM/VRAM.
      Step 4: Flushes `sys.stdout` & `sys.stderr` safely without closing them, and guards
              `logging.shutdown()` right at the end when `exit_process=True`.
      Step 5: Writes `SHUTDOWN_COMPLETE status=OK exit_code=0 elapsed_ms=...`, syncs & closes
              the shutdown log, and calls `os._exit(0)` if `exit_process=True`.
    """
    global _SHUTDOWN_COMPLETED, _LAST_SHUTDOWN_LOG_PATH

    with _SHUTDOWN_LOCK:
        if _SHUTDOWN_COMPLETED:
            if exit_process:
                os._exit(0)
            return {
                "ok": True,
                "success": True,
                "already_shut_down": True,
                "reason": str(reason),
                "terminated_workers": [],
                "terminated_tree_pids": [],
                "shutdown_log_path": str(_LAST_SHUTDOWN_LOG_PATH) if _LAST_SHUTDOWN_LOG_PATH else "",
            }
        _SHUTDOWN_COMPLETED = True

        t0_mono = time.monotonic()
        started_dt = datetime.now()
        step_errors: list[str] = []

        ctx: dict[str, Any] = {}
        try:
            if callable(server_context):
                ctx = server_context() or {}
            elif isinstance(server_context, dict):
                ctx = server_context
            elif callable(_SERVER_CONTEXT_PROVIDER):
                ctx = _SERVER_CONTEXT_PROVIDER() or {}
        except Exception:
            ctx = {}

        sd_ev = ctx.get("shutdown_event")
        if sd_ev is not None and hasattr(sd_ev, "set"):
            try:
                sd_ev.set()
            except Exception:
                pass

        rt = _resolve_runtime_paths()
        server_pid = int(ctx.get("server_pid") or os.getpid())
        shutdown_log_path, sd_fh = _open_shutdown_log_file(started_dt, rt["daily_logs_root"])
        _LAST_SHUTDOWN_LOG_PATH = shutdown_log_path

        _write_shutdown_log_line(
            sd_fh,
            f"SHUTDOWN_START reason={reason} server_pid={server_pid} caller_pid={os.getpid()} "
            f"exit_process={bool(exit_process)} base_dir={rt['base_dir']}",
        )

        try:
            from Core.master_logger import flush_async_logs as _flush_async_sd, log_master_event as _log_master_sd

            _flush_async_sd(timeout=2.0)
            _log_master_sd(
                "SHUTDOWN",
                f"Initiating graceful shutdown (reason={reason}, server_pid={server_pid}, exit_process={bool(exit_process)})",
                extra={"shutdown_log_path": str(shutdown_log_path), "reason": str(reason)},
            )
        except Exception:
            _log_master_sd = None  # type: ignore

        terminated_workers: list[int] = []
        terminated_tree_pids: list[int] = []
        dedup_tree_pids: list[int] = []
        server_stopped = False
        purge_res: dict[str, Any] = {}

        # Step 1: Before-RAM/VRAM snapshot & terminate ONLY Hub-owned child worker trees
        try:
            b_rss_before, b_priv_before = _get_process_memory_mb(server_pid)
            gpu_before = _get_gpu_stats_fast()
            workers = _discover_hub_workers(server_pid, rt)
            _write_shutdown_log_line(
                sd_fh,
                f"STEP_1_SNAPSHOT backend_rss_mb={b_rss_before} backend_private_mb={b_priv_before} "
                f"discovered_workers={len(workers)} worker_pids={[int(w.get('pid') or 0) for w in workers]} "
                f"gpu_used_vram_mb={gpu_before.get('used_vram_mb')} gpu_name={gpu_before.get('name')}",
            )
            for w in workers:
                w_pid = int(w.get("pid") or 0)
                if w_pid > 0:
                    tree_killed = _terminate_pid_tree_safely(w_pid, timeout_sec=(0.8 if exit_process else 1.5))
                    if tree_killed:
                        terminated_workers.append(w_pid)
                        terminated_tree_pids.extend(tree_killed)
            dedup_tree_pids = list(dict.fromkeys(terminated_tree_pids))
            _mark_slot_files_stopped(rt, set(terminated_workers), reason=reason)
            _write_shutdown_log_line(
                sd_fh,
                f"STEP_1_WORKERS_TERMINATED terminated_workers={terminated_workers} "
                f"terminated_tree_pids={dedup_tree_pids}",
            )
        except Exception:
            tb_s1 = traceback.format_exc()
            step_errors.append(f"step1_workers: {tb_s1}")
            _write_shutdown_log_line(sd_fh, f"STEP_1_ERROR\n{tb_s1.rstrip()}")

        # Step 2: Stop HTTP server cleanly BEFORE shutting down logging/streams
        stop_srv = ctx.get("stop_http_server")
        if callable(stop_srv):
            try:
                stop_srv()
                server_stopped = True
                _write_shutdown_log_line(sd_fh, "STEP_2_HTTP_SERVER stopped=True")
            except BaseException as srv_exc:
                if is_benign_socket_disconnect(srv_exc):
                    server_stopped = True
                    _write_shutdown_log_line(
                        sd_fh,
                        f"STEP_2_HTTP_SERVER stopped=True benign_disconnect={type(srv_exc).__name__}",
                    )
                else:
                    server_stopped = False
                    tb_s2 = traceback.format_exc()
                    step_errors.append(f"step2_http_server: {tb_s2}")
                    _write_shutdown_log_line(sd_fh, f"STEP_2_HTTP_SERVER_ERROR\n{tb_s2.rstrip()}")
        else:
            _write_shutdown_log_line(sd_fh, "STEP_2_HTTP_SERVER skipped=no_callback")

        # Step 3: Full cold RAM & GPU session purge (skipped on hard exit_process=True so OS reclaims instantly)
        if not exit_process:
            try:
                purge_res = purge_memory(mode="full_cold", server_context=ctx)
                gpu_after = (purge_res.get("stats") or {}).get("gpu") or {}
                _write_shutdown_log_line(
                    sd_fh,
                    f"STEP_3_PURGE_MEMORY mode=full_cold before_private_mb={purge_res.get('before_private_mb')} "
                    f"after_private_mb={purge_res.get('after_private_mb')} freed_private_mb={purge_res.get('freed_private_mb')} "
                    f"backend_before_mb={purge_res.get('backend_before_private_mb')} "
                    f"backend_after_mb={purge_res.get('backend_after_private_mb')} "
                    f"cleared_caches={purge_res.get('cleared_caches')} "
                    f"gpu_used_vram_after_mb={gpu_after.get('used_vram_mb')}",
                )
            except Exception:
                tb_s3 = traceback.format_exc()
                step_errors.append(f"step3_purge_memory: {tb_s3}")
                _write_shutdown_log_line(sd_fh, f"STEP_3_PURGE_ERROR\n{tb_s3.rstrip()}")
        else:
            _write_shutdown_log_line(sd_fh, "STEP_3_PURGE_MEMORY skipped=fast_os_exit")

        elapsed_pre_flush_ms = round((time.monotonic() - t0_mono) * 1000.0, 2)
        if callable(_log_master_sd):
            try:
                _log_master_sd(
                    "SHUTDOWN",
                    f"Graceful shutdown complete (reason={reason}, elapsed={elapsed_pre_flush_ms}ms, "
                    f"terminated_workers={terminated_workers}, freed_ram_mb={purge_res.get('freed_ram_mb', 0.0)})",
                    level="WARN" if step_errors else "INFO",
                    extra={
                        "reason": str(reason),
                        "terminated_workers": terminated_workers,
                        "terminated_tree_pids": dedup_tree_pids,
                        "server_stopped": server_stopped,
                        "shutdown_log_path": str(shutdown_log_path),
                        "errors_count": len(step_errors),
                    },
                )
            except Exception:
                pass

        # Step 4a: Flush SQLite WAL CSV mirror & close SQLite connections cleanly
        try:
            from Core.sqlite_store import flush_inventory_csv_mirror, shutdown_sqlite_store

            flush_res_sq = flush_inventory_csv_mirror(force=True)
            shutdown_sqlite_store(flush_csv=True)
            _write_shutdown_log_line(
                sd_fh,
                f"STEP_4A_SQLITE_SHUTDOWN flushed={flush_res_sq.get('flushed')} rows={flush_res_sq.get('rows')}",
            )
        except Exception as _sq_exc:
            _write_shutdown_log_line(sd_fh, f"STEP_4A_SQLITE_SHUTDOWN_ERROR err={_sq_exc}")

        # Step 4b: Spawn detached shutdown log digest + Google Drive sync (auto-disabled in pytest/sandbox)
        if not str(reason).endswith("_test") and "dry" not in str(reason).lower():
            try:
                from Core.maintenance_scheduler import spawn_detached_shutdown_log_sync

                bg_sync_res = spawn_detached_shutdown_log_sync()
                _write_shutdown_log_line(
                    sd_fh,
                    f"STEP_4B_DETACHED_LOG_SYNC spawned={bg_sync_res.get('spawned')} "
                    f"reason={bg_sync_res.get('reason', 'ok')} pid={bg_sync_res.get('pid')}",
                )
            except Exception as _bg_exc:
                _write_shutdown_log_line(sd_fh, f"STEP_4B_DETACHED_LOG_SYNC_ERROR err={_bg_exc}")

        # Step 4: Flush stdout/stderr WITHOUT closing them, and guard logging.shutdown() at end
        try:
            _flush_logs_and_streams(closing_process=bool(exit_process))
            _write_shutdown_log_line(
                sd_fh,
                f"STEP_4_STREAMS_FLUSHED closing_process={bool(exit_process)} stdout_closed={getattr(sys.stdout, 'closed', False)}",
            )
        except Exception:
            tb_s4 = traceback.format_exc()
            step_errors.append(f"step4_flush: {tb_s4}")
            _write_shutdown_log_line(sd_fh, f"STEP_4_FLUSH_ERROR\n{tb_s4.rstrip()}")

        # Step 5: Final SHUTDOWN_COMPLETE record + fsync + close + optional clean exit(0)
        elapsed_ms = round((time.monotonic() - t0_mono) * 1000.0, 2)
        _write_shutdown_log_line(
            sd_fh,
            f"SHUTDOWN_COMPLETE status=OK exit_code=0 elapsed_ms={elapsed_ms} "
            f"reason={reason} errors={len(step_errors)}",
        )
        if sd_fh is not None:
            try:
                sd_fh.flush()
                try:
                    os.fsync(sd_fh.fileno())
                except OSError:
                    pass
                sd_fh.close()
            except Exception:
                pass

        res = {
            "ok": True,
            "success": True,
            "already_shut_down": False,
            "reason": str(reason),
            "terminated_workers": terminated_workers,
            "terminated_tree_pids": dedup_tree_pids,
            "server_stopped": server_stopped,
            "purge": purge_res,
            "shutdown_log_path": str(shutdown_log_path),
            "elapsed_ms": elapsed_ms,
            "errors": step_errors,
        }

        if exit_process:
            try:
                from Core.master_logger import flush_async_logs as _flush_async_exit
                _flush_async_exit(timeout=1.0)
            except Exception:
                pass
            if os.name == "nt":
                try:
                    import ctypes
                    k32 = ctypes.windll.kernel32
                    k32.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                    k32.TerminateProcess.restype = ctypes.c_int
                    k32.TerminateProcess(ctypes.c_void_p(-1), 0)
                except Exception:
                    pass
            os._exit(0)
        return res


def register_graceful_shutdown_hooks(
    server_context_provider: Optional[Callable[[], dict[str, Any]]] = None,
) -> dict[str, Any]:
    """
    Registers idempotent `atexit` and main-thread signal hooks (`SIGINT`, `SIGTERM`,
    and Windows `SIGBREAK` when available) wired to `shutdown_all_resources`.
    """
    global _ATEXIT_REGISTERED, _SERVER_CONTEXT_PROVIDER

    with _HOOKS_LOCK:
        if callable(server_context_provider):
            _SERVER_CONTEXT_PROVIDER = server_context_provider

        if not _ATEXIT_REGISTERED:
            atexit.register(
                lambda: shutdown_all_resources(
                    server_context=_SERVER_CONTEXT_PROVIDER,
                    reason="atexit",
                    exit_process=False,
                )
            )
            _ATEXIT_REGISTERED = True

        on_main_thread = threading.current_thread() is threading.main_thread()
        if on_main_thread:
            cand_sigs = [
                getattr(signal, "SIGINT", None),
                getattr(signal, "SIGTERM", None),
                getattr(signal, "SIGBREAK", None),
            ]

            def _sig_handler(signum: int, _frame: Any) -> None:
                shutdown_all_resources(
                    server_context=_SERVER_CONTEXT_PROVIDER,
                    reason=f"signal_{signum}",
                    exit_process=True,
                )

            for sig in cand_sigs:
                if sig is None or int(sig) in _REGISTERED_SIGNALS:
                    continue
                try:
                    signal.signal(sig, _sig_handler)
                    _REGISTERED_SIGNALS.add(int(sig))
                except Exception:
                    continue

        return {
            "ok": True,
            "atexit_registered": _ATEXIT_REGISTERED,
            "registered_signals": sorted(_REGISTERED_SIGNALS),
            "on_main_thread": on_main_thread,
        }


__all__ = [
    "DEFAULT_MEMORY_STATS_TTL_SECONDS",
    "VALID_PURGE_MODES",
    "get_memory_stats",
    "invalidate_memory_stats_cache",
    "is_benign_socket_disconnect",
    "purge_memory",
    "register_child_pid",
    "register_frontend_pid",
    "register_graceful_shutdown_hooks",
    "reset_shutdown_state_for_tests",
    "shutdown_all_resources",
    "unregister_child_pid",
]
