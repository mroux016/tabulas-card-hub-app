from __future__ import annotations
# ==============================================================================
# launch_tabulas_hub.py
# Unified Python React + Full REST API Server & Launcher for C:\Tabulas Card Hub
# Release: v0.25.0-beta.9
# ==============================================================================
__version__ = "0.25.0-beta.9"
__last_updated__ = "2026-12-01 15:00:00"
import argparse
from collections import OrderedDict
import contextlib
import csv
from datetime import date as _dt_date, datetime as _dt_datetime, time as _dt_time
from decimal import Decimal as _Decimal
import errno
from http.cookies import SimpleCookie
import hashlib
import json
import logging
import math
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
import warnings
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote as _url_quote, unquote, urlparse

warnings.filterwarnings(
    "ignore",
    message=r"builtin type (SwigPyPacked|SwigPyObject|swigvarlink) has no __module__ attribute",
    category=DeprecationWarning,
)

_ACTIVE_HTTP_SERVER = None
_ACTIVE_SERVER_PORT = 5000
_ACTIVE_FORCE_BROWSER = False
_ACTIVE_OPEN_WINDOW = True
_ACTIVE_WEBVIEW_WINDOW = None
_RESTART_LOCK = threading.Lock()
_RESTART_IN_PROGRESS = False

WINDOWS_APP_USER_MODEL_ID = "Tabulas.CardHub.Desktop"
SHELL32_CARDBOARD_BOX_ICON_INDEX = 265
_WM_SETICON = 0x0080
_ICON_SMALL = 0
_ICON_BIG = 1


def set_windows_app_user_model_id(app_id: str = WINDOWS_APP_USER_MODEL_ID) -> bool:
    """Sets the Windows AppUserModelID so Tabulas has its own taskbar group instead of python.exe."""
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(str(app_id))
        return True
    except Exception:
        return False


def extract_shell32_icon_handles(
    icon_index: int = SHELL32_CARDBOARD_BOX_ICON_INDEX,
    dll_path: str | None = None,
) -> tuple[int, int]:
    """Extracts `(h_large, h_small)` icon handles from `SHELL32.dll` using `ExtractIconExW`."""
    if not sys.platform.startswith("win") and dll_path is None:
        return (0, 0)
    try:
        import ctypes
        sys_root = os.environ.get("SystemRoot", r"C:\Windows")
        target_dll = str(dll_path or os.path.join(sys_root, "System32", "SHELL32.dll"))
        large = (ctypes.c_void_p * 1)()
        small = (ctypes.c_void_p * 1)()
        count = int(ctypes.windll.shell32.ExtractIconExW(target_dll, int(icon_index), large, small, 1) or 0)
        if count <= 0:
            return (0, 0)
        return (int(large[0] or 0), int(small[0] or 0))
    except Exception:
        return (0, 0)


def apply_windows_window_icon(
    hwnd: int,
    icon_index: int = SHELL32_CARDBOARD_BOX_ICON_INDEX,
    dll_path: str | None = None,
) -> bool:
    """Applies `ICON_BIG` and `ICON_SMALL` from `SHELL32.dll` to a native Win32 window `HWND`."""
    if not hwnd or (not sys.platform.startswith("win") and dll_path is None):
        return False
    try:
        import ctypes
        h_large, h_small = extract_shell32_icon_handles(icon_index=icon_index, dll_path=dll_path)
        if not h_large and not h_small:
            return False
        user32 = ctypes.windll.user32
        if h_large:
            user32.SendMessageW(int(hwnd), _WM_SETICON, _ICON_BIG, int(h_large))
        if h_small or h_large:
            user32.SendMessageW(int(hwnd), _WM_SETICON, _ICON_SMALL, int(h_small or h_large))
        return True
    except Exception:
        return False


def _apply_pywebview_windows_icon(win, icon_index: int = SHELL32_CARDBOARD_BOX_ICON_INDEX) -> bool:
    """Resolves the `pywebview` native `HWND` and applies the Windows cardboard box icon."""
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes
        hwnd = 0
        for _ in range(15):
            native = getattr(win, "native", None)
            handle = getattr(native, "Handle", None)
            if handle is not None:
                try:
                    hwnd = int(handle.ToInt64()) if hasattr(handle, "ToInt64") else int(handle)
                except Exception:
                    hwnd = 0
            if not hwnd:
                title = str(getattr(win, "title", "") or "Tabulas Card Management Hub")
                hwnd = int(ctypes.windll.user32.FindWindowW(None, title) or 0)
            if hwnd:
                break
            time.sleep(0.2)
        return apply_windows_window_icon(hwnd, icon_index=icon_index) if hwnd else False
    except Exception:
        return False


def build_restart_command(
    port: int,
    *,
    force_browser: bool = False,
    open_window: bool = True,
    script_path: str | None = None,
    dev_sandbox: bool = False,
    wait_port_release: float = 15.0,
) -> list[str]:
    """Build the child command for self-restart, preserving window vs. headless mode."""
    script = script_path or str(Path(__file__).resolve())
    cmd = [sys.executable, script, "--port", str(int(port))]
    if dev_sandbox:
        cmd.append("--dev-sandbox")
    if wait_port_release and float(wait_port_release) > 0:
        cmd.extend(["--wait-port-release", str(int(round(float(wait_port_release))))])
    if force_browser:
        cmd.append("--browser")
        cmd.append("--no-open")
    elif not open_window:
        cmd.append("--no-open")
    return cmd


def wait_for_port_available(host: str, port: int, timeout_s: float = 15.0, poll_s: float = 0.15) -> bool:
    """Polls until TCP `(host, port)` can be bound (port released by prior process)."""
    import socket as _sock
    deadline = time.monotonic() + max(0.0, float(timeout_s or 0.0))
    while True:
        try:
            with _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM) as s:
                s.bind((host, int(port)))
                return True
        except OSError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(max(0.05, float(poll_s)))


_HANDOFF_ENV_STRIP_KEYS = frozenset({
    "APP_MODE",
    "TABULAS_CODE_ENV",
    "TABULAS_DEV_SANDBOX",
    "TABULAS_APP_DIR",
})


def _signal_background_shutdown() -> None:
    """Signals all background daemon loops and schedulers to stop promptly."""
    g = globals()
    for ev_name in ("_SHUTDOWN_EVENT", "_LANES_REFRESH_STOP", "_LANES_REFRESH_WAKE"):
        ev = g.get(ev_name)
        if ev is not None and hasattr(ev, "set"):
            try:
                ev.set()
            except Exception:
                pass
    try:
        from Core.maintenance_scheduler import stop_maintenance_scheduler_daemon

        stop_maintenance_scheduler_daemon()
    except Exception:
        pass


def _close_http_server_bounded(srv, timeout_s: float = 1.2) -> None:
    """Stops `srv.shutdown()` with a strict timeout and always closes the listening socket."""
    if srv is None:
        return

    def _do_srv_shutdown() -> None:
        try:
            srv.shutdown()
        except Exception:
            pass

    t_sd = threading.Thread(target=_do_srv_shutdown, daemon=True, name="tabulas-http-shutdown")
    t_sd.start()
    if threading.current_thread().name != "tabulas-http-shutdown":
        t_sd.join(timeout=max(0.1, float(timeout_s)))
    try:
        srv.server_close()
    except Exception:
        pass


def _destroy_webview_window_bounded(win, timeout_s: float = 0.8) -> None:
    """Destroys a `pywebview` window on a daemon thread with a bounded join."""
    if win is None:
        return

    def _do_win_destroy() -> None:
        try:
            win.destroy()
        except Exception:
            pass

    t_win = threading.Thread(target=_do_win_destroy, daemon=True, name="tabulas-win-destroy")
    t_win.start()
    t_win.join(timeout=max(0.1, float(timeout_s)))


def _terminate_owned_child_workers_fast(timeout_s: float = 0.6) -> list[int]:
    """Terminates only Hub-owned worker child processes quickly before hard exit."""
    killed: list[int] = []
    try:
        from Core.memory_manager import (
            _discover_hub_workers,
            _resolve_runtime_paths,
            _terminate_pid_tree_safely,
        )

        rt = _resolve_runtime_paths()
        workers = _discover_hub_workers(os.getpid(), rt)
        for w in workers:
            w_pid = int(w.get("pid") or 0)
            if w_pid > 0:
                tree = _terminate_pid_tree_safely(w_pid, timeout_sec=max(0.1, float(timeout_s)))
                if tree:
                    killed.extend(tree)
    except Exception:
        pass
    return killed


def build_environment_handoff_env(
    norm_target: str,
    target_dir: Path | str,
    base_env: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    """
    Constructs a clean child environment for Prod <-> Dev/Sandbox handoff:
      - Strips any inherited `APP_MODE`, `TABULAS_CODE_ENV`, `TABULAS_DEV_SANDBOX`, `TABULAS_APP_DIR`.
      - For `prod`: sets `APP_MODE=prod` and `TABULAS_CODE_ENV=prod` (never leaking sandbox/dev vars).
      - For `dev`: sets `APP_MODE=sandbox`, `TABULAS_CODE_ENV=dev`, `TABULAS_DEV_SANDBOX=1`, `TABULAS_APP_DIR`.
    """
    src_env = os.environ if base_env is None else base_env
    child_env = {
        str(k): str(v)
        for k, v in src_env.items()
        if str(k).upper() not in _HANDOFF_ENV_STRIP_KEYS
    }
    child_env["PYTHONIOENCODING"] = "utf-8"
    child_env["PYTHONUTF8"] = "1"
    if str(norm_target).strip().lower() == "dev":
        child_env["APP_MODE"] = "sandbox"
        child_env["TABULAS_CODE_ENV"] = "dev"
        child_env["TABULAS_DEV_SANDBOX"] = "1"
        child_env["TABULAS_APP_DIR"] = str(target_dir)
    else:
        child_env["APP_MODE"] = "prod"
        child_env["TABULAS_CODE_ENV"] = "prod"
    return child_env


def request_environment_handoff(
    target_env: str = "",
    *,
    confirm: bool = False,
    port: Optional[int] = None,
    busy_checker=None,
    spawn_fn=None,
    exit_fn=None,
    delay_seconds: float = 0.5,
) -> tuple[int, dict]:
    """
    Handoff between Production (`App`) and True Dev/Sandbox (`App_Sandbox` with `--dev-sandbox`).
    Shuts down the current HTTP server first and spawns the target process with
    `--wait-port-release 15` so port 5000 is released cleanly before the new server binds.
    """
    global _RESTART_IN_PROGRESS
    import Core.config as _cfg_h

    cur_code_env = _cfg_h.get_code_env() if hasattr(_cfg_h, "get_code_env") else "prod"
    raw_t = str(target_env or "").strip().lower()
    if not raw_t:
        norm_target = "prod" if cur_code_env == "dev" else "dev"
    elif raw_t in ("dev", "dev-sandbox", "dev_sandbox", "sandbox"):
        norm_target = "dev"
    elif raw_t in ("prod", "production"):
        norm_target = "prod"
    else:
        return 400, {"ok": False, "error": "invalid_target", "message": f"Unsupported target environment: {target_env!r}"}

    target_dir = Path(_cfg_h.DEV_SANDBOX_APP_DIR if norm_target == "dev" else _cfg_h.PROD_APP_DIR)
    target_script = target_dir / "launch_tabulas_hub.py"
    if not target_script.is_file():
        return 404, {
            "ok": False,
            "error": "target_launcher_missing",
            "message": f"Target launcher not found at {target_script}",
            "target_dir": str(target_dir),
        }

    if not confirm:
        try:
            from Core.health_checks import any_prod_job_running

            if cur_code_env == "prod" and any_prod_job_running():
                return 409, {
                    "ok": False,
                    "error": "prod_job_running",
                    "requires_confirm": True,
                    "message": "A production job is running. Re-send with confirm=true to switch environments.",
                }
        except Exception:
            pass
        if busy_checker is not None:
            busy_res = busy_checker()
            is_busy = bool(busy_res[0]) if isinstance(busy_res, tuple) else bool(busy_res)
            if is_busy:
                return 409, {
                    "ok": False,
                    "error": "prod_job_running",
                    "requires_confirm": True,
                    "message": "A background job is running. Re-send with confirm=true to switch environments.",
                }

    with _RESTART_LOCK:
        if _RESTART_IN_PROGRESS:
            return 200, {"ok": True, "switching": True, "target_env": norm_target, "message": "Environment switch already in progress..."}
        _RESTART_IN_PROGRESS = True

    eff_port = int(port or _ACTIVE_SERVER_PORT or os.environ.get("TABULAS_PORT", 5000) or 5000)
    force_browser = bool(_ACTIVE_FORCE_BROWSER)
    open_window = bool(_ACTIVE_OPEN_WINDOW)

    cmd = build_restart_command(
        eff_port,
        force_browser=force_browser,
        open_window=open_window,
        script_path=str(target_script),
        dev_sandbox=(norm_target == "dev"),
        wait_port_release=15.0,
    )
    child_env = build_environment_handoff_env(norm_target, target_dir)
    if norm_target == "prod":
        try:
            if hasattr(_cfg_h, "_read_persisted_app_mode") and hasattr(_cfg_h, "persist_app_mode"):
                if _cfg_h._read_persisted_app_mode() != "prod":
                    _cfg_h.persist_app_mode("prod")
        except Exception:
            pass

    def _default_spawn():
        kwargs: dict = {
            "cwd": str(target_dir),
            "env": child_env,
            "close_fds": True,
            "stdin": subprocess.DEVNULL,
        }
        if not open_window:
            kwargs["stdout"] = subprocess.DEVNULL
            kwargs["stderr"] = subprocess.DEVNULL
        cflags = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        if not open_window and sys.platform.startswith("win"):
            cflags |= int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        if cflags:
            kwargs["creationflags"] = cflags
        subprocess.Popen(cmd, **kwargs)

    do_spawn = spawn_fn or _default_spawn
    do_exit = exit_fn or (lambda: os._exit(0))

    def _handoff_worker():
        global _ACTIVE_HTTP_SERVER, _ACTIVE_WEBVIEW_WINDOW
        try:
            if delay_seconds > 0:
                time.sleep(delay_seconds)
            _signal_background_shutdown()
            srv = _ACTIVE_HTTP_SERVER
            _ACTIVE_HTTP_SERVER = None
            _close_http_server_bounded(srv, timeout_s=1.0)
            do_spawn()
            win = _ACTIVE_WEBVIEW_WINDOW
            _ACTIVE_WEBVIEW_WINDOW = None
            _destroy_webview_window_bounded(win, timeout_s=0.8)
            if exit_fn is None:
                _terminate_owned_child_workers_fast(timeout_s=0.6)
        finally:
            do_exit()

    threading.Thread(target=_handoff_worker, daemon=True, name="tabulas-env-handoff").start()
    return 200, {
        "ok": True,
        "switching": True,
        "target_env": norm_target,
        "target_script": str(target_script),
        "port": eff_port,
        "message": f"Switching to {'Dev/Sandbox (App_Sandbox)' if norm_target == 'dev' else 'Production (App)'} on port {eff_port}...",
    }


def request_clean_server_restart(
    *,
    force: bool = False,
    busy_checker=None,
    spawn_fn=None,
    exit_fn=None,
    delay_seconds: float = 0.6,
) -> dict:
    """
    Triggers a clean self-restart of the Tabulas Card Hub server, respecting active
    worker pool locks unless `force=True`.
    """
    global _RESTART_IN_PROGRESS
    from Core.maintenance_scheduler import is_worker_pool_busy

    if not force:
        checker = busy_checker or is_worker_pool_busy
        busy_res = checker()
        if isinstance(busy_res, tuple):
            is_busy, busy_reason = bool(busy_res[0]), str(busy_res[1] or "")
        else:
            is_busy, busy_reason = bool(busy_res), ""
        if is_busy:
            return {
                "ok": False,
                "success": False,
                "aborted": True,
                "reason": "worker_pool_busy",
                "error": f"Cannot restart while a background job is running ({busy_reason or 'active worker slot'}).",
            }

    with _RESTART_LOCK:
        if _RESTART_IN_PROGRESS:
            return {
                "ok": True,
                "success": True,
                "restarting": True,
                "message": "Server restart is already in progress...",
            }
        _RESTART_IN_PROGRESS = True

    port = int(_ACTIVE_SERVER_PORT or os.environ.get("TABULAS_PORT", 5000) or 5000)
    force_browser = bool(_ACTIVE_FORCE_BROWSER)
    open_window = bool(_ACTIVE_OPEN_WINDOW)
    script_path = str(Path(__file__).resolve())

    def _default_spawn():
        import Core.config as _cfg_r
        is_dev_sb = bool(getattr(_cfg_r, "is_dev_sandbox_overlay", lambda: False)())
        cmd = build_restart_command(
            port,
            force_browser=force_browser,
            open_window=open_window,
            script_path=script_path,
            dev_sandbox=is_dev_sb,
            wait_port_release=15.0,
        )
        child_env = {
            str(k): str(v)
            for k, v in os.environ.items()
            if str(k).upper() not in _HANDOFF_ENV_STRIP_KEYS
        }
        child_env["PYTHONIOENCODING"] = "utf-8"
        child_env["PYTHONUTF8"] = "1"
        if hasattr(_cfg_r, "get_app_mode"):
            child_env["APP_MODE"] = str(_cfg_r.get_app_mode())
        if is_dev_sb:
            child_env["TABULAS_DEV_SANDBOX"] = "1"
            child_env["TABULAS_CODE_ENV"] = "dev"
            child_env["TABULAS_APP_DIR"] = str(_SCRIPT_DIR)
        elif str(child_env.get("APP_MODE") or "").lower() != "sandbox":
            child_env["TABULAS_CODE_ENV"] = "prod"
        kwargs: dict = {
            "cwd": str(HUB_DIR),
            "env": child_env,
            "close_fds": True,
            "stdin": subprocess.DEVNULL,
        }
        if not open_window:
            kwargs["stdout"] = subprocess.DEVNULL
            kwargs["stderr"] = subprocess.DEVNULL
        cflags = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        if not open_window and sys.platform.startswith("win"):
            cflags |= int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        if cflags:
            kwargs["creationflags"] = cflags
        subprocess.Popen(cmd, **kwargs)

    do_spawn = spawn_fn or _default_spawn
    do_exit = exit_fn or (lambda: os._exit(0))

    def _restart_worker():
        global _ACTIVE_HTTP_SERVER, _ACTIVE_WEBVIEW_WINDOW
        try:
            if delay_seconds > 0:
                time.sleep(delay_seconds)
            _signal_background_shutdown()
            srv = _ACTIVE_HTTP_SERVER
            _ACTIVE_HTTP_SERVER = None
            _close_http_server_bounded(srv, timeout_s=1.0)
            do_spawn()
            win = _ACTIVE_WEBVIEW_WINDOW
            _ACTIVE_WEBVIEW_WINDOW = None
            _destroy_webview_window_bounded(win, timeout_s=0.8)
            if exit_fn is None:
                _terminate_owned_child_workers_fast(timeout_s=0.6)
        finally:
            do_exit()

    t = threading.Thread(target=_restart_worker, daemon=True, name="tabulas-clean-restart")
    t.start()
    return {
        "ok": True,
        "success": True,
        "restarting": True,
        "message": "Restarting Tabulas Card Hub server...",
    }


_SCRIPT_DIR = Path(__file__).resolve().parent
HUB_DIR = Path(os.environ.get("CARDS_BASE_DIR", r"C:\Tabulas Card Hub"))
# Pre-import CLI flag detection so Core.config binds Sandbox/Dev paths on import
if "--dev-sandbox" in sys.argv[1:]:
    os.environ["APP_MODE"] = "sandbox"
    os.environ["TABULAS_CODE_ENV"] = "dev"
    os.environ["TABULAS_DEV_SANDBOX"] = "1"
    os.environ["TABULAS_APP_DIR"] = str(_SCRIPT_DIR)
elif "--sandbox" in sys.argv[1:]:
    os.environ["APP_MODE"] = "sandbox"
elif __name__ == "__main__" and _SCRIPT_DIR.name.lower() == "app_sandbox" and not str(os.environ.get("APP_MODE") or "").strip():
    os.environ["APP_MODE"] = "sandbox"
    os.environ["TABULAS_CODE_ENV"] = "dev"
    os.environ["TABULAS_DEV_SANDBOX"] = "1"
    os.environ["TABULAS_APP_DIR"] = str(_SCRIPT_DIR)

for _sp in (HUB_DIR, _SCRIPT_DIR):
    if _sp.exists() and str(_sp) not in sys.path:
        sys.path.insert(0, str(_sp))
if str(_SCRIPT_DIR) not in sys.path or sys.path[0] != str(_SCRIPT_DIR):
    if str(_SCRIPT_DIR) in sys.path:
        sys.path.remove(str(_SCRIPT_DIR))
    sys.path.insert(0, str(_SCRIPT_DIR))

from Core.config import (
    APP_DIR,
    ARCHIVE_DIR,
    ARCHIVE_SCAN_PATH,
    BATCHES_DIR,
    CACHE_SYSTEM_DIR,
    CARD_LEVEL_TARGETS_FILE,
    CHECKLIST_PATH,
    COLLECTION_HISTORY_FILE,
    DAILY_LOGS_ROOT,
    EXPENSES_CSV_FILE,
    FALLBACK_SCAN_PATH,
    INPUT_PATH,
    INVENTORY_FILE,
    LABELS_OUTPUT_DIR,
    LEGACY_SET_TEMPLATES_DIR,
    LOGS_DIR,
    MARKET_ALERTS_FILE,
    MARKET_COMPS_CACHE_FILE,
    MARKET_SETTINGS_FILE,
    MASTER_DIRECTORY_CSV_FILE,
    RECOMMENDED_LOTS_FILE,
    REFERENCE_TEMPLATES_DIR as SET_LIBRARY_DIR,
    REVIEWED_CARDS_DIR,
    RUNTIME_DIR,
    SET_CART_JSON_FILE,
    SET_CHECKLISTS_DIR,
    SET_LIBRARY_ROOT,
    SOLD_CARDS_CSV,
    SPLITTER_STAGING_DIR,
    TRACKING_FILE,
    atomic_write_bytes,
    atomic_write_text,
    load_scraper_settings,
    save_scraper_settings,
    get_daily_log_dir,
    interprocess_file_lock,
)

try:
    from Core.secret_vault import install_secret_redacting_filter as _install_hub_secret_redactor

    _install_hub_secret_redactor()
except Exception:
    pass


def _safe_long_path(p) -> str:
    """C9: long-path / Windows MAX_PATH-safe string for PIL/cv2 opens (falls back to `str(p)`)."""
    try:
        from Core.safe_image_io import long_path

        return long_path(p)
    except Exception:
        return str(p)


def _current_app_mode_safe() -> str:
    """C3: effective mode of THIS process (`sandbox` only when paths were redirected at import)."""
    try:
        import Core.config as _cfg_m

        return "sandbox" if bool(getattr(_cfg_m, "SANDBOX_ACTIVE_AT_IMPORT", False)) else "prod"
    except Exception:
        return "prod"


def _sandbox_active_safe() -> bool:
    return _current_app_mode_safe() == "sandbox"


def _current_code_env_safe() -> str:
    try:
        import Core.config as _cfg_m

        return str(_cfg_m.get_code_env()) if hasattr(_cfg_m, "get_code_env") else "prod"
    except Exception:
        return "prod"


def _dev_sandbox_overlay_safe() -> bool:
    try:
        import Core.config as _cfg_m

        return bool(_cfg_m.is_dev_sandbox_overlay()) if hasattr(_cfg_m, "is_dev_sandbox_overlay") else False
    except Exception:
        return False


def _get_log_viewer_roots() -> list[Path]:
    """C5: active `DAILY_LOGS_ROOT` first, then read-only legacy roots (`<root>/Logs` + config legacy list)."""
    roots: list[Path] = [Path(DAILY_LOGS_ROOT)]
    try:
        import Core.config as _cfg_l

        legacy = list(getattr(_cfg_l, "LEGACY_DAILY_LOGS_ROOTS", []) or [])
        # When this module's DAILY_LOGS_ROOT was overridden (tests / %TEMP%), never mix in config's legacy roots
        if Path(getattr(_cfg_l, "DAILY_LOGS_ROOT", DAILY_LOGS_ROOT)) != Path(DAILY_LOGS_ROOT):
            legacy = []
    except Exception:
        legacy = []
    for cand in [Path(DAILY_LOGS_ROOT) / "Logs", *[Path(p) for p in legacy]]:
        if cand not in roots:
            roots.append(cand)
    return roots


def _write_ui_action_sync(ui_log: Path, line_str: str, category: str, title: str, message: str, logs_root: Path | None) -> None:
    try:
        from Core.secret_vault import scrub_secrets_from_text

        line_str = scrub_secrets_from_text(line_str)
        message = scrub_secrets_from_text(message)
        title = scrub_secrets_from_text(title)
    except Exception:
        pass
    try:
        from Core.config import assert_pytest_prod_write_blocked
        assert_pytest_prod_write_blocked(ui_log, operation="log_ui_action")
        ui_log.parent.mkdir(parents=True, exist_ok=True)
        with open(ui_log, "a", encoding="utf-8") as f:
            f.write(line_str)
    except Exception as exc:
        if "PYTEST PROD WRITE BLOCKED" in str(exc):
            raise
        pass
    try:
        from Core.master_logger import log_ui_action

        log_ui_action(f"{category}: {title}", details={"message": message} if message else None, logs_root=logs_root)
    except Exception as exc:
        if "PYTEST PROD WRITE BLOCKED" in str(exc):
            raise
        pass


def _log_ui_action_to_file(category: str, title: str, message: str = ""):
    """Auto-appends UI/API actions into `<DAILY_LOGS_ROOT>/YYYYMMDD/YYYYMMDD_ui_actions.log` and Master Log asynchronously."""
    try:
        import Core.config as _cfg
        from datetime import datetime
        from Core.master_logger import enqueue_async_log_call

        day_dir = get_daily_log_dir()
        now_dt = datetime.now()
        ui_log = day_dir / f"{now_dt.strftime('%Y%m%d')}_ui_actions.log"
        _cfg.assert_pytest_prod_write_blocked(ui_log, operation="log_ui_action")
        line_str = f"[{now_dt.strftime('%Y-%m-%d %H:%M:%S')}] [{category}] {title} — {message}\n"
        logs_root = Path(getattr(_cfg, "DAILY_LOGS_ROOT", DAILY_LOGS_ROOT))
        enqueue_async_log_call(_write_ui_action_sync, ui_log, line_str, category, title, message, logs_root)
    except Exception as exc:
        if "PYTEST PROD WRITE BLOCKED" in str(exc):
            raise
        pass


def _is_benign_socket_disconnect(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    try:
        from Core.memory_manager import is_benign_socket_disconnect

        return bool(is_benign_socket_disconnect(exc))
    except Exception:
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return True
        if isinstance(exc, OSError):
            if getattr(exc, "winerror", None) in (10053, 10054, 10038):
                return True
            if getattr(exc, "errno", None) in (errno.EPIPE, errno.ECONNRESET, errno.ECONNABORTED, errno.EBADF):
                return True
        return False


def _log_master_safe(
    category: str,
    message: str,
    *,
    level: str = "INFO",
    extra: dict | None = None,
    source: str = "hub",
) -> None:
    try:
        from Core.master_logger import log_master_event

        log_master_event(category, message, level=level, extra=extra, source=source)
    except Exception:
        pass


def _log_http_access_safe(
    method: str,
    path: str,
    status: int,
    duration_ms: float,
    *,
    error_payload=None,
    client_ip: str = "",
    query: str = "",
) -> None:
    try:
        import Core.config as _cfg
        from Core.master_logger import enqueue_async_log_call, log_http_access

        logs_root = Path(getattr(_cfg, "DAILY_LOGS_ROOT", DAILY_LOGS_ROOT))
        st_code = int(status)
        dur_f = float(duration_ms)
        if st_code >= 400:
            log_http_access(
                method,
                path,
                st_code,
                dur_f,
                error_payload=error_payload,
                client_ip=client_ip,
                query=query,
                logs_root=logs_root,
            )
        else:
            enqueue_async_log_call(
                log_http_access,
                method,
                path,
                st_code,
                dur_f,
                error_payload=error_payload,
                client_ip=client_ip,
                query=query,
                logs_root=logs_root,
            )
    except Exception:
        pass


def _log_worker_event_safe(
    event: str,
    *,
    lane: str = "",
    job_type: str = "",
    pid: int | None = None,
    details: dict | None = None,
) -> None:
    try:
        from Core.master_logger import log_worker_event

        log_worker_event(event, lane=lane, job_type=job_type, pid=pid, details=details)
    except Exception:
        pass


def _log_backend_exception_safe(context: str, exc: BaseException | None = None, *, tb_str: str | None = None) -> None:
    try:
        from Core.master_logger import log_backend_exception

        log_backend_exception(context, exc=exc, tb_str=tb_str)
    except Exception:
        pass


def _log_client_error_safe(payload: dict, *, client_ip: str = "") -> None:
    try:
        from Core.master_logger import log_client_error

        log_client_error(payload if isinstance(payload, dict) else {"message": str(payload)}, client_ip=client_ip)
    except Exception:
        pass


def _emit_dev_tool_monitor_line(line: str, tool_slug: str = "dev_tools") -> None:
    txt = str(line or "").rstrip("\r\n")
    if not txt:
        return
    try:
        import cli

        if hasattr(cli, "append_dev_tool_monitor_line"):
            cli.append_dev_tool_monitor_line(txt, tool_name=str(tool_slug or "dev_tools"))
        else:
            cli.append_job_log(f"[DEV:{tool_slug}] {txt}", lane="slot_1")
    except Exception:
        pass
    _bump_revision("lanes")
    try:
        wake_lanes_snapshot_refresher()
    except Exception:
        pass


def _safe_trigger_settings_snapshot(reason: str) -> None:
    try:
        def _run():
            try:
                from Core.settings_backup import trigger_auto_snapshot
                trigger_auto_snapshot(reason=reason)
            except Exception:
                pass
        threading.Thread(target=_run, name="tabulas-auto-settings-snapshot", daemon=True).start()
    except Exception:
        pass


_VENDOR_SCRIPT_MAP: dict[str, dict[str, str]] = {
    "react.production.min.js": {
        "cdn_url": "https://unpkg.com/react@18/umd/react.production.min.js",
        "crossorigin": "crossorigin ",
    },
    "react-dom.production.min.js": {
        "cdn_url": "https://unpkg.com/react-dom@18/umd/react-dom.production.min.js",
        "crossorigin": "crossorigin ",
    },
    "babel.min.js": {
        "cdn_url": "https://unpkg.com/@babel/standalone/babel.min.js",
        "crossorigin": "",
    },
}


def _find_cached_vendor_script(filename: str) -> Path | None:
    fname = str(filename or "").strip()
    if fname not in _VENDOR_SCRIPT_MAP:
        return None
    import Core.config as _cfg

    candidates = [
        _SCRIPT_DIR / "assets" / "vendor" / fname,
        Path(getattr(_cfg, "CACHE_SYSTEM_DIR", CACHE_SYSTEM_DIR)) / "vendor_js" / fname,
        Path(CACHE_SYSTEM_DIR) / "vendor_js" / fname,
    ]
    for cand in candidates:
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                return cand
        except OSError:
            continue
    return None


def _build_vendor_script_tags() -> str:
    tags: list[str] = []
    for fname, meta in _VENDOR_SCRIPT_MAP.items():
        xo = meta.get("crossorigin", "")
        cdn = meta["cdn_url"]
        if _find_cached_vendor_script(fname) is not None:
            tags.append(
                f'  <script {xo}src="/api/vendor/{fname}" '
                f'onerror="this.onerror=null;this.src=\'{cdn}\'"></script>'
            )
        else:
            tags.append(f'  <script {xo}src="{cdn}"></script>')
    return "\n".join(tags)


def _warm_vendor_scripts_cache(
    target_dir: Path | None = None,
    *,
    http_get=None,
    timeout: float = 8.0,
) -> dict:
    """
    Downloads missing React / ReactDOM / Babel vendor bundles into `CACHE_SYSTEM_DIR / "vendor_js"`
    atomically so subsequent page loads serve `/api/vendor/<filename>` locally with ETag caching.
    """
    import Core.config as _cfg

    dest_dir = Path(target_dir) if target_dir is not None else (
        Path(getattr(_cfg, "CACHE_SYSTEM_DIR", CACHE_SYSTEM_DIR)) / "vendor_js"
    )
    if http_get is None:
        try:
            import requests

            http_get = requests.get
        except Exception:
            return {"ok": False, "downloaded": [], "cached": [], "errors": {"requests": "unavailable"}}

    downloaded: list[str] = []
    already_cached: list[str] = []
    errors: dict[str, str] = {}

    for fname, meta in _VENDOR_SCRIPT_MAP.items():
        if target_dir is None and _find_cached_vendor_script(fname) is not None:
            already_cached.append(fname)
            continue
        dest_file = dest_dir / fname
        try:
            if dest_file.is_file() and dest_file.stat().st_size > 0:
                already_cached.append(fname)
                continue
        except OSError:
            pass
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            resp = http_get(
                meta["cdn_url"],
                headers={"User-Agent": "TabulasCardHub/1.0"},
                timeout=timeout,
            )
            status_code = int(getattr(resp, "status_code", 0) or 0)
            body = getattr(resp, "content", None)
            if body is None:
                body = str(getattr(resp, "text", "") or "").encode("utf-8")
            if status_code == 200 and body and len(body) > 256:
                tmp_file = dest_dir / f".{fname}.{os.getpid()}.{threading.get_ident()}.tmp"
                tmp_file.write_bytes(body)
                os.replace(str(tmp_file), str(dest_file))
                downloaded.append(fname)
            else:
                errors[fname] = f"HTTP {status_code} ({len(body or b'')} bytes)"
        except Exception as exc:
            errors[fname] = str(exc)

    return {
        "ok": len(errors) == 0,
        "downloaded": downloaded,
        "cached": already_cached,
        "errors": errors,
        "target_dir": str(dest_dir),
    }


def _start_background_vendor_js_prewarm():
    """Spawns a non-blocking daemon thread to warm missing vendor JS bundles in `Cache/System/vendor_js`."""
    if os.environ.get("TABULAS_DISABLE_VENDOR_PREWARM", "").strip().lower() in ("1", "true", "yes"):
        return
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    if all(_find_cached_vendor_script(fname) is not None for fname in _VENDOR_SCRIPT_MAP):
        return

    def _vendor_worker():
        try:
            res = _warm_vendor_scripts_cache()
            dl = res.get("downloaded") or []
            if dl:
                print(f"  [VENDOR]  Cached {len(dl)} local UI bundle(s): {', '.join(dl)}", flush=True)
        except Exception:
            pass

    threading.Thread(target=_vendor_worker, name="tabulas-vendor-js-prewarm", daemon=True).start()


_SERVER_BOOT_EPOCH: float = time.time()
_SERVER_SESSION_ID: str = uuid.uuid4().hex[:12]

_REVISION_LOCK = threading.Lock()
_REVISION_COUNTERS: dict[str, int] = {
    "batches": 1,
    "commit_status": 1,
    "status": 1,
    "checkpoints": 1,
    "lanes": 1,
    "checklist": 1,
}
_STATUS_RESPONSE_CACHE_LOCK = threading.Lock()
_STATUS_RESPONSE_CACHE: dict[str, object] = {"rev": "", "data": None}


_QUARANTINED_MF_CACHE_LOCK = threading.RLock()
_QUARANTINED_MF_CACHE: dict[str, Any] = {"sig": None, "etag": "", "data": None}


def _invalidate_quarantined_multifeeds_cache() -> None:
    with _QUARANTINED_MF_CACHE_LOCK:
        _QUARANTINED_MF_CACHE["sig"] = None
        _QUARANTINED_MF_CACHE["etag"] = ""
        _QUARANTINED_MF_CACHE["data"] = None


def _compute_quarantined_mf_sig() -> tuple:
    b_dir = Path(BATCHES_DIR)
    q_db = Path(CACHE_SYSTEM_DIR) / "scan_queue.sqlite3"
    q_db_sig = _stat_sig_parts(q_db)
    dir_sigs: list[str] = []
    for sub in (b_dir, b_dir / "_Quarantine_Multifeeds", b_dir / "Quarantined_Multifeeds", b_dir.parent / "_Quarantine_Multifeeds", b_dir.parent / "Quarantined_Multifeeds"):
        dir_sigs.append(_stat_sig_parts(sub))
    return (str(b_dir), q_db_sig, tuple(dir_sigs), _get_revision_counter("batches"))


def _get_quarantined_multifeeds_cached() -> tuple[dict, str]:
    sig = _compute_quarantined_mf_sig()
    with _QUARANTINED_MF_CACHE_LOCK:
        if _QUARANTINED_MF_CACHE.get("sig") == sig and _QUARANTINED_MF_CACHE.get("data") is not None:
            return _QUARANTINED_MF_CACHE["data"], str(_QUARANTINED_MF_CACHE["etag"])
    from Core.global_scan_queue import list_quarantined_multifeeds

    res_mf = list_quarantined_multifeeds(batches_dir=BATCHES_DIR)
    sig_after = _compute_quarantined_mf_sig()
    etag = f'"qmf-{hashlib.sha1(repr(sig_after).encode("utf-8")).hexdigest()[:16]}"'
    with _QUARANTINED_MF_CACHE_LOCK:
        _QUARANTINED_MF_CACHE["sig"] = sig_after
        _QUARANTINED_MF_CACHE["etag"] = etag
        _QUARANTINED_MF_CACHE["data"] = res_mf
    return res_mf, etag


def _bump_revision(key: str) -> int:
    if key == "batches":
        _invalidate_quarantined_multifeeds_cache()
    with _REVISION_LOCK:
        val = int(_REVISION_COUNTERS.get(key, 0)) + 1
        _REVISION_COUNTERS[key] = val
        return val


def _get_revision_counter(key: str) -> int:
    with _REVISION_LOCK:
        return int(_REVISION_COUNTERS.get(key, 0))


def _stat_sig_parts(p: Path) -> str:
    try:
        st = p.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return "0"


def _compute_batches_revision(include_cards_for: str = "") -> str:
    h = hashlib.sha1()
    h.update(f"c={_get_revision_counter('batches')}|inc={include_cards_for}".encode("utf-8"))
    b_root = BATCHES_DIR
    if b_root.is_dir():
        try:
            entries = sorted((e for e in os.scandir(b_root) if e.is_dir() and e.name.lower() != "archive"), key=lambda x: x.name)
            for ent in entries:
                bp = Path(ent.path)
                has_lock = (bp / "_COMMITTED.lock").exists()
                man_sig = _stat_sig_parts(bp / "Batch_Inventory_Manifest.csv")
                meta_sig = _stat_sig_parts(bp / "batch_items_metadata.json")
                rep_sig = _stat_sig_parts(bp / "batch_ingest_report.json")
                h.update(f"|{ent.name}:{int(has_lock)}:{man_sig}:{meta_sig}:{rep_sig}".encode("utf-8"))
        except OSError:
            h.update(b"|err")
    return f"b-{_get_revision_counter('batches')}-{h.hexdigest()[:16]}"


def _compute_commit_status_revision(sys_dir: Path) -> str:
    h = hashlib.sha1()
    h.update(f"c={_get_revision_counter('commit_status')}".encode("utf-8"))
    if sys_dir.is_dir():
        try:
            items = sorted(
                (e for e in os.scandir(sys_dir) if e.name.startswith("commit_phase2_") and e.name.endswith(".json")),
                key=lambda x: x.name,
            )
            for ent in items:
                try:
                    st = ent.stat()
                    h.update(f"|{ent.name}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
                except OSError:
                    pass
        except OSError:
            pass
    return f"cs-{_get_revision_counter('commit_status')}-{h.hexdigest()[:16]}"


def _compute_checkpoints_revision() -> str:
    import Core.config as _cfg

    h = hashlib.sha1()
    h.update(f"c={_get_revision_counter('checkpoints')}|ln={_get_revision_counter('lanes')}".encode("utf-8"))
    logs_base = Path(getattr(_cfg, "LOGS_DIR", LOGS_DIR))
    sys_dir = Path(getattr(_cfg, "CACHE_SYSTEM_DIR", CACHE_SYSTEM_DIR))
    cp_dir = logs_base / "checkpoints"
    if cp_dir.is_dir():
        try:
            items = sorted(
                (e for e in os.scandir(cp_dir) if e.name.startswith("checkpoint_") and e.name.endswith(".json")),
                key=lambda x: x.name,
            )
            for ent in items:
                try:
                    st = ent.stat()
                    h.update(f"|{ent.name}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
                except OSError:
                    pass
        except OSError:
            pass
    for scan_d in dict.fromkeys([sys_dir, logs_base]):
        if scan_d.is_dir():
            try:
                state_items = sorted(
                    (e for e in os.scandir(scan_d) if e.name.startswith("job_state_") and e.name.endswith(".json")),
                    key=lambda x: x.name,
                )
                for ent in state_items:
                    try:
                        st = ent.stat()
                        h.update(f"|st:{ent.name}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
                    except OSError:
                        pass
            except OSError:
                pass
    return f"cp-{_get_revision_counter('checkpoints')}-{h.hexdigest()[:16]}"


_ACTIVE_CHECKPOINT_SUPPRESS_STATUSES = frozenset({"RUNNING", "RESUMING"})


def _filter_checkpoints_for_active_lanes(
    checkpoints: list[dict],
    lane_states: Optional[dict[str, dict]] = None,
) -> list[dict]:
    """Suppress resumable checkpoints whose lane is currently RUNNING or RESUMING."""
    if lane_states is None:
        try:
            import cli

            lane_states = cli.get_all_lanes_state()
        except Exception:
            lane_states = {}
    active_lanes: set[str] = set()
    active_cp_ids: set[str] = set()
    if isinstance(lane_states, dict):
        for lk, st in lane_states.items():
            if not isinstance(st, dict):
                continue
            status_u = str(st.get("status") or "").strip().upper()
            is_paused = bool(st.get("is_paused", False))
            if status_u in _ACTIVE_CHECKPOINT_SUPPRESS_STATUSES and not is_paused:
                lk_s = str(lk or "").strip()
                if lk_s:
                    active_lanes.add(lk_s)
                st_lane = str(st.get("lane") or "").strip()
                if st_lane:
                    active_lanes.add(st_lane)
                st_cp = str(st.get("checkpoint_id") or "").strip()
                if st_cp:
                    active_cp_ids.add(st_cp)
    out: list[dict] = []
    for cp in (checkpoints or []):
        if not isinstance(cp, dict):
            continue
        cp_lane = str(cp.get("lane") or "").strip()
        cp_id = str(cp.get("checkpoint_id") or "").strip()
        if cp_lane and cp_lane in active_lanes:
            continue
        if cp_id and cp_id in active_cp_ids:
            continue
        out.append(cp)
    return out


def _list_active_resumable_checkpoints(lane_states: Optional[dict[str, dict]] = None) -> list[dict]:
    from Core.job_checkpoints import list_resumable_checkpoints

    return _filter_checkpoints_for_active_lanes(list_resumable_checkpoints(), lane_states=lane_states)


def _dismiss_resumable_checkpoints_for_lane(
    lane: str,
    checkpoint_id: str = "",
    job_type: str = "",
) -> list[str]:
    """Mark any resumable checkpoints matching a resumed lane/job_type as resumed."""
    from Core.job_checkpoints import list_resumable_checkpoints, mark_checkpoint_resumed

    dismissed: list[str] = []
    target_lane = str(lane or "").strip()
    explicit_cp = str(checkpoint_id or "").strip()
    target_jt = str(job_type or "").strip()
    if explicit_cp and mark_checkpoint_resumed(explicit_cp):
        dismissed.append(explicit_cp)
    for cp in list_resumable_checkpoints():
        if not isinstance(cp, dict):
            continue
        cid = str(cp.get("checkpoint_id") or "").strip()
        if not cid or cid in dismissed:
            continue
        cp_lane = str(cp.get("lane") or "").strip()
        cp_jt = str(cp.get("job_type") or "").strip()
        matched = bool(
            (target_lane and cp_lane == target_lane)
            or (target_jt and not cp_lane and cp_jt == target_jt)
        )
        if matched and mark_checkpoint_resumed(cid):
            dismissed.append(cid)
    return dismissed


def _compute_status_revision() -> str:
    import Core.config as _cfg

    h = hashlib.sha1()
    with _CACHE_PREWARM_LOCK:
        pw_st = str(_CACHE_PREWARM_STATE.get("status") or "idle")
        pw_done = int(bool(_CACHE_PREWARM_STATE.get("done") or pw_st == "ready"))
        pw_pct = int(_CACHE_PREWARM_STATE.get("percent") or 0)
    h.update(f"c={_get_revision_counter('status')}|v={__version__}|pw={pw_st}:{pw_done}:{pw_pct}".encode("utf-8"))
    for p in (
        getattr(_cfg, "RESUME_FILE", None),
        getattr(_cfg, "UPDATER_CONFIG_FILE", None),
        getattr(_cfg, "CHECKLIST_PATH", CHECKLIST_PATH),
    ):
        if p is not None:
            h.update(f"|{Path(p).name}:{_stat_sig_parts(Path(p))}".encode("utf-8"))
    return f"st-{_get_revision_counter('status')}-{h.hexdigest()[:16]}"


def _compute_lanes_revision() -> str:
    import Core.config as _cfg

    h = hashlib.sha1()
    bg_rev = 0
    try:
        from Core.maintenance_scheduler import get_background_tasks_revision

        bg_rev = get_background_tasks_revision()
    except Exception:
        bg_rev = 0
    h.update(f"c={_get_revision_counter('lanes')}|cp={_compute_checkpoints_revision()}|bg={bg_rev}".encode("utf-8"))
    inline_snap = _get_active_inline_tasks()
    if inline_snap:
        h.update(f"|inl={len(inline_snap)}|t={int(time.time())}".encode("utf-8"))
        for it in inline_snap:
            h.update(
                f"|{it.get('task_id')}:{it.get('status')}:{it.get('current')}:{it.get('percent')}:{it.get('updated_at')}".encode(
                    "utf-8"
                )
            )
    sys_dir = Path(getattr(_cfg, "CACHE_SYSTEM_DIR", CACHE_SYSTEM_DIR))
    logs_dir = Path(getattr(_cfg, "LOGS_DIR", LOGS_DIR))
    for scan_d in dict.fromkeys([sys_dir, logs_dir]):
        if scan_d.is_dir():
            try:
                items = sorted(
                    (
                        e
                        for e in os.scandir(scan_d)
                        if (e.name.startswith("job_state_") and e.name.endswith(".json"))
                        or (e.name.startswith("slot_") and e.name.endswith(".log"))
                        or (e.name.startswith("job_log_") and e.name.endswith(".log"))
                        or e.name.startswith("global_scan_queue.sqlite3")
                        or e.name == "maintenance_bg_tasks.json"
                    ),
                    key=lambda x: x.name,
                )
                for ent in items:
                    try:
                        st = ent.stat()
                        h.update(f"|{ent.name}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
                    except OSError:
                        pass
            except OSError:
                pass
    return f"ln-{_get_revision_counter('lanes')}-{h.hexdigest()[:16]}"


_TABULAS_HTML_SHELL_V2 = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Tabulas Card Management Hub — C:\Tabulas Card Hub</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <style>
    :root, html[data-text-size="auto"] { --tabulas-font-size: clamp(13.5px, 0.5vw + 7.5px, 16px); }
    @media (max-height: 820px), (max-width: 1366px) {
      html[data-text-size="auto"] { --tabulas-font-size: 13.5px; }
    }
    html[data-text-size="auto"][data-ui-density="compact"] { --tabulas-font-size: 13.5px; }
    html[data-text-size="xs"] { --tabulas-font-size: 12px; }
    html[data-text-size="s"] { --tabulas-font-size: 13.5px; }
    html[data-text-size="m"] { --tabulas-font-size: 15px; }
    html[data-text-size="l"] { --tabulas-font-size: 16.5px; }
    html[data-text-size="xl"] { --tabulas-font-size: 18px; }

    :root, html[data-ui-density="standard"] {
      --tabulas-density-pad-y: 0.48rem;
      --tabulas-density-pad-x: 0.65rem;
      --tabulas-row-height: 38px;
      --tabulas-header-pad-y: 0.5rem;
      --tabulas-header-pad-x: 1rem;
      --tabulas-main-pad: 0.9rem;
      --tabulas-card-pad: 0.95rem;
      --tabulas-section-gap: 0.85rem;
      --tabulas-control-pad-y: 0.38rem;
      --tabulas-control-pad-x: 0.72rem;
      --tabulas-toolbar-gap: 0.55rem;
      --tabulas-nav-item-pad-y: 0.48rem;
    }
    html[data-ui-density="compact"] {
      --tabulas-density-pad-y: 0.22rem;
      --tabulas-density-pad-x: 0.42rem;
      --tabulas-row-height: 28px;
      --tabulas-header-pad-y: 0.25rem;
      --tabulas-header-pad-x: 0.65rem;
      --tabulas-main-pad: 0.5rem;
      --tabulas-card-pad: 0.55rem;
      --tabulas-section-gap: 0.45rem;
      --tabulas-control-pad-y: 0.22rem;
      --tabulas-control-pad-x: 0.5rem;
      --tabulas-toolbar-gap: 0.35rem;
      --tabulas-nav-item-pad-y: 0.28rem;
    }
    html[data-ui-density="comfortable"] {
      --tabulas-density-pad-y: 0.78rem;
      --tabulas-density-pad-x: 0.92rem;
      --tabulas-row-height: 50px;
      --tabulas-header-pad-y: 0.75rem;
      --tabulas-header-pad-x: 1.25rem;
      --tabulas-main-pad: 1.35rem;
      --tabulas-card-pad: 1.35rem;
      --tabulas-section-gap: 1.25rem;
      --tabulas-control-pad-y: 0.55rem;
      --tabulas-control-pad-x: 0.95rem;
      --tabulas-toolbar-gap: 0.8rem;
      --tabulas-nav-item-pad-y: 0.68rem;
    }

    html { font-size: var(--tabulas-font-size); background: #020617; color: #f1f5f9; }
    body { margin: 0; background: #020617; color: #f1f5f9; font-family: system-ui, -apple-system, sans-serif; }
    .no-scrollbar::-webkit-scrollbar { display: none; }
    .no-scrollbar { -ms-overflow-style: none; scrollbar-width: none; }

    /* Structural layout, z-index hierarchy & density rules (works identically with Tailwind CDN or offline) */
    .tabulas-app-shell { height: 100vh; width: 100vw; overflow: hidden; display: flex; flex-direction: column; }
    .tabulas-workspace-body { flex: 1 1 0%; display: flex; min-height: 0; overflow: hidden; position: relative; }
    .tabulas-nav-rail { flex-shrink: 0; height: 100%; overflow: visible; width: 74px; position: relative; z-index: 45; }
    .tabulas-nav-rail.tabulas-nav-pinned { width: 16rem; }
    .tabulas-nav-aside { height: 100%; width: 74px; display: flex; flex-direction: column; position: relative; background: #0b1120; }
    .tabulas-nav-aside.tabulas-nav-expanded { width: 16rem; }
    .tabulas-nav-aside.tabulas-nav-floating { position: absolute; left: 0; top: 0; bottom: 0; z-index: 50; }
    .tabulas-center-col { flex: 1 1 0%; display: flex; flex-direction: column; min-width: 0; height: 100%; overflow: hidden; position: relative; z-index: 10; }
    .tabulas-header { display: flex; align-items: center; justify-content: space-between; gap: var(--tabulas-toolbar-gap); flex-shrink: 0; padding: var(--tabulas-header-pad-y) var(--tabulas-header-pad-x); position: relative; z-index: 20; }
    .tabulas-main { flex: 1 1 0%; display: flex; flex-direction: column; min-width: 0; min-height: 0; overflow-y: auto; }
    .tabulas-main-fixed { overflow: hidden; padding: var(--tabulas-card-pad); gap: var(--tabulas-section-gap); }
    .tabulas-flex-col { flex: 1 1 0%; display: flex; flex-direction: column; min-height: 0; min-width: 0; overflow: hidden; }
    .tabulas-table-scroll { flex: 1 1 0%; min-height: 0; min-width: 0; overflow: auto; }
    .tabulas-sticky-summary { position: sticky; top: 0; z-index: 15; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: var(--tabulas-toolbar-gap); flex-shrink: 0; }
    .tabulas-table { border-collapse: collapse; table-layout: fixed; }
    .tabulas-table thead { position: sticky; top: 0; z-index: 10; }
    .tabulas-banner { width: 100%; flex-shrink: 0; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.5rem; padding: 0.3rem 0.9rem; position: relative; z-index: 40; }

    /* High-specificity density rules (independent of Text Size; beat Tailwind CDN utility padding) */
    html[data-ui-density] .tabulas-header { padding: var(--tabulas-header-pad-y) var(--tabulas-header-pad-x); gap: var(--tabulas-toolbar-gap); }
    html[data-ui-density] .tabulas-main { padding: var(--tabulas-main-pad); gap: var(--tabulas-section-gap); }
    html[data-ui-density] .tabulas-main-fixed { padding: var(--tabulas-card-pad); gap: var(--tabulas-section-gap); }
    html[data-ui-density] .tabulas-flex-col { gap: var(--tabulas-section-gap); }
    html[data-ui-density] .tabulas-sticky-summary { padding: var(--tabulas-density-pad-y) var(--tabulas-density-pad-x); gap: var(--tabulas-toolbar-gap); }
    html[data-ui-density] .tabulas-main table th,
    html[data-ui-density] .tabulas-main table td,
    html[data-ui-density] .tabulas-table th,
    html[data-ui-density] .tabulas-table td { padding: var(--tabulas-density-pad-y) var(--tabulas-density-pad-x); }
    html[data-ui-density] .tabulas-main tbody tr,
    html[data-ui-density] .tabulas-batch-row { height: var(--tabulas-row-height); }
    html[data-ui-density] .tabulas-main .rounded-2xl.border:not(.tabulas-table-scroll):not(.p-0),
    html[data-ui-density] .tabulas-density-card { padding: var(--tabulas-card-pad); }
    html[data-ui-density] .tabulas-main input:not([type="checkbox"]):not([type="radio"]):not([type="range"]),
    html[data-ui-density] .tabulas-main select,
    html[data-ui-density] .tabulas-main textarea { padding: var(--tabulas-control-pad-y) var(--tabulas-control-pad-x); }
    html[data-ui-density] .tabulas-main button:not(.p-0):not(.p-0\.5):not(.p-1):not([data-density-ignore]) { padding-top: var(--tabulas-control-pad-y); padding-bottom: var(--tabulas-control-pad-y); }
    html[data-ui-density] .tabulas-nav-aside nav button { padding-top: var(--tabulas-nav-item-pad-y); padding-bottom: var(--tabulas-nav-item-pad-y); }
  </style>
  <script>
    (function () {
      try {
        var root = document.documentElement;
        var validSizes = { auto: 1, xs: 1, s: 1, m: 1, l: 1, xl: 1 };
        var savedSize = (window.localStorage && window.localStorage.getItem('tabulas_text_size_v1')) || 'auto';
        root.setAttribute('data-text-size', validSizes[savedSize] ? savedSize : 'auto');
        var validDensities = { compact: 1, standard: 1, comfortable: 1 };
        var savedDensity = window.localStorage && window.localStorage.getItem('tabulas_ui_density_v1');
        var defDensity = (window.innerHeight <= 900 || window.innerWidth <= 1440) ? 'compact' : 'standard';
        root.setAttribute('data-ui-density', (savedDensity && validDensities[savedDensity]) ? savedDensity : defDensity);
      } catch (_e) {}
    })();
  </script>
__TABULAS_BOOT_SANDBOX_SCRIPT__
__TABULAS_VENDOR_SCRIPTS__
</head>
<body class="bg-slate-950 text-slate-100">
  <div id="root">
    <div style="min-height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;background:#020617;color:#e2e8f0;font-family:system-ui,sans-serif;">
      <div style="font-size:28px;">🗃️</div>
      <div style="font-size:15px;font-weight:700;color:#38bdf8;">Loading Tabulas Card Management Hub...</div>
      <div id="boot-status" style="font-size:12px;color:#94a3b8;font-family:monospace;">Compiling UI bundle...</div>
    </div>
  </div>

  <script id="tabulas-jsx-source" type="text/plain">__TABULAS_JSX_SOURCE__</script>

  <script>
    (function () {
      function reportClientError(stage, message, stack, snippet) {
        try {
          fetch('/api/client-error', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              stage: String(stage || 'runtime'),
              message: String(message || 'Unknown error'),
              stack: String(stack || ''),
              snippet: String(snippet || ''),
            }),
          }).catch(function () {});
        } catch (_e) {}
      }

      function escapeHtml(s) {
        return String(s || '')
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;');
      }

      function showBootDiagnostic(stage, message, stack, snippet) {
        reportClientError(stage, message, stack, snippet);
        var rootEl = document.getElementById('root');
        if (!rootEl) return;
        var fullText = '[' + stage + '] ' + message + (snippet ? '\n\n' + snippet : '') + (stack ? '\n\n' + stack : '');
        rootEl.innerHTML =
          '<div style="min-height:100vh;padding:28px;background:#020617;color:#f1f5f9;font-family:system-ui,sans-serif;box-sizing:border-box;">' +
          '  <div style="max-width:960px;margin:0 auto;background:#0f172a;border:1px solid #f43f5e;border-radius:16px;padding:22px;box-shadow:0 20px 50px rgba(0,0,0,0.6);">' +
          '    <div style="font-size:16px;font-weight:800;color:#fda4af;margin-bottom:6px;">⚠️ Tabulas UI Boot / Render Error (' + escapeHtml(stage) + ')</div>' +
          '    <div style="font-size:13px;color:#e2e8f0;margin-bottom:12px;">' + escapeHtml(message) + '</div>' +
          (snippet ? '<pre style="background:#020617;border:1px solid #334155;border-radius:10px;padding:12px;font-size:11.5px;color:#7dd3fc;overflow:auto;max-height:260px;white-space:pre;">' + escapeHtml(snippet) + '</pre>' : '') +
          (stack ? '<pre style="background:#020617;border:1px solid #334155;border-radius:10px;padding:12px;font-size:11px;color:#fca5a5;overflow:auto;max-height:220px;white-space:pre-wrap;margin-top:10px;">' + escapeHtml(stack) + '</pre>' : '') +
          '    <div style="display:flex;flex-wrap:wrap;gap:10px;margin-top:16px;">' +
          '      <button id="diag-copy-btn" style="padding:8px 14px;border-radius:10px;border:1px solid #38bdf8;background:#0c4a6e;color:#e0f2fe;font-weight:700;cursor:pointer;font-size:12px;">📋 Copy Error Details</button>' +
          '      <button onclick="window.location.reload()" style="padding:8px 14px;border-radius:10px;border:1px solid #475569;background:#1e293b;color:#f1f5f9;font-weight:700;cursor:pointer;font-size:12px;">🔄 Reload Window</button>' +
          '      <button id="diag-rb-btn" style="padding:8px 14px;border-radius:10px;border:1px solid #f59e0b;background:#78350f;color:#fef3c7;font-weight:700;cursor:pointer;font-size:12px;">⏪ Emergency Rollback to Previous Snapshot</button>' +
          '    </div>' +
          '  </div>' +
          '</div>';
        var copyBtn = document.getElementById('diag-copy-btn');
        if (copyBtn) {
          copyBtn.onclick = function () {
            if (navigator.clipboard) navigator.clipboard.writeText(fullText).catch(function () {});
            copyBtn.textContent = '✅ Copied!';
          };
        }
        var rbBtn = document.getElementById('diag-rb-btn');
        if (rbBtn) {
          rbBtn.onclick = function () {
            rbBtn.textContent = '⏳ Checking snapshots...';
            fetch('/api/updater')
              .then(function (r) { return r.json(); })
              .then(function (d) {
                var snaps = (d && d.snapshots) || [];
                var prevSnap = snaps.find(function (s) { return !s.is_current; });
                if (!prevSnap) { rbBtn.textContent = 'No prior snapshot found'; return; }
                rbBtn.textContent = '⏪ Rolling back to v' + prevSnap.version + '...';
                return fetch('/api/updater/action', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ action: 'rollback', targetVersion: prevSnap.version }),
                }).then(function () { window.location.reload(); });
              })
              .catch(function (e) { rbBtn.textContent = 'Rollback failed: ' + e.message; });
          };
        }
      }

      window.addEventListener('error', function (ev) {
        if (ev && ev.error) {
          showBootDiagnostic('window.onerror', ev.message || String(ev.error), ev.error.stack || '', '');
        }
      });
      window.addEventListener('unhandledrejection', function (ev) {
        var r = ev && ev.reason;
        reportClientError('unhandledrejection', r && r.message ? r.message : String(r), r && r.stack ? r.stack : '', '');
      });

      function bootApp() {
        var statusEl = document.getElementById('boot-status');
        if (!window.React || !window.ReactDOM || !window.Babel) {
          showBootDiagnostic(
            'CDN Load Error',
            'Required frontend libraries failed to load (React=' + !!window.React + ', ReactDOM=' + !!window.ReactDOM + ', Babel=' + !!window.Babel + '). Check internet connectivity or firewall access to unpkg.com.',
            '',
            ''
          );
          return;
        }

        var srcEl = document.getElementById('tabulas-jsx-source');
        var rawSrc = srcEl ? srcEl.textContent : '';
        if (!rawSrc || rawSrc.trim().length < 50) {
          showBootDiagnostic('Source Empty', 'App.jsx source payload was empty.', '', '');
          return;
        }

        if (statusEl) statusEl.textContent = 'Compiling App.jsx (' + Math.round(rawSrc.length / 1024) + ' KB)...';

        var compiled;
        try {
          compiled = window.Babel.transform(rawSrc, {
            presets: [['react', { runtime: 'classic' }]],
            compact: false,
            filename: 'App.jsx',
          });
        } catch (babelErr) {
          var snippet = '';
          if (babelErr && babelErr.loc && babelErr.loc.line) {
            var lines = rawSrc.split(/\r?\n/);
            var ln = babelErr.loc.line;
            var start = Math.max(1, ln - 6);
            var end = Math.min(lines.length, ln + 6);
            var out = [];
            for (var i = start; i <= end; i++) {
              out.push((i === ln ? '>> ' : '   ') + String(i).padStart(5, ' ') + ' | ' + lines[i - 1]);
            }
            snippet = out.join('\n');
          }
          showBootDiagnostic('Babel JSX Compile Error', babelErr.message || String(babelErr), babelErr.stack || '', snippet);
          return;
        }

        var AppComponent = null;
        try {
          var factory = new Function('React', 'ReactDOM', compiled.code + '\n;return (typeof App !== "undefined" ? App : null);');
          AppComponent = factory(window.React, window.ReactDOM);
          if (!AppComponent) {
            throw new Error('Compiled App.jsx did not define function App().');
          }
        } catch (evalErr) {
          var codeLines = (compiled && compiled.code ? compiled.code : '').split(/\r?\n/);
          var badLines = [];
          for (var ci = 0; ci < codeLines.length; ci++) {
            if (/^\s*(import|export)\b/.test(codeLines[ci])) {
              badLines.push(String(ci + 1).padStart(5, ' ') + ' | ' + codeLines[ci]);
              if (badLines.length >= 12) break;
            }
          }
          var execSnippet = badLines.length
            ? 'Detected module statement(s) in compiled output:\n' + badLines.join('\n')
            : codeLines.slice(0, 12).map(function (l, idx) { return String(idx + 1).padStart(5, ' ') + ' | ' + l; }).join('\n');
          showBootDiagnostic('Module Execution Error', evalErr.message || String(evalErr), evalErr.stack || '', execSnippet);
          return;
        }

        class RootBootErrorBoundary extends window.React.Component {
          constructor(props) {
            super(props);
            this.state = { error: null };
          }
          static getDerivedStateFromError(err) {
            return { error: err };
          }
          componentDidCatch(err, info) {
            reportClientError('React Root Crash', err && err.message ? err.message : String(err), (err && err.stack ? err.stack : '') + '\n' + (info && info.componentStack ? info.componentStack : ''), '');
          }
          render() {
            if (this.state.error) {
              var eObj = this.state.error;
              return window.React.createElement(
                'div',
                { style: { minHeight: '100vh', padding: '28px', background: '#020617', color: '#f1f5f9' } },
                window.React.createElement(
                  'div',
                  { style: { maxWidth: '880px', margin: '0 auto', background: '#0f172a', border: '1px solid #f43f5e', borderRadius: '16px', padding: '20px' } },
                  window.React.createElement('div', { style: { fontSize: '15px', fontWeight: 800, color: '#fda4af', marginBottom: '8px' } }, '⚠️ React Root Render Error'),
                  window.React.createElement('pre', { style: { background: '#020617', padding: '12px', borderRadius: '10px', fontSize: '12px', color: '#fca5a5', overflow: 'auto', whiteSpace: 'pre-wrap' } }, String(eObj.message || eObj) + '\n\n' + String(eObj.stack || '')),
                  window.React.createElement('button', { onClick: function () { window.location.reload(); }, style: { marginTop: '12px', padding: '8px 14px', borderRadius: '10px', background: '#0284c7', color: '#fff', fontWeight: 700, border: 'none', cursor: 'pointer' } }, '🔄 Reload App')
                )
              );
            }
            return this.props.children;
          }
        }

        try {
          var root = window.ReactDOM.createRoot(document.getElementById('root'));
          root.render(
            window.React.createElement(
              RootBootErrorBoundary,
              null,
              window.React.createElement(AppComponent, null)
            )
          );
        } catch (mountErr) {
          showBootDiagnostic('React Mount Error', mountErr.message || String(mountErr), mountErr.stack || '', '');
        }
      }

      if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', bootApp);
      } else {
        setTimeout(bootApp, 0);
      }
    })();
  </script>
</body>
</html>
"""


def _build_tabulas_react_html_v2(jsx_path: Path) -> str:
    """
    Prepares `App.jsx` for browser/pywebview execution using explicit `Babel.transform(..., compact=False)`
    and a full diagnostic error screen so >500 KB files and any compile/runtime errors never produce a silent blank screen.
    """
    raw_jsx = Path(jsx_path).read_text(encoding="utf-8-sig")
    cleaned = raw_jsx.replace("\r\n", "\n").replace("\r", "\n")

    # Strip TypeScript pragma
    cleaned = re.sub(r"^\s*//\s*@ts-nocheck\s*\n?", "", cleaned, flags=re.MULTILINE)

    # Convert React & ReactDOM imports into global destructuring
    cleaned = re.sub(
        r"^\s*import\s+React\s*,\s*\{([^}]+)\}\s+from\s+['\"]react['\"]\s*;?(?:[ \t]*//[^\n]*)?[ \t]*$",
        r"const {\1} = React;",
        cleaned,
        flags=re.MULTILINE,
    )
    cleaned = re.sub(
        r"^\s*import\s+\{([^}]+)\}\s+from\s+['\"]react['\"]\s*;?(?:[ \t]*//[^\n]*)?[ \t]*$",
        r"const {\1} = React;",
        cleaned,
        flags=re.MULTILINE,
    )
    cleaned = re.sub(
        r"^\s*import\s+(?:\*\s+as\s+)?React\s+from\s+['\"]react['\"]\s*;?(?:[ \t]*//[^\n]*)?[ \t]*$",
        "",
        cleaned,
        flags=re.MULTILINE,
    )
    cleaned = re.sub(
        r"^\s*import\s+(?:ReactDOM\s*,\s*)?\{([^}]+)\}\s+from\s+['\"]react-dom(?:/client)?['\"]\s*;?(?:[ \t]*//[^\n]*)?[ \t]*$",
        r"const {\1} = ReactDOM;",
        cleaned,
        flags=re.MULTILINE,
    )

    # Strip any remaining top-level ES module imports (single-line or multi-line)
    cleaned = re.sub(
        r"^\s*import\s+(?:type\s+)?(?:\*\s+as\s+[A-Za-z_$][\w$]*|[A-Za-z_$][\w$]*(?:\s*,\s*(?:\{[^}]*\}|\*\s+as\s+[A-Za-z_$][\w$]*))?|\{[^}]*\})\s+from\s+['\"][^'\"]+['\"]\s*;?(?:[ \t]*//[^\n]*)?[ \t]*$",
        "",
        cleaned,
        flags=re.MULTILINE,
    )
    cleaned = re.sub(
        r"^\s*import\s+['\"][^'\"]+['\"]\s*;?(?:[ \t]*//[^\n]*)?[ \t]*$",
        "",
        cleaned,
        flags=re.MULTILINE,
    )

    # Strip ES module exports so `new Function(...)` can execute cleanly
    cleaned = re.sub(r"^\s*export\s+default\s+function\s+App\s*\(", "function App(", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*export\s+default\s+App\s*;?(?:[ \t]*//[^\n]*)?[ \t]*$", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*export\s+(?=(?:async\s+)?(?:function|const|let|var|class)\b)", "", cleaned, flags=re.MULTILINE)

    # Prevent any literal </script sequence inside App.jsx from prematurely closing the source tag
    safe_jsx = re.sub(r"</script", r"<\/script", cleaned, flags=re.IGNORECASE)
    boot_sb_script = ""
    try:
        from Core.health_checks import sandbox_status as _boot_sb_status

        sb_json = json.dumps(_boot_sb_status(), default=str).replace("</", "<\\/")
        boot_sb_script = f"<script>window.__TABULAS_BOOT_SANDBOX_STATUS__ = {sb_json};</script>"
    except Exception:
        boot_sb_script = "<script>window.__TABULAS_BOOT_SANDBOX_STATUS__ = null;</script>"
    html_out = _TABULAS_HTML_SHELL_V2.replace("__TABULAS_BOOT_SANDBOX_SCRIPT__", boot_sb_script)
    html_out = html_out.replace("__TABULAS_VENDOR_SCRIPTS__", _build_vendor_script_tags())
    return html_out.replace("__TABULAS_JSX_SOURCE__", safe_jsx)


def _build_tabulas_precompiled_html(dist_bundle_path: Path) -> str:
    """
    Lightweight v0.31.0+ HTML shell for esbuild pre-compiled `frontend/dist/app.bundle.js`:
    - Zero `babel.min.js`, zero `<script type="text/babel">`, zero 2.5 MB inline JSX
    - Loads only React, ReactDOM, and cache-busted `/static/dist/app.bundle.js?v=<mtime_ns>`
    - Mounts `window.__TABULAS_APP__` inside `RootBootErrorBoundary`
    """
    try:
        v_tag = int(Path(dist_bundle_path).stat().st_mtime_ns)
    except OSError:
        v_tag = int(time.time())
    boot_sb_script = "<script>window.__TABULAS_BOOT_SANDBOX_STATUS__ = null;</script>"
    try:
        from Core.health_checks import sandbox_status as _boot_sb_status

        sb_json = json.dumps(_boot_sb_status(), default=str).replace("</", "<\\/")
        boot_sb_script = f"<script>window.__TABULAS_BOOT_SANDBOX_STATUS__ = {sb_json};</script>"
    except Exception:
        pass
    head_prefix = _TABULAS_HTML_SHELL_V2.split("__TABULAS_BOOT_SANDBOX_SCRIPT__", 1)[0]
    return f"""{head_prefix}  <style>
    .tabulas-boot-err {{ padding: 24px; max-width: 820px; margin: 40px auto; background: #0f172a; border: 1px solid #ef4444; border-radius: 10px; }}
    .tabulas-boot-err pre {{ white-space: pre-wrap; word-break: break-word; background: #020617; padding: 12px; border-radius: 6px; color: #fca5a5; font-size: 12px; }}
  </style>
  {boot_sb_script}
</head>
<body class="bg-slate-950 text-slate-100">
  <div id="root"></div>
  <script src="/api/vendor/react.production.min.js" crossorigin="anonymous"></script>
  <script src="/api/vendor/react-dom.production.min.js" crossorigin="anonymous"></script>
  <script src="/static/dist/app.bundle.js?v={v_tag}"></script>
  <script>
    (function () {{
      var rootEl = document.getElementById("root");
      function showBootError(title, detail) {{
        if (!rootEl) return;
        rootEl.innerHTML = "";
        var box = document.createElement("div");
        box.className = "tabulas-boot-err";
        var h = document.createElement("h2");
        h.textContent = title;
        var p = document.createElement("pre");
        p.textContent = String(detail || "Unknown boot error");
        box.appendChild(h);
        box.appendChild(p);
        rootEl.appendChild(box);
      }}
      window.addEventListener("error", function (ev) {{
        if (rootEl && !rootEl.hasChildNodes()) {{
          showBootError("Tabulas Boot Error", (ev && ev.message) || String(ev));
        }}
      }});
      var React = window.React;
      var ReactDOM = window.ReactDOM;
      if (!React || !ReactDOM) {{
        showBootError("Tabulas Boot Error", "React / ReactDOM failed to load from /api/vendor/.");
        return;
      }}
      var RootApp = window.__TABULAS_APP__ || window.App;
      if (typeof RootApp !== "function") {{
        showBootError("Tabulas Boot Error", "window.__TABULAS_APP__ is not registered by /static/dist/app.bundle.js.");
        return;
      }}
      class RootBootErrorBoundary extends React.Component {{
        constructor(props) {{
          super(props);
          this.state = {{ err: null }};
        }}
        static getDerivedStateFromError(error) {{
          return {{ err: error }};
        }}
        componentDidCatch(error, info) {{
          try {{ console.error("[Tabulas RootBootErrorBoundary]", error, info); }} catch (_e) {{}}
        }}
        render() {{
          if (this.state.err) {{
            return React.createElement(
              "div",
              {{ className: "tabulas-boot-err" }},
              React.createElement("h2", null, "Tabulas UI Runtime Error"),
              React.createElement("pre", null, String((this.state.err && (this.state.err.stack || this.state.err.message)) || this.state.err))
            );
          }}
          return this.props.children;
        }}
      }}
      var el = React.createElement(RootBootErrorBoundary, null, React.createElement(RootApp, null));
      if (typeof ReactDOM.createRoot === "function") {{
        ReactDOM.createRoot(rootEl).render(el);
      }} else {{
        ReactDOM.render(el, rootEl);
      }}
    }})();
  </script>
</body>
</html>
"""


# ==============================================================================
# MTIME-KEYED IN-MEMORY CHECKLIST CACHE & SKU RANGE PARSER
# ==============================================================================
_MEM_CACHE_LOCK = threading.RLock()
_INV_LOAD_LOCK = threading.Lock()
_DIR_LOAD_LOCK = threading.Lock()
_LOTS_CACHE_LOCK = threading.Lock()
_SHUTDOWN_EVENT = threading.Event()
_CHK_MASTER_CACHE = {"mtime": -1.0, "path": "", "df": None, "known_sets": [], "known_years": []}
_CHK_SET_CACHE: "OrderedDict[str, tuple[float, object]]" = OrderedDict()
_INV_MEM_CACHE = {"path": "", "mtime": -1.0, "rows": []}
_DIR_MEM_CACHE = {"mtime": -1.0, "rows": []}
_DIR_ENRICHED_CACHE: dict[str, Any] = {"sig": None, "rows": []}
_SALES_LOTS_CACHE: dict[tuple, dict] = {}


def _invalidate_checklist_ram_cache() -> dict[str, object]:
    """Immediately invalidates Master Checklist & Set Checklist in-memory RAM caches."""
    with _MEM_CACHE_LOCK:
        _CHK_MASTER_CACHE["mtime"] = -1.0
        _CHK_MASTER_CACHE["path"] = ""
        _CHK_MASTER_CACHE["df"] = None
        _CHK_MASTER_CACHE["known_sets"] = []
        _CHK_MASTER_CACHE["known_years"] = []
        _CHK_SET_CACHE.clear()
    try:
        from Core.review_api_helpers import clear_checklist_ram_index_cache

        clear_checklist_ram_index_cache()
    except Exception:
        pass
    _bump_revision("checklist")
    _bump_revision("status")
    return {"cleared": ["chk_master_cache", "chk_set_cache", "checklist_ram_index_cache"]}


def _build_undo_memory_server_context() -> dict:
    """Provides cache stats, cache purge, and HTTP/webview shutdown callbacks for Core.undo_memory_routes & Core.memory_manager."""
    def _get_hub_cache_stats() -> dict:
        with _MEM_CACHE_LOCK:
            master_df = _CHK_MASTER_CACHE.get("df")
            master_rows = int(len(master_df)) if master_df is not None else 0
            set_cache_count = len(_CHK_SET_CACHE)
            set_cache_rows = sum(
                int(len(v[1]))
                for v in _CHK_SET_CACHE.values()
                if isinstance(v, tuple) and len(v) >= 2 and v[1] is not None
            )
            inv_rows = len(_INV_MEM_CACHE.get("rows") or [])
            dir_rows = len(_DIR_MEM_CACHE.get("rows") or [])
        return {
            "checklist_master_loaded": master_df is not None,
            "checklist_master_rows": master_rows,
            "checklist_set_caches": set_cache_count,
            "checklist_set_rows": set_cache_rows,
            "inventory_cached_rows": inv_rows,
            "directory_cached_rows": dir_rows,
        }

    def _clear_hub_caches(mode: str = "full_cold") -> dict:
        cleared: list[str] = []
        mode_s = str(mode or "full_cold").strip().lower()
        with _MEM_CACHE_LOCK:
            if mode_s == "inventory":
                _INV_MEM_CACHE["path"] = ""
                _INV_MEM_CACHE["mtime"] = -1.0
                _INV_MEM_CACHE["rows"] = []
                _INV_DF_MEM_CACHE["path"] = ""
                _INV_DF_MEM_CACHE["mtime"] = -1.0
                _INV_DF_MEM_CACHE["df"] = None
                cleared.append("inventory_mem_cache")
            else:
                _CHK_MASTER_CACHE["mtime"] = -1.0
                _CHK_MASTER_CACHE["path"] = ""
                _CHK_MASTER_CACHE["df"] = None
                _CHK_MASTER_CACHE["known_sets"] = []
                _CHK_MASTER_CACHE["known_years"] = []
                _CHK_SET_CACHE.clear()
                _INV_MEM_CACHE["path"] = ""
                _INV_MEM_CACHE["mtime"] = -1.0
                _INV_MEM_CACHE["rows"] = []
                _INV_DF_MEM_CACHE["path"] = ""
                _INV_DF_MEM_CACHE["mtime"] = -1.0
                _INV_DF_MEM_CACHE["df"] = None
                _DIR_MEM_CACHE["mtime"] = -1.0
                _DIR_MEM_CACHE["rows"] = []
                _DIR_ENRICHED_CACHE["sig"] = None
                _DIR_ENRICHED_CACHE["rows"] = []
                _SALES_LOTS_CACHE.clear()
                cleared.extend([
                    "chk_master_cache",
                    "chk_set_cache",
                    "inventory_mem_cache",
                    "directory_mem_cache",
                    "directory_enriched_cache",
                    "sales_lots_cache",
                ])
        return {"cleared": cleared}

    def _stop_http_server() -> None:
        global _ACTIVE_HTTP_SERVER, _ACTIVE_WEBVIEW_WINDOW
        _signal_background_shutdown()
        win = _ACTIVE_WEBVIEW_WINDOW
        _ACTIVE_WEBVIEW_WINDOW = None
        _destroy_webview_window_bounded(win, timeout_s=0.8)
        srv = _ACTIVE_HTTP_SERVER
        _ACTIVE_HTTP_SERVER = None
        _close_http_server_bounded(srv, timeout_s=1.2)

    return {
        "get_hub_cache_stats": _get_hub_cache_stats,
        "clear_hub_caches": _clear_hub_caches,
        "invalidate_checklist_cache": _invalidate_checklist_ram_cache,
        "dev_monitor_sink": _emit_dev_tool_monitor_line,
        "begin_inline_task": _begin_inline_task,
        "update_inline_task": _update_inline_task,
        "end_inline_task": _end_inline_task,
        "stop_http_server": _stop_http_server,
        "shutdown_event": _SHUTDOWN_EVENT,
        "server_pid": os.getpid(),
        "webview_active": _ACTIVE_WEBVIEW_WINDOW is not None,
    }


_INV_META_MTIME_CACHE = {"mtime": -1.0, "map": {}}
_DEFAULT_VALUATION_TRANSPORT = None
_DEFAULT_AI_COMP_TRANSPORT = None
_DEFAULT_SLABSQUATCH_RSS_TRANSPORT = None
_DEFAULT_COMC_RSS_TRANSPORT = None
_DEFAULT_VALUATION_DB_PATH: Path | None = None


def _get_effective_hub_base_dir() -> Path:
    env_b = str(os.environ.get("CARDS_BASE_DIR") or "").strip()
    if env_b:
        return Path(env_b)
    return HUB_DIR


def _parse_safe_float(val, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else default
    s = str(val).strip().replace("$", "").replace(",", "").replace("%", "")
    if not s or s.lower() in ("nan", "none", "null", "n/a", "na", "<na>", "-", "."):
        return default
    try:
        f = float(s)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _parse_safe_int(val, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int):
        return val
    f = _parse_safe_float(val, float(default))
    try:
        return int(f)
    except (TypeError, ValueError, OverflowError):
        return default


def _parse_safe_bool(val, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off", ""):
        return False
    return default


def _live_notifications_csv() -> Path:
    import Core.config as _cfg_n

    init_base = getattr(_cfg_n, "_INITIAL_BASE_DIR", None)
    cfg_p = Path(getattr(_cfg_n, "NOTIFICATIONS_HISTORY_CSV", _get_effective_hub_base_dir() / "Cache" / "System" / "notifications_history.csv"))
    eff_base = _get_effective_hub_base_dir()
    if init_base is not None and eff_base != Path(init_base) and cfg_p.is_relative_to(Path(init_base)):
        return eff_base / cfg_p.relative_to(Path(init_base))
    return cfg_p


def _live_sold_cards_csv() -> Path:
    import Core.config as _cfg_s

    init_base = getattr(_cfg_s, "_INITIAL_BASE_DIR", None)
    if init_base is not None and Path(SOLD_CARDS_CSV) != Path(init_base) / "Data" / "Sales_Hub" / "Sold_Cards.csv":
        return Path(SOLD_CARDS_CSV)
    cfg_p = Path(getattr(_cfg_s, "SOLD_CARDS_CSV", _get_effective_hub_base_dir() / "Data" / "Sales_Hub" / "Sold_Cards.csv"))
    eff_base = _get_effective_hub_base_dir()
    if init_base is not None and eff_base != Path(init_base) and cfg_p.is_relative_to(Path(init_base)):
        return eff_base / cfg_p.relative_to(Path(init_base))
    return cfg_p


def _safe_public_mobile_devices() -> list[dict]:
    from Core.secret_vault import list_mobile_devices

    out = []
    for d in list_mobile_devices() or []:
        if not isinstance(d, dict):
            continue
        out.append({
            "device_id": str(d.get("device_id") or ""),
            "label": str(d.get("label") or "Mobile Device"),
            "token_prefix": str(d.get("token_prefix") or ""),
            "created_at": str(d.get("created_at") or ""),
            "last_used_at": d.get("last_used_at"),
            "revoked": bool(d.get("revoked", False)),
        })
    return out


def _safe_quota_status() -> dict:
    try:
        from Core.valuation_engine import get_quota_status

        q = get_quota_status(db_path=_DEFAULT_VALUATION_DB_PATH)
        if isinstance(q, dict):
            return q
    except Exception:
        pass
    return {
        "cardsight": {"used": 0, "limit": 750, "reserve_buffer": 100, "remaining": 750},
        "gemini_grounded_search": {"used": 0, "limit": 5000, "remaining": 5000},
        "compsniper": {"used": 0, "limit": 100, "remaining": 100},
        "compsapi": {"used": 0, "limit": 100, "remaining": 100},
    }


def _get_gemini_billing_circuit_fields() -> dict:
    try:
        from Core.vision_grader import get_billing_circuit_status

        st = get_billing_circuit_status("gemini") or {}
        is_open = bool(st.get("open"))
        return {
            "billing_circuit_open": is_open,
            "billing_circuit_reason": str(st.get("message") or "") if is_open else "",
        }
    except Exception:
        return {"billing_circuit_open": False, "billing_circuit_reason": ""}


def _safe_ai_budget_summary() -> dict:
    try:
        from Core.valuation_ai_pipeline import get_ai_budget_summary

        res = get_ai_budget_summary(db_path=_DEFAULT_VALUATION_DB_PATH)
        if "billing_circuit_open" not in res:
            res.update(_get_gemini_billing_circuit_fields())
        return res
    except Exception:
        return {
            "day_key": "",
            "month_key": "",
            "allowed": True,
            **_get_gemini_billing_circuit_fields(),
            "daily_cap_usd": 5.0,
            "monthly_cap_usd": 50.0,
            "daily_spent_usd": 0.0,
            "monthly_spent_usd": 0.0,
            "daily_remaining_usd": 5.0,
            "monthly_remaining_usd": 50.0,
            "daily": {"calls": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "thought_tokens": 0, "grounding_queries": 0, "est_cost_usd": 0.0, "cached_hit_rate_pct": 0.0},
            "monthly": {"calls": 0, "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0, "thought_tokens": 0, "grounding_queries": 0, "est_cost_usd": 0.0, "cached_hit_rate_pct": 0.0},
            "by_model": {},
            "cached_hit_rate_pct": 0.0,
        }


def _build_v2_quotas_payload() -> dict:
    from Core.pricing_policy import load_pricing_policy
    from Core.secret_vault import UI_VAULT_SECRET_KEYS, has_secret
    from Core.valuation_store import EBAY_BROWSE_DAILY_BUDGET, get_daily_api_usage

    pol = load_pricing_policy()
    am_cfg = pol.get("active_market") if isinstance(pol.get("active_market"), dict) else {}
    try:
        ebay_limit = max(1, int(float(am_cfg.get("daily_budget") or EBAY_BROWSE_DAILY_BUDGET)))
    except Exception:
        ebay_limit = EBAY_BROWSE_DAILY_BUDGET

    ebay_usage = get_daily_api_usage(
        "ebay_browse",
        daily_limit=ebay_limit,
        db_path=_DEFAULT_VALUATION_DB_PATH,
    )
    monthly_q = _safe_quota_status()
    ai_budget = _safe_ai_budget_summary()
    cb_fields = _get_gemini_billing_circuit_fields()
    vault_configured = {k: bool(has_secret(k)) for k in UI_VAULT_SECRET_KEYS}
    return {
        "ebay_browse": ebay_usage,
        "cardsight": monthly_q.get("cardsight") or {"used": 0, "limit": 750, "remaining": 750, "reserve_buffer": 100},
        "compsniper": monthly_q.get("compsniper") or {"used": 0, "limit": 100, "remaining": 100},
        "compsapi": monthly_q.get("compsapi") or {"used": 0, "limit": 100, "remaining": 100},
        "gemini_grounded_search": monthly_q.get("gemini_grounded_search") or {"used": 0, "limit": 5000, "remaining": 5000},
        "monthly_quotas": monthly_q,
        "ai_budget": ai_budget,
        **cb_fields,
        "vault_configured": vault_configured,
    }


def _build_security_secrets_status_payload() -> dict:
    from Core.secret_vault import UI_VAULT_SECRET_KEYS, get_secrets_status

    st = get_secrets_status(include_optional_valuation=True) or {}
    raw_prov = st.get("providers") if isinstance(st.get("providers"), dict) else {}
    safe_providers: dict[str, dict] = {}
    for k in UI_VAULT_SECRET_KEYS:
        info = raw_prov.get(k) if isinstance(raw_prov.get(k), dict) else {}
        safe_providers[k] = {
            "key_name": k,
            "label": str(info.get("label") or k),
            "configured": bool(info.get("configured", False)),
            "masked_hint": str(info.get("masked_hint") or "") if info.get("configured") else "",
            "backend": str(info.get("backend") or st.get("backend") or ""),
        }
    return {
        "ok": True,
        "success": True,
        "backend": str(st.get("backend") or ""),
        "supported_keys": list(UI_VAULT_SECRET_KEYS),
        "providers": safe_providers,
        "secrets": safe_providers,
        "mobile_devices": _safe_public_mobile_devices(),
        "quotas": _safe_quota_status(),
    }


def _build_policy_live_preview(policy: dict, params: dict | None = None) -> dict:
    from Core.pricing_policy import (
        calculate_bundle_and_net_profit,
        calculate_ebay_order_fee,
        calculate_grading_ev_and_roi,
        calculate_shipping_tier,
    )

    p_in = params if isinstance(params, dict) else {}
    try:
        unit_price = max(0.0, float(p_in.get("unit_price") or p_in.get("list_price") or p_in.get("sample_price") or 3.50))
    except Exception:
        unit_price = 3.50
    try:
        card_count = max(1, int(float(p_in.get("card_count") or 1)))
    except Exception:
        card_count = 1
    platform = str(p_in.get("platform") or "collx").strip().lower() or "collx"
    buyer_pays = bool(p_in.get("buyer_pays_shipping", True))
    try:
        mkt_val = max(0.0, float(p_in.get("market_value") or round(unit_price * 0.82, 2)))
    except Exception:
        mkt_val = 2.85
    try:
        psa9_v = max(0.0, float(p_in.get("projected_psa9") or 18.00))
    except Exception:
        psa9_v = 18.00
    try:
        psa10_v = max(0.0, float(p_in.get("projected_psa10") or 52.00))
    except Exception:
        psa10_v = 52.00
    try:
        est_psa_v = float(p_in.get("est_psa") or 9.5)
    except Exception:
        est_psa_v = 9.5

    active_calc = calculate_bundle_and_net_profit(
        unit_price,
        card_count=card_count,
        is_total_price=False,
        platform=platform,
        buyer_pays_shipping=buyer_pays,
        policy=policy,
    )
    ship_calc = calculate_shipping_tier(
        active_calc.get("discounted_sale_price", unit_price * card_count),
        card_count=card_count,
        policy=policy,
    )
    grade_calc = calculate_grading_ev_and_roi(
        mkt_val,
        projected_psa9=psa9_v,
        projected_psa10=psa10_v,
        est_psa=est_psa_v,
        policy=policy,
    )
    scenarios = {
        "single_pwe_collx": calculate_bundle_and_net_profit(2.50, card_count=1, platform="collx", buyer_pays_shipping=True, policy=policy),
        "bundle_3_collx": calculate_bundle_and_net_profit(1.50, card_count=3, platform="collx", buyer_pays_shipping=True, policy=policy),
        "bundle_5_collx": calculate_bundle_and_net_profit(1.25, card_count=5, platform="collx", buyer_pays_shipping=True, policy=policy),
        "bundle_10_collx": calculate_bundle_and_net_profit(0.99, card_count=10, platform="collx", buyer_pays_shipping=True, policy=policy),
        "ground_60_ebay": calculate_bundle_and_net_profit(60.00, card_count=1, platform="ebay", buyer_pays_shipping=True, policy=policy),
    }
    return {
        "active": active_calc,
        "shipping": ship_calc,
        "grading_ev": grade_calc,
        "scenarios": scenarios,
        "ebay_fee_tier_under_10": calculate_ebay_order_fee(9.99, policy=policy),
        "ebay_fee_tier_over_10": calculate_ebay_order_fee(15.00, policy=policy),
    }


def _resolve_card_by_sku_across_hub(sku: str, batch_name: str = "") -> tuple[dict | None, str, str]:
    """
    Looks up `sku` in an uncommitted batch (`Batch_Inventory_Manifest.csv` + `batch_items_metadata.json`)
    or committed `Inventory.csv` (+ `inventory_valuation_meta.json`).
    Returns `(card_dict_or_none, source_kind, resolved_batch_name)`.
    """
    import cli as _cli_mod

    sk = str(sku or "").strip()
    if not sk:
        return None, "", ""

    b_hint = str(batch_name or "").strip()
    cand_batches: list[Path] = []
    if b_hint and BATCHES_DIR.exists():
        cand_batches.append(BATCHES_DIR / b_hint)
    elif BATCHES_DIR.exists():
        cand_batches.extend(
            d for d in BATCHES_DIR.iterdir() if d.is_dir() and d.name.lower() != "archive" and not (d / "_COMMITTED.lock").exists()
        )

    for b_dir in cand_batches:
        man_p = b_dir / "Batch_Inventory_Manifest.csv"
        if not man_p.is_file():
            continue
        for rec in _read_csv_records(man_p, max_rows=20000):
            if str(rec.get("SKU") or "").strip() == sk:
                out = dict(rec)
                out["_BatchName"] = b_dir.name
                meta_p = b_dir / "batch_items_metadata.json"
                if meta_p.is_file():
                    try:
                        rm = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                        if isinstance(rm, dict) and isinstance(rm.get(sk), dict):
                            for mk, mv in rm[sk].items():
                                if mv is not None:
                                    out[mk] = mv
                    except Exception:
                        pass
                return out, "batch", b_dir.name

    for inv_r in _get_cached_inventory_records():
        if str(inv_r.get("SKU") or "").strip() == sk:
            out = dict(inv_r)
            meta_map = _cli_mod.load_inventory_valuation_meta(_cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR))
            if sk in meta_map:
                out.update(meta_map[sk])
            return out, "inventory", ""

    return None, "", ""


def _get_inventory_cache_signature() -> tuple[float, float, float, float]:
    """Computes cache invalidation signature across Inventory.csv, inventory.sqlite3 (+ WAL), and valuation meta sidecar."""
    import cli as _cli_mod
    from Core.inventory_db import get_inventory_db_path

    def _safe_mtime_ns(p: Optional[Path]) -> float:
        if p is None:
            return -1.0
        try:
            return float(p.stat().st_mtime_ns) if p.is_file() else -1.0
        except OSError:
            return -1.0

    inv_p = Path(INVENTORY_FILE)
    try:
        db_p = get_inventory_db_path()
    except Exception:
        db_p = None
    wal_p = Path(str(db_p) + "-wal") if db_p is not None else None
    meta_p = _cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR)
    return (
        _safe_mtime_ns(inv_p),
        _safe_mtime_ns(db_p),
        _safe_mtime_ns(wal_p),
        _safe_mtime_ns(meta_p),
    )


def _load_unified_inventory_cache() -> tuple[Any, list[dict], tuple[float, float, float, float]]:
    """Single locked SQLite read populating both `_INV_DF_MEM_CACHE` and `_INV_MEM_CACHE`
    without duplicate DataFrame builds during startup pre-warm or concurrent route access.
    """
    import pandas as pd
    import cli as _cli_mod
    from Core.database import EFFECTIVE_INVENTORY_COLUMNS, load_inventory_df, normalize_set_name
    from Core.inventory_db import get_inventory_db_path

    inv_p = Path(INVENTORY_FILE)
    key_p = str(inv_p)
    try:
        db_p = get_inventory_db_path()
    except Exception:
        db_p = None
    if not inv_p.exists() and (db_p is None or not db_p.is_file()):
        empty_df = pd.DataFrame(columns=EFFECTIVE_INVENTORY_COLUMNS)
        return empty_df, [], (-1.0, -1.0, -1.0, -1.0)

    meta_p = _cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR)

    def _norm_rows(rows: list[dict], meta_map: dict[str, dict]) -> list[dict]:
        for r in rows:
            if "Set" in r:
                r["Set"] = normalize_set_name(r.get("Set"))
            sk_k = str(r.get("SKU") or "").strip()
            if sk_k and sk_k in meta_map:
                for mk, mv in meta_map[sk_k].items():
                    if mv is not None:
                        r[mk] = mv
        return rows

    sig = _get_inventory_cache_signature()
    with _MEM_CACHE_LOCK:
        if (
            _INV_DF_MEM_CACHE.get("df") is not None
            and _INV_DF_MEM_CACHE.get("path") == key_p
            and _INV_DF_MEM_CACHE.get("mtime") == sig
            and _INV_MEM_CACHE.get("path") == key_p
            and _INV_MEM_CACHE.get("mtime") == sig
        ):
            return _INV_DF_MEM_CACHE["df"], list(_INV_MEM_CACHE["rows"]), sig

    with _INV_LOAD_LOCK:
        sig = _get_inventory_cache_signature()
        with _MEM_CACHE_LOCK:
            if (
                _INV_DF_MEM_CACHE.get("df") is not None
                and _INV_DF_MEM_CACHE.get("path") == key_p
                and _INV_DF_MEM_CACHE.get("mtime") == sig
                and _INV_MEM_CACHE.get("path") == key_p
                and _INV_MEM_CACHE.get("mtime") == sig
            ):
                return _INV_DF_MEM_CACHE["df"], list(_INV_MEM_CACHE["rows"]), sig
        meta_map_now = _cli_mod.load_inventory_valuation_meta(meta_p)
        df_inv = load_inventory_df()
        if df_inv is None:
            df_inv = pd.DataFrame(columns=EFFECTIVE_INVENTORY_COLUMNS)
        raw_rows = df_inv.to_dict(orient="records") if not df_inv.empty else []
        normed = _norm_rows(raw_rows, meta_map_now)
        sig_after = _get_inventory_cache_signature()
        with _MEM_CACHE_LOCK:
            _INV_META_MTIME_CACHE["map"] = meta_map_now
            _INV_META_MTIME_CACHE["mtime"] = sig_after[3]
            _INV_DF_MEM_CACHE["path"] = key_p
            _INV_DF_MEM_CACHE["mtime"] = sig_after
            _INV_DF_MEM_CACHE["df"] = df_inv
            _INV_MEM_CACHE["path"] = key_p
            _INV_MEM_CACHE["rows"] = normed
            _INV_MEM_CACHE["mtime"] = sig_after
            _COMPLETION_RESP_CACHE.clear()
            _PURCHASE_PLANNER_CACHE.clear()
            return df_inv, list(normed), sig_after


def _get_cached_inventory_records() -> list[dict]:
    """Authoritative SQLite-backed in-memory cache for inventory records enriched with v0.29 valuation sidecar metadata."""
    import cli as _cli_mod
    from Core.database import normalize_set_name

    meta_p = _cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR)
    try:
        _, rows, _ = _load_unified_inventory_cache()
        return rows
    except Exception:
        fallback = _read_csv_records(INVENTORY_FILE, max_rows=50000)
        meta_map = _cli_mod.load_inventory_valuation_meta(meta_p)
        for r in fallback:
            if "Set" in r:
                r["Set"] = normalize_set_name(r.get("Set"))
            sk_k = str(r.get("SKU") or "").strip()
            if sk_k and sk_k in meta_map:
                for mk, mv in meta_map[sk_k].items():
                    if mv is not None:
                        r[mk] = mv
        return fallback


_SET_CHECKLIST_LOAD_LOCK = threading.RLock()
_INV_DF_MEM_CACHE: dict[str, Any] = {"path": "", "mtime": -1.0, "df": None}
_COMPLETION_RESP_CACHE: dict[tuple, dict] = {}
_PURCHASE_PLANNER_CACHE: dict[tuple, dict] = {}
_VALUES_COMPS_LIST_LOCK = threading.RLock()
_VALUES_COMPS_LIST_CACHE: dict[str, Any] = {"key": None, "ts": 0.0, "bundle": None}


def _update_inventory_mem_caches_after_save(saved_df) -> None:
    """Immediately refreshes in-memory inventory caches after atomic write so reads never re-parse CSV."""
    inv_p = Path(INVENTORY_FILE)
    try:
        st_i = inv_p.stat()
        mt_s = float(st_i.st_mtime)
        mt_ns = float(st_i.st_mtime_ns)
    except OSError:
        mt_s = -1.0
        mt_ns = -1.0
    try:
        import cli as _cli_mod
        meta_p = _cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR)
        meta_mt = meta_p.stat().st_mtime if meta_p.is_file() else -1.0
    except Exception:
        meta_mt = -1.0
    try:
        rows_now = saved_df.to_dict(orient="records") if (saved_df is not None and not saved_df.empty) else []
    except Exception:
        rows_now = []
    sig_now = _get_inventory_cache_signature()
    with _MEM_CACHE_LOCK:
        _INV_DF_MEM_CACHE["path"] = str(inv_p)
        _INV_DF_MEM_CACHE["mtime"] = sig_now
        _INV_DF_MEM_CACHE["df"] = saved_df
        if rows_now:
            meta_map_now = _INV_META_MTIME_CACHE.get("map") or {}
            if meta_map_now:
                for r in rows_now:
                    sk_k = str(r.get("SKU") or "").strip()
                    if sk_k and sk_k in meta_map_now:
                        for mk, mv in meta_map_now[sk_k].items():
                            if mv is not None:
                                r[mk] = mv
            _INV_MEM_CACHE["path"] = str(inv_p)
            _INV_MEM_CACHE["rows"] = rows_now
            _INV_MEM_CACHE["mtime"] = sig_now
        else:
            _INV_MEM_CACHE["path"] = ""
            _INV_MEM_CACHE["mtime"] = -1.0
        _COMPLETION_RESP_CACHE.clear()
        _PURCHASE_PLANNER_CACHE.clear()
        _SALES_LOTS_CACHE.clear()
    with _VALUES_COMPS_LIST_LOCK:
        _VALUES_COMPS_LIST_CACHE["key"] = None
        _VALUES_COMPS_LIST_CACHE["ts"] = 0.0
        _VALUES_COMPS_LIST_CACHE["bundle"] = None


def _patch_inventory_mem_caches_in_place(updated_rows_by_sku: dict[str, dict[str, Any]]) -> None:
    """Patches `_INV_DF_MEM_CACHE` and `_INV_MEM_CACHE` in-place for O(K) SKU updates (zero full-CSV copy)."""
    if not updated_rows_by_sku:
        return
    sig_now = _get_inventory_cache_signature()
    with _MEM_CACHE_LOCK:
        patched_df_skus: set[str] = set()
        patched_row_skus: set[str] = set()
        df_cached = _INV_DF_MEM_CACHE.get("df")
        if df_cached is not None and not df_cached.empty and "SKU" in df_cached.columns:
            sku_col = df_cached["SKU"].fillna("").astype(str).str.strip()
            idx_map = {sv: idx for idx, sv in zip(df_cached.index, sku_col.tolist()) if sv in updated_rows_by_sku}
            for u_sku, u_row in updated_rows_by_sku.items():
                ir = idx_map.get(u_sku)
                if ir is None:
                    continue
                for ck, cv in u_row.items():
                    if ck not in df_cached.columns:
                        df_cached[ck] = ""
                    df_cached.at[ir, ck] = "" if cv is None else str(cv)
                patched_df_skus.add(u_sku)
        rows_cached = _INV_MEM_CACHE.get("rows")
        if isinstance(rows_cached, list) and rows_cached:
            for r in rows_cached:
                sk_k = str(r.get("SKU") or "").strip()
                if sk_k in updated_rows_by_sku:
                    u_row = updated_rows_by_sku[sk_k]
                    for ck, cv in u_row.items():
                        r[ck] = "" if cv is None else str(cv)
                    patched_row_skus.add(sk_k)
        target_skus = set(updated_rows_by_sku.keys())
        if (
            df_cached is not None
            and isinstance(rows_cached, list)
            and target_skus.issubset(patched_df_skus)
            and target_skus.issubset(patched_row_skus)
        ):
            _INV_DF_MEM_CACHE["mtime"] = sig_now
            _INV_MEM_CACHE["mtime"] = sig_now
        else:
            _INV_DF_MEM_CACHE["mtime"] = -1.0
            _INV_MEM_CACHE["mtime"] = -1.0
        _COMPLETION_RESP_CACHE.clear()
        _PURCHASE_PLANNER_CACHE.clear()
        _SALES_LOTS_CACHE.clear()
    with _VALUES_COMPS_LIST_LOCK:
        _VALUES_COMPS_LIST_CACHE["key"] = None
        _VALUES_COMPS_LIST_CACHE["ts"] = 0.0
        _VALUES_COMPS_LIST_CACHE["bundle"] = None


def _remove_skus_from_last_attribute_audit_cache(skus: list[str] | tuple[str, ...] | set[str]) -> int:
    """Removes specified SKU(s) from `Cache/System/last_attribute_audit.json` atomically."""
    clean_skus = {str(s or "").strip().upper() for s in (skus or ()) if str(s or "").strip()}
    if not clean_skus:
        return 0
    import Core.config as _cfg_live

    raw_lp = Path(_cfg_live.CACHE_SYSTEM_DIR) / "last_attribute_audit.json"
    lp = Path(_cfg_live.resolve_sandbox_write_path(raw_lp))
    _cfg_live.assert_pytest_prod_write_blocked(lp, operation="update_last_attribute_audit")
    if not lp.is_file():
        return 0
    try:
        data = json.loads(lp.read_text(encoding="utf-8-sig") or "{}")
    except Exception:
        return 0
    if not isinstance(data, dict):
        return 0
    mm_list = data.get("mismatches")
    if not isinstance(mm_list, list):
        return 0
    kept = [
        m for m in mm_list
        if str((m or {}).get("sku") or "").strip().upper() not in clean_skus
    ]
    removed = len(mm_list) - len(kept)
    if removed <= 0:
        return 0
    data["mismatches"] = kept
    data["mismatch_count"] = len(kept)
    lp.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(lp, json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return removed


def _apply_inventory_sku_patches(
    patch_items: list[dict[str, Any]],
    *,
    default_confirm_deviation: bool = False,
    default_manual_subset_override: bool = False,
    default_confirm_audit: bool = False,
    require_existing_sku: bool = False,
) -> tuple[int, dict[str, Any]]:
    """
    Ultra-fast O(K) SQLite WAL inventory patcher (v0.31.0-beta.2):
    - Reads ONLY target SKU row(s) from `Data/inventory.sqlite3` (zero full 11k-row copy/rewrite!)
    - Recalculates ROI/attributes ONLY for patched row(s)
    - NEVER silently overwrites a user-chosen/custom `Subset`
    - Executes single/batch SQLite WAL `UPSERT` (`upsert_inventory_rows`)
    - Supports `confirm_audit=True` to stamp `Audit_Confirmed_At` and clear audit cache
    - Patches `_INV_DF_MEM_CACHE` & `_INV_MEM_CACHE` in-place
    - Enqueues physical `_Cards` file renames asynchronously off the HTTP thread
    - Schedules a coalesced 5s debounced mirror flush to `Inventory.csv`
    """
    from datetime import datetime as _dt, timezone as _tz
    import pandas as pd
    import cli as _cli_mod
    from Core.database import (
        _normalize_field_for_diff,
        normalize_set_name,
        sync_card_attributes_with_checklist,
    )
    from Core.inventory_db import (
        enqueue_scoped_card_file_renames,
        ensure_inventory_synced_from_csv,
        get_inventory_rows_by_skus,
        schedule_inventory_csv_mirror_flush,
        upsert_inventory_rows,
    )
    from Core.valuation_engine import build_stack_cache_key, invalidate_stack_cache_key
    from Core.vision_grader import recalculate_dataframe_multi_grader_roi

    t0 = time.perf_counter()
    now_iso = _dt.now(_tz.utc).isoformat(timespec="seconds")
    if not patch_items:
        return 400, {"ok": False, "success": False, "error": "No patch updates supplied"}

    from Core.label_engine import extract_sku_from_scan, parse_pos_qr_payload

    req_skus = [
        extract_sku_from_scan(it.get("sku") or it.get("SKU") or "")
        for it in patch_items
        if isinstance(it, dict) and extract_sku_from_scan(it.get("sku") or it.get("SKU") or "")
    ]
    if not req_skus:
        return 400, {"ok": False, "success": False, "error": "No SKU identifiers supplied"}

    ensure_inventory_synced_from_csv()
    existing_by_sku = get_inventory_rows_by_skus(req_skus)

    warnings: list[str] = []
    meta_revalue_updates: dict[str, dict] = {}
    keys_to_invalidate: set[str] = set()
    changed_sku_diffs: list[tuple[str, list[str]]] = []
    rename_specs: list[dict[str, Any]] = []
    patched_skus_order: list[str] = []
    patched_rows_by_sku: dict[str, dict[str, Any]] = {}
    prev_by_sku_patched: dict[str, dict[str, Any]] = {}
    recalc_skus: list[str] = []
    manual_price_overrides: dict[str, tuple[Optional[str], Optional[str]]] = {}
    training_rows_to_record: list[dict[str, Any]] = []
    audit_confirmed_skus: list[str] = []
    audit_confirmed_ts: str = ""
    missing_sku = ""

    val_affecting_fields = (
        "Set", "Subset", "Card Number", "Player", "Print Run",
        "Is_Auto", "Auto_Type", "Is_Relic", "Relic_Type", "Is_Rookie", "Attributes",
    )
    diff_tracked_fields = val_affecting_fields + (
        "Team", "Raw_Price", "Rec_Sale_Price", "Manual_Attr_Override", "Manual_Attr_Override_Note",
    )
    identity_file_fields = (
        "Set", "Subset", "Card Number", "Player",
        "Is_Graded", "Grading_Company", "Graded_Grade",
    )

    for item in patch_items:
        if not isinstance(item, dict):
            continue
        sku_s = extract_sku_from_scan(item.get("sku") or item.get("SKU") or "")
        if not sku_s:
            continue
        if sku_s not in existing_by_sku:
            if require_existing_sku:
                missing_sku = sku_s
                break
            continue

        updates_raw = item.get("updates") if isinstance(item.get("updates"), dict) else item
        confirm_dev = bool(item.get("confirm_deviation", default_confirm_deviation))
        man_sub_ovr = bool(item.get("manual_subset_override", default_manual_subset_override))
        confirm_audit = bool(
            item.get("confirm_audit", updates_raw.get("confirm_audit", default_confirm_audit))
        )

        prev_r = dict(patched_rows_by_sku.get(sku_s) or existing_by_sku[sku_s])
        if sku_s not in prev_by_sku_patched:
            prev_by_sku_patched[sku_s] = dict(existing_by_sku[sku_s])
        row_dict_cur = dict(prev_r)

        has_explicit_sub = "Subset" in updates_raw and str(updates_raw.get("Subset") or "").strip() != ""
        for uk, uv in updates_raw.items():
            if uk in ("confirm_deviation", "manual_subset_override", "confirm_audit", "updates", "SKU", "sku"):
                continue
            if uk in ("Subset_Parallel", "Parallel"):
                if not has_explicit_sub and uv is not None and str(uv).strip() != "":
                    row_dict_cur["Subset"] = str(uv).strip()
                continue
            row_dict_cur[uk] = "" if uv is None else str(uv)

        if confirm_audit:
            row_dict_cur["Audit_Confirmed_At"] = now_iso
            row_dict_cur["_updated_at"] = now_iso
            audit_confirmed_ts = now_iso
            if sku_s not in audit_confirmed_skus:
                audit_confirmed_skus.append(sku_s)
        else:
            row_dict_cur["_updated_at"] = now_iso

        row_dict_cur["SKU"] = sku_s
        if "Set" in row_dict_cur:
            row_dict_cur["Set"] = normalize_set_name(row_dict_cur.get("Set"))
        if "Card Number" in row_dict_cur:
            row_dict_cur["Card Number"] = str(row_dict_cur.get("Card Number") or "").strip().lstrip("#")

        in_raw = _normalize_field_for_diff("Raw_Price", row_dict_cur.get("Raw_Price"))
        in_rec = _normalize_field_for_diff("Rec_Sale_Price", row_dict_cur.get("Rec_Sale_Price"))

        id_triple_changed = (
            _normalize_field_for_diff("Set", row_dict_cur.get("Set")) != _normalize_field_for_diff("Set", prev_r.get("Set"))
            or _normalize_field_for_diff("Subset", row_dict_cur.get("Subset")) != _normalize_field_for_diff("Subset", prev_r.get("Subset"))
            or _normalize_field_for_diff("Card Number", row_dict_cur.get("Card Number")) != _normalize_field_for_diff("Card Number", prev_r.get("Card Number"))
        )
        manual_ovr_confirmed = confirm_dev or bool(_normalize_field_for_diff("Manual_Attr_Override", row_dict_cur.get("Manual_Attr_Override")))
        if id_triple_changed and not manual_ovr_confirmed:
            sync_res = sync_card_attributes_with_checklist(
                row_dict_cur,
                prev_row=prev_r,
                confirm_deviation=confirm_dev,
                manual_subset_override=man_sub_ovr,
            )
            if sync_res.get("subset_warning"):
                warnings.append(str(sync_res["subset_warning"]))
            if sync_res.get("synced_from_checklist"):
                synced_r = sync_res["row"]
                for sk_col in (
                    "Subset", "Print Run", "Is_Auto", "Auto_Type", "Is_Relic",
                    "Relic_Type", "Is_Rookie", "Attributes", "Player", "Team",
                    "Manual_Attr_Override", "Manual_Attr_Override_Fields", "Manual_Attr_Override_Note",
                ):
                    row_dict_cur[sk_col] = "" if synced_r.get(sk_col) is None else str(synced_r.get(sk_col))
        elif id_triple_changed and man_sub_ovr and not confirm_dev:
            sync_res = sync_card_attributes_with_checklist(
                row_dict_cur,
                prev_row=prev_r,
                confirm_deviation=False,
                manual_subset_override=True,
            )
            if sync_res.get("subset_warning"):
                warnings.append(str(sync_res["subset_warning"]))

        if "Print Label" in updates_raw and _normalize_field_for_diff("Print Label", row_dict_cur.get("Print Label")):
            in_pl = _normalize_field_for_diff("Print Label", row_dict_cur.get("Print Label"))
            prev_pl = _normalize_field_for_diff("Print Label", prev_r.get("Print Label"))
            if in_pl != prev_pl:
                pl_is_no = in_pl.lower() in ("no", "false", "0", "n")
                row_dict_cur["Print Label"] = "No" if pl_is_no else "Yes"
                row_dict_cur["Label_Printed"] = "True" if pl_is_no else "False"
        elif "Label_Printed" in updates_raw:
            lp_true = bool(_normalize_field_for_diff("Label_Printed", row_dict_cur.get("Label_Printed")))
            row_dict_cur["Print Label"] = "No" if lp_true else "Yes"
            row_dict_cur["Label_Printed"] = "True" if lp_true else "False"
        else:
            prev_lp = _normalize_field_for_diff("Label_Printed", prev_r.get("Label_Printed"))
            row_dict_cur["Print Label"] = _normalize_field_for_diff("Print Label", prev_r.get("Print Label")) or ("No" if prev_lp else "Yes")
            row_dict_cur["Label_Printed"] = "True" if prev_lp else "False"

        raw_edited = in_raw != _normalize_field_for_diff("Raw_Price", prev_r.get("Raw_Price"))
        rec_edited = in_rec != _normalize_field_for_diff("Rec_Sale_Price", prev_r.get("Rec_Sale_Price"))
        label_fields_changed = any(
            _normalize_field_for_diff(cf, row_dict_cur.get(cf)) != _normalize_field_for_diff(cf, prev_r.get(cf))
            for cf in ("Set", "Subset", "Card Number", "Player", "Team", "Print Run")
        )
        roi_affecting_changed = label_fields_changed or raw_edited or rec_edited or any(
            _normalize_field_for_diff(cf, row_dict_cur.get(cf)) != _normalize_field_for_diff(cf, prev_r.get(cf))
            for cf in (
                "Is_Graded", "Grading_Company", "Graded_Grade", "Estimated_Grade", "Pre_Grade",
                "PSA_10_Value", "PSA_9_Value", "BGS_95_Value", "SGC_10_Value", "Cost_Basis", "Purchase_Price",
            )
        )
        if roi_affecting_changed or not in_rec:
            recalc_skus.append(sku_s)
        if raw_edited or rec_edited or not in_rec:
            manual_price_overrides[sku_s] = (
                in_raw if (raw_edited or (not in_rec and in_raw)) else None,
                in_rec if rec_edited else None,
            )

        id_file_changed = any(
            _normalize_field_for_diff(cf, row_dict_cur.get(cf)) != _normalize_field_for_diff(cf, prev_r.get(cf))
            for cf in identity_file_fields
        )
        if id_file_changed:
            rename_specs.append({
                "sku": sku_s,
                "old_set": prev_r.get("Set") or "",
                "new_set": row_dict_cur.get("Set") or "",
                "subset": row_dict_cur.get("Subset") or "Base",
                "card_number": row_dict_cur.get("Card Number") or "0",
                "player": row_dict_cur.get("Player") or "Unknown Player",
                "front_file": prev_r.get("Front_File") or row_dict_cur.get("Front_File") or "",
                "back_file": prev_r.get("Back_File") or row_dict_cur.get("Back_File") or "",
                "corners_file": prev_r.get("Corners_File") or row_dict_cur.get("Corners_File") or "",
                "Is_Graded": row_dict_cur.get("Is_Graded") or "False",
                "Grading_Company": row_dict_cur.get("Grading_Company") or "",
                "Graded_Grade": row_dict_cur.get("Graded_Grade") or "",
                "identity_changed": id_triple_changed,
            })

        patched_rows_by_sku[sku_s] = row_dict_cur
        if sku_s not in patched_skus_order:
            patched_skus_order.append(sku_s)

    if missing_sku:
        return 404, {"ok": False, "success": False, "error": f"SKU '{missing_sku}' not found"}
    if not patched_skus_order:
        return 400, {"ok": False, "success": False, "error": "No matching SKUs found to patch"}

    # Scoped ROI recalc on ONLY patched rows (1-row DataFrame instead of 11,000 rows!)
    if recalc_skus:
        uniq_recalc_skus = list(dict.fromkeys(recalc_skus))
        sub_df = pd.DataFrame([patched_rows_by_sku[sk] for sk in uniq_recalc_skus])
        sub_recalc = recalculate_dataframe_multi_grader_roi(sub_df)
        for sk_r, rec_after in zip(uniq_recalc_skus, sub_recalc.to_dict(orient="records")):
            patched_rows_by_sku[sk_r] = {k: ("" if v is None else str(v)) for k, v in rec_after.items()}

    for sk_m, (keep_raw, keep_rec) in manual_price_overrides.items():
        r_m = patched_rows_by_sku[sk_m]
        if keep_raw is not None:
            r_m["Raw_Price"] = keep_raw
            try:
                raw_f = float(re.sub(r"[^0-9.\-]", "", str(keep_raw)) or "0")
            except Exception:
                raw_f = 0.0
            r_m["Valuation_Source"] = "Manual" if raw_f > 0 else "Uncomped"
        if keep_rec is not None:
            r_m["Rec_Sale_Price"] = keep_rec

    updated_rows: list[dict[str, Any]] = []
    for sku_s in patched_skus_order:
        row_dict_after = patched_rows_by_sku[sku_s]
        prev_r = prev_by_sku_patched[sku_s]
        diffs_list: list[str] = []
        val_changed_cols: list[str] = []
        for df_col in diff_tracked_fields:
            norm_old = _normalize_field_for_diff(df_col, prev_r.get(df_col))
            norm_new = _normalize_field_for_diff(df_col, row_dict_after.get(df_col))
            if norm_old != norm_new:
                diffs_list.append(f"{df_col}: {norm_old!r} -> {norm_new!r}")
                if df_col in val_affecting_fields:
                    val_changed_cols.append(df_col)
        if diffs_list:
            changed_sku_diffs.append((sku_s, diffs_list))
        if val_changed_cols:
            reason_s = f"Edited: {', '.join(val_changed_cols)}"
            row_dict_after["Needs_Revalue"] = "True"
            row_dict_after["Needs_Revalue_Reason"] = reason_s
            meta_revalue_updates[sku_s] = {"Needs_Revalue": True, "Needs_Revalue_Reason": reason_s}
            try:
                sk_old = build_stack_cache_key(prev_r)
                sk_new = build_stack_cache_key(row_dict_after)
                if sk_old:
                    keys_to_invalidate.add(sk_old)
                if sk_new:
                    keys_to_invalidate.add(sk_new)
            except Exception:
                pass
            training_rows_to_record.append(row_dict_after)
        updated_rows.append(row_dict_after)

    # Atomic single/batch SQLite WAL UPSERT + in-place RAM cache patch + debounced CSV mirror
    upsert_inventory_rows(updated_rows, mark_dirty=True)
    _patch_inventory_mem_caches_in_place(patched_rows_by_sku)
    schedule_inventory_csv_mirror_flush(5.0, inv_path=INVENTORY_FILE)

    audit_removed = False
    if audit_confirmed_skus:
        _remove_skus_from_last_attribute_audit_cache(audit_confirmed_skus)
        audit_removed = True

    # Async scoped physical file renames off the HTTP request thread
    if rename_specs:
        enqueue_scoped_card_file_renames(
            rename_specs,
            inv_path=INVENTORY_FILE,
            on_paths_updated=_patch_inventory_mem_caches_in_place,
        )

    for sk_inv in keys_to_invalidate:
        try:
            invalidate_stack_cache_key(sk_inv, db_path=_DEFAULT_VALUATION_DB_PATH)
        except Exception:
            pass
    if meta_revalue_updates:
        try:
            _cli_mod.upsert_inventory_valuation_meta(
                meta_revalue_updates,
                _cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR),
            )
        except Exception:
            pass
    for tr_row in training_rows_to_record:
        try:
            from Core.vision_grader import record_attribute_training_label
            is_a = bool(_normalize_field_for_diff("Is_Auto", tr_row.get("Is_Auto")))
            is_rel = bool(_normalize_field_for_diff("Is_Relic", tr_row.get("Is_Relic")))
            has_pr = bool(_normalize_field_for_diff("Print Run", tr_row.get("Print Run")))
            if is_a or is_rel or has_pr:
                record_attribute_training_label(tr_row, source="inventory_edit")
        except Exception:
            pass
    if 1 <= len(changed_sku_diffs) <= 20:
        for c_sku, c_diffs in changed_sku_diffs:
            _log_ui_action_to_file("Inventory", f"Patched SKU {c_sku}", ", ".join(c_diffs))

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return 200, {
        "ok": True,
        "success": True,
        "count": len(updated_rows),
        "rows": updated_rows,
        "warnings": warnings,
        "renamed_files": 0,
        "renamedFiles": 0,
        "elapsed_ms": elapsed_ms,
        "csv_flush_queued": True,
        "audit_removed": audit_removed,
        "audit_confirmed_at": audit_confirmed_ts if audit_removed else "",
    }


def _get_cached_inventory_df_and_mtime():
    """Shared locked SQLite-backed in-memory cache for `load_inventory_df()` (unified with `_INV_MEM_CACHE`)."""
    df, _, sig = _load_unified_inventory_cache()
    return df, int(hash(sig))


def _load_market_comps_index_safe() -> dict[str, dict]:
    """Safely loads Market_Comps.csv indexed by Comp_Key using mtime-cached index."""
    try:
        from Core.market_engine import load_market_comps_by_key_cached

        _, by_key = load_market_comps_by_key_cached()
        return by_key
    except Exception:
        pass
    return {}


def _build_hydrated_values_comps_detail(lookup_key: str, records: list[dict]) -> dict:
    """
    Hydrates a card-level Values & Comps detail payload calling `build_values_comps_detail` ONCE:
      - `comp_provenance.json` (`comps_used`, `direct_url`, `matched_title`, `match_kind`, `source_quotes`)
      - `Market_Comps.csv` `Card_URL` / `Source_URL` fallback
      - Enriched `source_links` + backward-compatible `comp_sources`
      - Image URLs (`front_url`, `back_url`, `corners_url`) on every copy
    """
    from Core.comp_provenance import get_card_provenance, load_comp_provenance
    from Core.comp_sources import load_comp_sources
    from Core.config import sanitize_filename_part
    from Core.market_engine import build_comp_key
    from Core.valuation_store import build_values_card_key, build_values_comps_detail

    lookup_clean = str(lookup_key or "").strip()
    lookup_up = lookup_clean.upper()
    rep_rec = None
    resolved_card_key = ""
    if lookup_clean and records:
        for r in records:
            if str(r.get("SKU") or "").strip().upper() == lookup_up:
                rep_rec = r
                resolved_card_key = build_values_card_key(r)
                break
        if rep_rec is None:
            for r in records:
                ck_r = build_values_card_key(r)
                if ck_r == lookup_clean:
                    rep_rec = r
                    resolved_card_key = ck_r
                    break

    prov = None
    fallback_card_url = ""
    sources = load_comp_sources()
    if rep_rec is not None:
        print_run_val = str(rep_rec.get("Print Run") or rep_rec.get("Print_Run") or "").strip()
        set_v = rep_rec.get("Set") or rep_rec.get("set_name") or ""
        sub_v = rep_rec.get("Subset") or rep_rec.get("subset") or "Base"
        num_v = rep_rec.get("Card Number") or rep_rec.get("Card_Number") or rep_rec.get("card_number") or ""
        plr_v = rep_rec.get("Player") or rep_rec.get("player") or ""
        comp_key = build_comp_key(set_v, sub_v, num_v, plr_v, print_run=print_run_val)
        try:
            prov_store = load_comp_provenance()
            prov = get_card_provenance(comp_key=comp_key, card_key=resolved_card_key, data=prov_store)
        except Exception:
            prov = None
        comps_by_key = _load_market_comps_index_safe()
        comp_row = comps_by_key.get(comp_key)
        if not comp_row and print_run_val:
            comp_key_nopr = build_comp_key(set_v, sub_v, num_v, plr_v, print_run="")
            comp_row = comps_by_key.get(comp_key_nopr)
        if isinstance(comp_row, dict):
            fallback_card_url = str(comp_row.get("Card_URL") or comp_row.get("Source_URL") or "").strip()

    detail = build_values_comps_detail(
        lookup_key,
        records,
        provenance=prov,
        fallback_card_url=fallback_card_url,
        sources=sources,
    )
    summary_d = detail.get("card_summary") or {}
    if not summary_d:
        detail.setdefault("comp_sources", [])
        return detail
    copies_list = detail.get("copies") or []
    top_sku = str(copies_list[0].get("sku") or "").strip().upper() if copies_list else ""
    s_fold = sanitize_filename_part(summary_d.get("set_name") or "Unknown_Set")
    for cp in detail.get("copies") or []:
        f_name = str(cp.get("front_file") or "").strip()
        b_name = str(cp.get("back_file") or "").strip()
        c_name = str(cp.get("corners_file") or "").strip()
        cp["front_url"] = f"/static/cards/{_url_quote(s_fold)}/{_url_quote(f_name)}" if f_name else ""
        cp["back_url"] = f"/static/cards/{_url_quote(s_fold)}/{_url_quote(b_name)}" if b_name else ""
        cp["corners_url"] = f"/static/cards/{_url_quote(s_fold)}/{_url_quote(c_name)}" if c_name else ""

    enriched_links = list(detail.get("source_links") or [])
    detail["source_links"] = enriched_links
    detail["comp_sources"] = enriched_links
    detail["pinned_url"] = str((prov or {}).get("pinned_url") or detail.get("pinned_url") or "").strip()
    detail["rejected_urls"] = list((prov or {}).get("rejected_urls") or detail.get("rejected_urls") or [])

    # Fast read-only v2 SQLite audit attachment (never runs synchronous scraping or AI)
    v2_audit_summary = None
    v2_audit_full = None
    if top_sku:
        try:
            from Core.valuation_engine import _annotate_listings_with_exclusions, build_cross_check_links, build_stack_cache_key, get_card_valuation_audit
            from Core.valuation_store import (
                build_v2_valuation_source_rows,
                get_excluded_listing_fingerprints,
                get_v2_audit_summaries_by_skus,
            )

            v2_map = get_v2_audit_summaries_by_skus([top_sku], db_path=_DEFAULT_VALUATION_DB_PATH)
            v2_audit_summary = v2_map.get(top_sku)
            v2_raw = get_card_valuation_audit(top_sku, db_path=_DEFAULT_VALUATION_DB_PATH)
            if isinstance(v2_raw, dict) and v2_raw.get("found", True) and not v2_raw.get("error"):
                v2_audit_full = dict(v2_raw)
        except Exception:
            v2_audit_summary = None
            v2_audit_full = None
    detail["v2_audit"] = v2_audit_summary

    if v2_audit_full is not None:
        try:
            from Core.valuation_engine import _annotate_listings_with_exclusions, build_cross_check_links, build_stack_cache_key
            from Core.valuation_store import build_v2_valuation_source_rows, get_excluded_listing_fingerprints

            eff_sk = str(v2_audit_full.get("stack_key") or "").strip() or (
                build_stack_cache_key(rep_rec) if isinstance(rep_rec, dict) else ""
            )
            excl_act_fps = get_excluded_listing_fingerprints(eff_sk, bucket="active", db_path=_DEFAULT_VALUATION_DB_PATH) if eff_sk else set()
            excl_sold_fps = get_excluded_listing_fingerprints(eff_sk, bucket="sold", db_path=_DEFAULT_VALUATION_DB_PATH) if eff_sk else set()
            ann_act, _, excl_act_cnt = _annotate_listings_with_exclusions(
                v2_audit_full.get("active_listings") or (), excl_act_fps, default_source="ebay_browse"
            )
            ann_sold, _, excl_sold_cnt = _annotate_listings_with_exclusions(
                v2_audit_full.get("accepted_comps") or (), excl_sold_fps
            )
            v2_audit_full["active_listings"] = ann_act
            v2_audit_full["accepted_comps"] = ann_sold
            v2_math_sub = v2_audit_full.get("v2_valuation") if isinstance(v2_audit_full.get("v2_valuation"), dict) else {}
            detail["stack_key"] = eff_sk
            detail["active_listings"] = ann_act
            detail["accepted_comps"] = ann_sold
            detail["user_excluded_active_count"] = excl_act_cnt
            detail["user_excluded_sold_count"] = excl_sold_cnt
            detail["v2_valuation"] = v2_math_sub
            detail["completed_sales_range"] = v2_audit_full.get("completed_sales_range") or v2_math_sub.get("completed_sales_range") or {}
            detail["current_listings_range"] = v2_audit_full.get("current_listings_range") or v2_math_sub.get("current_listings_range") or {}
            detail["recommended_list_prices"] = v2_audit_full.get("recommended_list_prices") or v2_math_sub.get("recommended_list_prices") or {}
            detail["str_pct"] = v2_audit_full.get("str_pct") if v2_audit_full.get("str_pct") is not None else v2_math_sub.get("str_pct")
            detail["liquidity_tier"] = v2_audit_full.get("liquidity_tier") or v2_math_sub.get("liquidity_tier") or ""
            detail["ival_usd"] = v2_audit_full.get("ival_usd") if v2_audit_full.get("ival_usd") is not None else v2_math_sub.get("ival_usd")
            detail["comc_floor"] = v2_audit_full.get("comc_floor")
            detail["comc_ask_ladder"] = v2_audit_full.get("comc_ask_ladder") or []
            detail["vetoed_comps"] = list(v2_audit_full.get("vetoed_comps") or [])
            detail["search_provenance"] = v2_audit_full.get("search_provenance") or {}
            from Core.valuation_engine import build_cross_check_links as _build_xcheck_links
            detail["cross_check_links"] = (
                v2_audit_full.get("cross_check_links")
                or (detail["search_provenance"].get("cross_check_links") if isinstance(detail["search_provenance"], dict) else None)
                or (_build_xcheck_links(rep_rec) if isinstance(rep_rec, dict) else [])
            )
            detail["priced_at_utc"] = str(
                v2_audit_full.get("priced_at_utc")
                or v2_audit_full.get("cached_at")
                or v2_audit_full.get("audit_updated_at")
                or ""
            ).strip()
            if ann_sold:
                merged_comps: list[dict] = []
                seen_fps: set[str] = set()
                for sc in ann_sold:
                    fp = str(sc.get("listing_fingerprint") or "")
                    if fp:
                        seen_fps.add(fp)
                    merged_comps.append({
                        "title": sc.get("title") or "",
                        "price": sc.get("item_price") if sc.get("item_price") is not None else sc.get("price"),
                        "item_price": sc.get("item_price"),
                        "shipping_price": sc.get("shipping_price", 0.0),
                        "total_price": sc.get("total_price"),
                        "date": sc.get("sale_date") or sc.get("date") or "",
                        "sale_date": sc.get("sale_date") or sc.get("date") or "",
                        "grade_bucket": sc.get("grade_bucket") or "Raw",
                        "url": sc.get("url") or "",
                        "source": sc.get("source") or sc.get("venue") or "130point / eBay Sold",
                        "listing_fingerprint": fp,
                        "user_excluded": bool(sc.get("user_excluded")),
                    })
                for lc in detail.get("comps_used") or []:
                    if isinstance(lc, dict) and str(lc.get("listing_fingerprint") or "") not in seen_fps:
                        merged_comps.append(lc)
                detail["comps_used"] = merged_comps

            v2_src_rows = build_v2_valuation_source_rows(rep_rec or summary_d, v2_audit_full)
            detail["v2_source_rows"] = v2_src_rows
            if v2_src_rows:
                existing_ids = {str(s.get("id") or "").strip().lower() for s in enriched_links if isinstance(s, dict)}
                merged_links = list(v2_src_rows) + [
                    s for s in enriched_links
                    if isinstance(s, dict) and str(s.get("id") or "").strip().lower() not in existing_ids
                ]
                detail["source_links"] = merged_links
                detail["comp_sources"] = merged_links
        except Exception:
            detail.setdefault("active_listings", [])
            detail.setdefault("accepted_comps", [])
            detail.setdefault("v2_source_rows", [])
    else:
        detail["active_listings"] = []
        detail["accepted_comps"] = []
        detail["user_excluded_active_count"] = 0
        detail["user_excluded_sold_count"] = 0
        detail["v2_source_rows"] = []
    return detail


def _resolve_values_comps_target_row(inv_df, sku_v: str, card_key_v: str):
    """Resolves `(target_idx, card_dict, target_comp_key, target_card_key)` from `inv_df`."""
    from Core.market_engine import build_comp_key
    from Core.valuation_store import build_values_card_key, build_values_comps_detail

    target_idx = None
    if sku_v:
        matches = inv_df.index[inv_df["SKU"].astype(str).str.strip().str.upper() == sku_v.upper()].tolist()
        if matches:
            target_idx = matches[0]
    if target_idx is None and card_key_v:
        tmp_detail = build_values_comps_detail(card_key_v, inv_df.to_dict(orient="records"))
        top_copies = tmp_detail.get("copies") or []
        if top_copies:
            sku_pick = str(top_copies[0].get("sku") or "").strip()
            matches = inv_df.index[inv_df["SKU"].astype(str).str.strip().str.upper() == sku_pick.upper()].tolist()
            if matches:
                target_idx = matches[0]
    if target_idx is None:
        return None, None, "", ""

    card_dict = inv_df.loc[target_idx].to_dict()
    target_comp_key = build_comp_key(
        card_dict.get("Set", ""),
        card_dict.get("Subset", "Base"),
        card_dict.get("Card Number", ""),
        card_dict.get("Player", ""),
        print_run=card_dict.get("Print Run", ""),
    )
    target_card_key = build_values_card_key(card_dict)
    return target_idx, card_dict, target_comp_key, target_card_key


def _apply_valuation_to_active_siblings(
    inv_df,
    target_idx,
    card_dict: dict,
    val_res: Optional[dict],
    *,
    force_clear_if_uncomped: bool = False,
) -> tuple[bool, int]:
    """
    Propagates `val_res` (or resets to `Uncomped` when `force_clear_if_uncomped=True`
    and no price is present) across all active non-Sold sibling SKUs sharing that card,
    preserving Sold rows and SKU-specific manual/custom overrides.
    """
    from Core.graded_cards import is_card_graded
    from Core.market_engine import build_comp_key
    from Core.valuation_store import build_values_card_key, load_valuation_overrides

    target_comp_key = build_comp_key(
        card_dict.get("Set", ""),
        card_dict.get("Subset", "Base"),
        card_dict.get("Card Number", ""),
        card_dict.get("Player", ""),
        print_run=card_dict.get("Print Run", ""),
    )
    target_card_key = build_values_card_key(card_dict)
    target_pr = str(card_dict.get("Print Run") or "").strip()

    overrides = load_valuation_overrides()
    manual_skus = {str(k).strip().upper() for k in (overrides.get("manual_values") or {}).keys()}
    comp_skus = {str(k).strip().upper() for k in (overrides.get("custom_comps") or {}).keys()}
    overridden_skus = manual_skus | comp_skus

    vr = val_res or {}
    has_any_price = any(
        vr.get(k) is not None
        for k in ("raw_value", "psa_value", "bgs_value", "psa_9_value", "psa_10_value", "bgs_9_5_value")
    )

    for col_ensure in (
        "Raw_Price", "PSA_9_Price", "PSA_10_Price", "BGS_9_5_Price",
        "Est_Graded_PSA", "Est_Graded_BGS", "Rec_Sale_Price", "Valuation_Source",
    ):
        if col_ensure not in inv_df.columns:
            inv_df[col_ensure] = ""

    changed = False
    updated_skus_count = 0

    for row_idx, row_series in inv_df.iterrows():
        row_status = str(row_series.get("Status") or "").strip().lower()
        if row_status == "sold":
            continue
        row_dict = row_series.to_dict()
        row_comp_key = build_comp_key(
            row_dict.get("Set", ""),
            row_dict.get("Subset", "Base"),
            row_dict.get("Card Number", ""),
            row_dict.get("Player", ""),
            print_run=row_dict.get("Print Run", ""),
        )
        row_pr = str(row_dict.get("Print Run") or "").strip()
        is_same_card = (
            row_idx == target_idx
            or row_comp_key == target_comp_key
            or (not target_pr and not row_pr and build_values_card_key(row_dict) == target_card_key)
        )
        if not is_same_card:
            continue

        row_sku_up = str(row_dict.get("SKU") or "").strip().upper()
        if row_idx != target_idx and row_sku_up in overridden_skus:
            continue

        row_changed = False
        if not has_any_price and force_clear_if_uncomped:
            if row_sku_up in overridden_skus:
                continue
            for col_clr in (
                "Raw_Price", "PSA_9_Price", "PSA_10_Price", "BGS_9_5_Price",
                "Est_Graded_PSA", "Est_Graded_BGS", "Rec_Sale_Price",
            ):
                inv_df.at[row_idx, col_clr] = ""
            inv_df.at[row_idx, "Valuation_Source"] = "Uncomped"
            row_changed = True
        else:
            if vr.get("raw_value") is not None:
                raw_str = f"{float(vr['raw_value']):.2f}"
                inv_df.at[row_idx, "Raw_Price"] = raw_str
                if not is_card_graded(row_dict) and row_sku_up not in overridden_skus:
                    inv_df.at[row_idx, "Rec_Sale_Price"] = raw_str
                row_changed = True
            if vr.get("psa_9_value") is not None:
                inv_df.at[row_idx, "PSA_9_Price"] = f"{float(vr['psa_9_value']):.2f}"
                row_changed = True
            if vr.get("psa_10_value") is not None:
                inv_df.at[row_idx, "PSA_10_Price"] = f"{float(vr['psa_10_value']):.2f}"
                row_changed = True
            if vr.get("bgs_9_5_value") is not None:
                inv_df.at[row_idx, "BGS_9_5_Price"] = f"{float(vr['bgs_9_5_value']):.2f}"
                row_changed = True
            if vr.get("psa_value") is not None:
                inv_df.at[row_idx, "Est_Graded_PSA"] = f"{float(vr['psa_value']):.2f}"
                row_changed = True
            if vr.get("bgs_value") is not None:
                inv_df.at[row_idx, "Est_Graded_BGS"] = f"{float(vr['bgs_value']):.2f}"
                row_changed = True
            if vr.get("source"):
                existing_raw = str(row_dict.get("Raw_Price") or "").strip()
                existing_psa = str(row_dict.get("Est_Graded_PSA") or "").strip()
                if has_any_price or (not existing_raw and not existing_psa):
                    inv_df.at[row_idx, "Valuation_Source"] = str(vr["source"])
                    row_changed = True

        if row_changed:
            changed = True
            updated_skus_count += 1

    return changed, updated_skus_count


def _remove_market_comp_cache_entry(comp_key: str) -> bool:
    """Removes a `Comp_Key` row from `Market_Comps.csv` safely."""
    import pandas as pd
    import Core.market_engine as _me

    if not comp_key:
        return False
    cache_path = _me.MARKET_COMPS_CACHE_FILE
    if not cache_path.exists():
        return False
    try:
        df = pd.read_csv(cache_path, dtype=str, keep_default_na=False)
        if df.empty or "Comp_Key" not in df.columns:
            return False
        mask = df["Comp_Key"].astype(str).str.strip() != str(comp_key).strip()
        if int((~mask).sum()) == 0:
            return False
        _me.save_market_comps_cache(df[mask])
        return True
    except Exception:
        return False


def _upsert_market_comp_cache_entry(comp_row: dict) -> None:
    """Atomically upserts a single comp row into `Market_Comps.csv`."""
    import pandas as pd
    import Core.market_engine as _me

    ck = str((comp_row or {}).get("Comp_Key") or "").strip()
    if not ck:
        return
    clean_row = {col: str(comp_row.get(col, "") or "") for col in _me.MARKET_COMPS_COLUMNS}
    try:
        cache_path = _me.MARKET_COMPS_CACHE_FILE
        if cache_path.exists():
            df = pd.read_csv(cache_path, dtype=str, keep_default_na=False)
        else:
            df = pd.DataFrame(columns=_me.MARKET_COMPS_COLUMNS)
        if not df.empty and "Comp_Key" in df.columns:
            df = df[df["Comp_Key"].astype(str).str.strip() != ck]
        new_df = pd.concat([df, pd.DataFrame([clean_row])], ignore_index=True)
        _me.save_market_comps_cache(new_df)
    except Exception:
        pass


def _get_cached_directory_records() -> list[dict]:
    """mtime-validated in-memory cache for TCDB_Set_Directory.csv enriched with live SID-first Tracked/Cart status."""
    try:
        from Core.config import normalize_brand_name
        from Core.release_date_sync import load_release_dates_store, lookup_cached_release_date
        from Core.scraper_engine import (
            format_release_date_display,
            is_pre_release_set,
            load_set_cart,
            load_tcdb_master_directory,
            load_tracked_sets_meta,
            normalize_release_date,
        )
        from Core.tcdb_directory import canonical_tcdb_sid, enrich_directory_rows_with_status

        def _enrich_dir_rows(raw_rows: list[dict]) -> list[dict]:
            rel_store = load_release_dates_store()
            enriched = []
            for idx, row in enumerate(raw_rows):
                if idx and (idx % 2000 == 0):
                    time.sleep(0)
                r = dict(row)
                canon_sid = canonical_tcdb_sid(sid=r.get("SID"), url=r.get("TCDB_URL"))
                if canon_sid:
                    r["SID"] = canon_sid
                rel_iso = normalize_release_date(str(r.get("Release_Date") or ""))
                rel_unrel = str(r.get("Release_Status") or "").strip().lower() == "pre-release"
                if not rel_iso:
                    cached_rel = lookup_cached_release_date(
                        sid=str(r.get("SID") or ""),
                        set_name=str(r.get("Set_Name") or ""),
                        tcdb_url=str(r.get("TCDB_URL") or ""),
                        store=rel_store,
                    )
                    if cached_rel.get("release_date"):
                        rel_iso = cached_rel["release_date"]
                    if not rel_unrel and str(cached_rel.get("release_status") or "").lower() == "pre-release":
                        rel_unrel = True
                rel_disp = format_release_date_display(rel_iso)
                rel_status = "Pre-Release" if is_pre_release_set(rel_iso, is_unreleased_flag=rel_unrel) else ""
                r["Release_Date"] = rel_iso
                r["Release_Date_Display"] = rel_disp
                r["Release_Status"] = rel_status
                r["release_date"] = rel_iso
                r["release_date_display"] = rel_disp
                r["Manufacturer"] = normalize_brand_name(
                    str(r.get("Set_Name") or ""),
                    url=str(r.get("TCDB_URL") or ""),
                    existing_mfg=str(r.get("Manufacturer") or ""),
                    category=str(r.get("Category") or ""),
                )
                enriched.append(r)
            try:
                tracked_meta = load_tracked_sets_meta(prioritize=False)
            except Exception:
                tracked_meta = {}
            try:
                cart_rows = load_set_cart()
            except Exception:
                cart_rows = []
            return enrich_directory_rows_with_status(
                enriched,
                tracked_rows=tracked_meta,
                cart_rows=cart_rows,
            )

        import Core.config as _cfg_d

        def _safe_mtime_ns(p_obj) -> int:
            try:
                p_c = Path(p_obj)
                return int(p_c.stat().st_mtime_ns) if p_c.is_file() else 0
            except Exception:
                return 0

        def _compute_dir_enriched_sig() -> tuple:
            mt_dir = _safe_mtime_ns(MASTER_DIRECTORY_CSV_FILE)
            mt_ov = 0
            if getattr(_cfg_d, "is_dev_sandbox_overlay", lambda: False)():
                mt_ov = _safe_mtime_ns(_cfg_d.get_sandbox_directory_overlay_path())
            base_data_dir = Path(getattr(_cfg_d, "DATA_DIR", Path(_cfg_d.BASE_DIR) / "Data"))
            rel_p = getattr(_cfg_d, "RELEASE_DATES_FILE", base_data_dir / "release_dates_cache.json")
            trk_p = getattr(_cfg_d, "TRACKED_SETS_JSON_FILE", base_data_dir / "tracked_sets.json")
            ref_gen_mt = 0
            try:
                from Core.review_api_helpers import get_reference_cache_generation_path

                ref_gen_mt = _safe_mtime_ns(get_reference_cache_generation_path())
            except Exception:
                ref_gen_mt = 0
            return (
                mt_dir,
                mt_ov,
                _safe_mtime_ns(rel_p),
                _safe_mtime_ns(trk_p),
                _safe_mtime_ns(SET_CART_JSON_FILE),
                ref_gen_mt,
            )

        sig_enriched = _compute_dir_enriched_sig()
        with _MEM_CACHE_LOCK:
            if (
                MASTER_DIRECTORY_CSV_FILE.exists()
                and _DIR_ENRICHED_CACHE.get("sig") == sig_enriched
                and _DIR_ENRICHED_CACHE.get("rows")
            ):
                return list(_DIR_ENRICHED_CACHE["rows"])

        with _DIR_LOAD_LOCK:
            sig_enriched = _compute_dir_enriched_sig()
            with _MEM_CACHE_LOCK:
                if (
                    MASTER_DIRECTORY_CSV_FILE.exists()
                    and _DIR_ENRICHED_CACHE.get("sig") == sig_enriched
                    and _DIR_ENRICHED_CACHE.get("rows")
                ):
                    return list(_DIR_ENRICHED_CACHE["rows"])
                sig_dir = (sig_enriched[0], sig_enriched[1])
                raw_rows = (
                    list(_DIR_MEM_CACHE["rows"])
                    if (MASTER_DIRECTORY_CSV_FILE.exists() and _DIR_MEM_CACHE["mtime"] == sig_dir and _DIR_MEM_CACHE["rows"])
                    else None
                )

            if raw_rows is None:
                df_dir = load_tcdb_master_directory()
                raw_rows = df_dir.to_dict(orient="records")

            enriched_rows = _enrich_dir_rows(raw_rows)
            with _MEM_CACHE_LOCK:
                if MASTER_DIRECTORY_CSV_FILE.exists():
                    _DIR_MEM_CACHE["rows"] = raw_rows
                    _DIR_MEM_CACHE["mtime"] = sig_dir
                    _DIR_ENRICHED_CACHE["sig"] = sig_enriched
                    _DIR_ENRICHED_CACHE["rows"] = enriched_rows
            return list(enriched_rows)
    except Exception:
        return []


_CACHE_PREWARM_LOCK = threading.RLock()
_CACHE_PREWARM_STATE: dict[str, Any] = {
    "status": "idle",
    "done": False,
    "percent": 0,
    "elapsed_s": 0.0,
    "summary": "",
    "steps": {
        "inventory": {"status": "pending", "count": 0},
        "directory": {"status": "pending", "count": 0},
        "checklist": {"status": "pending", "count": 0},
    },
}


def _get_cache_prewarm_status() -> dict[str, Any]:
    with _CACHE_PREWARM_LOCK:
        st = str(_CACHE_PREWARM_STATE.get("status") or "idle")
        pct = int(_CACHE_PREWARM_STATE.get("percent") or 0)
        done_flag = bool(_CACHE_PREWARM_STATE.get("done") or st == "ready" or pct >= 100)
        return {
            "ok": True,
            "status": st,
            "done": done_flag,
            "percent": 100 if done_flag else pct,
            "elapsed_s": float(_CACHE_PREWARM_STATE.get("elapsed_s") or 0.0),
            "summary": str(_CACHE_PREWARM_STATE.get("summary") or ""),
            "steps": {
                k: dict(v) for k, v in (_CACHE_PREWARM_STATE.get("steps") or {}).items()
            },
        }


def _start_background_cache_prewarm():
    """
    Pre-warms Master_Checklist.csv, TCDB_Set_Directory.csv, Inventory.csv, and Rate Learner
    telemetry into mtime-checked RAM caches in a non-blocking daemon thread at startup so the
    desktop window opens immediately while first-click UI queries become instantaneous.
    """
    import threading

    with _CACHE_PREWARM_LOCK:
        _CACHE_PREWARM_STATE["status"] = "warming"
        _CACHE_PREWARM_STATE["done"] = False
        _CACHE_PREWARM_STATE["percent"] = 10
        _CACHE_PREWARM_STATE["elapsed_s"] = 0.0
        _CACHE_PREWARM_STATE["summary"] = "Pre-warming Inventory, Set Directory & Master Checklist..."
        _CACHE_PREWARM_STATE["steps"] = {
            "inventory": {"status": "running", "count": 0},
            "directory": {"status": "pending", "count": 0},
            "checklist": {"status": "pending", "count": 0},
        }

    def _prewarm_worker():
        t0 = time.time()
        parts: list[str] = []
        bg_rid = ""
        finish_background_task = None
        try:
            try:
                from Core.maintenance_scheduler import register_background_task, update_background_task, finish_background_task as _fin_bg

                finish_background_task = _fin_bg
                bg_rid = register_background_task(
                    task_id="cache_prewarm",
                    job_type="cache_prewarm",
                    title="Startup Cache Pre-Warm",
                    icon="🧠",
                    trigger="background",
                    detail="Pre-warming Inventory, Set Directory & Master Checklist into RAM...",
                )
                update_background_task(bg_rid, current=0, total=3, percent=10)
            except Exception:
                bg_rid = ""

            try:
                inv_rows = _get_cached_inventory_records()
                parts.append(f"Inventory ({len(inv_rows):,} SKUs)")
                with _CACHE_PREWARM_LOCK:
                    _CACHE_PREWARM_STATE["percent"] = 35
                    _CACHE_PREWARM_STATE["steps"]["inventory"] = {"status": "ready", "count": len(inv_rows)}
                    _CACHE_PREWARM_STATE["steps"]["directory"] = {"status": "running", "count": 0}
                if bg_rid:
                    try:
                        update_background_task(bg_rid, current=1, total=3, percent=35, detail=f"Loaded Inventory ({len(inv_rows):,} SKUs)")
                    except Exception:
                        pass
            except Exception:
                with _CACHE_PREWARM_LOCK:
                    _CACHE_PREWARM_STATE["percent"] = 35
                    _CACHE_PREWARM_STATE["steps"]["inventory"] = {"status": "error", "count": 0}
                    _CACHE_PREWARM_STATE["steps"]["directory"] = {"status": "running", "count": 0}

            # Brief GIL yield so initial boot HTTP requests return promptly
            time.sleep(0.05)

            try:
                dir_rows = _get_cached_directory_records()
                parts.append(f"Set Directory ({len(dir_rows):,} sets)")
                with _CACHE_PREWARM_LOCK:
                    _CACHE_PREWARM_STATE["percent"] = 65
                    _CACHE_PREWARM_STATE["steps"]["directory"] = {"status": "ready", "count": len(dir_rows)}
                    _CACHE_PREWARM_STATE["steps"]["checklist"] = {"status": "running", "count": 0}
                if bg_rid:
                    try:
                        update_background_task(bg_rid, current=2, total=3, percent=65, detail=f"Loaded Set Directory ({len(dir_rows):,} sets)")
                    except Exception:
                        pass
            except Exception:
                with _CACHE_PREWARM_LOCK:
                    _CACHE_PREWARM_STATE["percent"] = 65
                    _CACHE_PREWARM_STATE["steps"]["directory"] = {"status": "error", "count": 0}
                    _CACHE_PREWARM_STATE["steps"]["checklist"] = {"status": "running", "count": 0}

            time.sleep(0.05)

            try:
                chk_df = _get_cached_checklist_df("")
                parts.append(f"Master Checklist ({len(chk_df):,} rows)")
                with _CACHE_PREWARM_LOCK:
                    _CACHE_PREWARM_STATE["percent"] = 95
                    _CACHE_PREWARM_STATE["steps"]["checklist"] = {"status": "ready", "count": len(chk_df)}
            except Exception:
                with _CACHE_PREWARM_LOCK:
                    _CACHE_PREWARM_STATE["percent"] = 95
                    _CACHE_PREWARM_STATE["steps"]["checklist"] = {"status": "error", "count": 0}

            try:
                from Core.rate_learner import get_rate_learner
                get_rate_learner().get_dashboard_summary()
            except Exception:
                pass
            try:
                from Core.compute_backend import trigger_background_hardware_probe
                trigger_background_hardware_probe(force=False)
            except Exception:
                pass
        finally:
            elapsed = round(time.time() - t0, 2)
            summary = f"Pre-warmed RAM caches in {elapsed:.2f}s: " + (", ".join(parts) if parts else "completed")
            with _CACHE_PREWARM_LOCK:
                steps_map = _CACHE_PREWARM_STATE.get("steps") or {}
                for step_k in ("inventory", "directory", "checklist"):
                    step_v = steps_map.get(step_k)
                    if isinstance(step_v, dict) and step_v.get("status") in ("running", "pending"):
                        step_v["status"] = "error"
                _CACHE_PREWARM_STATE["status"] = "ready"
                _CACHE_PREWARM_STATE["done"] = True
                _CACHE_PREWARM_STATE["percent"] = 100
                _CACHE_PREWARM_STATE["elapsed_s"] = elapsed
                _CACHE_PREWARM_STATE["summary"] = summary
            try:
                _bump_revision("status")
            except Exception:
                pass
            if bg_rid and finish_background_task is not None:
                try:
                    finish_background_task(bg_rid, status="COMPLETED", detail=summary)
                except Exception:
                    pass
            try:
                print(f"  [PRELOAD] {summary}", flush=True)
            except Exception:
                pass
            try:
                _log_ui_action_to_file("System", "Startup Cache Pre-Warm", summary)
                _log_master_safe("PREWARM", summary)
            except Exception:
                pass

    threading.Thread(target=_prewarm_worker, name="tabulas-cache-prewarm", daemon=True).start()


def _start_background_proxy_bootstrap():
    """
    Non-blocking startup hook that validates/launches configured localhost `wireproxy`
    instances and auto-attaches the healthiest non-quarantined proxy profile at Hub boot.
    """
    def _proxy_worker():
        try:
            from Core.scraper_engine import initialize_configured_proxy
            pool = (load_scraper_settings() or {}).get("scraper_proxy_pool") or []
            if not pool:
                return
            print(f"  [PROXY] Bootstrapping {len(pool)} configured proxy profile(s)...", flush=True)
            res = initialize_configured_proxy(pool, launch_local=True, reason="hub boot auto-init")
            for item in res.get("results") or []:
                hp = str(item.get("proxy") or "").replace("http://", "").replace("https://", "")
                if item.get("ok"):
                    q_tag = " [QUARANTINED]" if item.get("quarantined") else ""
                    print(
                        f"  [PROXY OK]{q_tag} {hp} -> ip={item.get('ip')} "
                        f"(loc={item.get('loc') or '?'}, colo={item.get('colo') or '?'})",
                        flush=True,
                    )
                else:
                    print(f"  [PROXY DOWN] {hp} -> {item.get('error') or 'unreachable'}", flush=True)
            if res.get("attached") and res.get("profile"):
                print(f"  [PROXY ATTACHED] {res['profile'].get('display')}", flush=True)
            elif res.get("all_quarantined"):
                print(
                    f"  [PROXY QUARANTINED] All profiles quarantined (cooldown: {res.get('cooldown_eta_str')})",
                    flush=True,
                )
        except Exception as e:
            print(f"  [PROXY WARN] Startup proxy check failed: {e}", flush=True)

    threading.Thread(target=_proxy_worker, name="tabulas-proxy-bootstrap", daemon=True).start()


def _expand_sku_tokens(raw_skus: list[str]) -> list[str]:
    """Expands SKU tokens, offline POS QR v4 payloads, and ranges preserving zero-padding."""
    from Core.label_engine import parse_pos_qr_payload

    out: list[str] = []
    seen: set[str] = set()
    for raw_tok in raw_skus or []:
        # Split on commas/semicolons/newlines FIRST so spaces inside a POS QR v4 payload stay intact
        for chunk in re.split(r"[,;\r\n]+", str(raw_tok or "").strip()):
            c_s = chunk.strip()
            if not c_s:
                continue
            qr_parsed = parse_pos_qr_payload(c_s)
            if qr_parsed.get("is_pos_qr"):
                q_sku = str(qr_parsed.get("sku") or "").strip()
                if q_sku and q_sku not in seen:
                    seen.add(q_sku)
                    out.append(q_sku)
                continue
            for tok in re.split(r"\s+", c_s):
                t_c = tok.strip()
                if not t_c:
                    continue
                qr_tok = parse_pos_qr_payload(t_c)
                if qr_tok.get("is_pos_qr"):
                    t_c = str(qr_tok.get("sku") or "").strip()
                    if t_c and t_c not in seen:
                        seen.add(t_c)
                        out.append(t_c)
                    continue
                if "-" in t_c:
                    p1, p2 = t_c.split("-", 1)
                    p1_s, p2_s = p1.strip(), p2.strip()
                    if p1_s.isdigit() and p2_s.isdigit():
                        s_i, e_i = int(p1_s), int(p2_s)
                        lo, hi = min(s_i, e_i), min(max(s_i, e_i), min(s_i, e_i) + 5000)
                        has_pad = p1_s.startswith("0") or p2_s.startswith("0") or hi >= 1000000
                        pad_w = max(len(p1_s), len(p2_s), 7 if hi >= 1000000 else 0) if has_pad else 0
                        for n_i in range(lo, hi + 1):
                            sku_s = f"{n_i:0{pad_w}d}" if pad_w > 0 else str(n_i)
                            if sku_s not in seen:
                                seen.add(sku_s)
                                out.append(sku_s)
                        continue
                if t_c.isdigit():
                    n_i = int(t_c)
                    if t_c.startswith("0"):
                        t_c = t_c.zfill(max(len(t_c), 7 if n_i >= 1000000 else len(t_c)))
                    elif n_i >= 1000000:
                        t_c = f"{n_i:07d}"
                    else:
                        t_c = str(n_i)
                if t_c not in seen:
                    seen.add(t_c)
                    out.append(t_c)
    return out


_CANON_SET_LOOKUP_CACHE: dict[str, Any] = {"sig": None, "lookup": None}


def _get_cached_canonical_set_name_lookup(set_checklists_dir: Path, directory_csv: Path) -> Any:
    from Core.checklist_cleaner import build_canonical_set_name_lookup

    try:
        sc_mt = int(set_checklists_dir.stat().st_mtime_ns) if set_checklists_dir.exists() else 0
    except OSError:
        sc_mt = 0
    try:
        dir_mt = int(directory_csv.stat().st_mtime_ns) if directory_csv.is_file() else 0
    except OSError:
        dir_mt = 0
    sig = (str(set_checklists_dir), sc_mt, str(directory_csv), dir_mt)
    with _MEM_CACHE_LOCK:
        if _CANON_SET_LOOKUP_CACHE.get("sig") == sig and _CANON_SET_LOOKUP_CACHE.get("lookup") is not None:
            return _CANON_SET_LOOKUP_CACHE["lookup"]
    built = build_canonical_set_name_lookup(
        set_checklists_dir=set_checklists_dir,
        directory_csv=directory_csv,
    )
    with _MEM_CACHE_LOCK:
        _CANON_SET_LOOKUP_CACHE["sig"] = sig
        _CANON_SET_LOOKUP_CACHE["lookup"] = built
    return built


def _get_cached_checklist_df_and_mtime(set_name: str = "") -> tuple[Any, Optional[int]]:
    """Returns `(df, mtime_ns)` from the mtime-validated checklist cache."""
    import pandas as pd
    from Core.checklist_cleaner import build_canonical_set_name_lookup, normalize_set_name_casing
    from Core.config import CHECKLIST_COLUMNS, CHECKLIST_PATH, MASTER_DIRECTORY_CSV_FILE, SET_CHECKLISTS_DIR, sanitize_filename_part
    from Core.database import normalize_set_name

    # Fast path for warm per-set CSV cache hit (avoids scanning Set_Checklists/ dir on every lookup)
    if set_name:
        norm_fast = normalize_set_name(set_name)
        if norm_fast:
            try:
                fast_csv = SET_CHECKLISTS_DIR / f"{sanitize_filename_part(norm_fast)}.csv"
                if fast_csv.is_file():
                    fast_mt = int(fast_csv.stat().st_mtime_ns)
                    fast_key = str(fast_csv)
                    with _MEM_CACHE_LOCK:
                        fast_hit = _CHK_SET_CACHE.get(fast_key)
                        if fast_hit is not None and fast_hit[0] == fast_mt:
                            _CHK_SET_CACHE.move_to_end(fast_key)
                            return fast_hit[1], fast_mt
            except OSError:
                pass

    if not set_name and CHECKLIST_PATH.exists():
        import Core.config as _cfg_fast
        ov_p_fast = None
        ov_mt_fast = 0
        if getattr(_cfg_fast, "is_dev_sandbox_overlay", lambda: False)():
            ov_p_fast = _cfg_fast.get_sandbox_checklist_overlay_path()
            if ov_p_fast.is_file():
                try:
                    ov_mt_fast = int(ov_p_fast.stat().st_mtime_ns)
                except OSError:
                    ov_mt_fast = 0
        mt_fast = (int(CHECKLIST_PATH.stat().st_mtime_ns), ov_mt_fast)
        with _MEM_CACHE_LOCK:
            if (
                _CHK_MASTER_CACHE["df"] is not None
                and _CHK_MASTER_CACHE["mtime"] == mt_fast
                and _CHK_MASTER_CACHE.get("path") == str(CHECKLIST_PATH)
            ):
                return _CHK_MASTER_CACHE["df"], mt_fast

    canon_lkp = _get_cached_canonical_set_name_lookup(SET_CHECKLISTS_DIR, MASTER_DIRECTORY_CSV_FILE)
    set_name = normalize_set_name_casing(normalize_set_name(set_name), canonical_lookup=canon_lkp)

    def _ensure_cols(df_in):
        for col in CHECKLIST_COLUMNS:
            if col not in df_in.columns:
                df_in[col] = ""
        if not df_in.empty and "Set" in df_in.columns:
            uniq_raw = df_in["Set"].unique().tolist()
            val_map = {
                raw_v: normalize_set_name_casing(normalize_set_name(raw_v), canonical_lookup=canon_lkp)
                for raw_v in uniq_raw
            }
            df_in["Set"] = df_in["Set"].map(val_map)
        return df_in

    import Core.config as _cfg_chk
    import Core.database as _db

    set_chk_dirs = (
        _cfg_chk.get_set_checklists_read_dirs()
        if hasattr(_cfg_chk, "get_set_checklists_read_dirs") and Path(SET_CHECKLISTS_DIR) == Path(getattr(_cfg_chk, "SET_CHECKLISTS_DIR", SET_CHECKLISTS_DIR))
        else [SET_CHECKLISTS_DIR]
    )

    if set_name:
        cand_csv = SET_CHECKLISTS_DIR / f"{sanitize_filename_part(set_name)}.csv"
        target_low = sanitize_filename_part(set_name).lower()
        for sc_dir in set_chk_dirs:
            if not sc_dir.exists():
                continue
            direct_cand = sc_dir / f"{sanitize_filename_part(set_name)}.csv"
            if direct_cand.exists():
                cand_csv = direct_cand
                break
            fuzzy_cand = next((p for p in sc_dir.glob("*.csv") if p.stem.lower() == target_low), None)
            if fuzzy_cand is not None and fuzzy_cand.exists():
                cand_csv = fuzzy_cand
                break
        if cand_csv.exists():
            st = cand_csv.stat()
            mt_ns = int(st.st_mtime_ns)
            key = str(cand_csv)
            with _MEM_CACHE_LOCK:
                cached = _CHK_SET_CACHE.get(key)
                if cached is not None and cached[0] == mt_ns:
                    _CHK_SET_CACHE.move_to_end(key)
                    return cached[1], mt_ns
            with _SET_CHECKLIST_LOAD_LOCK:
                with _MEM_CACHE_LOCK:
                    cached = _CHK_SET_CACHE.get(key)
                    if cached is not None and cached[0] == mt_ns:
                        _CHK_SET_CACHE.move_to_end(key)
                        return cached[1], mt_ns
                df_s = _ensure_cols(pd.read_csv(cand_csv, dtype=str, keep_default_na=False))
                with _MEM_CACHE_LOCK:
                    _CHK_SET_CACHE[key] = (mt_ns, df_s)
                    _CHK_SET_CACHE.move_to_end(key)
                    while len(_CHK_SET_CACHE) > 24:
                        _CHK_SET_CACHE.popitem(last=False)
                return df_s, mt_ns

    if not CHECKLIST_PATH.exists():
        return pd.DataFrame(columns=CHECKLIST_COLUMNS), None

    ov_p = None
    ov_mt_ns = 0
    if getattr(_cfg_chk, "is_dev_sandbox_overlay", lambda: False)():
        ov_p = _cfg_chk.get_sandbox_checklist_overlay_path()
        if ov_p.is_file():
            try:
                ov_mt_ns = int(ov_p.stat().st_mtime_ns)
            except OSError:
                ov_mt_ns = 0
    mt_master_ns = (int(CHECKLIST_PATH.stat().st_mtime_ns), ov_mt_ns)
    with _MEM_CACHE_LOCK:
        need_master = (
            _CHK_MASTER_CACHE["df"] is None
            or _CHK_MASTER_CACHE["mtime"] != mt_master_ns
            or _CHK_MASTER_CACHE.get("path") != str(CHECKLIST_PATH)
        )
    if need_master:
        with _db._CHECKLIST_LOAD_LOCK:
            with _MEM_CACHE_LOCK:
                need_master = (
                    _CHK_MASTER_CACHE["df"] is None
                    or _CHK_MASTER_CACHE["mtime"] != mt_master_ns
                    or _CHK_MASTER_CACHE.get("path") != str(CHECKLIST_PATH)
                )
            if need_master:
                df_m = _ensure_cols(pd.read_csv(CHECKLIST_PATH, dtype=str, keep_default_na=False))
                time.sleep(0)
                if ov_p is not None and ov_p.is_file() and ov_p.stat().st_size > 0:
                    try:
                        ov_df = _ensure_cols(pd.read_csv(ov_p, dtype=str, keep_default_na=False))
                        if not ov_df.empty:
                            ov_sets = {str(s).strip().casefold() for s in ov_df["Set"].dropna().tolist() if str(s).strip()}
                            if ov_sets:
                                df_m = df_m[~df_m["Set"].astype(str).str.strip().str.casefold().isin(ov_sets)]
                            df_m = pd.concat([df_m, ov_df], ignore_index=True)
                    except Exception:
                        pass
                k_sets_cf: dict[str, str] = {}
                for raw_s in df_m["Set"].dropna().unique().tolist():
                    s_clean = normalize_set_name_casing(str(raw_s), canonical_lookup=canon_lkp)
                    if s_clean:
                        k_sets_cf.setdefault(s_clean.strip().casefold(), s_clean)
                k_sets = sorted(k_sets_cf.values(), key=lambda x: x.casefold())
                k_yrs = set()
                for s_v in k_sets:
                    m_yr = re.search(r"\b((?:19|20)\d{2}(?:-\d{2})?)\b", str(s_v))
                    if m_yr:
                        k_yrs.add(m_yr.group(1))
                with _MEM_CACHE_LOCK:
                    for old_sk in [k for k in _CHK_SET_CACHE if str(k).startswith("__master_slice__::")]:
                        _CHK_SET_CACHE.pop(old_sk, None)
                    _CHK_MASTER_CACHE["df"] = df_m
                    _CHK_MASTER_CACHE["known_sets"] = k_sets
                    _CHK_MASTER_CACHE["known_years"] = sorted(list(k_yrs), reverse=True)
                    _CHK_MASTER_CACHE["mtime"] = mt_master_ns
                    _CHK_MASTER_CACHE["path"] = str(CHECKLIST_PATH)

    with _MEM_CACHE_LOCK:
        master_df = _CHK_MASTER_CACHE["df"]
        if set_name:
            slice_key = f"__master_slice__::{set_name.strip().casefold()}"
            cached_slice = _CHK_SET_CACHE.get(slice_key)
            if cached_slice is not None and cached_slice[0] == mt_master_ns:
                _CHK_SET_CACHE.move_to_end(slice_key)
                return cached_slice[1], mt_master_ns
            df_slice = master_df[master_df["Set"].astype(str).str.strip().str.casefold() == set_name.strip().casefold()].copy()
            _CHK_SET_CACHE[slice_key] = (mt_master_ns, df_slice)
            _CHK_SET_CACHE.move_to_end(slice_key)
            while len(_CHK_SET_CACHE) > 24:
                _CHK_SET_CACHE.popitem(last=False)
            return df_slice, mt_master_ns
        return master_df, mt_master_ns


def _get_cached_checklist_df(set_name: str = ""):
    """
    Fast mtime-keyed checklist loader:
      - If `set_name` is provided and `Checklists/Set_Checklists/<Set>.csv` exists, reads & caches
        that single set CSV directly (50x+ faster than scanning the full 76MB Master_Checklist.csv).
      - Otherwise returns the cached Master_Checklist.csv DataFrame, reloading only when file mtime changes.
    """
    df_res, _ = _get_cached_checklist_df_and_mtime(set_name)
    return df_res


def consolidate_single_react_app_file():
    app_jsx = APP_DIR / "App.jsx"
    app_tsx = APP_DIR / "app.tsx"
    if app_tsx.exists():
        try:
            if not app_jsx.exists() or app_tsx.stat().st_size > app_jsx.stat().st_size:
                shutil.copy2(app_tsx, app_jsx)
            backup_dir = APP_DIR / "Core" / ".verified_backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(app_tsx, backup_dir / "app.tsx.bak")
            app_tsx.unlink()
        except Exception:
            pass


_PREFLIGHT_WIDTH = 84
_STARTUP_LOG_LOCK = threading.Lock()
_STARTUP_LOGGING_CONFIGURED = False


def clear_terminal_if_tty() -> bool:
    """Clears the launch console on interactive TTYs (never under pytest or TABULAS_NO_CLEAR=1)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    if str(os.environ.get("TABULAS_NO_CLEAR") or "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    try:
        if not sys.stdout or not sys.stdout.isatty():
            return False
        sys.stdout.flush()
        if os.name == "nt":
            os.system("cls")
        else:
            sys.stdout.write("\033[2J\033[H")
            sys.stdout.flush()
        return True
    except Exception:
        return False


def setup_startup_logging(log_path: Path | None = None) -> Path:
    """
    Redirects Python warnings and noisy third-party startup logs into `Logs/startup.log`
    so the launch terminal only displays the clean pre-flight table and server banner.
    """
    global _STARTUP_LOGGING_CONFIGURED
    import Core.config as _cfg_s

    target = Path(log_path) if log_path is not None else (Path(getattr(_cfg_s, "LOGS_ROOT_DIR", DAILY_LOGS_ROOT)) / "startup.log")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if target.is_file() and target.stat().st_size > 2 * 1024 * 1024:
            tail_txt = target.read_text(encoding="utf-8", errors="replace")[-262144:]
            target.write_text(tail_txt, encoding="utf-8")
    except Exception:
        pass
    try:
        with _STARTUP_LOG_LOCK:
            with open(target, "a", encoding="utf-8") as fh:
                fh.write(f"\n=== Tabulas Hub Startup {_dt_datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (pid={os.getpid()}) ===\n")
    except Exception:
        pass

    def _startup_showwarning(message, category, filename, lineno, file=None, line=None):
        try:
            formatted = warnings.formatwarning(message, category, filename, lineno, line=line)
            with _STARTUP_LOG_LOCK:
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write(f"[{_dt_datetime.now().strftime('%H:%M:%S')}] {formatted.rstrip()}\n")
        except Exception:
            pass

    warnings.showwarning = _startup_showwarning
    warnings.simplefilter("default")

    if not _STARTUP_LOGGING_CONFIGURED:
        _STARTUP_LOGGING_CONFIGURED = True
        try:
            root_logger = logging.getLogger()
            fh = logging.FileHandler(target, encoding="utf-8")
            fh.setLevel(logging.INFO)
            fh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
            for h in list(root_logger.handlers):
                if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler):
                    h.setLevel(logging.ERROR)
            root_logger.addHandler(fh)
            for noisy in ("urllib3", "requests", "PIL", "onnxruntime", "matplotlib", "werkzeug", "numba", "asyncio", "huggingface_hub"):
                logging.getLogger(noisy).setLevel(logging.WARNING)
        except Exception:
            pass
    return target


def _truncate_cell(text: str, width: int, *, left_elide: bool = False) -> str:
    s = str(text or "")
    if len(s) <= width:
        return s
    if width <= 3:
        return s[:width]
    if left_elide:
        return "..." + s[-(width - 3):]
    return s[: width - 3] + "..."


def format_preflight_table(
    rows: list[tuple[str, str, str]],
    *,
    title: str = "",
    width: int = _PREFLIGHT_WIDTH,
) -> list[str]:
    """Formats a fixed-width pre-flight table where every line stays within `width` characters."""
    w = max(60, int(width))
    c1, c2 = 24, 6
    c3 = w - c1 - c2 - 6  # " | " x 2 == 6
    sep = "=" * w
    rule = f"{'-' * c1}-+-{'-' * c2}-+-{'-' * c3}"
    lines: list[str] = [sep]
    if title:
        lines.append(_truncate_cell(title, w))
        lines.append(sep)
    lines.append(f"{'Check':<{c1}} | {'Status':<{c2}} | {'Detail':<{c3}}")
    lines.append(rule)
    for label, status, detail in rows:
        l_s = _truncate_cell(label, c1)
        st_s = _truncate_cell(status, c2)
        d_s = _truncate_cell(detail, c3, left_elide=True)
        lines.append(f"{l_s:<{c1}} | {st_s:<{c2}} | {d_s:<{c3}}")
    lines.append(sep)
    return lines


def run_health_check() -> bool:
    mode_tag = "SANDBOX" if _sandbox_active_safe() else "PROD"
    if not HUB_DIR.exists():
        for ln in format_preflight_table(
            [("Hub Directory", "ERR", f"Not found: {HUB_DIR}")],
            title=f"TABULAS CARD HUB PRE-FLIGHT CHECK ({HUB_DIR}) [{mode_tag}]",
        ):
            print(ln)
        return False
    consolidate_single_react_app_file()

    if _sandbox_active_safe():
        try:
            import Core.config as _cfg_sb

            if not _cfg_sb.is_sandbox_seeded():
                _cfg_sb.seed_sandbox_data()
        except Exception:
            pass

    rows: list[tuple[str, str, str]] = []
    # Automatically run updater.py on startup to apply any new packages in .\Updates
    try:
        import updater
        upd_res = updater.check_and_apply_pending_updates(auto_apply=True)
        rows.append(("Auto-Updater", "OK", str(upd_res.get("message") or "Checked")))
    except Exception as e:
        rows.append(("Auto-Updater", "WARN", f"Skipped: {e}"))
    try:
        import cli
        maint_res = cli.run_startup_maintenance()
        rows.append(("Startup Maintenance", "OK", str(maint_res.get("message") or "Complete")))
    except Exception as e:
        rows.append(("Startup Maintenance", "WARN", f"Skipped: {e}"))

    def _resolve_code_path(rel_p: str) -> Path:
        for root_c in (APP_DIR, HUB_DIR, _SCRIPT_DIR):
            cand = root_c / rel_p
            if cand.exists():
                return cand
        return APP_DIR / rel_p

    checks = [
        ("Master Inventory CSV", INVENTORY_FILE, False),
        ("Expenses Ledger CSV", EXPENSES_CSV_FILE, False),
        ("Sold Cards CSV", SOLD_CARDS_CSV, False),
        ("Master Checklist CSV", CHECKLIST_PATH, False),
        ("Set Checklists Folder", SET_CHECKLISTS_DIR, False),
        ("TCDB Set Directory CSV", MASTER_DIRECTORY_CSV_FILE, False),
        ("Tracked Sets Registry", TRACKING_FILE, False),
        ("Incoming Scans", INPUT_PATH, True),
        ("Uncommitted Batches", BATCHES_DIR, True),
        ("My Collection (_Cards)", REVIEWED_CARDS_DIR, True),
        ("Reference Library", SET_LIBRARY_DIR, True),
        ("Unified Archive Vault", ARCHIVE_DIR, True),
        ("Core Python Engine", _resolve_code_path("Core/config.py"), False),
        ("CLI Background Worker", _resolve_code_path("cli.py"), False),
        ("Unified React UI", _resolve_code_path("App.jsx"), False),
    ]
    for label, path, shallow_dir_count in checks:
        if path.exists():
            if path.is_dir():
                if shallow_dir_count:
                    top_dirs = sum(1 for p in path.iterdir() if p.is_dir())
                    top_files = sum(1 for p in path.iterdir() if p.is_file())
                    detail = f"{top_dirs:,} folders, {top_files:,} files" if top_files else f"{top_dirs:,} folders"
                else:
                    cnt = sum(1 for p in path.iterdir() if p.is_file())
                    detail = f"{cnt:,} files"
                rows.append((label, "OK", f"{path} ({detail})"))
            else:
                size_mb = path.stat().st_size / (1024.0 * 1024.0)
                size_str = f"{size_mb:,.1f} MB" if size_mb >= 1.0 else f"{path.stat().st_size / 1024.0:,.1f} KB"
                rows.append((label, "OK", f"{path} ({size_str})"))
        else:
            rows.append((label, "--", f"{path} (not created yet)"))

    for ln in format_preflight_table(
        rows,
        title=f"TABULAS CARD HUB PRE-FLIGHT CHECK ({HUB_DIR}) [{mode_tag}]",
    ):
        print(ln)
    return True


def _read_csv_records(csv_path: Path, max_rows: int = 50000) -> list[dict]:
    if not csv_path.exists():
        return []
    try:
        with open(csv_path, "r", encoding="utf-8-sig", errors="replace") as f:
            reader = csv.DictReader(f)
            out = []
            for idx, row in enumerate(reader):
                if idx >= max_rows:
                    break
                out.append({str(k or "").strip(): str(v or "").strip() for k, v in row.items() if k})
            return out
    except Exception:
        return []


def _write_csv_records(csv_path: Path, records: list[dict], explicit_cols: list[str] | None = None):
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    if not records:
        cols = explicit_cols or []

        def _write_empty(tmp_p: Path):
            with open(tmp_p, "w", encoding="utf-8-sig", newline="") as f:
                if cols:
                    writer = csv.DictWriter(f, fieldnames=cols)
                    writer.writeheader()

        with interprocess_file_lock(csv_path.with_suffix(csv_path.suffix + ".lock")):
            atomic_write_bytes(csv_path, _write_empty)
        return

    cols = explicit_cols or list(records[0].keys())
    for r in records:
        for k in r.keys():
            if k not in cols:
                cols.append(k)

    def _write_rows(tmp_p: Path):
        with open(tmp_p, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(records)

    with interprocess_file_lock(csv_path.with_suffix(csv_path.suffix + ".lock")):
        atomic_write_bytes(csv_path, _write_rows)


def _read_json_file(json_path: Path, default_val):
    if not json_path.exists():
        return default_val
    try:
        return json.loads(json_path.read_text(encoding="utf-8-sig", errors="replace"))
    except Exception:
        return default_val


def _write_json_file(json_path: Path, data):
    json_path.parent.mkdir(parents=True, exist_ok=True)
    with interprocess_file_lock(json_path.with_suffix(json_path.suffix + ".lock")):
        atomic_write_text(json_path, json.dumps(data, indent=2), encoding="utf-8")


def _discover_incoming_scans(force_refresh: bool = False) -> list[dict]:
    """
    Live filesystem discovery of all unarchived incoming scan batches.
    Delegates to `Core.scope_staging.discover_incoming_scans_cached` (shared directory-mtime
    cache; `force_refresh=True` bypasses the cache immediately).
    """
    try:
        from Core.config import is_incoming_batch_visible
        from Core.scope_staging import discover_incoming_scans_cached

        return [
            item
            for item in discover_incoming_scans_cached(force_refresh=force_refresh)
            if isinstance(item, dict) and is_incoming_batch_visible(str(item.get("batchName") or ""))
        ]
    except Exception:
        return []


setattr(_discover_incoming_scans, "_is_scope_staging_incoming_wrapper", True)


def _discover_uncommitted_batches(include_cards_for: str = "") -> list[dict]:
    from Core.database import normalize_set_name
    from Core.review_api_helpers import (
        HYDRATE_META_KEYS,
        PARKED_UNKNOWNS_BATCH_NAME,
        enrich_batch_cards_for_guided_review,
        extract_batch_sort_metadata,
        get_card_commit_blockers,
        is_unknown_or_unmatched_card_row,
    )

    from Core.config import is_incoming_batch_visible

    batches_dir = BATCHES_DIR
    if not batches_dir.exists():
        return []
    dirs = [
        d
        for d in batches_dir.iterdir()
        if d.is_dir()
        and d.name.lower() != "archive"
        and (not d.name.startswith("_") or d.name == PARKED_UNKNOWNS_BATCH_NAME)
        and is_incoming_batch_visible(d.name)
    ]
    raw_entries = []
    for d in dirs:
        if (d / "_COMMITTED.lock").exists():
            continue
        man_p = d / "Batch_Inventory_Manifest.csv"
        if not man_p.exists():
            continue

        ingest_report = None
        holder_badges: list[str] = []
        holder_counts: dict[str, int] = {}
        orphans_list: list[dict] = []
        orphan_count = 0
        ingest_report_p = d / "batch_ingest_report.json"
        if ingest_report_p.exists():
            try:
                raw_rep = json.loads(ingest_report_p.read_text(encoding="utf-8-sig"))
                if isinstance(raw_rep, dict):
                    ingest_report = raw_rep
                    holder_badges = list(raw_rep.get("holder_badges") or [])
                    holder_counts = dict(raw_rep.get("holder_counts") or {})
                    orphans_list = list(raw_rep.get("orphans") or [])
                    orphan_count = int(raw_rep.get("orphan_count") if raw_rep.get("orphan_count") is not None else len(orphans_list))
            except Exception:
                pass

        items_meta: dict = {}
        meta_p = d / "batch_items_metadata.json"
        if meta_p.is_file():
            try:
                raw_meta = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                if isinstance(raw_meta, dict):
                    items_meta = {str(k).strip(): v for k, v in raw_meta.items() if isinstance(v, dict)}
            except Exception:
                items_meta = {}

        q_order, created_at, folder_ctime = extract_batch_sort_metadata(
            d, ingest_report=ingest_report, items_meta=items_meta
        )
        sort_key = (
            1 if d.name == PARKED_UNKNOWNS_BATCH_NAME else 0,
            0 if q_order is not None else 1,
            int(q_order) if q_order is not None else 0,
            str(created_at or ""),
            float(folder_ctime),
            d.name.lower(),
        )
        raw_entries.append((
            sort_key,
            d,
            q_order,
            created_at,
            ingest_report,
            holder_badges,
            holder_counts,
            orphans_list,
            orphan_count,
            items_meta,
        ))

    if not raw_entries:
        return []

    raw_entries.sort(key=lambda item: item[0])

    valid_entries = []
    for item in raw_entries:
        _, d, q_order, created_at, ingest_report, holder_badges, holder_counts, orphans_list, orphan_count, items_meta = item
        try:
            man_p = d / "Batch_Inventory_Manifest.csv"
            rows = _read_csv_records(man_p, max_rows=20000)
            for r in rows:
                if "Set" in r:
                    r["Set"] = normalize_set_name(r.get("Set"))
            needs_rev = sum(1 for r in rows if str(r.get("Needs_Review", "")).lower() == "true")
            unknown_cnt = 0
            holdout_cnt = 0
            blockers_by_sku: dict[str, list[str]] = {}
            req_cnum = (d.name == PARKED_UNKNOWNS_BATCH_NAME)
            for r in rows:
                sk_c = str(r.get("SKU") or "").strip()
                m_c = items_meta.get(sk_c)
                is_unk = is_unknown_or_unmatched_card_row(r, m_c)
                if is_unk:
                    unknown_cnt += 1
                bl = get_card_commit_blockers(r, m_c, require_card_number=req_cnum)
                if bl:
                    holdout_cnt += 1
                    if sk_c:
                        blockers_by_sku[sk_c] = bl
            ready_cnt = max(0, len(rows) - holdout_cnt)
            below_185 = 0
            for r in rows:
                try:
                    if int(float(str(r.get("OCR_Confidence") or "0"))) < 185:
                        below_185 += 1
                except Exception:
                    below_185 += 1
            valid_entries.append((
                d, rows, needs_rev, unknown_cnt, holdout_cnt, ready_cnt, below_185, q_order, created_at,
                ingest_report, holder_badges, holder_counts, orphans_list, orphan_count, items_meta, blockers_by_sku,
            ))
        except Exception:
            continue

    if not valid_entries:
        return []

    lock_map: dict[str, str] = {}
    try:
        from Core.commit_pipeline import check_active_scan_locks
        lock_map = check_active_scan_locks([v[0].name for v in valid_entries], batches_dir=batches_dir)
    except Exception:
        lock_map = {}

    include_all = str(include_cards_for or "").strip() == "__ALL__"
    valid_names = {v[0].name for v in valid_entries}
    active_target = include_cards_for if include_cards_for in valid_names else valid_entries[0][0].name

    out = []
    for (
        d, rows, needs_rev, unknown_cnt, holdout_cnt, ready_cnt, below_190, q_order, created_at,
        ingest_report, holder_badges, holder_counts, orphans_list, orphan_count, items_meta, blockers_by_sku,
    ) in valid_entries:
        should_load = include_all or (d.name == active_target)
        tagged_rows = []
        if should_load:
            for r in rows:
                row_copy = {**r, "_BatchName": d.name}
                sku_k = str(r.get("SKU") or "").strip()
                m_entry = items_meta.get(sku_k)
                if m_entry:
                    for mk in HYDRATE_META_KEYS:
                        if mk in m_entry and m_entry[mk] is not None:
                            row_copy[mk] = m_entry[mk]
                    if not str(row_copy.get("Original_Batch") or "").strip() and str(m_entry.get("original_batch") or "").strip():
                        row_copy["Original_Batch"] = str(m_entry.get("original_batch") or "").strip()
                    if not str(row_copy.get("Parked_At") or "").strip() and str(m_entry.get("parked_at") or "").strip():
                        row_copy["Parked_At"] = str(m_entry.get("parked_at") or "").strip()
                    if not str(row_copy.get("Parked_Note") or "").strip() and str(m_entry.get("parked_note") or "").strip():
                        row_copy["Parked_Note"] = str(m_entry.get("parked_note") or "").strip()
                    for vmk in (
                        "Rip_Status",
                        "Is_Rip_Card",
                        "Shipping_Tier",
                        "Net_Pocket_Profit",
                        "Grading_Net_EV",
                        "Grading_ROI_Pct",
                        "Cache_TTL_Tier",
                        "Comp_Count",
                        "Comp_Confidence",
                        "Market_Value",
                        "Suggested_List_Price",
                        "Projected_PSA9",
                        "Projected_PSA10",
                        "Last_Priced_At",
                    ):
                        if vmk in m_entry and m_entry[vmk] is not None:
                            row_copy[vmk] = m_entry[vmk]
                tagged_rows.append(row_copy)
            enrich_batch_cards_for_guided_review(
                d,
                d.name,
                tagged_rows,
                items_meta,
                include_subset_options=False,
                allow_master_csv_scan=False,
            )
        lock_reason = str(lock_map.get(d.name) or "")
        out.append({
            "batchName": d.name,
            "isParkedBatch": bool(d.name == PARKED_UNKNOWNS_BATCH_NAME),
            "folderPath": str(d),
            "cardCount": len(rows),
            "needsReviewCount": needs_rev,
            "unknownCount": unknown_cnt,
            "holdoutCount": holdout_cnt,
            "readyCount": ready_cnt,
            "blockersBySku": blockers_by_sku,
            "below190Count": below_190,
            "created_at": created_at,
            "queue_order": q_order,
            "isLockedByScanIngest": bool(lock_reason),
            "lockReason": lock_reason,
            "holder_badges": holder_badges,
            "holderBadges": holder_badges,
            "holder_counts": holder_counts,
            "holderCounts": holder_counts,
            "orphan_count": orphan_count,
            "orphanCount": orphan_count,
            "orphans": orphans_list,
            "ingest_report": ingest_report,
            "cards": tagged_rows,
        })
    return out


_INLINE_TASKS_LOCK = threading.Lock()
_INLINE_ACTIVE_TASKS: dict[str, dict] = {}


def _begin_inline_task(task_type: str, title: str, icon: str = "✂️", detail: str = "") -> str:
    """Register a short-lived synchronous UI/API task so the top-bar running bubble can show it."""
    from datetime import datetime
    task_id = f"inline_{uuid.uuid4().hex[:10]}"
    now_ep = time.time()
    rec = {
        "task_id": task_id,
        "job_type": str(task_type or "inline_task"),
        "title": str(title or "Running Task"),
        "process_name": str(title or "Running Task"),
        "job_icon": str(icon or "⚙️"),
        "status": "RUNNING",
        "detail": str(detail or ""),
        "start_epoch": now_ep,
        "paused_at_epoch": None,
        "total_paused_seconds": 0.0,
        "active_elapsed_seconds": 0.0,
        "updated_at": datetime.now().isoformat(),
    }
    with _INLINE_TASKS_LOCK:
        _INLINE_ACTIVE_TASKS[task_id] = rec
    return task_id


def _update_inline_task(task_id: str, **updates) -> None:
    if not task_id:
        return
    from datetime import datetime
    now_ep = time.time()
    with _INLINE_TASKS_LOCK:
        rec = _INLINE_ACTIVE_TASKS.get(task_id)
        if rec is None:
            return
        prev_status = str(rec.get("status") or "RUNNING").upper()
        for k, v in updates.items():
            rec[k] = list(v) if k == "logs" and isinstance(v, list) else v
        new_status = str(rec.get("status") or prev_status).upper()
        if new_status == "PAUSED" and prev_status != "PAUSED":
            if not rec.get("paused_at_epoch"):
                rec["paused_at_epoch"] = now_ep
        elif new_status == "RUNNING" and prev_status == "PAUSED":
            prev_p = rec.get("paused_at_epoch")
            if prev_p is not None and float(prev_p or 0.0) > 0.0:
                rec["total_paused_seconds"] = round(
                    max(0.0, float(rec.get("total_paused_seconds") or 0.0)) + max(0.0, now_ep - float(prev_p)),
                    3,
                )
            rec["paused_at_epoch"] = None
        rec["updated_at"] = datetime.now().isoformat()


def _end_inline_task(task_id: str) -> None:
    if not task_id:
        return
    with _INLINE_TASKS_LOCK:
        _INLINE_ACTIVE_TASKS.pop(task_id, None)


def _end_inline_tasks_by_type(task_type: str) -> None:
    if not task_type:
        return
    with _INLINE_TASKS_LOCK:
        to_remove = [tid for tid, rec in _INLINE_ACTIVE_TASKS.items() if rec.get("job_type") == task_type]
        for tid in to_remove:
            _INLINE_ACTIVE_TASKS.pop(tid, None)


def _is_inline_task_type(task_id: str, task_type: str) -> bool:
    if not task_id or not task_type:
        return False
    with _INLINE_TASKS_LOCK:
        rec = _INLINE_ACTIVE_TASKS.get(task_id)
        return bool(rec and rec.get("job_type") == task_type)


def _get_active_inline_tasks() -> list[dict]:
    now_ep = time.time()
    with _INLINE_TASKS_LOCK:
        out = []
        for t in _INLINE_ACTIVE_TASKS.values():
            cp = dict(t)
            if isinstance(cp.get("logs"), list):
                cp["logs"] = list(cp["logs"])
            s_ep = float(t.get("start_epoch") or now_ep)
            tot_p = max(0.0, float(t.get("total_paused_seconds") or 0.0))
            p_ep = t.get("paused_at_epoch")
            st_u = str(t.get("status") or "RUNNING").upper()
            if st_u == "PAUSED":
                eff_p = float(p_ep) if (p_ep is not None and float(p_ep or 0.0) > 0.0) else now_ep
                active_el = round(max(0.0, (eff_p - s_ep) - tot_p), 1)
                cp["paused_at_epoch"] = eff_p
            else:
                active_el = round(max(0.0, (now_ep - s_ep) - tot_p), 1)
                cp["paused_at_epoch"] = None
            cp["total_paused_seconds"] = round(tot_p, 3)
            cp["active_elapsed_seconds"] = active_el
            cp["elapsed_seconds"] = active_el
            out.append(cp)
        return out


@contextlib.contextmanager
def _track_inline_task(task_type: str, title: str, icon: str = "✂️", detail: str = ""):
    task_id = _begin_inline_task(task_type, title, icon=icon, detail=detail)
    try:
        yield task_id
    finally:
        _end_inline_task(task_id)


_RECONCILE_JOBS_LOCK = threading.Lock()
_RECONCILE_JOBS: dict[str, dict] = {}
_RECONCILE_STOP_EVENTS: dict[str, threading.Event] = {}
_RECONCILE_LATEST_JOB_ID: str = ""


def _start_async_reconcile_job(
    *,
    apply_fixes: bool,
    set_filter: Optional[str],
    include_reviewed: bool,
    checkpoint_id: str = "",
) -> dict:
    """Launch two-way download <-> checklist reconciliation in a tracked background thread."""
    global _RECONCILE_LATEST_JOB_ID
    from datetime import datetime
    from Core.job_checkpoints import make_checkpoint_id, mark_checkpoint_completed, save_job_checkpoint
    from Core.library_reconciler import reconcile_downloads_with_checklist

    job_id = f"rec_{uuid.uuid4().hex[:10]}"
    title_lbl = (
        f"Reconcile Downloads ↔ Checklist ({'Apply' if apply_fixes else 'Dry-Run'})"
        + (f" — {set_filter}" if set_filter else "")
    )
    cp_id = str(checkpoint_id or "").strip() or make_checkpoint_id(
        "reconcile_downloads", "inline", set_filter or ("apply" if apply_fixes else "dry_run")
    )
    task_id = _begin_inline_task("reconcile_downloads", title_lbl, icon="🔁", detail="Initializing reconciliation...")
    _update_inline_task(
        task_id,
        stoppable=True,
        job_id=job_id,
        checked_rows=0,
        checked_files=0,
        current_set=set_filter or "",
        percent=0,
    )

    stop_evt = threading.Event()
    started_iso = datetime.now().isoformat(timespec="seconds")
    rec_state = {
        "job_id": job_id,
        "task_id": task_id,
        "checkpoint_id": cp_id,
        "status": "RUNNING",
        "running": True,
        "dry_run": not apply_fixes,
        "applied": False,
        "apply_fixes": bool(apply_fixes),
        "set_filter": set_filter,
        "include_reviewed": bool(include_reviewed),
        "phase": "starting",
        "checked_rows": 0,
        "total_rows": 0,
        "checked_files": 0,
        "current_set": set_filter or "",
        "percent": 0,
        "detail": "Starting two-way reconciliation...",
        "logs": [],
        "error": "",
        "result": None,
        "started_at": started_iso,
        "finished_at": "",
    }
    with _RECONCILE_JOBS_LOCK:
        _RECONCILE_JOBS[job_id] = rec_state
        _RECONCILE_STOP_EVENTS[job_id] = stop_evt
        _RECONCILE_LATEST_JOB_ID = job_id
        # Bound history to most recent 20 jobs
        if len(_RECONCILE_JOBS) > 20:
            oldest_keys = list(_RECONCILE_JOBS.keys())[:-20]
            for ok in oldest_keys:
                if not _RECONCILE_JOBS.get(ok, {}).get("running"):
                    _RECONCILE_JOBS.pop(ok, None)
                    _RECONCILE_STOP_EVENTS.pop(ok, None)

    chk_path = CHECKLIST_PATH
    ref_dir = SET_LIBRARY_DIR
    rev_dir = REVIEWED_CARDS_DIR if include_reviewed else None

    def _worker():
        log_buf: list[str] = []

        def _rec_log(msg: str):
            line = str(msg)
            log_buf.append(line)
            tail = log_buf[-250:]
            with _RECONCILE_JOBS_LOCK:
                st = _RECONCILE_JOBS.get(job_id)
                if st is not None:
                    st["detail"] = line[:200]
                    st["logs"] = list(tail)
            _update_inline_task(task_id, detail=line[:180], logs=tail)

        def _rec_prog(pinfo: dict):
            c_rows = int(pinfo.get("checked_rows") or 0)
            t_rows = int(pinfo.get("total_rows") or 0)
            c_files = int(pinfo.get("checked_files") or 0)
            cur_s = str(pinfo.get("current_set") or "")
            pct_v = int(pinfo.get("percent") or 0)
            phase_v = str(pinfo.get("phase") or "running")
            with _RECONCILE_JOBS_LOCK:
                st = _RECONCILE_JOBS.get(job_id)
                if st is not None:
                    st["phase"] = phase_v
                    st["checked_rows"] = c_rows
                    st["total_rows"] = t_rows
                    st["checked_files"] = c_files
                    st["current_set"] = cur_s
                    st["percent"] = pct_v
            _update_inline_task(
                task_id,
                current=c_rows,
                total=max(t_rows, 1) if t_rows > 0 else 0,
                percent=pct_v,
                checked_rows=c_rows,
                checked_files=c_files,
                current_set=cur_s,
                detail=f"{cur_s or phase_v} ({c_rows:,} rows, {c_files:,} files)",
            )

        try:
            res = reconcile_downloads_with_checklist(
                checklist_path=chk_path,
                ref_dir=ref_dir,
                reviewed_dir=rev_dir,
                set_filter=set_filter,
                apply_fixes=apply_fixes,
                log_cb=_rec_log,
                progress_cb=_rec_prog,
                should_stop_cb=stop_evt.is_set,
            )
            if apply_fixes and res.get("csv_written"):
                with _MEM_CACHE_LOCK:
                    _CHK_MASTER_CACHE["mtime"] = -1.0
                    _CHK_SET_CACHE.clear()
            was_stopped = bool(res.get("stopped") or stop_evt.is_set())
            if was_stopped:
                save_job_checkpoint(
                    cp_id,
                    lane="reconcile_downloads",
                    job_type="reconcile_downloads",
                    label=title_lbl,
                    payload={
                        "apply": bool(apply_fixes),
                        "dry_run": not apply_fixes,
                        "set_filter": set_filter or "",
                        "include_reviewed": bool(include_reviewed),
                    },
                    progress={
                        "done": int(res.get("checked_rows") or 0),
                        "total": max(1, int(res.get("checked_rows") or 1)),
                        "current_item": "Stopped reconciliation — ready to resume",
                    },
                    completed_keys=[],
                    batch_name=set_filter or "",
                    reason="stopped",
                )
            elif checkpoint_id:
                mark_checkpoint_completed(cp_id)

            final_status = "STOPPED" if was_stopped else ("COMPLETED" if res.get("ok", True) else "FAILED")
            err_msg = "" if (was_stopped or res.get("ok", True)) else (
                (res.get("messages") or ["Reconciliation failed."])[-1]
            )
            with _RECONCILE_JOBS_LOCK:
                st = _RECONCILE_JOBS.get(job_id)
                if st is not None:
                    st["status"] = final_status
                    st["running"] = False
                    st["applied"] = bool(res.get("applied", False))
                    st["checked_rows"] = int(res.get("checked_rows") or 0)
                    st["checked_files"] = int(res.get("checked_files") or 0)
                    st["percent"] = 100 if final_status == "COMPLETED" else st.get("percent", 0)
                    st["result"] = res
                    st["error"] = err_msg
                    st["finished_at"] = datetime.now().isoformat(timespec="seconds")
        except Exception as exc:
            err_s = str(exc)
            _rec_log(f"[Reconcile] ERROR: {err_s}")
            with _RECONCILE_JOBS_LOCK:
                st = _RECONCILE_JOBS.get(job_id)
                if st is not None:
                    st["status"] = "FAILED"
                    st["running"] = False
                    st["error"] = err_s
                    st["finished_at"] = datetime.now().isoformat(timespec="seconds")
        finally:
            _end_inline_task(task_id)
            with _RECONCILE_JOBS_LOCK:
                _RECONCILE_STOP_EVENTS.pop(job_id, None)

    threading.Thread(target=_worker, name=f"reconcile-{job_id}", daemon=True).start()
    return {
        "success": True,
        "ok": True,
        "async": True,
        "status": "RUNNING",
        "running": True,
        "job_id": job_id,
        "task_id": task_id,
        "checkpoint_id": cp_id,
        "dry_run": not apply_fixes,
        "applied": False,
        "set_filter": set_filter,
    }


def _get_reconcile_job_status(job_id: str = "") -> dict:
    with _RECONCILE_JOBS_LOCK:
        target_id = str(job_id or "").strip() or _RECONCILE_LATEST_JOB_ID
        st = _RECONCILE_JOBS.get(target_id) if target_id else None
        if st is None:
            return {
                "success": True,
                "status": "IDLE",
                "running": False,
                "job_id": "",
                "task_id": "",
                "result": None,
                "error": "",
            }
        cp = dict(st)
        cp["logs"] = list(st.get("logs") or [])
        cp["success"] = cp.get("status") != "FAILED"
        return cp


def _stop_reconcile_job(job_id: str = "", task_id: str = "", wait_timeout: float = 4.5) -> bool:
    target_jid = ""
    stop_evt = None
    with _RECONCILE_JOBS_LOCK:
        if job_id and job_id in _RECONCILE_STOP_EVENTS:
            target_jid = job_id
            stop_evt = _RECONCILE_STOP_EVENTS.get(job_id)
        elif task_id:
            for jid, rec in _RECONCILE_JOBS.items():
                if rec.get("task_id") == task_id and jid in _RECONCILE_STOP_EVENTS:
                    target_jid = jid
                    stop_evt = _RECONCILE_STOP_EVENTS.get(jid)
                    break
        elif _RECONCILE_LATEST_JOB_ID in _RECONCILE_STOP_EVENTS:
            target_jid = _RECONCILE_LATEST_JOB_ID
            stop_evt = _RECONCILE_STOP_EVENTS.get(target_jid)
    if stop_evt is None:
        return False
    stop_evt.set()
    deadline = time.monotonic() + max(0.2, float(wait_timeout))
    while time.monotonic() < deadline:
        with _RECONCILE_JOBS_LOCK:
            st = _RECONCILE_JOBS.get(target_jid)
            if st is None or not st.get("running"):
                return True
        time.sleep(0.1)
    return True


def _lookup_template_with_synthetic_fallback(
    set_name: str,
    subset_name: str,
    card_number: str,
    tcdb_cid: str = "",
) -> dict:
    """
    Wraps `resolve_template_reference_paths_tolerant()` (TCDB<cid> + prefix-tolerant [Subset])
    with an in-memory synthetic parallel preview fallback (`Core.color_calibration.build_synthetic_parallel_preview`)
    when an exact `(Player, Parallel)` Front reference image is missing.
    """
    from Core.config import canonical_subset_key, clean_valid_tcdb_cid, norm
    from Core.database import normalize_set_name
    from Core.review_api_helpers import (
        get_or_build_checklist_ram_index,
        get_set_checklist_cid_index,
        resolve_template_reference_paths_tolerant,
    )

    norm_s = normalize_set_name(set_name) if set_name else ""
    sub_ck = canonical_subset_key(subset_name or "Base", norm_s) if norm_s else ""
    cid_idx = get_set_checklist_cid_index(norm_s) if norm_s else {}
    row_by_cid = (cid_idx.get("row_by_cid") or {}) if isinstance(cid_idx, dict) else {}

    eff_cid = clean_valid_tcdb_cid(tcdb_cid)
    # Never allow a stale caller CID (e.g. Base's CID after dropdown switch) to override another subset!
    if eff_cid and sub_ck and eff_cid in row_by_cid:
        r_info = row_by_cid[eff_cid]
        if r_info.get("subset_canon") != sub_ck and r_info.get("raw_subset_canon") != sub_ck:
            eff_cid = ""

    if not eff_cid and norm_s and card_number:
        try:
            cn_n = norm(str(card_number or "").lstrip("#"))
            eff_cid = str((cid_idx.get("cid_by_sub_cnum") or {}).get((sub_ck, cn_n)) or "")
            if not eff_cid and cid_idx.get("empty"):
                s_df, mt_ns = _get_cached_checklist_df_and_mtime(norm_s)
                if s_df is not None and not s_df.empty:
                    idx = get_or_build_checklist_ram_index(s_df, set_name=norm_s, mtime_ns=mt_ns)
                    eff_cid = clean_valid_tcdb_cid(idx["cid_by_key"].get((cn_n, sub_ck), ""))
        except Exception:
            eff_cid = ""

    res = dict(
        resolve_template_reference_paths_tolerant(
            set_name,
            subset_name,
            card_number,
            tcdb_cid=eff_cid,
        )
        or {}
    )
    res.setdefault("front_rel", "")
    res.setdefault("back_rel", "")
    res.setdefault("front_abs", "")
    res.setdefault("back_abs", "")
    res.setdefault("match_kind", "none")
    res.setdefault("match_type", "none")
    res.setdefault("exact_card_match", res.get("match_kind") == "exact_card")
    res.setdefault("sample_label", "")
    res.setdefault("base_front_url", "")
    res.setdefault("base_back_url", "")
    res.setdefault("cid_tag", "")
    res["is_synthetic_preview"] = False
    res["synthetic_peer_count"] = 0
    res["front_data_url"] = ""

    if res.get("match_kind") in ("exact_card", "subset_exemplar") or not set_name or not card_number:
        return res

    try:
        import base64
        import io
        import numpy as np
        from PIL import Image
        from Core.color_calibration import build_synthetic_parallel_preview
        from Core.config import canonical_subset_key, norm, parse_unified_card_filename

        sub_clean = str(subset_name or "Base").strip() or "Base"
        target_sub_canon = canonical_subset_key(sub_clean, set_name)
        base_sub_canon = canonical_subset_key("Base", set_name)
        if not target_sub_canon or target_sub_canon == base_sub_canon:
            return res

        # Player A's own Base Front supplies the unmodified interior
        base_res = resolve_template_reference_paths_tolerant(set_name, "Base", card_number) or {}
        base_front_abs = str(base_res.get("front_abs") or "")
        if not base_front_abs or base_res.get("match_kind") != "exact_card":
            return res
        base_front_path = Path(base_front_abs)
        if not base_front_path.is_file():
            return res

        # Peer Fronts of the requested parallel (other card numbers) live in the same set folder
        s_dir = base_front_path.parent
        target_cnum_norm = norm(str(card_number or "").lstrip("#"))
        peer_paths: list[Path] = []
        for p in sorted(s_dir.iterdir()):
            if not p.is_file() or p.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                continue
            parsed = parse_unified_card_filename(p.name)
            if not parsed or parsed.get("side") != "F":
                continue
            p_cid = clean_valid_tcdb_cid(parsed.get("cid") or "")
            if p_cid and p_cid in row_by_cid:
                p_sub_canon = row_by_cid[p_cid].get("subset_canon") or ""
            else:
                raw_br = str(parsed.get("subset_bracket") or parsed.get("subset") or "")
                if len(raw_br) >= 40:
                    continue
                p_sub_canon = canonical_subset_key(parsed.get("subset") or "Base", set_name)
            if p_sub_canon != target_sub_canon:
                continue
            if norm(parsed.get("card_number") or "") == target_cnum_norm:
                continue
            peer_paths.append(p)
            if len(peer_paths) >= 7:
                break

        if not peer_paths:
            return res

        with Image.open(_safe_long_path(base_front_path)) as bim:
            base_rgb = np.asarray(bim.convert("RGB"), dtype=np.uint8)

        peer_rgbs: list[np.ndarray] = []
        for pp in peer_paths:
            try:
                with Image.open(_safe_long_path(pp)) as pim:
                    peer_rgbs.append(np.asarray(pim.convert("RGB"), dtype=np.uint8))
            except Exception:
                continue

        if not peer_rgbs:
            return res

        comp_rgb = build_synthetic_parallel_preview(base_rgb, peer_rgbs)
        buf = io.BytesIO()
        Image.fromarray(comp_rgb).save(buf, format="JPEG", quality=88)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        res["front_data_url"] = f"data:image/jpeg;base64,{b64}"
        res["is_synthetic_preview"] = True
        res["synthetic_peer_count"] = len(peer_rgbs)
        res["match_kind"] = "synthetic_preview"
        res["synthetic_source_subset"] = sub_clean
        if not res.get("back_rel") and (base_res or {}).get("back_rel"):
            res["back_rel"] = str(base_res.get("back_rel") or "")
            res["back_abs"] = str(base_res.get("back_abs") or "")
    except Exception:
        pass
    return res


_SYNCED_TERMINAL_VISUAL_JOBS_LOCK = threading.Lock()
_SYNCED_TERMINAL_VISUAL_JOBS: set[str] = set()
_VISUAL_CACHE_REFRESH_JOB_TYPES = frozenset({
    "commit_batches",
    "tcdb_scrape",
    "tcdb_images",
    "tcdb_checklists",
    "tcdb_directory",
    "image_update",
    "download_all_images",
    "tcdb_checklist_scrape",
    "tcdb_image_upgrade",
})


def _sync_server_visual_caches_for_completed_lanes(safe_states: dict) -> list[str]:
    """
    Flushes this HTTP server process's in-memory visual/neural caches once per
    completed commit or TCDB download worker job so the hub stays in sync with
    worker subprocesses without deleting freshly rebuilt disk caches.
    """
    triggered: list[str] = []
    candidates: list[tuple[str, dict]] = []
    for lk, st_obj in (safe_states or {}).items():
        if isinstance(st_obj, dict):
            candidates.append((str(lk), st_obj))
            for idx, pw in enumerate(st_obj.get("parallel_workers") or []):
                if isinstance(pw, dict):
                    pw_id = str(pw.get("lane") or pw.get("worker_id") or f"{lk}_w{idx}")
                    candidates.append((pw_id, pw))

    for lane_id, st_obj in candidates:
        status_u = str(st_obj.get("status") or "").strip().upper()
        job_type = str(st_obj.get("job_type") or "").strip().lower()
        if status_u != "COMPLETED" or job_type not in _VISUAL_CACHE_REFRESH_JOB_TYPES:
            continue
        ts_tok = str(
            st_obj.get("start_epoch")
            or st_obj.get("finished_at")
            or st_obj.get("started_at")
            or st_obj.get("updated_epoch")
            or "done"
        )
        sig_key = f"{lane_id}:{job_type}:{ts_tok}"
        with _SYNCED_TERMINAL_VISUAL_JOBS_LOCK:
            if sig_key in _SYNCED_TERMINAL_VISUAL_JOBS:
                continue
            if len(_SYNCED_TERMINAL_VISUAL_JOBS) >= 500:
                _SYNCED_TERMINAL_VISUAL_JOBS.clear()
            _SYNCED_TERMINAL_VISUAL_JOBS.add(sig_key)

        changed_sets: list[str] = []
        active_set_nm = str(st_obj.get("active_set_name") or "").strip()
        if active_set_nm:
            changed_sets.append(active_set_nm)
        try:
            from Core.vision_grader import invalidate_all_visual_caches
            invalidate_all_visual_caches(
                reason=f"hub_job_completed:{job_type}",
                changed_sets=changed_sets or None,
                purge_disk_caches=False,
            )
            triggered.append(sig_key)
        except Exception:
            pass
    return triggered


_ACTIVE_MONITOR_STATUSES: frozenset[str] = frozenset({"RUNNING", "STARTING", "QUEUED", "PAUSED"})


def _get_live_lanes_and_logs() -> dict:
    inline_tasks = []
    for t in _get_active_inline_tasks():
        cp = dict(t)
        cp.setdefault("is_background", False)
        if str(cp.get("status") or "").strip().upper() in _ACTIVE_MONITOR_STATUSES:
            inline_tasks.append(cp)

    bg_tasks: list[dict] = []
    recent_bg_tasks: list[dict] = []
    try:
        from Core.maintenance_scheduler import get_active_background_tasks, get_recent_background_tasks
        raw_bg = _run_lanes_probe_bounded(
            "bg_tasks",
            lambda: get_active_background_tasks(include_recent_seconds=0.0),
            [],
        )
        for bt in (raw_bg or []):
            if isinstance(bt, dict):
                st_u = str(bt.get("status") or "").strip().upper()
                if st_u not in _ACTIVE_MONITOR_STATUSES:
                    continue
                bcp = dict(bt)
                bcp["is_background"] = True
                if not bcp.get("task_id"):
                    bcp["task_id"] = str(bcp.get("run_id") or bcp.get("job_type") or "bg_task")
                bg_tasks.append(bcp)

        raw_recent_bg = _run_lanes_probe_bounded(
            "recent_bg_tasks",
            lambda: get_recent_background_tasks(recent_seconds=1800.0),
            [],
        )
        for bt in (raw_recent_bg or []):
            if isinstance(bt, dict):
                st_u = str(bt.get("status") or "").strip().upper()
                if st_u in _ACTIVE_MONITOR_STATUSES:
                    continue
                bcp = dict(bt)
                bcp["is_background"] = True
                if not bcp.get("task_id"):
                    bcp["task_id"] = str(bcp.get("run_id") or bcp.get("job_type") or "bg_task")
                recent_bg_tasks.append(bcp)
    except Exception:
        bg_tasks = []
        recent_bg_tasks = []

    seen_ids = {str(t.get("task_id") or "") for t in inline_tasks}
    seen_staging_jobs = {
        str(t.get("staging_job_id") or "") for t in inline_tasks if t.get("staging_job_id")
    }
    merged_inline = list(inline_tasks)
    for bt in bg_tasks:
        if str(bt.get("job_type") or "") == "scan_staging":
            if str(bt.get("status") or "").upper() != "RUNNING":
                continue
            stg_jid = str(bt.get("staging_job_id") or bt.get("task_id") or "")
            if stg_jid and stg_jid in seen_staging_jobs:
                continue
        bid = str(bt.get("run_id") or bt.get("task_id") or "")
        if bid and bid in seen_ids:
            continue
        seen_ids.add(bid)
        entry = dict(bt)
        if bt.get("run_id"):
            entry["task_id"] = str(bt["run_id"])
        merged_inline.append(entry)

    live_scraper_meta: dict = {}
    try:
        from Core.scraper_engine import get_live_scraper_monitor_meta
        live_scraper_meta = get_live_scraper_monitor_meta() or {}
    except Exception:
        live_scraper_meta = {}

    cloudflare_alert = {
        "needed": False,
        "ts": 0.0,
        "alert_id": "",
        "reason": "",
        "proxy_profile": "",
        "lane": "",
    }

    active_processes: list[dict] = []
    try:
        import cli
        all_states = _run_lanes_probe_bounded("all_lanes_state", cli.get_all_lanes_state, {}) or {}
        safe_states = {}
        logs_by_lane = _run_lanes_probe_bounded(
            "lane_logs",
            lambda: {lk: cli.get_active_job_logs(max_lines=500, lane=lk) for lk in cli.PROCESS_LANES.keys()},
            {},
        ) or {}
        for lk, st_obj in all_states.items():
            clean_st = {k: v for k, v in st_obj.items() if k != "parallel_workers"}
            clean_st["is_paused"] = (clean_st.get("status") == "PAUSED")
            clean_st["is_terminal"] = clean_st.get("status") in ("COMPLETED", "FAILED", "STOPPED", "INTERRUPTED")
            clean_st.setdefault("is_background", False)
            clean_st.setdefault("proxy_profile", "")
            clean_st.setdefault("cloudflare_captcha_needed", False)
            clean_st.setdefault("cloudflare_captcha_ts", 0.0)
            clean_st.setdefault("cloudflare_alert_id", "")
            clean_st.setdefault("cloudflare_captcha_reason", "")
            clean_st["paused_at_epoch"] = clean_st.get("paused_at_epoch", None)
            clean_st["total_paused_seconds"] = round(max(0.0, float(clean_st.get("total_paused_seconds") or 0.0)), 3)
            active_el_val = clean_st.get("active_elapsed_seconds")
            if active_el_val is None:
                active_el_val = cli.compute_active_elapsed_seconds(
                    str(clean_st.get("status") or "IDLE"),
                    clean_st.get("start_epoch"),
                    paused_at_epoch=clean_st.get("paused_at_epoch"),
                    total_paused_seconds=clean_st["total_paused_seconds"],
                    fallback_elapsed=float(clean_st.get("elapsed_seconds") or 0.0),
                )
            clean_st["active_elapsed_seconds"] = round(max(0.0, float(active_el_val)), 1)
            clean_st["elapsed_seconds"] = clean_st["active_elapsed_seconds"]

            if clean_st.get("status") in ("STARTING", "RUNNING", "PAUSED"):
                lane_log_txt = str(logs_by_lane.get(lk) or "")
                pause_reason_l = str(clean_st.get("pause_reason") or "").lower()
                if (
                    not clean_st["cloudflare_captcha_needed"]
                    and clean_st.get("status") == "PAUSED"
                    and "cloudflare" in pause_reason_l
                    and "[CLOUDFLARE_ACTION_REQUIRED]" in lane_log_txt
                ):
                    # Secondary log-marker fallback ONLY when the lane is actually paused for Cloudflare.
                    # Never fabricate time.time() or use advancing updated_epoch.
                    clean_st["cloudflare_captcha_needed"] = True
                    clean_st["cloudflare_captcha_ts"] = float(clean_st.get("cloudflare_captcha_ts") or 0.0)
                    clean_st["cloudflare_captcha_reason"] = str(
                        clean_st.get("pause_reason") or "Manual Cloudflare verification required"
                    )

                if clean_st["cloudflare_captcha_needed"]:
                    cand_ts = float(clean_st.get("cloudflare_captcha_ts") or 0.0)
                    cand_reason = str(
                        clean_st.get("cloudflare_captcha_reason")
                        or clean_st.get("pause_reason")
                        or "Manual Cloudflare verification required"
                    )
                    cand_alert_id = str(clean_st.get("cloudflare_alert_id") or "").strip()
                    if not cand_alert_id:
                        if cand_ts > 0.0:
                            cand_alert_id = f"{lk}:{cand_ts}"
                        else:
                            started_key = clean_st.get("start_epoch") or clean_st.get("started_at") or ""
                            cand_alert_id = f"{lk}:{started_key}:{cand_reason}"
                    clean_st["cloudflare_alert_id"] = cand_alert_id
                    if not cloudflare_alert["needed"] or cand_ts > float(cloudflare_alert.get("ts") or 0.0):
                        cloudflare_alert = {
                            "needed": True,
                            "ts": cand_ts,
                            "alert_id": cand_alert_id,
                            "reason": cand_reason,
                            "proxy_profile": str(clean_st.get("proxy_profile") or ""),
                            "lane": lk,
                        }
                active_processes.append({
                    "id": lk,
                    "title": str(clean_st.get("process_name") or clean_st.get("title") or lk),
                    "job_type": str(clean_st.get("job_type") or ""),
                    "status": str(clean_st.get("status") or ""),
                    "is_background": False,
                    "active_elapsed_seconds": clean_st["active_elapsed_seconds"],
                    "paused_at_epoch": clean_st["paused_at_epoch"],
                    "total_paused_seconds": clean_st["total_paused_seconds"],
                    "proxy_profile": str(clean_st.get("proxy_profile") or ""),
                    "cloudflare_captcha_needed": bool(clean_st.get("cloudflare_captcha_needed", False)),
                    "cloudflare_captcha_ts": float(clean_st.get("cloudflare_captcha_ts") or 0.0),
                    "cloudflare_alert_id": str(clean_st.get("cloudflare_alert_id") or ""),
                })
            else:
                clean_st["cloudflare_captcha_needed"] = False
                clean_st["cloudflare_captcha_ts"] = 0.0
                clean_st["cloudflare_alert_id"] = ""
                clean_st["cloudflare_captcha_reason"] = ""

            clean_workers = []
            for w in st_obj.get("parallel_workers") or []:
                if isinstance(w, dict):
                    cw = {wk: wv for wk, wv in w.items() if wk != "parallel_workers"}
                    cw["is_paused"] = (cw.get("status") == "PAUSED")
                    cw["is_terminal"] = cw.get("status") in ("COMPLETED", "FAILED", "STOPPED", "INTERRUPTED")
                    cw.setdefault("is_background", False)
                    cw.setdefault("proxy_profile", "")
                    cw.setdefault("cloudflare_captcha_needed", False)
                    cw.setdefault("cloudflare_captcha_ts", 0.0)
                    cw["paused_at_epoch"] = cw.get("paused_at_epoch", None)
                    cw["total_paused_seconds"] = round(max(0.0, float(cw.get("total_paused_seconds") or 0.0)), 3)
                    cw_active_el = cw.get("active_elapsed_seconds")
                    if cw_active_el is None:
                        cw_active_el = cli.compute_active_elapsed_seconds(
                            str(cw.get("status") or "IDLE"),
                            cw.get("start_epoch"),
                            paused_at_epoch=cw.get("paused_at_epoch"),
                            total_paused_seconds=cw["total_paused_seconds"],
                            fallback_elapsed=float(cw.get("elapsed_seconds") or 0.0),
                        )
                    cw["active_elapsed_seconds"] = round(max(0.0, float(cw_active_el)), 1)
                    cw["elapsed_seconds"] = cw["active_elapsed_seconds"]
                    clean_workers.append(cw)
            clean_st["parallel_workers"] = clean_workers
            safe_states[lk] = clean_st

        _sync_server_visual_caches_for_completed_lanes(safe_states)

        for mt in merged_inline:
            mt.setdefault("paused_at_epoch", None)
            mt.setdefault("total_paused_seconds", 0.0)
            mt.setdefault("active_elapsed_seconds", round(max(0.0, float(mt.get("elapsed_seconds") or 0.0)), 1))
            if mt.get("status") in ("RUNNING", "PAUSED"):
                active_processes.append({
                    "id": str(mt.get("task_id") or mt.get("run_id") or ""),
                    "title": str(mt.get("title") or mt.get("process_name") or "Background Task"),
                    "job_type": str(mt.get("job_type") or ""),
                    "status": str(mt.get("status") or "RUNNING"),
                    "is_background": bool(mt.get("is_background", False)),
                    "active_elapsed_seconds": float(mt.get("active_elapsed_seconds") or 0.0),
                    "paused_at_epoch": mt.get("paused_at_epoch", None),
                    "total_paused_seconds": float(mt.get("total_paused_seconds") or 0.0),
                    "trigger": str(mt.get("trigger") or ""),
                    "proxy_profile": str(mt.get("proxy_profile") or ""),
                    "cloudflare_captcha_needed": False,
                    "cloudflare_captcha_ts": 0.0,
                })

        resumable_cps: list[dict] = []
        try:
            from Core.job_checkpoints import list_resumable_checkpoints
            resumable_cps = _run_lanes_probe_bounded("checkpoints", list_resumable_checkpoints, []) or []
        except Exception:
            resumable_cps = []

        active_q_summary: dict = {}
        try:
            from Core.global_scan_queue import get_active_queue_summary
            active_q_summary = _run_lanes_probe_bounded("queue_summary", get_active_queue_summary, {}) or {}
        except Exception:
            active_q_summary = {}

        # Synchronize `slot_polish_1` and `slot_polish_2` strictly from each lane's own SQLite claimed row
        # (`WHERE status = 'claimed' AND claimed_by = lane_id`) + per-lane state file (never shared globally).
        try:
            s2_workers_list = active_q_summary.get("stage2_workers") if isinstance(active_q_summary, dict) else []
            s2_by_lane: dict[str, dict] = {}
            for w_item in (s2_workers_list or []):
                if isinstance(w_item, dict):
                    w_slot = str(w_item.get("slot") or w_item.get("lane") or "").strip()
                    if w_slot in ("slot_polish_1", "slot_polish_2"):
                        s2_by_lane[w_slot] = w_item

            s2_done_all = int((active_q_summary or {}).get("stage2_completed") or 0)
            s2_tot_raw = int((active_q_summary or {}).get("stage2_total") or 0)
            s2_tot_all = max(1, s2_tot_raw or 1)
            s2_rem_all = int((active_q_summary or {}).get("stage2_queued") or 0) + int((active_q_summary or {}).get("stage2_in_progress") or 0)
            s2_pct_all = (
                min(99, int(round(100.0 * s2_done_all / float(s2_tot_all))))
                if s2_rem_all > 0
                else (100 if s2_done_all > 0 else 0)
            )
            claimed_by_other_lane = {
                lk_o: str((s2_by_lane.get(lk_o) or {}).get("current_sku") or "").strip()
                for lk_o in ("slot_polish_1", "slot_polish_2")
            }
            active_proc_ids = {str(p.get("id") or "") for p in active_processes}

            for idx_p, lk_p in enumerate(("slot_polish_1", "slot_polish_2"), start=1):
                st_lane = safe_states.get(lk_p)
                if not isinstance(st_lane, dict):
                    st_lane = cli._default_idle_state(lk_p)
                    safe_states[lk_p] = st_lane
                w_q = s2_by_lane.get(lk_p) or {}
                own_sku = str(w_q.get("current_sku") or "").strip()
                own_batch = str(w_q.get("batch_name") or w_q.get("active_batch") or "").strip()
                own_status_l = str(w_q.get("status") or "").strip().lower()
                sibling_skus = {v for k_s, v in claimed_by_other_lane.items() if k_s != lk_p and v}

                if own_sku and own_status_l == "running":
                    if st_lane.get("status") not in ("RUNNING", "PAUSED"):
                        st_lane["status"] = "RUNNING"
                        st_lane["job_type"] = "stage2_polish"
                        st_lane["job_icon"] = "📐"
                        st_lane["title"] = str(w_q.get("title") or f"📐 Stage-2 CPU Pre-Grade Worker #{idx_p}")
                        st_lane["process_name"] = st_lane["title"]
                        st_lane["is_terminal"] = False
                        st_lane["is_paused"] = False
                    if int(w_q.get("pid") or 0) > 0 and not int(st_lane.get("pid") or 0):
                        st_lane["pid"] = int(w_q["pid"])
                    st_lane["current_sku"] = own_sku
                    st_lane["batch"] = own_batch
                    st_lane["batch_name"] = own_batch
                    st_lane["active_set_name"] = own_batch
                    st_lane["sub_name"] = own_batch
                    st_lane["sub_label"] = own_batch
                    st_lane["subtitle"] = f"Grading SKU {own_sku}"
                    st_lane["current_item"] = (
                        f"📐 [{own_batch}] Grading SKU {own_sku}" if own_batch else f"📐 Grading SKU {own_sku}"
                    )
                    st_lane["current"] = s2_done_all
                    st_lane["total"] = s2_tot_all
                    st_lane["completed_cards"] = s2_done_all
                    st_lane["total_cards"] = s2_tot_raw or s2_tot_all
                    if not st_lane.get("percent"):
                        st_lane["percent"] = s2_pct_all
                    if float(st_lane.get("active_elapsed_seconds") or 0.0) <= 0.0 and float(w_q.get("elapsed_sec") or 0.0) > 0.0:
                        st_lane["active_elapsed_seconds"] = round(float(w_q["elapsed_sec"]), 1)
                        st_lane["elapsed_seconds"] = st_lane["active_elapsed_seconds"]
                    if lk_p not in active_proc_ids:
                        active_processes.append({
                            "id": lk_p,
                            "title": str(st_lane.get("process_name") or st_lane.get("title") or lk_p),
                            "job_type": "stage2_polish",
                            "status": str(st_lane.get("status") or "RUNNING"),
                            "is_background": False,
                            "active_elapsed_seconds": float(st_lane.get("active_elapsed_seconds") or 0.0),
                            "paused_at_epoch": st_lane.get("paused_at_epoch", None),
                            "total_paused_seconds": float(st_lane.get("total_paused_seconds") or 0.0),
                            "proxy_profile": "",
                            "cloudflare_captcha_needed": False,
                            "cloudflare_captcha_ts": 0.0,
                            "cloudflare_alert_id": "",
                        })
                        active_proc_ids.add(lk_p)
                else:
                    cur_l_sku = str(st_lane.get("current_sku") or "").strip()
                    if not cur_l_sku or cur_l_sku in sibling_skus or st_lane.get("status") not in ("RUNNING", "PAUSED"):
                        st_lane["current_sku"] = ""
                        st_lane["subtitle"] = (
                            str(st_lane.get("subtitle") or st_lane.get("current_item") or "Idle")
                            if st_lane.get("status") in ("RUNNING", "PAUSED")
                            else "Idle"
                        )
                    else:
                        st_lane["subtitle"] = f"Grading SKU {cur_l_sku}"
        except Exception:
            pass

        def _parse_lane_ts_epoch(raw_ts: Any) -> Optional[float]:
            if isinstance(raw_ts, (int, float)):
                val_f = float(raw_ts)
                return val_f if val_f > 0 else None
            s_ts = str(raw_ts or "").strip()
            if not s_ts:
                return None
            try:
                return datetime.fromisoformat(s_ts.replace("Z", "+00:00")).timestamp()
            except Exception:
                pass
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
                try:
                    return datetime.strptime(s_ts, fmt).timestamp()
                except Exception:
                    continue
            return None

        for _lk_ps, _st_ps in safe_states.items():
            if not isinstance(_st_ps, dict):
                continue
            _st_u = str(_st_ps.get("status") or "").strip().upper()
            if _st_u in ("COMPLETED", "FAILED", "STOPPED", "INTERRUPTED"):
                _fin_ep = _parse_lane_ts_epoch(
                    _st_ps.get("finished_epoch")
                    or _st_ps.get("end_epoch")
                    or _st_ps.get("updated_at")
                )
                _st_ps["prior_session"] = bool(
                    _fin_ep is not None and _fin_ep < (_SERVER_BOOT_EPOCH - 1.0)
                )
            else:
                _st_ps["prior_session"] = False

        resumable_cps = _filter_checkpoints_for_active_lanes(resumable_cps, lane_states=safe_states)

        return {
            "lanes": safe_states,
            "logs": logs_by_lane,
            "inline_tasks": merged_inline,
            "background_tasks": bg_tasks,
            "recent_background_tasks": recent_bg_tasks,
            "active_processes": active_processes,
            "resumable_checkpoints": resumable_cps,
            "cloudflare_alert": cloudflare_alert,
            "active_queue_summary": active_q_summary,
            "runLogFiles": [],
            "server_boot_epoch": _SERVER_BOOT_EPOCH,
            "server_session_id": _SERVER_SESSION_ID,
        }
    except Exception as e:
        resumable_cps_err: list[dict] = []
        try:
            resumable_cps_err = _list_active_resumable_checkpoints()
        except Exception:
            resumable_cps_err = []
        return {
            "lanes": {},
            "logs": {},
            "inline_tasks": merged_inline,
            "background_tasks": bg_tasks,
            "recent_background_tasks": recent_bg_tasks,
            "active_processes": active_processes,
            "resumable_checkpoints": resumable_cps_err,
            "cloudflare_alert": cloudflare_alert,
            "error": str(e),
        }


_LANES_PROBE_TIMEOUT_SEC = 1.5
_LANES_REFRESH_INTERVAL_SEC = 0.5
_LANES_SNAPSHOT_PAIR: Optional[tuple[str, dict]] = None
_LANES_SNAPSHOT_UPDATED_AT: float = 0.0
_LANES_REFRESH_THREAD: Optional[threading.Thread] = None
_LANES_REFRESH_STOP = threading.Event()
_LANES_REFRESH_WAKE = threading.Event()
_LANES_REFRESH_START_LOCK = threading.Lock()
_LANES_PROBE_LOCK = threading.Lock()
_LANES_PROBE_INFLIGHT: dict[str, threading.Thread] = {}
_LANES_PROBE_CACHE: dict[str, Any] = {}


def _run_lanes_probe_bounded(probe_key: str, fn, fallback: Any, timeout_sec: float = _LANES_PROBE_TIMEOUT_SEC) -> Any:
    """
    Runs a potentially slow backend probe (`cli.get_all_lanes_state`, SQLite queue summary,
    checkpoint scan, log tailing) on a bounded helper thread with a hard `<=1.5s` timeout.
    Never spawns duplicate concurrent threads for the same `probe_key`; if a prior probe is
    still stuck, immediately returns the last known good value (or `fallback`).
    """
    done_ev = threading.Event()
    box: dict[str, Any] = {}

    with _LANES_PROBE_LOCK:
        existing = _LANES_PROBE_INFLIGHT.get(probe_key)
        if existing is not None and existing.is_alive():
            return _LANES_PROBE_CACHE.get(probe_key, fallback)

        def _runner():
            try:
                val = fn()
                box["value"] = val
                with _LANES_PROBE_LOCK:
                    _LANES_PROBE_CACHE[probe_key] = val
            except Exception:
                pass
            finally:
                with _LANES_PROBE_LOCK:
                    if _LANES_PROBE_INFLIGHT.get(probe_key) is threading.current_thread():
                        _LANES_PROBE_INFLIGHT.pop(probe_key, None)
                done_ev.set()

        th = threading.Thread(target=_runner, name=f"lanes-probe-{probe_key}", daemon=True)
        _LANES_PROBE_INFLIGHT[probe_key] = th
        th.start()

    if done_ev.wait(timeout=max(0.05, float(timeout_sec))) and "value" in box:
        return box["value"]
    with _LANES_PROBE_LOCK:
        return _LANES_PROBE_CACHE.get(probe_key, fallback)


def _build_empty_lanes_snapshot() -> dict:
    return {
        "lanes": {},
        "logs": {},
        "inline_tasks": [],
        "background_tasks": [],
        "recent_background_tasks": [],
        "active_processes": [],
        "resumable_checkpoints": [],
        "cloudflare_alert": {
            "needed": False,
            "ts": 0.0,
            "alert_id": "",
            "reason": "",
            "proxy_profile": "",
            "lane": "",
        },
        "active_queue_summary": {},
        "runLogFiles": [],
        "server_boot_epoch": _SERVER_BOOT_EPOCH,
        "server_session_id": _SERVER_SESSION_ID,
        "revision": "ln-0-init",
    }


_LIVE_JOBS_SNAPSHOT_PAIR: Optional[dict] = None


def _build_fast_initial_live_jobs_snapshot() -> dict:
    """
    Lock-free, non-blocking initial `/api/jobs/live` snapshot (<1ms) used while
    the background refresher thread is warming `_LIVE_JOBS_SNAPSHOT_PAIR`.
    Never imports `cli`, never reads disk state files, and never contends on
    `_CACHE_PREWARM_LOCK`, `_MEM_CACHE_LOCK`, or `_CHECKLIST_LOAD_LOCK`.
    """
    import sys as _sys

    jobs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    bg_active: list[dict[str, Any]] = []
    recent_bg: list[dict[str, Any]] = []
    try:
        ms_mod = _sys.modules.get("Core.maintenance_scheduler")
        if ms_mod is not None and hasattr(ms_mod, "get_active_background_tasks"):
            bg_active = list(ms_mod.get_active_background_tasks(include_recent_seconds=0.0) or [])
            if hasattr(ms_mod, "get_recent_background_tasks"):
                recent_bg = list(ms_mod.get_recent_background_tasks(recent_seconds=1800.0) or [])
            for bg in bg_active + recent_bg[:10]:
                if not isinstance(bg, dict):
                    continue
                rid = str(bg.get("run_id") or bg.get("task_id") or "")
                if not rid or rid in seen_ids:
                    continue
                seen_ids.add(rid)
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
                    "cancellable": bool(bg.get("cancellable") or bg.get("stoppable")),
                    "stoppable": bool(bg.get("stoppable") or bg.get("cancellable")),
                    "trigger": str(bg.get("trigger") or "background"),
                    "run_id": rid,
                    "source": "background",
                    "recent_logs": [str(x) for x in (bg.get("logs") or [])[-50:]],
                })
    except Exception:
        pass
    try:
        for it in _get_active_inline_tasks() or []:
            if not isinstance(it, dict):
                continue
            tid = str(it.get("task_id") or "")
            if not tid or tid in seen_ids:
                continue
            seen_ids.add(tid)
            st_raw = str(it.get("status") or "RUNNING").strip().upper()
            st_norm = "running" if st_raw in ("STARTING", "RUNNING") else ("failed" if st_raw == "FAILED" else "completed")
            jobs.append({
                "job_id": tid,
                "lane": tid,
                "job_type": str(it.get("job_type") or "inline_task"),
                "title": str(it.get("title") or tid),
                "icon": str(it.get("icon") or "⚙️"),
                "status": st_norm,
                "stage": str(it.get("current_item") or it.get("detail") or ""),
                "completed": int(it.get("current") or 0),
                "total": max(1, int(it.get("total") or 1)),
                "percent": round(float(it.get("percent") or 0.0), 1),
                "elapsed_seconds": int(it.get("elapsed_seconds") or 0),
                "updated_at": str(it.get("updated_at") or ""),
                "is_background": True,
                "source": "inline",
                "recent_logs": [str(x) for x in (it.get("logs") or [])[-50:]],
            })
    except Exception:
        pass
    active_id = next((j["job_id"] for j in jobs if j.get("status") == "running"), None)
    return {
        "ok": True,
        "revision": f"fast-{len(jobs)}-{active_id or 'idle'}",
        "active_job_id": active_id,
        "jobs": jobs,
        "background_tasks": bg_active,
        "recent_background_tasks": recent_bg,
    }


def get_cached_live_jobs_snapshot() -> dict:
    """Returns the latest non-blocking RAM snapshot of `/api/jobs/live`."""
    snap = _LIVE_JOBS_SNAPSHOT_PAIR
    if isinstance(snap, dict):
        return snap
    _LANES_REFRESH_WAKE.set()
    return _build_fast_initial_live_jobs_snapshot()


def _send_duplicate_job_409(handler, res_job: dict, fallback_job_type: str) -> bool:
    """Returns True and sends HTTP 409 if `res_job` indicates an in-flight duplicate job."""
    if not isinstance(res_job, dict) or not (res_job.get("already_running") or res_job.get("alreadyRunning")):
        return False
    handler._send_json(
        {
            "ok": False,
            "success": False,
            "already_running": True,
            "existing_lane": str(res_job.get("existing_lane") or res_job.get("lane") or ""),
            "existing_pid": int(res_job.get("existing_pid") or res_job.get("pid") or 0),
            "job_type": str(res_job.get("job_type") or fallback_job_type),
            "message": str(res_job.get("message") or f"{fallback_job_type} is already running."),
        },
        status=409,
        no_cache=True,
    )
    return True


def _fast_lanes_payload_after_dispatch(res_job: Optional[dict] = None) -> dict:
    """
    Returns a fresh lanes payload in <5ms after dispatching a background job by patching
    the newly-started lane into the cached RAM snapshot and waking the background refresher.
    """
    _bump_revision("lanes")
    wake_lanes_snapshot_refresher()
    pair = _LANES_SNAPSHOT_PAIR
    if isinstance(pair, tuple) and len(pair) == 2 and isinstance(pair[1], dict):
        snap_copy = dict(pair[1])
        lanes_map = dict(snap_copy.get("lanes") or {})
        target_lane = str((res_job or {}).get("lane") or "").strip()
        if target_lane:
            try:
                import cli as _cli_mod
                lane_st = _cli_mod.get_active_job_state(lane=target_lane)
                base_l = _cli_mod.base_lane_from_slot(target_lane)
                if base_l in lanes_map and isinstance(lanes_map[base_l], dict):
                    base_copy = dict(lanes_map[base_l])
                    if target_lane == base_l:
                        base_copy.update(lane_st)
                    workers = list(base_copy.get("parallel_workers") or [])
                    replaced = False
                    for idx_w, w in enumerate(workers):
                        if isinstance(w, dict) and str(w.get("lane") or "") == target_lane:
                            workers[idx_w] = lane_st
                            replaced = True
                            break
                    if not replaced:
                        workers.append(lane_st)
                    base_copy["parallel_workers"] = workers
                    lanes_map[base_l] = base_copy
            except Exception:
                pass
        snap_copy["lanes"] = lanes_map
        return snap_copy
    return _get_live_lanes_and_logs()


def _collect_live_lanes_snapshot_once() -> tuple[str, dict]:
    """
    Executes on the single background daemon thread (`_lanes_snapshot_refresher_loop`).
    Leaf probes are individually bounded; NEVER stamps a fresh revision onto a stale
    fallback payload so ETag/304 responses cannot freeze the UI.
    Also refreshes `_LIVE_JOBS_SNAPSHOT_PAIR` so `GET /api/jobs/live` is <1ms non-blocking.
    """
    global _LANES_SNAPSHOT_PAIR, _LANES_SNAPSHOT_UPDATED_AT, _LIVE_JOBS_SNAPSHOT_PAIR
    try:
        data = _get_live_lanes_and_logs()
    except Exception:
        data = None
    if not isinstance(data, dict):
        prev = _LANES_SNAPSHOT_PAIR
        if prev is not None:
            return prev
        data = _build_empty_lanes_snapshot()
        rev_l = str(data.get("revision") or "ln-0-init")
    else:
        data = dict(data)
        # Compute revision strictly from the returned snapshot content + registry counters
        # so stale data can NEVER be served under a fresh ETag.
        try:
            from Core.maintenance_scheduler import get_background_tasks_revision

            bg_rev = get_background_tasks_revision()
        except Exception:
            bg_rev = 0
        h_rev = hashlib.sha1()
        h_rev.update(f"c={_get_revision_counter('lanes')}|bg={bg_rev}".encode("utf-8"))
        for l_k, l_v in sorted((data.get("lanes") or {}).items()):
            if isinstance(l_v, dict):
                h_rev.update(
                    f"|{l_k}:{l_v.get('status')}:{l_v.get('current')}:{l_v.get('total')}:{l_v.get('updated_at')}".encode(
                        "utf-8"
                    )
                )
        for it in data.get("inline_tasks") or []:
            if isinstance(it, dict):
                h_rev.update(f"|inl:{it.get('task_id')}:{it.get('status')}:{it.get('current')}:{it.get('updated_at')}".encode("utf-8"))
        for bg in data.get("background_tasks") or []:
            if isinstance(bg, dict):
                h_rev.update(f"|bg:{bg.get('run_id')}:{bg.get('status')}:{bg.get('current')}:{len(bg.get('logs') or [])}".encode("utf-8"))
        for rbg in data.get("recent_background_tasks") or []:
            if isinstance(rbg, dict):
                h_rev.update(f"|rbg:{rbg.get('run_id')}:{rbg.get('status')}:{rbg.get('finished_epoch')}".encode("utf-8"))
        for ln_k, ln_arr in sorted((data.get("logs") or {}).items()):
            if isinstance(ln_arr, list):
                last_l = ln_arr[-1] if ln_arr else ""
                h_rev.update(f"|lg:{ln_k}:{len(ln_arr)}:{last_l}".encode("utf-8"))
        rev_l = f"ln-{_get_revision_counter('lanes')}-{h_rev.hexdigest()[:16]}"
        data["revision"] = rev_l

    try:
        from Core.health_checks import build_live_jobs

        _LIVE_JOBS_SNAPSHOT_PAIR = build_live_jobs()
    except Exception:
        pass

    pair = (str(rev_l), data)
    _LANES_SNAPSHOT_PAIR = pair
    _LANES_SNAPSHOT_UPDATED_AT = time.time()
    return pair


def _lanes_snapshot_refresher_loop() -> None:
    while not _LANES_REFRESH_STOP.is_set() and not _SHUTDOWN_EVENT.is_set():
        try:
            _collect_live_lanes_snapshot_once()
        except Exception:
            pass
        _LANES_REFRESH_WAKE.wait(timeout=_LANES_REFRESH_INTERVAL_SEC)
        _LANES_REFRESH_WAKE.clear()


def _ensure_lanes_snapshot_refresher_started() -> None:
    global _LANES_REFRESH_THREAD
    th = _LANES_REFRESH_THREAD
    if th is not None and th.is_alive():
        return
    with _LANES_REFRESH_START_LOCK:
        th = _LANES_REFRESH_THREAD
        if th is not None and th.is_alive():
            return
        _LANES_REFRESH_STOP.clear()
        th = threading.Thread(
            target=_lanes_snapshot_refresher_loop,
            name="tabulas-lanes-snapshot-refresher",
            daemon=True,
        )
        _LANES_REFRESH_THREAD = th
        th.start()


def wake_lanes_snapshot_refresher() -> None:
    _ensure_lanes_snapshot_refresher_started()
    _LANES_REFRESH_WAKE.set()


def stop_lanes_snapshot_refresher() -> None:
    _LANES_REFRESH_STOP.set()
    _LANES_REFRESH_WAKE.set()


def get_cached_lanes_snapshot() -> tuple[str, dict]:
    """
    Strictly lock-free `<1ms` RAM read used by `GET /api/lanes`.
    NEVER performs disk I/O, SQLite opens, subprocess calls, or blocking locks on the HTTP thread.
    """
    _ensure_lanes_snapshot_refresher_started()
    pair = _LANES_SNAPSHOT_PAIR
    if pair is not None:
        return pair
    _LANES_REFRESH_WAKE.set()
    empty = _build_empty_lanes_snapshot()
    return (str(empty["revision"]), empty)


def _normalize_player_alnum(name: str) -> str:
    from Core.config import strip_accents
    return re.sub(r"[^a-z0-9]+", "", strip_accents(str(name or "")).lower())


def _build_unique_checklist_map(chk_df) -> tuple[dict[tuple[str, str, str], dict], set[tuple[str, str, str]]]:
    """Index Master_Checklist rows by exact (Set, Subset, Card Number), excluding ambiguous multi-row keys."""
    from Core.database import normalize_set_name
    counts: dict[tuple[str, str, str], int] = {}
    first_row: dict[tuple[str, str, str], dict] = {}
    if chk_df is None or chk_df.empty:
        return {}, set()
    for _, row in chk_df.iterrows():
        s_val = normalize_set_name(row.get("Set"))
        sub_val = str(row.get("Subset") or "Base").strip() or "Base"
        cn_val = str(row.get("Card Number") or "").strip().lstrip("#")
        if not s_val or not cn_val:
            continue
        key = (s_val, sub_val, cn_val)
        counts[key] = counts.get(key, 0) + 1
        if key not in first_row:
            first_row[key] = {
                "Set": s_val,
                "Subset": sub_val,
                "Card Number": cn_val,
                "Player": str(row.get("Player") or "").strip(),
                "Team": str(row.get("Team") or "").strip(),
            }
    ambiguous = {k for k, c in counts.items() if c > 1}
    unique_map = {k: v for k, v in first_row.items() if k not in ambiguous}
    return unique_map, ambiguous


def _audit_inventory_names_against_checklist(inv_df=None, chk_df=None) -> dict:
    """Compare Inventory SKUs against unambiguous Master_Checklist rows by exact (Set, Subset, Card Number)."""
    from Core.database import load_inventory_df, normalize_set_name

    if inv_df is None:
        inv_df = load_inventory_df()
    if chk_df is None:
        chk_df = _get_cached_checklist_df()

    unique_map, ambiguous_keys = _build_unique_checklist_map(chk_df)
    mismatches: list[dict] = []
    matched_unique = 0
    ambiguous_skipped = 0
    unmatched_skipped = 0
    name_mismatch_count = 0
    punctuation_only_count = 0

    if inv_df is not None and not inv_df.empty:
        for _, row in inv_df.iterrows():
            sku_str = str(row.get("SKU") or "").strip()
            s_val = normalize_set_name(row.get("Set"))
            sub_val = str(row.get("Subset") or "Base").strip() or "Base"
            cn_val = str(row.get("Card Number") or "").strip().lstrip("#")
            key = (s_val, sub_val, cn_val)
            if key in ambiguous_keys:
                ambiguous_skipped += 1
                continue
            chk_rec = unique_map.get(key)
            if not chk_rec:
                unmatched_skipped += 1
                continue

            matched_unique += 1
            inv_player = str(row.get("Player") or "").strip()
            chk_player = str(chk_rec.get("Player") or "").strip()
            if not chk_player or inv_player == chk_player:
                continue

            if _normalize_player_alnum(inv_player) == _normalize_player_alnum(chk_player):
                cat = "punctuation_only"
                punctuation_only_count += 1
            else:
                cat = "name_mismatch"
                name_mismatch_count += 1

            mismatches.append({
                "sku": sku_str,
                "set": s_val,
                "subset": sub_val,
                "card_number": cn_val,
                "current_player": inv_player,
                "checklist_player": chk_player,
                "current_team": str(row.get("Team") or "").strip(),
                "checklist_team": str(chk_rec.get("Team") or "").strip(),
                "category": cat,
                "front_file": str(row.get("Front_File") or "").strip(),
                "back_file": str(row.get("Back_File") or "").strip(),
                "corners_file": str(row.get("Corners_File") or "").strip(),
            })

    return {
        "success": True,
        "total_inventory": int(len(inv_df)) if inv_df is not None else 0,
        "matched_unique": matched_unique,
        "ambiguous_skipped": ambiguous_skipped,
        "unmatched_skipped": unmatched_skipped,
        "mismatch_count": len(mismatches),
        "name_mismatch_count": name_mismatch_count,
        "punctuation_only_count": punctuation_only_count,
        "mismatches": mismatches,
    }


def _atomic_rename_file(src: Path, dst: Path) -> bool:
    """Atomically rename/move `src` to `dst` (handles Windows case-only renames and cross-device fallback)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_parent_res = src.parent.resolve()
    dst_parent_res = dst.parent.resolve()
    if src_parent_res == dst_parent_res and src.name == dst.name:
        return False

    if src_parent_res == dst_parent_res and src.name.lower() == dst.name.lower():
        tmp_path = dst.parent / f".{dst.name}.{uuid.uuid4().hex[:8]}.tmp"
        os.replace(src, tmp_path)
        os.replace(tmp_path, dst)
        return True

    try:
        os.replace(src, dst)
        return True
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        tmp_path = dst.parent / f".{dst.name}.{uuid.uuid4().hex[:8]}.tmp"
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
        src.unlink()
        return True


def _repair_inventory_names_from_checklist(
    skus: list[str] | None = None,
    repair_all: bool = False,
    category: str = "all",
) -> dict:
    """Update Inventory Player/Team from unambiguous Master_Checklist rows and atomically rename _F/_B/_C images."""
    from Core.config import (
        INVENTORY_FILE,
        REVIEWED_CARDS_DIR,
        build_card_image_filenames,
        sanitize_filename_part,
    )
    from Core.database import (
        _index_reviewed_cards_by_sku,
        load_inventory_df,
        normalize_set_name,
        save_inventory_df,
    )

    target_skus = {str(s).strip() for s in (skus or []) if str(s or "").strip()}
    if not repair_all and not target_skus:
        raise ValueError("Provide a non-empty list of SKUs or set all=true.")

    cat_filter = str(category or "all").strip().lower()
    repaired_skus: list[str] = []
    renamed_files: list[dict] = []
    errors: list[dict] = []

    inv_lock = INVENTORY_FILE.with_suffix(".csv.lock")
    with interprocess_file_lock(inv_lock, timeout=30.0):
        inv_df = load_inventory_df()
        chk_df = _get_cached_checklist_df()
        unique_map, ambiguous_keys = _build_unique_checklist_map(chk_df)
        if inv_df.empty or not unique_map:
            return {
                "success": True,
                "repaired_count": 0,
                "renamed_files_count": 0,
                "repaired_skus": [],
                "renamed_files": [],
                "errors": [],
            }

        sku_file_index = _index_reviewed_cards_by_sku()
        changed_any = False

        for idx, row in inv_df.iterrows():
            sku_str = str(row.get("SKU") or "").strip()
            if not repair_all and sku_str not in target_skus:
                continue

            s_val = normalize_set_name(row.get("Set"))
            sub_val = str(row.get("Subset") or "Base").strip() or "Base"
            cn_val = str(row.get("Card Number") or "").strip().lstrip("#")
            key = (s_val, sub_val, cn_val)
            if key in ambiguous_keys:
                continue
            chk_rec = unique_map.get(key)
            if not chk_rec:
                continue

            inv_player = str(row.get("Player") or "").strip()
            chk_player = str(chk_rec.get("Player") or "").strip()
            if not chk_player or inv_player == chk_player:
                continue

            row_cat = "punctuation_only" if _normalize_player_alnum(inv_player) == _normalize_player_alnum(chk_player) else "name_mismatch"
            if repair_all and cat_filter in ("name_mismatch", "punctuation_only") and row_cat != cat_filter:
                continue

            chk_team = str(chk_rec.get("Team") or "").strip()
            inv_df.at[idx, "Player"] = chk_player
            if chk_team:
                inv_df.at[idx, "Team"] = chk_team
            changed_any = True
            repaired_skus.append(sku_str)

            new_f, new_b, new_c = build_card_image_filenames(s_val, sub_val, cn_val, chk_player, sku_str)
            set_dir = REVIEWED_CARDS_DIR / sanitize_filename_part(s_val)

            for side_tag, col_name, new_fname in (
                ("F", "Front_File", new_f),
                ("B", "Back_File", new_b),
                ("C", "Corners_File", new_c),
            ):
                old_val = str(row.get(col_name) or "").strip()
                src_path = None
                if old_val:
                    cand_abs = Path(old_val)
                    if cand_abs.is_absolute() and cand_abs.exists():
                        src_path = cand_abs
                    else:
                        cand_rel = set_dir / Path(old_val).name
                        if cand_rel.exists():
                            src_path = cand_rel
                if src_path is None:
                    idx_path = sku_file_index.get((sku_str, side_tag))
                    if idx_path is not None and idx_path.exists():
                        src_path = idx_path

                if src_path is not None and src_path.exists():
                    dst_path = set_dir / new_fname
                    try:
                        did_rename = _atomic_rename_file(src_path, dst_path)
                        inv_df.at[idx, col_name] = new_fname
                        if did_rename:
                            renamed_files.append({
                                "sku": sku_str,
                                "side": side_tag,
                                "old_file": src_path.name,
                                "new_file": dst_path.name,
                            })
                            _log_ui_action_to_file(
                                "Maintenance",
                                "Inventory Name Repair",
                                f"{sku_str} [{side_tag}]: {src_path.name} -> {dst_path.name}",
                            )
                    except Exception as exc:
                        errors.append({"sku": sku_str, "side": side_tag, "error": str(exc)})

        if changed_any:
            save_inventory_df(inv_df)
            with _MEM_CACHE_LOCK:
                _INV_MEM_CACHE["mtime"] = -1.0

    return {
        "success": True,
        "repaired_count": len(repaired_skus),
        "renamed_files_count": len(renamed_files),
        "repaired_skus": repaired_skus,
        "renamed_files": renamed_files,
        "errors": errors,
    }


def _load_tracked_sets_list() -> list[dict]:
    from Core.config import DEAD_BACKS_CACHE_PATH, DEAD_FRONTS_CACHE_PATH, format_display_set_name, normalize_brand_name
    from Core.release_date_sync import load_release_dates_store, lookup_cached_release_date
    from Core.scraper_engine import (
        _stat_mtime_size,
        format_release_date_display,
        get_tracked_set_queue_metrics,
        is_pre_release_set,
        load_tracked_sets_meta,
        normalize_release_date,
        sort_sets_by_release_date,
    )
    from Core.tcdb_directory import canonical_tcdb_sid

    meta = load_tracked_sets_meta(prioritize=True)
    rel_store = load_release_dates_store()
    db_mt, _ = _stat_mtime_size(DEAD_BACKS_CACHE_PATH)
    df_mt, _ = _stat_mtime_size(DEAD_FRONTS_CACHE_PATH)

    items: list[dict] = []
    for u, m in meta.items():
        fn = m.get("folder_name", "")
        disp_name = format_display_set_name(fn)
        chk_title = str(m.get("checklist_set_name") or disp_name).strip()
        rel_iso = normalize_release_date(str(m.get("release_date") or ""))
        rel_unrel = str(m.get("release_status") or "").strip().lower() == "pre-release"
        if not rel_iso:
            cached_rel = lookup_cached_release_date(
                set_name=chk_title or disp_name,
                tcdb_url=u,
                store=rel_store,
            )
            if cached_rel.get("release_date"):
                rel_iso = cached_rel["release_date"]
            if not rel_unrel and str(cached_rel.get("release_status") or "").lower() == "pre-release":
                rel_unrel = True
        rel_disp = format_release_date_display(rel_iso)
        rel_status = "Pre-Release" if is_pre_release_set(rel_iso, is_unreleased_flag=rel_unrel) else ""
        try:
            q_metrics = get_tracked_set_queue_metrics(
                set_url=u,
                folder_name=fn,
                chk_title=chk_title,
                dead_backs_mtime=db_mt,
                dead_fronts_mtime=df_mt,
            )
        except Exception:
            q_metrics = {"subset_updates_needed": 0, "missing_fronts": 0, "missing_backs": 0}

        items.append({
            "SID": canonical_tcdb_sid(sid=m.get("sid"), url=u),
            "Folder_Name": fn,
            "Display_Name": disp_name,
            "Checklist_Set_Name": chk_title,
            "Sport": m.get("sport", "Baseball"),
            "Year": m.get("year", ""),
            "Manufacturer": normalize_brand_name(chk_title or disp_name, url=u, existing_mfg=m.get("manufacturer", "")),
            "Checklist_Source": m.get("checklist_source", "Auto"),
            "Last_Scraped": m.get("last_scraped", "") or "NEVER",
            "Last_Upgraded": m.get("last_upgraded", "") or "NEVER",
            "Release_Date": rel_iso,
            "Release_Date_Display": rel_disp,
            "Release_Status": rel_status,
            "release_date": rel_iso,
            "release_date_display": rel_disp,
            "Subset_Updates_Needed": q_metrics["subset_updates_needed"],
            "Missing_Fronts": q_metrics["missing_fronts"],
            "Missing_Backs": q_metrics["missing_backs"],
            "TCDB_URL": u,
        })
    return sort_sets_by_release_date(items, date_key="Release_Date", name_key="Display_Name")


def _save_tracked_sets_list(
    items: list[dict],
    *,
    allow_shrink: bool = False,
    deleted_urls: Optional[list[str]] = None,
) -> dict:
    from Core.config import normalize_brand_name
    from Core.scraper_engine import is_pre_release_set, normalize_release_date, save_all_tracked_sets
    from Core.tcdb_directory import deduplicate_tracked_sets

    del_urls_clean = [str(u).strip() for u in (deleted_urls or []) if str(u or "").strip()]
    valid_items = [
        r for r in (items or [])
        if isinstance(r, dict)
        and str(r.get("TCDB_URL") or "").strip()
        and str(r.get("Folder_Name") or "").strip()
    ]
    deduped_items, removed_rows, stats = deduplicate_tracked_sets(valid_items, prefer_latest_scraped=True)

    new_dict = {}
    for r in deduped_items:
        u = str(r.get("TCDB_URL") or "").strip()
        fn = str(r.get("Folder_Name") or "").strip().replace(" ", "_")
        if not u or not fn:
            continue
        rel_iso = normalize_release_date(str(r.get("Release_Date") or ""))
        rel_unrel = str(r.get("Release_Status") or "").strip().lower() == "pre-release"
        new_dict[u] = {
            "folder_name": fn,
            "sport": str(r.get("Sport") or "Baseball").strip(),
            "year": str(r.get("Year") or "").strip(),
            "manufacturer": normalize_brand_name(fn, url=u, existing_mfg=str(r.get("Manufacturer") or "").strip()),
            "checklist_source": str(r.get("Checklist_Source") or "Auto").strip(),
            "last_scraped": "" if str(r.get("Last_Scraped", "")).upper() == "NEVER" else str(r.get("Last_Scraped", "")),
            "last_upgraded": "" if str(r.get("Last_Upgraded", "")).upper() == "NEVER" else str(r.get("Last_Upgraded", "")),
            "release_date": rel_iso,
            "release_status": "Pre-Release" if is_pre_release_set(rel_iso, is_unreleased_flag=rel_unrel) else "",
        }
    replace_flag = bool(allow_shrink) or not (del_urls_clean and not new_dict)
    saved_map = save_all_tracked_sets(
        new_dict,
        allow_shrink=bool(allow_shrink),
        deleted_urls=del_urls_clean or None,
        replace_existing=replace_flag,
    )
    with _MEM_CACHE_LOCK:
        _DIR_MEM_CACHE["mtime"] = -1.0
    removed_count = len(removed_rows)
    saved_n = len(saved_map)
    msg = (
        f"Saved {saved_n} set(s); skipped {removed_count} duplicate SID/set row(s)."
        if removed_count > 0
        else f"Saved {saved_n} set(s) to tracked_sets.json."
    )
    return {
        "saved_count": saved_n,
        "removed_duplicates": removed_count,
        "skipped_duplicates": removed_count,
        "stats": stats,
        "message": msg,
    }


def _build_dashboard_summary() -> dict:
    """
    Fast, read-only Home Dashboard telemetry endpoint built purely from cached
    inventory, tracked sets, rate learner stats, and Listing_Drafts.csv — ZERO
    recursive media scans and ZERO external HTTP requests.
    """
    from datetime import datetime
    from Core.config import sanitize_filename_part

    def _safe_float(v, default: float = 0.0) -> float:
        try:
            s = str(v or "").strip().replace("$", "").replace(",", "")
            return float(s) if s else default
        except Exception:
            return default

    # 1. Tracked sets missing checklists (Last_Scraped blank/NEVER or CSV absent on disk)
    tracked_sets: list[dict] = []
    try:
        tracked_sets = _load_tracked_sets_list()
    except Exception:
        tracked_sets = []

    existing_csv_stems: set[str] = set()
    try:
        if SET_CHECKLISTS_DIR.exists():
            existing_csv_stems = {p.stem.strip().lower() for p in SET_CHECKLISTS_DIR.glob("*.csv") if p.is_file()}
    except Exception:
        existing_csv_stems = set()

    never_scraped_sets: list[dict] = []
    for ts in tracked_sets:
        folder_name = str(ts.get("Folder_Name") or "").strip()
        set_name = folder_name.replace("_", " ").strip()
        last_scraped = str(ts.get("Last_Scraped") or "").strip()
        cand_stems = {
            sanitize_filename_part(set_name).lower(),
            sanitize_filename_part(folder_name).lower(),
            folder_name.lower(),
            set_name.lower(),
        }
        has_csv = bool(existing_csv_stems.intersection(cand_stems))
        if (not last_scraped) or (last_scraped.upper() == "NEVER") or (not has_csv):
            never_scraped_sets.append({
                "setName": set_name or folder_name,
                "folderName": folder_name,
                "sport": str(ts.get("Sport") or "Baseball").strip(),
                "year": str(ts.get("Year") or "").strip(),
                "url": str(ts.get("TCDB_URL") or "").strip(),
            })

    # 2. Tracked sets with remaining TCDB reference front images to download
    sets_needing_images: list[dict] = []
    try:
        from Core.rate_learner import get_rate_learner
        rl_summary = get_rate_learner().get_dashboard_summary() or {}
        set_stats = rl_summary.get("setStats") or []
        stats_lookup: dict[str, dict] = {}
        for st in set_stats:
            if not isinstance(st, dict):
                continue
            sk = str(st.get("set_key") or "").strip().lower()
            sn = str(st.get("set_name") or "").strip().lower()
            for k in (sk, sn, sk.replace("_", " "), sn.replace(" ", "_"), sanitize_filename_part(sn).lower()):
                if k:
                    stats_lookup[k] = st

        seen_img_sets: set[str] = set()
        for ts in tracked_sets:
            folder_name = str(ts.get("Folder_Name") or "").strip()
            set_name = folder_name.replace("_", " ").strip()
            dedupe_k = (folder_name or set_name).lower()
            if not dedupe_k or dedupe_k in seen_img_sets:
                continue
            seen_img_sets.add(dedupe_k)
            st = None
            for k in (
                folder_name.lower(),
                set_name.lower(),
                sanitize_filename_part(set_name).lower(),
                sanitize_filename_part(folder_name).lower(),
            ):
                if k in stats_lookup:
                    st = stats_lookup[k]
                    break
            if not st:
                continue
            imaged = int(st.get("imaged_cards_on_tcdb", 0) or 0)
            fronts = int(st.get("fronts_downloaded", 0) or 0)
            total_cards = int(st.get("total_cards", 0) or 0)
            if imaged > fronts:
                sets_needing_images.append({
                    "setName": set_name or str(st.get("set_name") or folder_name),
                    "totalCards": total_cards,
                    "imagedOnTcdb": imaged,
                    "frontsDownloaded": fronts,
                    "remainingImages": imaged - fronts,
                })
        sets_needing_images.sort(key=lambda x: (-int(x["remainingImages"]), str(x["setName"])))
    except Exception:
        sets_needing_images = []

    # 3. Cached inventory-derived KPIs & workflow counts
    inv_rows = _get_cached_inventory_records()
    grading_candidates_count = 0
    grading_upside_total = 0.0
    unprinted_labels_count = 0

    drafted_skus: set[str] = set()
    try:
        from Core.sales_engine import load_listing_drafts_df
        df_drafts = load_listing_drafts_df()
        if df_drafts is not None and not df_drafts.empty and "SKU" in df_drafts.columns:
            drafted_skus = {str(s).strip() for s in df_drafts["SKU"].tolist() if str(s).strip()}
    except Exception:
        drafted_skus = set()

    from Core.database import resolve_print_label_value
    sellable_missing_drafts_count = 0
    for r in inv_rows:
        if resolve_print_label_value(r) == "Yes":
            unprinted_labels_count += 1

        status_low = str(r.get("Status") or "").strip().lower()
        if status_low == "sold":
            continue

        rec_act = str(r.get("Recommended_Action") or "").strip().upper()
        max_gain = _safe_float(r.get("Max_Net_Gain"), 0.0)
        if rec_act.startswith("GRADE") or rec_act.startswith("PC SLAB") or max_gain > 0.0:
            grading_candidates_count += 1
            if max_gain > 0.0:
                grading_upside_total += max_gain

        hold_low = str(r.get("Hold_Tag") or "").strip().lower()
        is_pc = ("personal collection" in hold_low) or ("(pc)" in hold_low) or (hold_low == "pc") or (status_low == "pc / hold")
        sku_str = str(r.get("SKU") or "").strip()
        if (not is_pc) and sku_str and (sku_str not in drafted_skus):
            sellable_missing_drafts_count += 1

    live_alerts_payload = {"alerts": [], "summary": {"total": 0, "grading_opportunities": 0, "stale_or_needs_revalue": 0, "pricing_anomalies": 0}}
    try:
        from Core.valuation_store import compute_live_urgent_alerts

        live_alerts_payload = compute_live_urgent_alerts(
            inv_rows,
            alert_settings=_read_json_file(MARKET_SETTINGS_FILE, {}),
            v2_db_path=_DEFAULT_VALUATION_DB_PATH,
        )
    except Exception:
        pass

    return {
        "neverScrapedSets": never_scraped_sets,
        "setsNeedingImages": sets_needing_images,
        "gradingCandidatesCount": grading_candidates_count,
        "gradingUpsideTotal": round(grading_upside_total, 2),
        "unprintedLabelsCount": unprinted_labels_count,
        "sellableMissingDraftsCount": sellable_missing_drafts_count,
        "alerts": live_alerts_payload.get("alerts") or [],
        "alertBreakdown": live_alerts_payload.get("summary") or {},
        "generatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _resolve_batch_preview_fallback(batches_root: Path, rel_part: str) -> Path | None:
    """
    When Stage-1 Fast ID mode leaves full-DPI files in Incoming_Scans, `/static/batches/<batch>/<file>`
    falls back seamlessly to `<BATCHES_DIR>/<batch>/<preview_f_path or preview_b_path>`.
    """
    clean_rel = str(rel_part or "").replace("\\", "/").lstrip("/")
    if "/" not in clean_rel:
        return None
    batch_name, file_rel = clean_rel.split("/", 1)
    if not batch_name or not file_rel:
        return None
    bdir = batches_root / batch_name
    if not bdir.is_dir():
        return None

    fname = Path(file_rel).name
    side = ""
    sku = ""
    m_uni = re.search(r"_\[(\d+)\]_([FB])\.[a-z0-9]+$", fname, re.IGNORECASE)
    if m_uni:
        sku, side = m_uni.group(1), m_uni.group(2).upper()
    else:
        m_leg = re.search(r"(?:^|_)(\d{7})_([FB])\.[a-z0-9]+$", fname, re.IGNORECASE)
        if m_leg:
            sku, side = m_leg.group(1), m_leg.group(2).upper()

    meta_p = bdir / "batch_items_metadata.json"
    if meta_p.is_file():
        try:
            raw_meta = json.loads(meta_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw_meta, dict):
                matched_entry = raw_meta.get(sku) if sku else None
                matched_side = side
                if not isinstance(matched_entry, dict):
                    for m_k, m_v in raw_meta.items():
                        if not isinstance(m_v, dict):
                            continue
                        if str(m_v.get("deferred_front_file") or "").strip() == fname:
                            matched_entry = m_v
                            matched_side = "F"
                            sku = sku or str(m_v.get("sku") or m_k)
                            break
                        if str(m_v.get("deferred_back_file") or "").strip() == fname:
                            matched_entry = m_v
                            matched_side = "B"
                            sku = sku or str(m_v.get("sku") or m_k)
                            break
                if isinstance(matched_entry, dict):
                    prev_rel = str(
                        matched_entry.get("preview_b_path" if matched_side == "B" else "preview_f_path") or ""
                    ).strip().lstrip("/\\")
                    if prev_rel:
                        cand_p = bdir / prev_rel
                        if cand_p.is_file():
                            return cand_p
        except Exception:
            pass

    if sku and side in ("F", "B"):
        for ext_cand in (".webp", ".jpg", ".jpeg", ".png"):
            cand_p = bdir / "_previews" / f"{sku}_{side}{ext_cand}"
            if cand_p.is_file():
                return cand_p
    return None


def _forward_scope_and_fast_id_fields(payload: dict, job_payload: dict) -> dict:
    """Forwards `scope_filters`, `batch_scope_filters`, and `fast_id_only` (snake/camelCase) into `job_payload`."""
    if not isinstance(payload, dict) or not isinstance(job_payload, dict):
        return job_payload
    sf_val = payload.get("scope_filters") if "scope_filters" in payload else payload.get("scopeFilters")
    if sf_val is None and "scopeFilters" in job_payload:
        sf_val = job_payload.get("scopeFilters")
    if sf_val is not None and "scope_filters" not in job_payload:
        job_payload["scope_filters"] = sf_val

    bsf_val = payload.get("batch_scope_filters") if "batch_scope_filters" in payload else payload.get("batchScopeFilters")
    if bsf_val is None and "batchScopeFilters" in job_payload:
        bsf_val = job_payload.get("batchScopeFilters")
    if bsf_val is not None and "batch_scope_filters" not in job_payload:
        job_payload["batch_scope_filters"] = bsf_val

    if "fast_id_only" in payload and "fast_id_only" not in job_payload:
        job_payload["fast_id_only"] = bool(payload.get("fast_id_only"))
    elif "fastIdOnly" in payload and "fast_id_only" not in job_payload:
        job_payload["fast_id_only"] = bool(payload.get("fastIdOnly"))
    elif "fastIdOnly" in job_payload and "fast_id_only" not in job_payload:
        job_payload["fast_id_only"] = bool(job_payload.get("fastIdOnly"))
    return job_payload


DEV_AND_UNDO_ROUTE_PREFIXES = (
    "/api/inventory/committed-batches",
    "/api/inventory/undo-commit",
    "/api/inventory/edit-sku",
    "/api/dev/orphan-collection-images",
    "/api/dev/inventory-audit",
    "/api/dev/checklist-cleanup",
    "/api/dev/memory-stats",
    "/api/dev/purge-memory",
    "/api/system/shutdown",
    "/api/shutdown",
    "/api/review/guided",
)
_UNDO_MEMORY_ROUTE_PREFIXES = DEV_AND_UNDO_ROUTE_PREFIXES


def _get_allowed_raw_scan_roots() -> list[Path]:
    import Core.config as _cfg

    roots: list[Path] = []
    for p in (
        BATCHES_DIR, INPUT_PATH, FALLBACK_SCAN_PATH, ARCHIVE_SCAN_PATH,
        getattr(_cfg, "BATCHES_DIR", None),
        getattr(_cfg, "INPUT_PATH", None),
        getattr(_cfg, "FALLBACK_SCAN_PATH", None),
        getattr(_cfg, "ARCHIVE_SCAN_PATH", None),
    ):
        if p is not None:
            p_obj = Path(p)
            if p_obj not in roots:
                roots.append(p_obj)
    return roots


_MOBILE_SESSION_COOKIE_NAME = "tabulas_mob_sess"


def _is_public_static_shell_get_route(route: str) -> bool:
    """
    Strictly whitelists static UI shell routes containing zero user data so remote
    Tailscale / LAN browsers can bootstrap `App.jsx` and exchange `?mobile_token=...`
    for an `HttpOnly` session cookie.
    """
    if route in ("/", "/index.html", "/favicon.ico"):
        return True
    if route.startswith("/api/vendor/"):
        fname = route[len("/api/vendor/"):].strip().strip("/\\")
        if fname and "/" not in fname and "\\" not in fname and fname in _VENDOR_SCRIPT_MAP:
            return True
    if route.startswith("/static/dist/"):
        rel = route[len("/static/dist/"):].strip().strip("/\\")
        if rel and ".." not in rel and "\\" not in rel:
            return True
    return False


def _extract_mobile_session_cookie(raw_cookie_header: str) -> str:
    if not raw_cookie_header or _MOBILE_SESSION_COOKIE_NAME not in raw_cookie_header:
        return ""
    try:
        jar = SimpleCookie()
        jar.load(raw_cookie_header)
        morsel = jar.get(_MOBILE_SESSION_COOKIE_NAME)
        if morsel is not None:
            return str(morsel.value or "").strip()
    except Exception:
        pass
    for part in raw_cookie_header.split(";"):
        piece = part.strip()
        if piece.startswith(f"{_MOBILE_SESSION_COOKIE_NAME}="):
            return piece[len(_MOBILE_SESSION_COOKIE_NAME) + 1:].strip().strip('"')
    return ""


def _sanitize_json_key(key) -> str:
    if isinstance(key, str):
        return key
    if key is None:
        return "null"
    if isinstance(key, bool):
        return "true" if key else "false"
    try:
        from Core.secret_vault import REDACTED_PLACEHOLDER, SecretValue

        if isinstance(key, SecretValue):
            return REDACTED_PLACEHOLDER
    except Exception:
        pass
    if isinstance(key, os.PathLike):
        return os.fspath(key)
    clean_k = _sanitize_for_strict_json(key)
    return "null" if clean_k is None else str(clean_k)


def _sanitize_for_strict_json(obj):
    """
    Fast recursive sanitizer ensuring 100% RFC-8259 strict JSON compatibility (`allow_nan=False`):
      - `float` / `np.floating` / `Decimal` NaN, +Inf, -Inf -> `None`
      - `np.integer` -> Python `int`
      - `np.bool_` -> Python `bool`
      - `np.ndarray` / `pd.Series` / `pd.Index` / `set` / `tuple` -> sanitized `list`
      - `pd.NA` / `pd.NaT` -> `None`
      - `Path` (`os.PathLike`) -> `str`
      - `SecretValue` -> `"[REDACTED_SECRET]"`
    """
    if obj is None or isinstance(obj, bool) or isinstance(obj, str):
        return obj
    t = type(obj)
    if t is int:
        return obj
    if t is float:
        return obj if math.isfinite(obj) else None
    if t is dict:
        return {_sanitize_json_key(k): _sanitize_for_strict_json(v) for k, v in obj.items()}
    if t is list or t is tuple:
        return [_sanitize_for_strict_json(x) for x in obj]

    t_name = t.__name__
    if t_name in ("NAType", "NaTType"):
        return None
    if t_name == "SecretValue":
        return "[REDACTED_SECRET]"

    if isinstance(obj, dict):
        return {_sanitize_json_key(k): _sanitize_for_strict_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_sanitize_for_strict_json(x) for x in obj]
    if isinstance(obj, os.PathLike):
        return os.fspath(obj)
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, float):
        f_val = float(obj)
        return f_val if math.isfinite(f_val) else None
    if isinstance(obj, _Decimal):
        try:
            f_dec = float(obj)
            return f_dec if math.isfinite(f_dec) else None
        except Exception:
            return None
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return bytes(obj).decode("utf-8", errors="replace")

    # NumPy / Pandas scalar & container types
    mod_name = getattr(t, "__module__", "") or ""
    if mod_name.startswith("numpy"):
        if hasattr(obj, "tolist") and hasattr(obj, "ndim"):
            if getattr(obj, "ndim", 0) == 0:
                return _sanitize_for_strict_json(obj.item())
            return [_sanitize_for_strict_json(x) for x in obj.tolist()]
        if hasattr(obj, "item"):
            return _sanitize_for_strict_json(obj.item())
    if mod_name.startswith("pandas"):
        try:
            import pandas as _pd

            if obj is _pd.NA or obj is _pd.NaT:
                return None
            if isinstance(obj, _pd.DataFrame):
                return [_sanitize_for_strict_json(r) for r in obj.to_dict(orient="records")]
            if isinstance(obj, (_pd.Series, _pd.Index)):
                return [_sanitize_for_strict_json(x) for x in obj.tolist()]
            if isinstance(obj, _pd.Timestamp):
                return None if _pd.isna(obj) else obj.isoformat()
        except Exception:
            pass

    if isinstance(obj, (_dt_datetime, _dt_date, _dt_time)):
        try:
            return obj.isoformat()
        except Exception:
            return str(obj)

    try:
        from Core.secret_vault import REDACTED_PLACEHOLDER, SecretValue

        if isinstance(obj, SecretValue):
            return REDACTED_PLACEHOLDER
    except Exception:
        pass

    return str(obj)


class _QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if exc is not None and _is_benign_socket_disconnect(exc):
            return
        tb_str = traceback.format_exc()
        _log_backend_exception_safe(f"HTTPServer handle_error from {client_address}", exc, tb_str=tb_str)
        super().handle_error(request, client_address)


class _TabulasPythonApiAndReactHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, format_str, *args):
        pass

    def _begin_request_log_context(self) -> tuple[float, str, str, str]:
        self._last_http_status = 200
        self._last_error_payload = None
        parsed = urlparse(str(getattr(self, "path", "/") or "/"))
        route_p = unquote(parsed.path)
        query_s = parsed.query
        if query_s:
            try:
                from Core.secret_vault import redact_query_string

                query_s = redact_query_string(query_s)
            except Exception:
                pass
        ca = getattr(self, "client_address", None)
        client_ip = str(ca[0]) if (isinstance(ca, (tuple, list)) and ca) else ""
        return time.perf_counter(), route_p, query_s, client_ip

    def _finish_request_log(self, t0: float, route_p: str, query_s: str, client_ip: str, *, default_method: str = "GET") -> None:
        dur_ms = (time.perf_counter() - t0) * 1000.0
        status_code = int(getattr(self, "_last_http_status", 200) or 200)
        err_pay = getattr(self, "_last_error_payload", None) if status_code >= 400 else None
        if query_s:
            try:
                from Core.secret_vault import redact_query_string

                query_s = redact_query_string(query_s)
            except Exception:
                pass
        cmd = str(getattr(self, "command", None) or default_method)
        _log_http_access_safe(
            cmd,
            route_p,
            status_code,
            dur_ms,
            error_payload=err_pay,
            client_ip=client_ip,
            query=query_s,
        )

    def _check_etag_304(self, rev_str: str) -> bool:
        hdrs = getattr(self, "headers", None)
        raw_inm = str(hdrs.get("If-None-Match") or "").strip() if hdrs is not None else ""
        if not raw_inm or not rev_str:
            return False
        tokens = [t.strip() for t in raw_inm.split(",") if t.strip()]
        matched = False
        for tok in tokens:
            if tok == "*":
                matched = True
                break
            if tok.startswith("W/"):
                tok = tok[2:].strip()
            if tok.strip('"') == rev_str:
                matched = True
                break
        if not matched:
            return False
        self._last_http_status = 304
        try:
            self.send_response(304)
            self.send_header("ETag", f'"{rev_str}"')
            self.send_header("X-Tabulas-Revision", str(rev_str))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "ETag, X-Tabulas-Revision")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.wfile.flush()
        except Exception as exc:
            if not _is_benign_socket_disconnect(exc):
                raise
        return True

    def _send_bytes(
        self,
        data: bytes,
        mime: str,
        status: int = 200,
        *,
        etag: str | None = None,
        cache_control: str | None = None,
    ):
        self._last_http_status = int(status)
        try:
            self.send_response(status)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Expose-Headers", "ETag, X-Tabulas-Revision")
            if etag:
                self.send_header("ETag", f'"{etag}"')
                self.send_header("X-Tabulas-Revision", str(etag))
            if cache_control:
                self.send_header("Cache-Control", cache_control)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
        except Exception as exc:
            if not _is_benign_socket_disconnect(exc):
                raise

    def _serve_template_thumb(self, raw_rel_or_url: str, width_raw: Any = "240"):
        import hashlib
        import io
        import urllib.parse
        from PIL import Image, ImageOps
        import Core.config as _cfg_live
        from Core.review_api_helpers import _resolve_live_reference_templates_dir

        raw_s = urllib.parse.unquote(str(raw_rel_or_url or "").strip())
        if not raw_s or "\x00" in raw_s:
            self._send_json({"ok": False, "error": "Invalid template path"}, status=400)
            return
        # Strip query string if caller passed a full relative URL
        if "?" in raw_s:
            raw_s = raw_s.split("?", 1)[0]
        raw_norm = raw_s.replace("\\", "/")
        if raw_norm.startswith("/static/templates/"):
            raw_norm = raw_norm[len("/static/templates/"):]
        elif raw_norm.startswith("static/templates/"):
            raw_norm = raw_norm[len("static/templates/"):]
        raw_norm = raw_norm.lstrip("/")
        if not raw_norm or ":" in raw_norm.split("/", 1)[0]:
            self._send_json({"ok": False, "error": "Invalid template path"}, status=400)
            return
        parts = [p for p in raw_norm.split("/") if p]
        if any(p == ".." for p in parts):
            self._send_json({"ok": False, "error": "Path traversal blocked"}, status=403)
            return

        try:
            w_int = int(str(width_raw or "240").strip())
        except Exception:
            w_int = 240
        w_clamped = max(64, min(640, w_int))

        live_tmpl_root = _resolve_live_reference_templates_dir()
        try:
            resolved_root = live_tmpl_root.resolve()
            resolved_file = (live_tmpl_root / "/".join(parts)).resolve()
            if not resolved_file.is_relative_to(resolved_root):
                self._send_json({"ok": False, "error": "Path traversal blocked"}, status=403)
                return
        except (OSError, ValueError):
            self._send_json({"ok": False, "error": "Invalid template path"}, status=400)
            return

        if not resolved_file.exists() or not resolved_file.is_file():
            self._send_json({"ok": False, "error": "Template image not found"}, status=404)
            return

        try:
            st = resolved_file.stat()
        except OSError:
            self._send_json({"ok": False, "error": "Template image unreadable"}, status=404)
            return

        sha1_hex = hashlib.sha1(
            f"{resolved_file}|{st.st_mtime_ns}|{st.st_size}|{w_clamped}".encode("utf-8")
        ).hexdigest()
        etag_val = f"{sha1_hex[:16]}_{w_clamped}w"
        if self._check_etag_304(etag_val):
            return

        thumb_root_raw = getattr(_cfg_live, "REF_THUMBS_CACHE_DIR", Path(_cfg_live.CACHE_DIR) / "Ref_Thumbs")
        thumb_root = Path(_cfg_live.resolve_sandbox_write_path(thumb_root_raw))
        thumb_path = thumb_root / f"{sha1_hex}_{w_clamped}w.webp"
        _cfg_live.assert_pytest_prod_write_blocked(thumb_path, operation="template_thumb_cache")

        data: bytes | None = None
        if thumb_path.is_file():
            try:
                data = thumb_path.read_bytes()
            except OSError:
                data = None

        if data is None:
            try:
                with Image.open(resolved_file) as im:
                    im = ImageOps.exif_transpose(im)
                    if im.mode not in ("RGB", "RGBA"):
                        im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
                    if im.width > w_clamped:
                        new_h = max(1, int(round(im.height * (w_clamped / float(im.width)))))
                        im = im.resize((w_clamped, new_h), Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    im.save(buf, format="WEBP", quality=72, method=4)
                    data = buf.getvalue()
            except Exception as exc:
                self._send_json({"ok": False, "error": f"Failed to encode thumbnail: {exc}"}, status=500)
                return
            try:
                thumb_root.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(thumb_path, lambda tmp_p: tmp_p.write_bytes(data))
            except Exception as exc:
                if "PYTEST PROD WRITE BLOCKED" in str(exc):
                    raise

        self._send_bytes(
            data,
            "image/webp",
            status=200,
            etag=etag_val,
            cache_control="public, max-age=86400",
        )

    def _maybe_dispatch_undo_memory_route(self, method: str, route: str, query: dict, payload: dict) -> bool:
        if not any(route.startswith(pfx) for pfx in DEV_AND_UNDO_ROUTE_PREFIXES):
            return False
        try:
            from Core.undo_memory_routes import handle_undo_memory_http_request

            res = handle_undo_memory_http_request(
                method,
                route,
                query,
                payload if isinstance(payload, dict) else {},
                server_context=_build_undo_memory_server_context(),
            )
            if res is not None:
                st_code, st_body = res
                self._send_json(st_body, status=int(st_code), no_cache=True)
                return True
        except ImportError:
            self._send_json({"ok": False, "success": False, "error": "undo_memory_routes module unavailable"}, status=501)
            return True
        return False

    def _serve_resolved_batch_image(self, res: dict, as_json_errors: bool = False):
        status = int(res.get("status") or 404)
        if status != 200:
            if as_json_errors:
                self._send_json({"ok": False, "success": False, "error": res.get("error", "Not found")}, status=status)
            else:
                self._last_http_status = status
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()
            return
        if res.get("is_pdf"):
            try:
                from Core.review_api_helpers import rasterize_pdf_page_bytes

                img_bytes, mime = rasterize_pdf_page_bytes(res["path"], page_index=int(res.get("pdf_page") or 0))
                self._send_bytes(img_bytes, mime, status=200)
            except Exception as exc:
                if as_json_errors:
                    self._send_json({"ok": False, "success": False, "error": f"PDF rasterization failed: {exc}"}, status=500)
                else:
                    self._last_http_status = 500
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
            return
        self._serve_static_file(res["path"], root_dir=res.get("root_dir"))

    def _send_json_with_etag(self, data, *, status: int = 200, no_cache: bool = False, etag: str | None = None):
        try:
            self._send_json(data, status=status, no_cache=no_cache, etag=etag)
        except TypeError:
            self._send_json(data, status=status, no_cache=no_cache)

    def _send_json(
        self,
        data,
        status: int = 200,
        no_cache: bool = False,
        etag: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ):
        self._last_http_status = int(status)
        clean_data = _sanitize_for_strict_json(data)
        if int(status) >= 400:
            self._last_error_payload = clean_data
        body = json.dumps(clean_data, allow_nan=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, If-None-Match, Authorization")
            self.send_header("Access-Control-Expose-Headers", "ETag, X-Tabulas-Revision")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(str(hk), str(hv))
            if etag:
                self.send_header("ETag", f'"{etag}"')
                self.send_header("X-Tabulas-Revision", str(etag))
                self.send_header("Cache-Control", "no-cache" if no_cache else "public, max-age=0, must-revalidate")
            elif no_cache:
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Content-Length", str(len(body)))
            if hasattr(self, "_headers_buffer") and isinstance(self._headers_buffer, list):
                self._headers_buffer.append(b"\r\n" + body)
                self.flush_headers()
            else:
                self.end_headers()
                self.wfile.write(body)
            self.wfile.flush()
        except Exception as exc:
            if not _is_benign_socket_disconnect(exc):
                raise

    def _enforce_remote_bearer_auth(self) -> bool:
        """
        Loopback requests (`127.0.0.1`, `::1`, `::ffff:127.0.0.1`) pass directly without token.
        Non-loopback LAN / Tailscale requests MUST supply either:
          1. A valid `Authorization: Bearer <token>`, OR
          2. A valid `Cookie: tabulas_mob_sess=<ticket>` whose bound `device_id` is still active
             (unrevoked) in `secret_vault` on every request.
        """
        from Core.secret_vault import (
            is_loopback_client_ip,
            verify_mobile_bearer_token,
            verify_mobile_session_ticket,
        )

        ca = getattr(self, "client_address", None)
        if ca is None:
            # In-process handler invocation via `__new__` (no network socket)
            return True
        client_ip = str(ca[0]) if (isinstance(ca, (tuple, list)) and ca) else str(ca)
        if is_loopback_client_ip(client_ip):
            return True

        hdrs = getattr(self, "headers", None)
        auth_hdr = str(hdrs.get("Authorization") or "").strip() if hdrs is not None else ""
        if auth_hdr:
            token = ""
            if auth_hdr.lower().startswith("bearer "):
                token = auth_hdr[7:].strip()
            device_meta = verify_mobile_bearer_token(token) if token else None
            if device_meta:
                self._authenticated_mobile_device = device_meta
                return True
        else:
            cookie_hdr = str(hdrs.get("Cookie") or "").strip() if hdrs is not None else ""
            sess_ticket = _extract_mobile_session_cookie(cookie_hdr)
            if sess_ticket:
                device_meta = verify_mobile_session_ticket(sess_ticket)
                if device_meta:
                    self._authenticated_mobile_device = device_meta
                    return True

        self._send_json(
            {
                "ok": False,
                "success": False,
                "error": "Unauthorized: valid mobile Bearer token required for remote access",
            },
            status=401,
            no_cache=True,
            extra_headers={"WWW-Authenticate": 'Bearer realm="TabulasCardHub"'},
        )
        return False

    def _serve_static_file(self, file_path: Path, root_dir: Path | None = None):
        try:
            resolved_file = file_path.resolve()
            if root_dir is not None:
                resolved_root = root_dir.resolve()
                if not resolved_file.is_relative_to(resolved_root):
                    self._last_http_status = 403
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
        except (OSError, ValueError):
            self._last_http_status = 400
            self.send_response(400)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if not resolved_file.exists() or not resolved_file.is_file():
            self._last_http_status = 404
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        mime, _ = mimetypes.guess_type(str(resolved_file))
        if not mime and resolved_file.suffix.lower() == ".webp":
            mime = "image/webp"
        data = resolved_file.read_bytes()
        self._last_http_status = 200
        try:
            self.send_response(200)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()
        except Exception as exc:
            if not _is_benign_socket_disconnect(exc):
                raise

    def do_OPTIONS(self):
        try:
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, If-None-Match, Authorization")
            self.send_header("Content-Length", "0")
            self.end_headers()
        except Exception as exc:
            if not _is_benign_socket_disconnect(exc):
                raise

    def do_GET(self):
        t0, route_p, query_s, client_ip = self._begin_request_log_context()
        try:
            self._do_get_inner()
        except Exception as exc:
            if _is_benign_socket_disconnect(exc):
                return
            self._last_http_status = 500
            tb_s = traceback.format_exc()
            traceback.print_exc()
            _log_backend_exception_safe(f"HTTP GET {route_p}", exc, tb_str=tb_s)
            try:
                self._send_json({"ok": False, "success": False, "error": f"Internal server error: {exc}"}, status=500)
            except Exception:
                pass
        finally:
            self._finish_request_log(t0, route_p, query_s, client_ip, default_method="GET")

    def _do_get_inner(self):
        parsed = urlparse(self.path)
        route = unquote(parsed.path)
        query = parse_qs(parsed.query)
        try:
            from Core.maintenance_scheduler import record_user_activity

            record_user_activity(route, source="http")
        except Exception:
            pass
        if not _is_public_static_shell_get_route(route):
            if not self._enforce_remote_bearer_auth():
                return

        if route == "/favicon.ico":
            self._last_http_status = 204
            try:
                self.send_response(204)
                self.end_headers()
                self.wfile.flush()
            except Exception as exc:
                if not _is_benign_socket_disconnect(exc):
                    raise
            return

        if route.startswith("/api/vendor/"):
            fname = route[len("/api/vendor/"):].strip().strip("/\\")
            if "/" in fname or "\\" in fname or fname not in _VENDOR_SCRIPT_MAP:
                self._send_json({"ok": False, "success": False, "error": f"Unknown vendor script: {fname}"}, status=404)
                return
            cached_p = _find_cached_vendor_script(fname)
            if cached_p is None:
                self._send_json({"ok": False, "success": False, "error": f"Vendor script not cached locally: {fname}"}, status=404)
                return
            st = cached_p.stat()
            etag_v = f"v-{st.st_mtime_ns}-{st.st_size}"
            if self._check_etag_304(etag_v):
                return
            data_b = cached_p.read_bytes()
            self._last_http_status = 200
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                self.send_header("ETag", f'"{etag_v}"')
                self.send_header("Content-Length", str(len(data_b)))
                self.end_headers()
                self.wfile.write(data_b)
                self.wfile.flush()
            except Exception as exc:
                if not _is_benign_socket_disconnect(exc):
                    raise
            return

        if route.startswith("/static/dist/"):
            rel_dist = route[len("/static/dist/"):].strip().lstrip("/\\")
            dist_root = (Path(__file__).resolve().parent / "frontend" / "dist").resolve()
            if not rel_dist or ".." in Path(rel_dist).parts or "\\" in rel_dist:
                self._send_json({"ok": False, "success": False, "error": "Invalid dist path"}, status=403)
                return
            target_dist = (dist_root / rel_dist).resolve()
            if not target_dist.is_relative_to(dist_root):
                self._send_json({"ok": False, "success": False, "error": "Forbidden"}, status=403)
                return
            if not target_dist.is_file():
                self._send_json({"ok": False, "success": False, "error": f"Dist asset not found: {rel_dist}"}, status=404)
                return
            st_d = target_dist.stat()
            etag_d = f"dist-{st_d.st_mtime_ns}-{st_d.st_size}"
            if self._check_etag_304(etag_d):
                return
            ext_d = target_dist.suffix.lower()
            if ext_d == ".js":
                mime_d = "application/javascript; charset=utf-8"
            elif ext_d == ".map":
                mime_d = "application/json; charset=utf-8"
            elif ext_d == ".css":
                mime_d = "text/css; charset=utf-8"
            else:
                mime_d, _ = mimetypes.guess_type(str(target_dist))
                mime_d = mime_d or "application/octet-stream"
            data_d = target_dist.read_bytes()
            self._last_http_status = 200
            try:
                self.send_response(200)
                self.send_header("Content-Type", mime_d)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                self.send_header("ETag", f'"{etag_d}"')
                self.send_header("Content-Length", str(len(data_d)))
                self.end_headers()
                self.wfile.write(data_d)
                self.wfile.flush()
            except Exception as exc:
                if not _is_benign_socket_disconnect(exc):
                    raise
            return

        if route in ("/", "/index.html"):
            _app_root = Path(__file__).resolve().parent
            _dist_bundle = _app_root / "frontend" / "dist" / "app.bundle.js"
            if _dist_bundle.is_file() and _dist_bundle.stat().st_size > 0:
                body = _build_tabulas_precompiled_html(_dist_bundle).encode("utf-8")
            else:
                _script_jsx = _app_root / "App.jsx"
                jsx_path = _script_jsx if _script_jsx.exists() else ((APP_DIR / "App.jsx") if (APP_DIR / "App.jsx").exists() else (HUB_DIR / "App.jsx"))
                body = _build_tabulas_react_html_v2(jsx_path).encode("utf-8")
            self._last_http_status = 200
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("Pragma", "no-cache")
                self.send_header("Expires", "0")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
            except Exception as exc:
                if not _is_benign_socket_disconnect(exc):
                    raise
            return

        if route.startswith("/static/cards/"):
            rel_part = route[len("/static/cards/"):].lstrip("/\\")
            self._serve_static_file(REVIEWED_CARDS_DIR / rel_part, root_dir=REVIEWED_CARDS_DIR)
            return
        if route.startswith("/static/templates/"):
            from Core.review_api_helpers import _resolve_live_reference_templates_dir

            rel_part = route[len("/static/templates/"):].lstrip("/\\")
            if not rel_part:
                self._send_json({"ok": False, "error": "Template path required"}, status=400)
                return
            thumb_flag = (query.get("thumb") or [""])[0].strip().lower() in ("1", "true", "yes")
            if thumb_flag:
                w_raw = (query.get("w") or ["240"])[0]
                self._serve_template_thumb(rel_part, w_raw)
                return
            live_tmpl_root = _resolve_live_reference_templates_dir()
            self._serve_static_file(live_tmpl_root / rel_part, root_dir=live_tmpl_root)
            return
        if route == "/api/templates/thumb":
            rel_q = (query.get("path") or query.get("url") or [""])[0]
            w_raw = (query.get("w") or ["240"])[0]
            self._serve_template_thumb(rel_q, w_raw)
            return
        if route.startswith("/static/batches/"):
            from Core.review_api_helpers import resolve_batch_card_image

            rel_part = route[len("/static/batches/"):].lstrip("/\\")
            clean_rel = rel_part.replace("\\", "/")
            if "/" in clean_rel:
                b_part, f_part = clean_rel.split("/", 1)
                full_q = (query.get("full") or ["0"])[0].strip().lower() in ("1", "true", "yes")
                res_img = resolve_batch_card_image(
                    BATCHES_DIR,
                    _get_allowed_raw_scan_roots(),
                    b_part,
                    rel_file=f_part,
                    full=full_q,
                )
                self._serve_resolved_batch_image(res_img, as_json_errors=False)
                return
            self._serve_static_file(BATCHES_DIR / rel_part, root_dir=BATCHES_DIR)
            return
        if route.startswith("/static/labels/"):
            rel_part = route[len("/static/labels/"):].lstrip("/\\")
            self._serve_static_file(LABELS_OUTPUT_DIR / rel_part, root_dir=LABELS_OUTPUT_DIR)
            return
        if route.startswith("/static/splitter/"):
            rel_part = route[len("/static/splitter/"):].lstrip("/\\")
            self._serve_static_file(SPLITTER_STAGING_DIR / rel_part, root_dir=SPLITTER_STAGING_DIR)
            return

        if route.startswith("/api/scope-filters"):
            try:
                from Core.scope_filters import handle_scope_filter_http_request

                sf_res = handle_scope_filter_http_request("GET", route, query, {})
                if sf_res is not None:
                    st_code, st_body = sf_res
                    self._send_json(st_body, status=int(st_code), no_cache=True)
                    return
            except ImportError:
                self._send_json({"success": False, "error": "scope_filters module unavailable"}, status=501)
                return

        if route == "/api/scan-staging/state":
            from Core.scope_staging import get_scan_staging_state

            force_ref = (
                (query.get("refresh") or ["false"])[0].strip().lower() in ("1", "true", "yes")
                or (query.get("fresh") or ["false"])[0].strip().lower() in ("1", "true", "yes")
            )
            st_payload = get_scan_staging_state(force_refresh=force_ref)
            rev_ss = str(st_payload.get("revision") or "")
            if rev_ss and self._check_etag_304(rev_ss):
                return
            self._send_json_with_etag(st_payload, no_cache=True, etag=rev_ss or None)
            return

        if route == "/api/scan-staging/sample-image":
            from Core.scope_staging import get_sample_image_response

            b_q = (query.get("batch") or query.get("batchName") or query.get("batch_name") or [""])[0].strip()
            side_q = (query.get("side") or ["F"])[0].strip().upper()
            full_q = (query.get("full") or ["0"])[0].strip().lower() in ("1", "true", "yes")
            res_img = get_sample_image_response(b_q, side=side_q, full=full_q)
            st_code = int(res_img.get("status") or 404)
            if st_code != 200:
                self._send_json(
                    {"ok": False, "success": False, "error": str(res_img.get("error") or "Sample image not found")},
                    status=st_code,
                )
                return
            etag_si = str(res_img.get("etag") or "")
            if etag_si and self._check_etag_304(etag_si):
                return
            self._send_bytes(
                res_img["bytes"],
                res_img.get("mime") or "image/jpeg",
                status=200,
                etag=etag_si or None,
                cache_control="public, max-age=0, must-revalidate",
            )
            return

        if self._maybe_dispatch_undo_memory_route("GET", route, query, {}):
            return

        if route == "/api/jobs/live":
            _ensure_lanes_snapshot_refresher_started()
            self._send_json(get_cached_live_jobs_snapshot(), status=200, no_cache=True)
            return

        if route in ("/api/health/full", "/api/sandbox/status", "/api/market/active-supply"):
            # v0.29.0-beta.9 ops routes (C1 / C3 / C4 / C7) dispatched via Core.health_checks
            from Core.health_checks import handle_ops_http_request, sandbox_status as _sb_status_fn

            if route == "/api/sandbox/status":
                _ln_pair = _LANES_SNAPSHOT_PAIR
                _ln_snap = _ln_pair[1] if (isinstance(_ln_pair, tuple) and len(_ln_pair) == 2 and isinstance(_ln_pair[1], dict)) else None
                self._send_json(_sb_status_fn(cached_lanes=_ln_snap), status=200, no_cache=True)
                return

            ops_res = handle_ops_http_request("GET", route, query, {})
            if ops_res is not None:
                self._send_json(ops_res[1], status=int(ops_res[0]), no_cache=True)
                return

        if route == "/api/status":
            rev_s = _compute_status_revision()
            if self._check_etag_304(rev_s):
                return
            with _STATUS_RESPONSE_CACHE_LOCK:
                if _STATUS_RESPONSE_CACHE.get("rev") == rev_s and isinstance(_STATUS_RESPONSE_CACHE.get("data"), dict):
                    cached_st = dict(_STATUS_RESPONSE_CACHE["data"])
                    cached_st["revision"] = rev_s
                    cached_st["cache_prewarm"] = _get_cache_prewarm_status()
                    self._send_json_with_etag(cached_st, no_cache=True, etag=rev_s)
                    return
            from Core.app_version import APP_RELEASE_DATE, APP_RELEASE_TITLE, APP_VERSION
            from Core.config import inspect_all_module_versions
            import Core.config as _cfg_st
            import updater

            def _load_resume_state_fast() -> dict:
                try:
                    raw_rf = getattr(_cfg_st, "RESUME_FILE", None)
                    if raw_rf is None:
                        return {}
                    res_p = _cfg_st.resolve_sandbox_read_path(raw_rf) if hasattr(_cfg_st, "resolve_sandbox_read_path") else Path(raw_rf)
                    if not res_p.is_file():
                        return {}
                    data_rf = json.loads(res_p.read_text(encoding="utf-8-sig"))
                    return data_rf if isinstance(data_rf, dict) else {}
                except Exception:
                    return {}

            upd_check = updater.check_and_apply_pending_updates(auto_apply=False)
            pending_mod_map = updater.get_pending_module_updates(upd_check.get("pending_packages"))
            timeline = updater.build_unified_updater_timeline(
                cfg=updater.load_updater_config(),
                current_version=APP_VERSION,
                include_remote=False,
            )
            status_payload = {
                "ok": True,
                "revision": rev_s,
                "version": APP_VERSION,
                "release_date": APP_RELEASE_DATE,
                "release_title": APP_RELEASE_TITLE,
                "baseDir": str(HUB_DIR),
                "setLibraryDir": str(SET_LIBRARY_DIR),
                "modules": inspect_all_module_versions(pending_updates_map=pending_mod_map),
                "resumeState": _load_resume_state_fast(),
                "app_mode": _current_app_mode_safe(),
                "data_mode": _current_app_mode_safe(),
                "code_env": _current_code_env_safe(),
                "dev_sandbox_overlay": _dev_sandbox_overlay_safe(),
                "sandbox_active": _sandbox_active_safe(),
                "cache_prewarm": _get_cache_prewarm_status(),
                "updater": {
                    "status": upd_check.get("status"),
                    "current_version": APP_VERSION,
                    "current_release_date": APP_RELEASE_DATE,
                    "current_release_title": APP_RELEASE_TITLE,
                    "latest_version": timeline.get("latest_version"),
                    "update_available": bool(timeline.get("update_available", False)),
                    "releases": timeline.get("releases", []),
                    "pending_count": upd_check.get("pending_count", 0),
                    "message": upd_check.get("message", ""),
                    "packages": upd_check.get("all_packages", []),
                    "changelog_entries": updater.get_unified_changelog_history(),
                    "snapshots": updater.list_available_rollback_versions(include_archived=False),
                    "archived_snapshots_count": updater.count_archived_rollback_snapshots(),
                },
            }
            with _STATUS_RESPONSE_CACHE_LOCK:
                _STATUS_RESPONSE_CACHE["rev"] = rev_s
                _STATUS_RESPONSE_CACHE["data"] = status_payload
            self._send_json_with_etag(status_payload, no_cache=True, etag=rev_s)
            return

        if route == "/api/updater/timeline":
            from Core.app_version import APP_VERSION
            import updater
            inc_remote = (query.get("includeRemote") or query.get("include_remote") or ["false"])[0].lower() == "true"
            cfg = updater.load_updater_config()
            timeline = updater.build_unified_updater_timeline(
                cfg=cfg,
                current_version=APP_VERSION,
                include_remote=inc_remote,
            )
            self._send_json({
                "ok": True,
                "success": True,
                **timeline,
                "config": updater.mask_updater_config(cfg),
                "snapshots": updater.list_available_rollback_versions(include_archived=False),
                "archived_snapshots_count": updater.count_archived_rollback_snapshots(),
            }, no_cache=True)
            return

        if route == "/api/updater":
            from Core.app_version import APP_VERSION
            from Core.config import inspect_all_module_versions
            import updater
            inc_arc = (query.get("includeArchived") or ["false"])[0].lower() == "true"
            upd_check = updater.check_and_apply_pending_updates(auto_apply=False)
            pending_mod_map = updater.get_pending_module_updates(upd_check.get("pending_packages"))
            all_snaps = updater.list_available_rollback_versions(include_archived=inc_arc)
            cfg = updater.load_updater_config()
            timeline = updater.build_unified_updater_timeline(
                cfg=cfg,
                current_version=APP_VERSION,
                include_remote=False,
            )
            self._send_json({
                **upd_check,
                "current_version": APP_VERSION,
                "current_release_date": timeline.get("current_release_date", ""),
                "current_release_title": timeline.get("current_release_title", ""),
                "latest_version": timeline.get("latest_version", APP_VERSION),
                "update_available": bool(timeline.get("update_available", False)),
                "releases": timeline.get("releases", []),
                "timeline": timeline,
                "modules": inspect_all_module_versions(pending_updates_map=pending_mod_map),
                "changelog_entries": updater.get_unified_changelog_history(),
                "snapshots": [s for s in all_snaps if not s.get("is_archived")],
                "archived_snapshots": [s for s in all_snaps if s.get("is_archived")],
                "archived_snapshots_count": updater.count_archived_rollback_snapshots(),
                "registry": updater.load_version_registry(),
            })
            return

        if route == "/api/updater/changelogs":
            import updater
            self._send_json({
                "ok": True,
                "success": True,
                "entries": updater.get_unified_changelog_history(),
            })
            return

        if route == "/api/updater/config":
            import updater
            cfg = updater.load_updater_config()
            self._send_json({
                "ok": True,
                "success": True,
                "config": updater.mask_updater_config(cfg),
            })
            return

        if route == "/api/templates/card-parallels-map":
            from Core.review_api_helpers import resolve_card_parallels_map

            set_n = (query.get("set_name") or query.get("set") or query.get("setName") or [""])[0].strip()
            cnum_n = (query.get("card_number") or query.get("cardNumber") or query.get("card_num") or [""])[0].strip()
            self._send_json(resolve_card_parallels_map(set_n, cnum_n))
            return

        if route == "/api/templates/parallel-preview":
            from Core.review_api_helpers import resolve_parallel_preview

            set_n = (query.get("set_name") or query.get("set") or [""])[0].strip()
            cnum_n = (query.get("card_number") or query.get("cardNumber") or query.get("card_num") or [""])[0].strip()
            sub_n = (
                query.get("subset_parallel")
                or query.get("subsetParallel")
                or query.get("subset")
                or query.get("parallel")
                or ["Base"]
            )[0].strip()
            self._send_json(resolve_parallel_preview(set_n, cnum_n, sub_n))
            return

        if route == "/api/templates/lookup":
            set_n = (query.get("set") or [""])[0].strip()
            sub_n = (query.get("subset") or ["Base"])[0].strip()
            cnum_n = (query.get("cardNumber") or [""])[0].strip()
            cid_n = (query.get("tcdbCid") or query.get("cid") or [""])[0].strip()
            self._send_json(_lookup_template_with_synthetic_fallback(set_n, sub_n, cnum_n, tcdb_cid=cid_n))
            return

        if route == "/api/expenses":
            from Core.sales_engine import load_expenses_and_pricing_config
            self._send_json(load_expenses_and_pricing_config())
            return

        if route == "/api/bookkeeping/inventory-assets":
            from Core.bookkeeping_assets import compute_inventory_asset_statement
            from Core.database import load_inventory_df
            from Core.sales_engine import load_expenses_and_pricing_config
            from Core.valuation_store import load_valuation_overrides
            inv_df = load_inventory_df()
            inv_records = inv_df.to_dict(orient="records") if (inv_df is not None and not inv_df.empty) else []
            overrides = load_valuation_overrides()
            exp_cfg = load_expenses_and_pricing_config()
            exp_records = exp_cfg.get("expenses_ledger", []) if isinstance(exp_cfg, dict) else []
            sold_records = _read_csv_records(SOLD_CARDS_CSV, max_rows=20000) if SOLD_CARDS_CSV.exists() else []
            statement = compute_inventory_asset_statement(
                inv_records,
                overrides=overrides,
                expenses_records=exp_records,
                sold_records=sold_records,
            )
            self._send_json({"success": True, **statement}, no_cache=True)
            return

        if route == "/api/analytics/inventory-value":
            import Core.config as _cfg_iv
            from Core.database import load_inventory_df
            from Core.inventory_analytics import build_inventory_value_analytics
            from Core.valuation_store import load_valuation_overrides

            inv_df = load_inventory_df()
            inv_records = inv_df.to_dict(orient="records") if (inv_df is not None and not inv_df.empty) else []
            overrides = load_valuation_overrides()
            _hist_file = _cfg_iv.COLLECTION_HISTORY_FILE
            history_rows = _read_csv_records(_hist_file, max_rows=5000) if _hist_file.exists() else []
            try:
                grading_fee = float((query.get("grading_fee") or ["25"])[0] or 25.0)
            except (TypeError, ValueError):
                grading_fee = 25.0
            analytics = build_inventory_value_analytics(
                inv_records,
                overrides=overrides,
                history_rows=history_rows,
                grading_fee_default=grading_fee,
            )
            self._send_json({"success": True, **analytics}, no_cache=True)
            return

        if route == "/api/compute/status":
            from Core.compute_backend import probe_system_hardware
            force_p = (query.get("refresh") or ["false"])[0].lower() == "true"
            self._send_json(probe_system_hardware(force_refresh=force_p, wait=False))
            return

        if route == "/api/scraper/settings":
            from Core.proxy_manager import load_proxy_rotation_settings
            self._send_json({"success": True, "settings": load_proxy_rotation_settings()})
            return

        if route == "/api/graded/settings":
            from Core.graded_cards import load_graded_settings
            self._send_json({"success": True, "settings": load_graded_settings(mask_token=True)})
            return

        if route == "/api/settings/comp-sources":
            from Core.comp_sources import load_comp_sources
            self._send_json({"success": True, "sources": load_comp_sources()})
            return

        if route == "/api/backup/sync-logs/status":
            from Core.settings_backup import get_last_log_sync_state

            st_sync = get_last_log_sync_state()
            self._send_json({"ok": True, "success": True, **st_sync}, no_cache=True)
            return

        if route == "/api/settings/backups":
            from Core.settings_backup import list_snapshots
            self._send_json({"success": True, **list_snapshots()}, no_cache=True)
            return

        if route == "/api/settings/backups/export":
            try:
                from Core.sqlite_store import flush_inventory_csv_mirror

                flush_inventory_csv_mirror(force=True)
            except Exception:
                pass
            from Core.settings_backup import export_snapshot
            sid = (query.get("id") or ["current"])[0].strip() or "current"
            try:
                snap = export_snapshot(snapshot_id=sid)
                self._send_json(snap, no_cache=True)
            except (FileNotFoundError, ValueError) as exc:
                self._send_json({"success": False, "error": str(exc)}, status=404 if isinstance(exc, FileNotFoundError) else 400)
            return

        if route == "/api/settings/ui-prefs":
            from Core.settings_backup import load_ui_preferences
            self._send_json({"success": True, "prefs": load_ui_preferences()}, no_cache=True)
            return

        if route == "/api/values-comps/list":
            from Core.valuation_store import (
                build_values_comps_list,
                get_v2_audit_summaries_by_skus,
                get_valuation_cache_db_path,
                load_valuation_overrides,
            )

            inv_sig = _get_inventory_cache_signature()
            try:
                from Core.valuation_store import _resolve_overrides_path
                ovr_p = _resolve_overrides_path(None)
                ovr_mt_ns = int(ovr_p.stat().st_mtime_ns) if ovr_p.is_file() else 0
            except Exception:
                ovr_mt_ns = 0
            try:
                vdb_p = get_valuation_cache_db_path(_DEFAULT_VALUATION_DB_PATH)
                vdb_mt_ns = int(vdb_p.stat().st_mtime_ns) if vdb_p.is_file() else 0
                vdb_wal = Path(str(vdb_p) + "-wal")
                vdb_wal_mt = int(vdb_wal.stat().st_mtime_ns) if vdb_wal.is_file() else 0
            except OSError:
                vdb_mt_ns = 0
                vdb_wal_mt = 0

            vc_cache_key = (inv_sig, ovr_mt_ns, vdb_mt_ns, vdb_wal_mt)
            now_vc = time.monotonic()
            bundle = None
            with _VALUES_COMPS_LIST_LOCK:
                if (
                    _VALUES_COMPS_LIST_CACHE.get("key") == vc_cache_key
                    and _VALUES_COMPS_LIST_CACHE.get("bundle") is not None
                    and (now_vc - float(_VALUES_COMPS_LIST_CACHE.get("ts") or 0.0)) < 15.0
                ):
                    bundle = _VALUES_COMPS_LIST_CACHE["bundle"]

            if bundle is None:
                with _VALUES_COMPS_LIST_LOCK:
                    now_vc2 = time.monotonic()
                    if (
                        _VALUES_COMPS_LIST_CACHE.get("key") == vc_cache_key
                        and _VALUES_COMPS_LIST_CACHE.get("bundle") is not None
                        and (now_vc2 - float(_VALUES_COMPS_LIST_CACHE.get("ts") or 0.0)) < 15.0
                    ):
                        bundle = _VALUES_COMPS_LIST_CACHE["bundle"]
                    else:
                        records = _get_cached_inventory_records()
                        overrides = load_valuation_overrides()
                        all_rows = build_values_comps_list(records, overrides=overrides)
                        sku_rec_map = {str(r.get("SKU") or "").strip().upper(): r for r in records if str(r.get("SKU") or "").strip()}
                        try:
                            v2_map = get_v2_audit_summaries_by_skus(
                                [str(r.get("highest_sku") or "").strip() for r in all_rows if r.get("highest_sku")],
                                db_path=_DEFAULT_VALUATION_DB_PATH,
                            )
                        except Exception:
                            v2_map = {}
                        for r in all_rows:
                            h_sku = str(r.get("highest_sku") or "").strip()
                            v2_s = v2_map.get(h_sku) or {}
                            rec_m = sku_rec_map.get(h_sku.upper()) or {}
                            r["sold_median_usd"] = v2_s.get("sold_median_usd")
                            r["sold_stale_warning"] = bool(v2_s.get("sold_stale_warning", False))
                            r["active_floor_usd"] = v2_s.get("active_floor_usd")
                            r["str_pct"] = v2_s.get("str_pct")
                            r["liquidity_tier"] = v2_s.get("liquidity_tier") or ""
                            r["tier_a_usd"] = v2_s.get("tier_a_usd")
                            r["tier_b_usd"] = v2_s.get("tier_b_usd")
                            r["tier_c_usd"] = v2_s.get("tier_c_usd")
                            r["ival_usd"] = v2_s.get("ival_usd")
                            r["fallback_tier"] = v2_s.get("fallback_tier") or ""
                            r["pop_dilution_risk"] = v2_s.get("pop_dilution_risk") or ""
                            r["gyr_ratio"] = v2_s.get("gyr_ratio")
                            r["rec_sale_price"] = rec_m.get("Rec_Sale_Price") or v2_s.get("tier_b_usd")
                            r["recommended_action"] = rec_m.get("Recommended_Action") or ""
                            r["needs_revalue"] = str(rec_m.get("Needs_Revalue") or "").strip().lower() in ("true", "1", "yes")
                            r["needs_revalue_reason"] = str(rec_m.get("Needs_Revalue_Reason") or "").strip()
                            r["priced_at_utc"] = str(v2_s.get("updated_at") or rec_m.get("Last_Priced_At") or "").strip()
                        sets_opt = sorted({str(r.get("set_name") or "").strip() for r in all_rows if r.get("set_name")})
                        subsets_opt = sorted({str(r.get("subset") or "").strip() for r in all_rows if r.get("subset")})
                        sources_opt = sorted({str(r.get("value_source") or "").strip() for r in all_rows if r.get("value_source")})
                        bundle = (all_rows, sets_opt, subsets_opt, sources_opt)
                        if all_rows:
                            _VALUES_COMPS_LIST_CACHE["key"] = vc_cache_key
                            _VALUES_COMPS_LIST_CACHE["ts"] = time.monotonic()
                            _VALUES_COMPS_LIST_CACHE["bundle"] = bundle

            all_rows, sets_opt, subsets_opt, sources_opt = bundle

            search_q = (query.get("search") or [""])[0].strip().lower()
            set_f = (query.get("set") or [""])[0].strip()
            subset_f = (query.get("subset") or [""])[0].strip()
            source_f = (query.get("source") or [""])[0].strip()
            vkind_f = (query.get("value_kind") or [""])[0].strip().lower()
            graded_f = (query.get("graded_filter") or [""])[0].strip().lower()
            sort_by = (query.get("sort_by") or ["highest_value"])[0].strip()
            sort_dir = (query.get("sort_dir") or ["desc"])[0].strip().lower()

            filtered = []
            for r in all_rows:
                if set_f and str(r.get("set_name") or "").strip() != set_f:
                    continue
                if subset_f and str(r.get("subset") or "").strip() != subset_f:
                    continue
                if source_f and str(r.get("value_source") or "").strip() != source_f:
                    continue
                if vkind_f and str(r.get("value_kind") or "").strip().lower() != vkind_f:
                    continue
                if graded_f == "graded" and int(r.get("graded_copy_count") or 0) <= 0:
                    continue
                if graded_f == "raw" and int(r.get("raw_copy_count") or 0) <= 0:
                    continue
                if search_q:
                    hay = " ".join([
                        str(r.get("set_name") or ""),
                        str(r.get("subset") or ""),
                        str(r.get("card_number") or ""),
                        str(r.get("player") or ""),
                        str(r.get("parallel") or ""),
                        str(r.get("est_grade") or ""),
                        str(r.get("value_source") or ""),
                    ]).lower()
                    if search_q not in hay:
                        continue
                filtered.append(r)

            numeric_keys = {"copy_count", "raw_copy_count", "graded_copy_count", "raw_value", "psa_value", "bgs_value", "highest_value"}
            reverse = sort_dir != "asc"
            if sort_by in numeric_keys:
                filtered.sort(key=lambda r: float(r.get(sort_by) if r.get(sort_by) is not None else -1.0), reverse=reverse)
            else:
                filtered.sort(key=lambda r: str(r.get(sort_by) or "").lower(), reverse=reverse)

            total_filtered = len(filtered)
            try:
                page_size_q = int((query.get("page_size") or ["0"])[0] or 0)
            except (TypeError, ValueError):
                page_size_q = 0
            try:
                page_q = max(1, int((query.get("page") or ["1"])[0] or 1))
            except (TypeError, ValueError):
                page_q = 1

            resp_payload = {
                "success": True,
                "rows": filtered,
                "total": total_filtered,
                "total_count": total_filtered,
                "total_all": len(all_rows),
                "filters": {
                    "sets": sets_opt,
                    "subsets": subsets_opt,
                    "sources": sources_opt,
                    "value_kinds": ["value", "comp"],
                },
            }
            if page_size_q > 0:
                total_pages = max(1, (total_filtered + page_size_q - 1) // page_size_q)
                safe_page = min(page_q, total_pages)
                start_i = (safe_page - 1) * page_size_q
                resp_payload["rows"] = filtered[start_i : start_i + page_size_q]
                resp_payload["page"] = safe_page
                resp_payload["page_size"] = page_size_q
                resp_payload["total_pages"] = total_pages
            self._send_json(resp_payload)
            return

        if route == "/api/values-comps/detail":
            card_key_q = (query.get("card_key") or [""])[0].strip()
            sku_q = (query.get("sku") or [""])[0].strip()
            lookup_q = card_key_q or sku_q
            if not lookup_q:
                self._send_json({"success": False, "error": "card_key or sku is required"}, status=400)
                return
            records = _get_cached_inventory_records()
            detail = _build_hydrated_values_comps_detail(lookup_q, records)
            if not detail.get("card_summary"):
                self._send_json({"success": False, "error": f"Card not found for {lookup_q}", "detail": detail}, status=404)
                return
            self._send_json({"success": True, "detail": detail})
            return

        if route == "/api/values-comps/audit":
            from Core.comp_validator import audit_inventory_comp_accuracy
            from Core.database import load_inventory_df
            from Core.valuation_store import load_valuation_overrides
            inv_df = load_inventory_df()
            records = inv_df.to_dict(orient="records") if (inv_df is not None and not inv_df.empty) else []
            overrides = load_valuation_overrides()
            market_comps_by_key = _load_market_comps_index_safe()
            audit_res = audit_inventory_comp_accuracy(
                records,
                overrides=overrides,
                market_comps_by_key=market_comps_by_key,
            )
            self._send_json({"success": True, "audit": audit_res})
            return

        if route == "/api/scraper/proxies/status":
            from Core.proxy_manager import get_proxies_status, load_proxy_rotation_settings
            from Core.scraper_engine import get_live_scraper_monitor_meta
            rot_cfg = load_proxy_rotation_settings()
            pool = rot_cfg.get("scraper_proxy_pool") or []
            include_direct = bool(rot_cfg.get("include_direct_in_rotation", True))
            force_refresh = (query.get("refresh") or ["false"])[0].lower() == "true"
            st = get_proxies_status(
                pool,
                include_direct=include_direct,
                check_capabilities=True,
                force_capability_refresh=force_refresh,
            )
            self._send_json({
                "success": True,
                "configured_pool": pool,
                "include_direct_in_rotation": bool(st.get("include_direct_in_rotation", include_direct)),
                "healthy_proxies": st.get("healthy_proxies", []),
                "results": st.get("results", []),
                "quarantine": st.get("quarantine", {}),
                "all_quarantined": bool(st.get("all_quarantined", False)),
                "all_web_quarantined": bool(st.get("all_web_quarantined", False)),
                "all_images_quarantined": bool(st.get("all_images_quarantined", False)),
                "min_cooldown_remaining_s": int(st.get("min_cooldown_remaining_s") or 0),
                "active_profile": get_live_scraper_monitor_meta(),
            })
            return

        if route == "/api/logs/digests":
            from Core.log_digest import list_generated_digests
            self._send_json({"success": True, "digests": list_generated_digests()})
            return

        if route == "/api/rate-learner":
            from Core.rate_learner import get_rate_learner
            self._send_json(get_rate_learner().get_dashboard_summary())
            return

        if route == "/api/dashboard/summary":
            self._send_json(_build_dashboard_summary())
            return

        if route == "/api/logs/list":
            from datetime import datetime
            files_out = []
            seen_log_paths: set[str] = set()
            cands: list[tuple[Path, Path]] = []
            # v0.29.0-beta.9 (C5): flattened root first, then read-only legacy `Logs\Logs` roots
            viewer_roots = _get_log_viewer_roots()
            legacy_resolved: set[Path] = set()
            for lr in viewer_roots[1:]:
                try:
                    legacy_resolved.add(lr.resolve())
                except Exception:
                    legacy_resolved.add(lr)
            for idx_r, lg_root in enumerate(viewer_roots):
                if not lg_root.exists():
                    continue
                for p in lg_root.rglob("*.log"):
                    try:
                        p_res = p.resolve()
                        if idx_r == 0 and any(lr in p_res.parents for lr in legacy_resolved):
                            continue
                        key_p = os.path.normcase(str(p_res))
                    except Exception:
                        key_p = os.path.normcase(str(p))
                    if key_p in seen_log_paths or not p.is_file():
                        continue
                    seen_log_paths.add(key_p)
                    cands.append((lg_root, p))
            if cands:
                cands.sort(key=lambda rp: rp[1].stat().st_mtime if rp[1].exists() else 0, reverse=True)
                for lg_root, p in cands[:80]:
                    try:
                        st = p.stat()
                        files_out.append({
                            "name": p.name,
                            "relPath": p.relative_to(lg_root).as_posix(),
                            "fullPath": str(p),
                            "sizeKb": round(st.st_size / 1024.0, 1),
                            "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                            "legacy": lg_root != DAILY_LOGS_ROOT,
                        })
                    except Exception:
                        continue
            self._send_json({
                "files": files_out,
                "logsDir": str(DAILY_LOGS_ROOT),
                "legacyLogsDirs": [str(r) for r in _get_log_viewer_roots()[1:]],
            })
            return

        if route == "/api/logs/download":
            rel_f = (query.get("file") or [""])[0].strip().lstrip("/\\")
            if not rel_f:
                self._last_http_status = 400
                self.send_response(400)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            try:
                target_log = None
                inside_any_root = False
                for lg_root in _get_log_viewer_roots():
                    lg_res = lg_root.resolve()
                    cand_log = (lg_root / rel_f).resolve()
                    if not cand_log.is_relative_to(lg_res):
                        continue
                    inside_any_root = True
                    if cand_log.is_file():
                        target_log = cand_log
                        break
                    if target_log is None:
                        target_log = cand_log
                if not inside_any_root or target_log is None:
                    self._last_http_status = 403
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            except (OSError, ValueError):
                self._last_http_status = 400
                self.send_response(400)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not target_log.exists() or not target_log.is_file():
                self._last_http_status = 404
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            raw_bytes = target_log.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{target_log.name}"')
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(raw_bytes)))
            self.end_headers()
            self.wfile.write(raw_bytes)
            return

        if route.startswith("/api/assets/logos/"):
            fname = route[len("/api/assets/logos/"):].strip("/\\")
            if not fname or ".." in fname or "/" in fname or "\\" in fname:
                self._send_json({"success": False, "error": "Invalid logo filename."}, status=400)
                return
            logos_root = (Path(__file__).resolve().parent / "assets" / "logos").resolve()
            logo_p = (logos_root / fname).resolve()
            if not logo_p.is_relative_to(logos_root) or not logo_p.is_file():
                self._send_json({"success": False, "error": "Logo not found."}, status=404)
                return
            ext = logo_p.suffix.lower()
            ctype = {
                ".png": "image/png",
                ".svg": "image/svg+xml",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
            }.get(ext, "application/octet-stream")
            raw_bytes = logo_p.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(raw_bytes)))
            self.end_headers()
            self.wfile.write(raw_bytes)
            return

        if route == "/api/grading/learning-status":
            try:
                from Core.vision_grader import get_grading_learning_summary
                summary = get_grading_learning_summary()
                self._send_json({"success": True, **summary})
            except Exception as exc:
                self._send_json({"success": False, "error": str(exc)}, status=500)
            return

        if route == "/api/grading/crop":
            import io
            from PIL import Image
            from Core.vision_grader import resolve_card_row_and_images

            t_type = str((query.get("targetType") or ["inventory"])[0] or "inventory").strip().lower()
            sku_v = str((query.get("sku") or [""])[0] or "").strip()
            b_name = str((query.get("batchName") or [""])[0] or "").strip()
            side_v = str((query.get("side") or ["front"])[0] or "front").strip().lower()
            try:
                nx = float((query.get("x") or ["0"])[0] or 0.0)
                ny = float((query.get("y") or ["0"])[0] or 0.0)
                nw = float((query.get("w") or ["0.15"])[0] or 0.15)
                nh = float((query.get("h") or ["0.15"])[0] or 0.15)
                pad_f = float((query.get("pad") or ["0.03"])[0] or 0.03)
                out_sz = max(64, min(512, int((query.get("size") or ["240"])[0] or 240)))
            except Exception:
                self._send_json({"success": False, "error": "Invalid crop coordinates."}, status=400)
                return

            resolved = resolve_card_row_and_images(t_type, sku_v, batch_name=b_name)
            if not resolved.get("success"):
                self._send_json(resolved, status=404)
                return
            img_p = resolved.get("back_path") if side_v == "back" else resolved.get("front_path")
            if img_p is None:
                img_p = resolved.get("front_path") or resolved.get("back_path")
            if img_p is None or not Path(img_p).exists():
                self._send_json({"success": False, "error": "Card image not found."}, status=404)
                return

            import Core.config as _cfg_crop

            resolved_img = Path(img_p).resolve()
            if t_type == "batch":
                allowed_roots = [r.resolve() for r in _get_allowed_raw_scan_roots()]
            else:
                rev_root = Path(getattr(_cfg_crop, "REVIEWED_CARDS_DIR", REVIEWED_CARDS_DIR)).resolve()
                allowed_roots = [rev_root]
            if not any(resolved_img.is_relative_to(ar) for ar in allowed_roots):
                self._send_json({"success": False, "error": "Forbidden image path."}, status=403)
                return

            try:
                with Image.open(_safe_long_path(resolved_img)) as im:
                    rgb = im.convert("RGB")
                    iw, ih = rgb.size
                    pad_f = max(0.0, min(0.25, pad_f))
                    cx1 = max(0, int(round((nx - pad_f) * iw)))
                    cy1 = max(0, int(round((ny - pad_f) * ih)))
                    cx2 = min(iw, max(cx1 + 16, int(round((nx + nw + pad_f) * iw))))
                    cy2 = min(ih, max(cy1 + 16, int(round((ny + nh + pad_f) * ih))))
                    crop_im = rgb.crop((cx1, cy1, cx2, cy2)).resize((out_sz, out_sz), Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    crop_im.save(buf, format="JPEG", quality=92)
                    jpg_bytes = buf.getvalue()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "private, max-age=60")
                self.send_header("Content-Length", str(len(jpg_bytes)))
                self.end_headers()
                self.wfile.write(jpg_bytes)
            except Exception as e:
                if _is_benign_socket_disconnect(e):
                    return
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/cf/status":
            from Core.cf_clearance_manager import get_cf_status

            self._send_json(get_cf_status(), no_cache=True)
            return

        if route == "/api/idle-governor/status":
            from Core.idle_governor import get_status as get_idle_governor_status

            self._send_json(get_idle_governor_status(), no_cache=True)
            return

        if route == "/api/lanes":
            rev_l, lanes_data = get_cached_lanes_snapshot()
            try:
                from Core.cf_clearance_manager import get_cf_status

                lanes_out = dict(lanes_data) if isinstance(lanes_data, dict) else lanes_data
                if isinstance(lanes_out, dict):
                    lanes_out["cf_status"] = get_cf_status()
            except Exception:
                lanes_out = lanes_data
            if self._check_etag_304(rev_l):
                return
            self._send_json_with_etag(lanes_out, no_cache=True, etag=rev_l)
            return

        if route == "/api/inventory":
            inv_rows_out = _get_cached_inventory_records()
            try:
                from Core.valuation_store import get_v2_audit_summaries_by_skus

                v2_map = get_v2_audit_summaries_by_skus(
                    [str(r.get("SKU") or "").strip() for r in inv_rows_out if r.get("SKU")],
                    db_path=_DEFAULT_VALUATION_DB_PATH,
                )
                if v2_map:
                    enriched_rows = []
                    for r in inv_rows_out:
                        sk_k = str(r.get("SKU") or "").strip()
                        v2_s = v2_map.get(sk_k)
                        if v2_s:
                            nr = dict(r)
                            for vk, vv in v2_s.items():
                                if vk not in nr or nr[vk] in (None, ""):
                                    nr[vk] = vv
                            enriched_rows.append(nr)
                        else:
                            enriched_rows.append(r)
                    inv_rows_out = enriched_rows
            except Exception:
                pass
            self._send_json(inv_rows_out)
            return

        if route == "/api/incoming-scans":
            force_ref = (
                (query.get("refresh") or ["false"])[0].strip().lower() in ("1", "true", "yes")
                or (query.get("fresh") or ["false"])[0].strip().lower() in ("1", "true", "yes")
            )
            self._send_json(_discover_incoming_scans(force_refresh=force_ref), no_cache=True)
            return

        if route == "/api/batches":
            batch_name = (query.get("batch") or [""])[0]
            rev_b = _compute_batches_revision(include_cards_for=batch_name)
            if self._check_etag_304(rev_b):
                return
            self._send_json_with_etag(_discover_uncommitted_batches(include_cards_for=batch_name), no_cache=True, etag=rev_b)
            return

        if route == "/api/batches/card-image":
            from Core.review_api_helpers import resolve_batch_card_image

            b_q = (query.get("batch") or query.get("batchName") or [""])[0].strip()
            sku_q = (query.get("sku") or [""])[0].strip()
            side_q = (query.get("side") or ["F"])[0].strip().upper()
            full_q = (query.get("full") or ["0"])[0].strip().lower() in ("1", "true", "yes")
            res_img = resolve_batch_card_image(
                BATCHES_DIR,
                _get_allowed_raw_scan_roots(),
                b_q,
                sku=sku_q,
                side=side_q,
                full=full_q,
            )
            self._serve_resolved_batch_image(res_img, as_json_errors=True)
            return

        if route == "/api/batches/commit-status":
            import Core.config as _cfg
            from Core.review_api_helpers import scan_commit_phase2_jobs

            sys_dir = Path(getattr(_cfg, "CACHE_SYSTEM_DIR", CACHE_SYSTEM_DIR))
            if CACHE_SYSTEM_DIR != Path(getattr(_cfg, "CACHE_SYSTEM_DIR", CACHE_SYSTEM_DIR)):
                sys_dir = CACHE_SYSTEM_DIR
            rev_cs = _compute_commit_status_revision(sys_dir)
            if self._check_etag_304(rev_cs):
                return
            jobs = scan_commit_phase2_jobs(sys_dir)
            self._send_json_with_etag({"ok": True, "success": True, "revision": rev_cs, "jobs": jobs}, no_cache=True, etag=rev_cs)
            return

        if route in ("/api/batches/parallel-options", "/api/checklists/parallel-options"):
            from Core.database import normalize_set_name
            from Core.review_api_helpers import fast_parallel_options

            set_name = normalize_set_name((query.get("set") or query.get("set_name") or [""])[0])
            card_num = (query.get("cardNumber") or query.get("card_number") or [""])[0].strip().lstrip("#")
            sub_hint = (query.get("subset") or query.get("subset_hint") or [""])[0].strip()
            plr_hint = (query.get("player") or query.get("player_hint") or [""])[0].strip()
            res_po = None
            if set_name:
                try:
                    cand_po = fast_parallel_options(
                        None,
                        set_name,
                        card_number=card_num,
                        subset_hint=sub_hint,
                        player_hint=plr_hint,
                        mtime_ns=None,
                    )
                    if isinstance(cand_po, dict) and cand_po.get("source") == "sqlite":
                        res_po = cand_po
                except Exception:
                    res_po = None
            if res_po is None:
                if set_name:
                    set_df, mt_ns = _get_cached_checklist_df_and_mtime(set_name)
                else:
                    set_df, mt_ns = None, None
                res_po = fast_parallel_options(
                    set_df,
                    set_name,
                    card_number=card_num,
                    subset_hint=sub_hint,
                    player_hint=plr_hint,
                    mtime_ns=mt_ns,
                )
            self._send_json(res_po)
            return

        if route == "/api/batches/orphans":
            from Core.orphan_matcher import RECOMMENDED_SCAN_PATTERN, list_batch_orphans
            batch_q = (query.get("batch") or query.get("batchName") or [""])[0].strip()
            if batch_q:
                try:
                    res = list_batch_orphans(batch_q, input_root=INPUT_PATH, batches_root=BATCHES_DIR)
                    for item in res.get("orphans") or []:
                        fname = str(item.get("filename") or "")
                        item["preview_url"] = (
                            f"/api/batches/orphan-image?batch={_url_quote(res['batch_name'], safe='')}"
                            f"&file={_url_quote(fname, safe='')}"
                        )
                    self._send_json({"ok": True, "success": True, **res}, no_cache=True)
                except ValueError as exc:
                    self._send_json({"ok": False, "success": False, "error": str(exc)}, status=400)
                except FileNotFoundError as exc:
                    self._send_json({"ok": False, "success": False, "error": str(exc)}, status=404)
                return

            # No batch specified: summarize all incoming/uncommitted batches with orphans
            summaries = []
            seen_names: set[str] = set()
            total_orphans = 0
            for inc in _discover_incoming_scans(force_refresh=True):
                bname = str(inc.get("batchName") or "").strip()
                if not bname or bname.lower() in seen_names:
                    continue
                seen_names.add(bname.lower())
                try:
                    info = list_batch_orphans(bname, input_root=INPUT_PATH, batches_root=BATCHES_DIR)
                    for item in info.get("orphans") or []:
                        fname = str(item.get("filename") or "")
                        item["preview_url"] = (
                            f"/api/batches/orphan-image?batch={_url_quote(info['batch_name'], safe='')}"
                            f"&file={_url_quote(fname, safe='')}"
                        )
                    if int(info.get("orphan_count") or 0) > 0:
                        total_orphans += int(info["orphan_count"])
                        summaries.append(info)
                except Exception:
                    continue
            self._send_json({
                "ok": True,
                "success": True,
                "batches": summaries,
                "total_orphans": total_orphans,
                "recommended_pattern": RECOMMENDED_SCAN_PATTERN,
            }, no_cache=True)
            return

        if route == "/api/batches/orphan-image":
            from Core.orphan_matcher import resolve_orphan_image_path
            batch_q = (query.get("batch") or query.get("batchName") or [""])[0].strip()
            file_q = (query.get("file") or query.get("filename") or [""])[0].strip()
            if not batch_q or not file_q:
                self._send_json({"ok": False, "success": False, "error": "Missing batch or file query parameter."}, status=400)
                return
            img_path = resolve_orphan_image_path(batch_q, file_q, input_root=INPUT_PATH, batches_root=BATCHES_DIR)
            if img_path is None:
                self._send_json({"ok": False, "success": False, "error": "Orphan image not found or invalid path."}, status=404)
                return
            self._serve_static_file(img_path, root_dir=img_path.parent)
            return

        if route == "/api/dev/prototypes/status":
            try:
                from Core.prototype_composites import get_prototype_cache_status

                st_proto = get_prototype_cache_status()
            except Exception as exc:
                st_proto = {
                    "available": False,
                    "indexed_sets": 0,
                    "proto_cards": 0,
                    "proto_finishes": 0,
                    "cache_bytes": 0,
                    "error": str(exc),
                }
            self._send_json({"ok": True, "success": True, **(st_proto if isinstance(st_proto, dict) else {})}, no_cache=True)
            return

        if route == "/api/system/prewarm-status":
            self._send_json(_get_cache_prewarm_status(), no_cache=True)
            return

        if route == "/api/multifeeds/quarantined":
            res_mf, etag = _get_quarantined_multifeeds_cached()
            req_hdrs = getattr(self, "headers", None)
            if_none = str(req_hdrs.get("If-None-Match") or "").strip() if req_hdrs is not None else ""
            if if_none and if_none == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                return
            self._send_json(res_mf, etag=etag)
            return

        if route in ("/api/multifeeds/image", "/api/multifeeds/quarantined-image"):
            from Core.global_scan_queue import resolve_quarantined_multifeed_image
            from Core.review_api_helpers import rasterize_pdf_page_bytes

            item_id_q = (query.get("id") or [""])[0].strip()
            side_q = (query.get("side") or ["F"])[0].strip().upper()
            batch_q = (query.get("batch") or query.get("batchName") or [""])[0].strip()
            file_q = (query.get("file") or query.get("filename") or [""])[0].strip()
            resolved_q = resolve_quarantined_multifeed_image(
                item_id_q,
                side=side_q,
                batch_name=batch_q,
                filename=file_q,
                batches_dir=BATCHES_DIR,
            )
            st_q = int(resolved_q.get("status") or 404)
            if st_q != 200:
                self._send_json({"ok": False, "error": str(resolved_q.get("error") or "Not found")}, status=st_q)
                return
            img_p_q = Path(resolved_q["path"])
            if resolved_q.get("is_pdf"):
                try:
                    jpeg_bytes, mime_t = rasterize_pdf_page_bytes(img_p_q, page_index=int(resolved_q.get("pdf_page") or 0))
                    self.send_response(200)
                    self.send_header("Content-Type", mime_t)
                    self.send_header("Content-Length", str(len(jpeg_bytes)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(jpeg_bytes)
                except Exception as exc_p:
                    self._send_json({"ok": False, "error": f"PDF preview failed: {exc_p}"}, status=500)
                return
            self._serve_static_file(img_p_q, root_dir=Path(resolved_q["root_dir"]))
            return

        if route == "/api/splitter/pending":
            from Core.flatbed_splitter import list_pending_splitter_reviews, load_splitter_profile
            batch_name = (query.get("batch") or [""])[0].strip()
            pending_items = list_pending_splitter_reviews(batch_name=batch_name)
            self._send_json({
                "success": True,
                "pending": pending_items,
                "count": len(pending_items),
                "profile": load_splitter_profile(),
            })
            return

        if route == "/api/checklists/lookup":
            from Core.database import normalize_set_name
            from Core.review_api_helpers import fast_checklist_lookup

            set_name = normalize_set_name((query.get("set") or [""])[0])
            q_txt = (query.get("q") or [""])[0].strip().lower()
            card_num = (query.get("cardNumber") or [""])[0].strip().lstrip("#")
            sub_hint = (query.get("subset") or [""])[0].strip()
            lim = max(10, min(200, int((query.get("limit") or ["40"])[0] or 40)))

            set_df, mt_ns = _get_cached_checklist_df_and_mtime(set_name if set_name else "")
            self._send_json(
                fast_checklist_lookup(
                    set_df,
                    set_name=set_name,
                    q_txt=q_txt,
                    card_num=card_num,
                    sub_hint=sub_hint,
                    lim=lim,
                    mtime_ns=mt_ns,
                )
            )
            return

        if route == "/api/checklists":
            from Core.config import TCDB_STANDARD_GLOSSARY
            from Core.database import normalize_set_name
            set_filter = normalize_set_name((query.get("set") or [""])[0])
            year_filter = (query.get("year") or [""])[0].strip()
            subset_filter = (query.get("subset") or [""])[0].strip()
            attr_filter = (query.get("attribute") or [""])[0].strip()
            status_filter = (query.get("status") or [""])[0].strip()
            q_filter = (query.get("q") or [""])[0].strip().lower()
            page_num = max(1, int((query.get("page") or ["1"])[0] or 1))
            limit_val = max(50, min(5000, int((query.get("limit") or ["350"])[0] or 350)))

            import Core.config as _cfg_cs
            chk_path = CHECKLIST_PATH
            set_chk_dirs = (
                _cfg_cs.get_set_checklists_read_dirs()
                if hasattr(_cfg_cs, "get_set_checklists_read_dirs") and Path(SET_CHECKLISTS_DIR) == Path(getattr(_cfg_cs, "SET_CHECKLISTS_DIR", SET_CHECKLISTS_DIR))
                else [SET_CHECKLISTS_DIR]
            )
            set_files_set: set[str] = set()
            for sc_d in set_chk_dirs:
                if sc_d.exists():
                    for p in sc_d.glob("*.csv"):
                        set_files_set.add(p.name)
            set_files = sorted(set_files_set)

            # Populate knownSets / knownYears from cached master metadata
            master_df = _get_cached_checklist_df("")
            total_records = len(master_df)
            known_sets = list(_CHK_MASTER_CACHE.get("known_sets") or [])
            known_years = list(_CHK_MASTER_CACHE.get("known_years") or [])

            # Fast path: use cached per-set CSV when a specific Set is chosen
            work_df = _get_cached_checklist_df(set_filter) if set_filter else master_df
            if not work_df.empty and year_filter:
                work_df = work_df[work_df["Set"].astype(str).str.contains(year_filter, regex=False, na=False)]

            known_subsets = sorted([s for s in work_df["Subset"].dropna().unique().tolist() if str(s).strip()]) if not work_df.empty else []

            if not work_df.empty:
                if subset_filter:
                    work_df = work_df[work_df["Subset"].astype(str) == subset_filter]
                if attr_filter:
                    work_df = work_df[work_df["Attributes"].astype(str).str.upper().str.contains(attr_filter.upper(), regex=False, na=False)]
                if status_filter in ("Downloaded (Front & Back)", "Missing Back Only", "Not Downloaded Yet"):
                    f_yes = work_df["Front_Downloaded"].astype(str).str.strip().str.lower() == "yes"
                    b_yes = work_df["Back_Downloaded"].astype(str).str.strip().str.lower() == "yes"
                    if status_filter == "Downloaded (Front & Back)":
                        work_df = work_df[f_yes & b_yes]
                    elif status_filter == "Missing Back Only":
                        work_df = work_df[f_yes & (~b_yes)]
                    else:
                        work_df = work_df[~f_yes]
                if q_filter:
                    q_mask = (
                        work_df["TCDB_CID"].astype(str).str.lower().str.contains(q_filter, regex=False, na=False)
                        | work_df["Player"].astype(str).str.lower().str.contains(q_filter, regex=False, na=False)
                        | work_df["Card Number"].astype(str).str.lower().str.contains(q_filter, regex=False, na=False)
                        | work_df["Subset"].astype(str).str.lower().str.contains(q_filter, regex=False, na=False)
                        | work_df["Team"].astype(str).str.lower().str.contains(q_filter, regex=False, na=False)
                        | work_df["Attributes"].astype(str).str.lower().str.contains(q_filter, regex=False, na=False)
                    )
                    work_df = work_df[q_mask]

            total_matching = len(work_df)
            offset = (page_num - 1) * limit_val
            rows = work_df.iloc[offset : offset + limit_val].to_dict(orient="records") if total_matching > 0 else []

            from Core.release_date_sync import load_release_dates_store, lookup_cached_release_date
            rel_store = load_release_dates_store()
            set_rel_map = {}
            for s_name in known_sets:
                rel_info = lookup_cached_release_date(set_name=str(s_name), store=rel_store)
                if rel_info.get("release_date"):
                    set_rel_map[str(s_name)] = rel_info["release_date"]
            selected_set_rel = ""
            if set_filter:
                selected_set_rel = set_rel_map.get(set_filter) or lookup_cached_release_date(set_name=set_filter, store=rel_store).get("release_date", "")

            self._send_json({
                "masterPath": str(chk_path),
                "setFiles": set_files,
                "knownSets": known_sets,
                "knownYears": known_years,
                "knownSubsets": known_subsets,
                "setReleaseDates": set_rel_map,
                "release_date": selected_set_rel,
                "totalRecords": total_records,
                "totalMatchingCount": total_matching,
                "page": page_num,
                "limit": limit_val,
                "glossary": TCDB_STANDARD_GLOSSARY,
                "rows": rows,
            })
            return

        if route == "/api/completion":
            import pandas as pd
            from Core.database import normalize_set_name
            from Core.market_engine import compute_all_set_completion_modes

            set_name = normalize_set_name((query.get("set") or [""])[0])
            mode_idx = max(0, min(4, int((query.get("modeIdx") or ["0"])[0] or 0)))
            excl_sn = (query.get("excludeSN") or ["false"])[0].lower() == "true"

            chk_df, chk_mt = _get_cached_checklist_df_and_mtime(set_name) if set_name else (pd.DataFrame(), -1)
            if chk_df is None or chk_df.empty or not set_name:
                self._send_json({"modes": [], "owned": [], "missing": [], "bySubset": [], "byPlayer": []})
                return

            inv_df, inv_mt = _get_cached_inventory_df_and_mtime()
            resp_key = (set_name, mode_idx, excl_sn, int(chk_mt), int(inv_mt))
            with _MEM_CACHE_LOCK:
                cached_comp = _COMPLETION_RESP_CACHE.get(resp_key)
            if cached_comp is not None:
                self._send_json(cached_comp)
                return

            res_all = compute_all_set_completion_modes(
                chk_df,
                inv_df,
                set_name=set_name,
                exclude_limited_print_runs=excl_sn,
                active_mode_idx=mode_idx,
            )
            modes_summary = res_all["modes"]
            owned_df = res_all["owned_df"]
            missing_df = res_all["missing_df"]
            combined_df = pd.concat([owned_df, missing_df], ignore_index=True) if (not owned_df.empty or not missing_df.empty) else pd.DataFrame()

            by_subset = []
            by_player = []
            if not combined_df.empty:
                sub_agg = (
                    combined_df.assign(_own=combined_df["Owned"].astype(bool).astype(int))
                    .groupby("Subset", sort=False)["_own"]
                    .agg(Owned="sum", Total="count")
                    .reset_index()
                )
                for sub_k, own_s, tot_s in zip(sub_agg["Subset"], sub_agg["Owned"], sub_agg["Total"]):
                    own_i, tot_i = int(own_s), int(tot_s)
                    by_subset.append({
                        "Subset": str(sub_k),
                        "Owned": own_i,
                        "Total": tot_i,
                        "Missing": tot_i - own_i,
                        "Pct": round((own_i / float(tot_i)) * 100.0, 1) if tot_i else 0.0,
                    })
                by_subset.sort(key=lambda x: (-x["Owned"], -x["Total"], x["Subset"]))

                plr_agg = (
                    combined_df.assign(_own=combined_df["Owned"].astype(bool).astype(int))
                    .groupby("Player", sort=False)["_own"]
                    .agg(Owned="sum", Total="count")
                    .reset_index()
                )
                for plr_k, own_p, tot_p in zip(plr_agg["Player"], plr_agg["Owned"], plr_agg["Total"]):
                    own_i, tot_i = int(own_p), int(tot_p)
                    by_player.append({
                        "Player": str(plr_k),
                        "Owned": own_i,
                        "Total": tot_i,
                        "Missing": tot_i - own_i,
                        "Pct": round((own_i / float(tot_i)) * 100.0, 1) if tot_i else 0.0,
                    })
                by_player.sort(key=lambda x: (-x["Owned"], -x["Total"], x["Player"]))

            resp_payload = {
                "modes": modes_summary,
                "owned": owned_df.head(2000).to_dict(orient="records") if not owned_df.empty else [],
                "missing": missing_df.head(2000).to_dict(orient="records") if not missing_df.empty else [],
                "bySubset": by_subset[:250],
                "byPlayer": by_player[:250],
            }
            with _MEM_CACHE_LOCK:
                if len(_COMPLETION_RESP_CACHE) >= 32:
                    _COMPLETION_RESP_CACHE.clear()
                _COMPLETION_RESP_CACHE[resp_key] = resp_payload
            self._send_json(resp_payload)
            return

        if route == "/api/purchase-planner":
            from urllib.parse import quote
            import pandas as pd
            from Core.config import canonical_subset_key, format_print_run, norm
            from Core.database import normalize_set_name
            from Core.market_engine import (
                _filter_set_rows_df,
                _safe_float,
                build_comp_key,
                generate_cards_to_buy_list,
                load_market_comps_by_key_cached,
            )

            set_name = normalize_set_name((query.get("set") or [""])[0])
            subset_f = (query.get("subset") or ["All Subsets"])[0].strip()
            player_f = (query.get("player") or [""])[0].strip()
            max_budget = float((query.get("maxBudget") or ["0"])[0] or 0)
            excl_sn = (query.get("excludeSN") or ["false"])[0].lower() == "true"

            set_slice, chk_mt = _get_cached_checklist_df_and_mtime(set_name) if set_name else (pd.DataFrame(), -1)
            if set_slice is None or set_slice.empty or not set_name:
                self._send_json({"rows": [], "summary": {"owned_count": 0, "total_count": 0, "missing_count": 0, "estimated_total_cost": 0.0}, "subsets": [], "players": []})
                return

            inv_df, inv_mt = _get_cached_inventory_df_and_mtime()
            try:
                comps_mt = int(MARKET_COMPS_CACHE_FILE.stat().st_mtime_ns) if MARKET_COMPS_CACHE_FILE.exists() else -1
            except OSError:
                comps_mt = -1
            pp_key = (set_name, subset_f, player_f, max_budget, excl_sn, int(chk_mt), int(inv_mt), comps_mt)
            with _MEM_CACHE_LOCK:
                cached_pp = _PURCHASE_PLANNER_CACHE.get(pp_key)
            if cached_pp is not None:
                self._send_json(cached_pp)
                return

            subsets_list = sorted(set_slice["Subset"].dropna().unique().tolist())
            players_list = sorted(set_slice["Player"].dropna().unique().tolist())[:500]

            if player_f:
                work = set_slice.copy()
                if subset_f and subset_f != "All Subsets":
                    work = work[work["Subset"].astype(str).str.lower() == subset_f.lower()]
                if player_f.startswith("#"):
                    cn_q = norm(player_f.lstrip("#"))
                    work = work[work["Card Number"].map(norm) == cn_q]
                else:
                    pf_low = player_f.lower()
                    work = work[
                        work["Player"].astype(str).str.lower().str.contains(pf_low, regex=False, na=False)
                        | work["Card Number"].astype(str).str.lower().eq(pf_low)
                    ]
                if excl_sn and not work.empty:
                    pr_nums = pd.to_numeric(work["Print Run"].map(format_print_run), errors="coerce")
                    work = work[pr_nums.isna()]

                inv_slice = _filter_set_rows_df(inv_df, set_name) if not inv_df.empty else pd.DataFrame()
                if not inv_slice.empty and "Status" in inv_slice.columns:
                    inv_slice = inv_slice[inv_slice["Status"] != "Sold"]
                canon_memo: dict[str, str] = {}

                def _canon_sub(s_v: str) -> str:
                    k = str(s_v)
                    h = canon_memo.get(k)
                    if h is None:
                        h = canonical_subset_key(k, set_name)
                        canon_memo[k] = h
                    return h

                owned_pairs = {
                    (norm(str(cn).lstrip("#")), _canon_sub(str(s)))
                    for cn, s in zip(inv_slice.get("Card Number", []), inv_slice.get("Subset", []))
                }
                work["Owned"] = [
                    (norm(str(cn).lstrip("#")), _canon_sub(str(s))) in owned_pairs
                    for cn, s in zip(work["Card Number"], work["Subset"])
                ]
                owned_cnt = int((work["Owned"] == True).sum())
                tot_cnt = len(work)
                miss = work[work["Owned"] != True].copy()

                if miss.empty:
                    buy_df = pd.DataFrame()
                    summary = {"owned_count": owned_cnt, "total_count": tot_cnt, "missing_count": 0, "estimated_total_cost": 0.0}
                else:
                    _, comps_by_key = load_market_comps_by_key_cached()
                    est_prices = []
                    prs_col = miss["Print Run"].tolist() if "Print Run" in miss.columns else [""] * len(miss)
                    for s_v, sub_v, cn_v, pl_v, pr_v in zip(
                        miss["Set"].tolist(),
                        miss["Subset"].tolist(),
                        miss["Card Number"].tolist(),
                        miss["Player"].tolist(),
                        prs_col,
                    ):
                        ck = build_comp_key(s_v, sub_v, cn_v, pl_v)
                        cc = comps_by_key.get(ck)
                        if cc and _safe_float(cc.get("Ungraded"), 0.0) > 0:
                            p_val = _safe_float(cc["Ungraded"], 1.50)
                        else:
                            pr_s = format_print_run(pr_v)
                            sub_u = str(sub_v or "Base").upper()
                            if pr_s == "1":
                                p_val = 150.00
                            elif pr_s.isdigit() and int(pr_s) <= 10:
                                p_val = 45.00
                            elif pr_s.isdigit() and int(pr_s) <= 50:
                                p_val = 18.00
                            elif pr_s.isdigit() and int(pr_s) <= 199:
                                p_val = 7.50
                            elif sub_u in ("BASE", "BASE SET"):
                                p_val = 1.25
                            else:
                                p_val = 3.00
                        est_prices.append(round(p_val, 2))
                    miss["Est_Cost_USD"] = est_prices
                    if max_budget > 0:
                        miss = miss[miss["Est_Cost_USD"] <= float(max_budget)].copy()
                    miss = miss.sort_values(by=["Est_Cost_USD", "Card Number"], ascending=[True, True]).reset_index(drop=True)
                    summary = {
                        "owned_count": owned_cnt,
                        "total_count": tot_cnt,
                        "missing_count": len(miss),
                        "estimated_total_cost": round(float(miss["Est_Cost_USD"].sum()), 2),
                    }
                    buy_df = miss.head(400).copy()
                    buy_df["eBay_Buy_Link"] = [
                        f"https://www.ebay.com/sch/i.html?_nkw={quote(f'{s_v} #{cn_v} {pl_v} {sub_v if sub_v != chr(66)+chr(97)+chr(115)+chr(101) else chr(39)*0}'.strip())}&_sop=15"
                        for s_v, sub_v, cn_v, pl_v in zip(
                            buy_df["Set"].tolist(),
                            buy_df["Subset"].tolist(),
                            buy_df["Card Number"].tolist(),
                            buy_df["Player"].tolist(),
                        )
                    ]
            else:
                target_type = "Specific Subset / Insert" if (subset_f and subset_f != "All Subsets") else "Set Completion"
                buy_df, summary = generate_cards_to_buy_list(
                    set_slice,
                    inv_df,
                    set_name=set_name,
                    target_type=target_type,
                    subset_filter="" if subset_f == "All Subsets" else subset_f,
                    rainbow_card_number="",
                    exclude_limited_print_runs=excl_sn,
                    max_budget_per_card=max_budget,
                    max_rows=400,
                )

            pp_payload = {
                "rows": buy_df.head(400).to_dict(orient="records") if not buy_df.empty else [],
                "summary": summary,
                "subsets": subsets_list,
                "players": players_list,
            }
            with _MEM_CACHE_LOCK:
                if len(_PURCHASE_PLANNER_CACHE) >= 32:
                    _PURCHASE_PLANNER_CACHE.clear()
                _PURCHASE_PLANNER_CACHE[pp_key] = pp_payload
            self._send_json(pp_payload)
            return

        if route == "/api/sales/strategy-recommendations":
            from Core.sales_engine import compute_expense_based_strategy_recommendations
            inv_df, _ = _get_cached_inventory_df_and_mtime()
            self._send_json(compute_expense_based_strategy_recommendations(inv_df))
            return

        if route == "/api/sales/grading-recommendations":
            from Core.sales_engine import filter_grading_recommendations
            inv_df, _ = _get_cached_inventory_df_and_mtime()
            records = inv_df.to_dict(orient="records") if (inv_df is not None and not inv_df.empty) else []
            include_all = (query.get("include_all") or ["false"])[0].strip().lower() == "true"
            grader_q = (query.get("grader") or [""])[0].strip()
            active_recs = [
                r for r in records
                if str(r.get("Status") or "").strip().lower() not in ("sold", "shipped", "archived", "disposed", "deleted")
            ]
            if include_all or grader_q.lower() == "hold raw":
                pool = active_recs
            else:
                pool = [
                    r for r in active_recs
                    if str(r.get("Recommended_Action") or "").strip().upper().startswith(("GRADE", "PC SLAB"))
                ]
            filters_dict = {
                "player": (query.get("player") or [""])[0].strip(),
                "set_name": (query.get("set_name") or query.get("set") or [""])[0].strip(),
                "subset": (query.get("subset") or [""])[0].strip(),
                "est_grade": (query.get("est_grade") or [""])[0].strip(),
                "grader": grader_q,
                "min_net_profit": (query.get("min_net_profit") or [""])[0].strip(),
                "min_roi_pct": (query.get("min_roi_pct") or [""])[0].strip(),
            }
            res = filter_grading_recommendations(pool, filters_dict)
            graders_opts = list(res.get("filter_options", {}).get("graders", []))
            for std_g in ("PSA", "BGS", "Hold Raw"):
                if std_g not in graders_opts:
                    graders_opts.append(std_g)
            res["filter_options"]["graders"] = graders_opts
            self._send_json({"success": True, **res}, no_cache=True)
            return

        if route == "/api/directory":
            self._send_json(_get_cached_directory_records())
            return

        if route == "/api/market-data":
            from Core.market_engine import load_grading_tiers_cache
            from Core.valuation_store import compute_live_urgent_alerts

            alert_settings = _read_json_file(MARKET_SETTINGS_FILE, {})
            inv_recs_m = _get_cached_inventory_records()
            live_alerts_m = compute_live_urgent_alerts(
                inv_recs_m,
                alert_settings=alert_settings if isinstance(alert_settings, dict) else {},
                v2_db_path=_DEFAULT_VALUATION_DB_PATH,
            )
            self._send_json({
                "tiers": load_grading_tiers_cache(),
                "comps": _read_csv_records(MARKET_COMPS_CACHE_FILE, max_rows=15000),
                "history": _read_csv_records(COLLECTION_HISTORY_FILE, max_rows=1000),
                "alerts": live_alerts_m.get("alerts") or [],
                "alertBreakdown": live_alerts_m.get("summary") or {},
                "alertSettings": alert_settings,
            })
            return

        if route == "/api/sales-data":
            from Core.sales_engine import load_expenses_and_pricing_config, load_listing_drafts_df
            self._send_json({
                "expensesConfig": load_expenses_and_pricing_config(),
                "listingDrafts": load_listing_drafts_df().to_dict(orient="records"),
                "recommendedLots": _read_json_file(RECOMMENDED_LOTS_FILE, []),
                "cardLevelTargets": _read_json_file(CARD_LEVEL_TARGETS_FILE, {}),
            })
            return

        if route == "/api/schedules":
            import cli
            self._send_json(cli.load_all_scheduled_jobs(query_live_os_status=True))
            return

        if route == "/api/maintenance/schedule":
            from Core.maintenance_scheduler import is_worker_pool_busy, load_maintenance_schedule
            _ln_pair_m = _LANES_SNAPSHOT_PAIR
            _ln_snap_m = _ln_pair_m[1] if (isinstance(_ln_pair_m, tuple) and len(_ln_pair_m) == 2 and isinstance(_ln_pair_m[1], dict)) else None
            busy, reason = is_worker_pool_busy(lanes_snapshot=_ln_snap_m)
            self._send_json({
                "schedule": load_maintenance_schedule(),
                "worker_busy": busy,
                "busy_reason": reason,
            })
            return

        if route == "/api/maintenance/idle-status":
            from Core.maintenance_scheduler import get_idle_maintenance_status

            self._send_json(get_idle_maintenance_status(), no_cache=True)
            return

        if route == "/api/maintenance/audit-inventory-names":
            self._send_json(_audit_inventory_names_against_checklist())
            return

        if route == "/api/maintenance/release-dates/status":
            from Core.release_date_sync import get_release_date_sync_status
            self._send_json(get_release_date_sync_status())
            return

        if route == "/api/maintenance/release-dates/options":
            from Core.release_date_sync import get_release_date_sync_filter_options
            self._send_json({"ok": True, "success": True, **get_release_date_sync_filter_options()})
            return

        if route == "/api/maintenance/reconcile-downloads/status":
            jid = (query.get("job_id") or [""])[0].strip()
            self._send_json(_get_reconcile_job_status(job_id=jid), no_cache=True)
            return

        if route == "/api/inventory/audit-attributes/latest":
            import Core.config as _cfg_live

            lp = Path(_cfg_live.CACHE_SYSTEM_DIR) / "last_attribute_audit.json"
            data_out = None
            if lp.is_file():
                try:
                    raw_l = json.loads(lp.read_text(encoding="utf-8-sig"))
                    if isinstance(raw_l, dict):
                        data_out = raw_l
                except Exception:
                    data_out = None
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "has_result": data_out is not None,
                    "generated_at_utc": (data_out or {}).get("generated_at_utc") or "",
                    "result": data_out,
                },
                no_cache=True,
            )
            return

        if route == "/api/checklists/cleanup-redundant-subsets/latest":
            import Core.config as _cfg_live

            lp = Path(_cfg_live.CACHE_SYSTEM_DIR) / "last_subset_cleanup_preview.json"
            data_out = None
            if lp.is_file():
                try:
                    raw_l = json.loads(lp.read_text(encoding="utf-8-sig"))
                    if isinstance(raw_l, dict):
                        data_out = raw_l
                except Exception:
                    data_out = None
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "has_result": data_out is not None,
                    "generated_at_utc": (data_out or {}).get("generated_at_utc") or "",
                    "result": data_out,
                },
                no_cache=True,
            )
            return

        if route == "/api/jobs/checkpoints":
            rev_cp = _compute_checkpoints_revision()
            if self._check_etag_304(rev_cp):
                return
            self._send_json_with_etag({"success": True, "revision": rev_cp, "checkpoints": _list_active_resumable_checkpoints()}, no_cache=True, etag=rev_cp)
            return

        if route == "/api/config/tracked-sets":
            self._send_json(_load_tracked_sets_list())
            return

        if route == "/api/tracked-sets/health":
            from Core.scraper_engine import get_tracked_sets_health
            self._send_json(get_tracked_sets_health(), no_cache=True)
            return

        if route == "/api/notifications":
            from Core.config import NOTIFICATIONS_CSV_COLUMNS
            notif_csv = _live_notifications_csv()
            notif_cols = list(NOTIFICATIONS_CSV_COLUMNS)
            for _extra_c in ("Toast_Only", "Inbox", "Unread_Badge"):
                if _extra_c not in notif_cols:
                    notif_cols.append(_extra_c)
            if not notif_csv.exists():
                _write_csv_records(notif_csv, [], explicit_cols=notif_cols)
            all_notifs = _read_csv_records(notif_csv, max_rows=5000)

            def _enrich_unread_badge(item: dict) -> dict:
                out_n = dict(item)
                raw_ub = out_n.get("Unread_Badge")
                sev_l = str(out_n.get("Severity") or "info").strip().lower()
                imp_l = str(out_n.get("Importance") or "").strip().lower()
                if raw_ub in ("True", "False", True, False):
                    ub_bool = str(raw_ub).strip().lower() == "true"
                else:
                    ub_bool = (sev_l in ("error", "warning", "high", "urgent")) or (imp_l in ("high", "urgent"))
                out_n["Unread_Badge"] = "True" if ub_bool else "False"
                out_n["unread_badge"] = ub_bool
                return out_n

            visible_history = [_enrich_unread_badge(n) for n in all_notifs if str(n.get("Cleared", "False")).lower() != "true"]
            visible_history.reverse()
            inbox_notifs = [
                n for n in visible_history
                if str(n.get("Toast_Only", "False")).lower() != "true"
                and str(n.get("Inbox", "True")).lower() != "false"
            ]
            unread_badge_count = sum(1 for n in inbox_notifs if bool(n.get("unread_badge")))
            self._send_json({
                "notifications": inbox_notifs,
                "history": visible_history,
                "unreadBadgeCount": unread_badge_count,
                "totalArchivedCount": len(all_notifs),
                "csvPath": str(notif_csv),
            })
            return

        if route == "/api/sold-cards":
            from Core.config import SOLD_CARDS_CSV_COLUMNS
            sold_csv = _live_sold_cards_csv()
            if not sold_csv.exists():
                _write_csv_records(sold_csv, [], explicit_cols=SOLD_CARDS_CSV_COLUMNS)
            sold_rows = _read_csv_records(sold_csv, max_rows=20000)
            sold_rows.reverse()
            self._send_json({
                "rows": sold_rows,
                "csvPath": str(sold_csv),
            })
            return

        if route == "/api/inventory/card-level":
            import pandas as pd
            from Core.database import group_inventory_with_graded_separation, load_inventory_df
            from Core.graded_cards import is_card_graded
            from Core.sales_engine import build_card_level_inventory_df
            inv_df = load_inventory_df()
            if inv_df.empty:
                self._send_json({"rows": [], "totalUniqueCards": 0})
                return
            graded_mask = inv_df.apply(lambda r: is_card_graded(r.to_dict()), axis=1)
            raw_df = inv_df[~graded_mask].copy()
            graded_df = inv_df[graded_mask].copy()
            rows_out = []
            if not raw_df.empty:
                raw_cl = build_card_level_inventory_df(raw_df, default_retain_qty=1)
                if not raw_cl.empty:
                    for rec in raw_cl.to_dict(orient="records"):
                        rec["Is_Graded"] = "False"
                        rec["Grading_Company"] = ""
                        rec["Graded_Grade"] = ""
                        rec["Graded_Badge"] = ""
                        rec["Cert_Numbers"] = ""
                        rows_out.append(rec)
            if not graded_df.empty:
                gr_cl = group_inventory_with_graded_separation(graded_df)
                if not gr_cl.empty:
                    for rec in gr_cl.to_dict(orient="records"):
                        # Align common sales_engine column names so existing UI tables render cleanly
                        rec.setdefault("Owned_Qty", int(rec.get("Total_Owned") or 0))
                        rec.setdefault("Retain_Qty", 1)
                        rec.setdefault("Surplus_Qty", max(0, int(rec.get("Total_Owned") or 0) - 1))
                        rec.setdefault("Avg_Raw_Price", float(rec.get("Avg_Value") or 0.0))
                        rec.setdefault("Total_Market_Value", float(rec.get("Total_Value") or 0.0))
                        rows_out.append(rec)
            self._send_json({
                "rows": rows_out,
                "totalUniqueCards": len(rows_out),
            })
            return

        if route == "/api/sales/set-blurb":
            from Core.sales_engine import fetch_and_cache_set_blurb
            set_q = (query.get("set") or [""])[0].strip()
            force_ref = (query.get("forceRefresh") or ["false"])[0].lower() == "true"
            reset_def = (query.get("resetToDefault") or ["false"])[0].lower() == "true"
            self._send_json(fetch_and_cache_set_blurb(set_q, force_refresh=force_ref, reset_to_default=reset_def))
            return

        if route == "/api/sales/listing-image":
            from Core.sales_engine import render_listing_upload_image_for_card

            sku_v = (query.get("sku") or [""])[0].strip()
            side_v = (query.get("side") or ["front"])[0].strip().lower()
            t_type = (query.get("targetType") or ["inventory"])[0].strip().lower()
            b_name = (query.get("batchName") or [""])[0].strip()
            fmt_v = (query.get("format") or ["JPEG"])[0].strip().upper()
            dl_flag = (query.get("download") or ["false"])[0].strip().lower() == "true"
            if not sku_v:
                self._send_json({"success": False, "error": "Missing required sku parameter."}, status=400)
                return
            try:
                img_bytes, ctype, meta = render_listing_upload_image_for_card(
                    sku=sku_v,
                    side=side_v,
                    target_type=t_type,
                    batch_name=b_name,
                    image_format=fmt_v,
                )
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                if dl_flag and meta.get("output_filename"):
                    self.send_header("Content-Disposition", f'attachment; filename="{meta["output_filename"]}"')
                self.send_header("Content-Length", str(len(img_bytes)))
                self.end_headers()
                self.wfile.write(img_bytes)
            except FileNotFoundError as e:
                self._send_json({"success": False, "error": str(e)}, status=404)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/sales/lots":
            import math
            from Core.sales_engine import build_card_level_inventory_df, generate_lot_and_set_recommendations

            def _sanitize_lot_val(v):
                if isinstance(v, float):
                    return 0.0 if (math.isnan(v) or math.isinf(v)) else v
                if isinstance(v, list):
                    return [_sanitize_lot_val(item) for item in v]
                if isinstance(v, dict):
                    return {str(k): _sanitize_lot_val(val) for k, val in v.items()}
                return v

            strict_multi = (query.get("strictMulti") or ["true"])[0].lower() == "true"
            inv_df, inv_mt_ns = _get_cached_inventory_df_and_mtime()
            try:
                tgt_mt = int(CARD_LEVEL_TARGETS_FILE.stat().st_mtime_ns) if CARD_LEVEL_TARGETS_FILE.exists() else 0
            except OSError:
                tgt_mt = 0
            try:
                ms_mt = int(MARKET_SETTINGS_FILE.stat().st_mtime_ns) if MARKET_SETTINGS_FILE.exists() else 0
            except OSError:
                ms_mt = 0
            lots_cache_key = (int(inv_mt_ns), bool(strict_multi), tgt_mt, ms_mt)

            with _MEM_CACHE_LOCK:
                cached_lots = _SALES_LOTS_CACHE.get(lots_cache_key)
            if cached_lots is None:
                with _LOTS_CACHE_LOCK:
                    with _MEM_CACHE_LOCK:
                        cached_lots = _SALES_LOTS_CACHE.get(lots_cache_key)
                    if cached_lots is None:
                        lots_df = generate_lot_and_set_recommendations(inv_df, only_surplus_multi_copies=strict_multi)
                        card_lvl_df = build_card_level_inventory_df(inv_df, default_retain_qty=1)
                        raw_lots = lots_df.to_dict(orient="records") if not lots_df.empty else []
                        clean_lots = []
                        for row in raw_lots:
                            cleaned = _sanitize_lot_val(row)
                            if not isinstance(cleaned.get("Included_Cards"), list):
                                cleaned["Included_Cards"] = []
                            if not isinstance(cleaned.get("Missing_Cards"), list):
                                cleaned["Missing_Cards"] = []
                            cleaned["Target_Total_Cards"] = int(cleaned.get("Target_Total_Cards") or cleaned.get("Total_Cards") or 0)
                            cleaned["Included_Count"] = int(cleaned.get("Included_Count") or len(cleaned["Included_Cards"]) or cleaned.get("Total_Cards") or 0)
                            cleaned["Missing_Count"] = int(cleaned.get("Missing_Count") or len(cleaned["Missing_Cards"]) or 0)
                            cleaned["Completion_Summary"] = str(cleaned.get("Completion_Summary") or "")
                            clean_lots.append(cleaned)
                        cached_lots = {
                            "lots": clean_lots,
                            "cardLevel": card_lvl_df.to_dict(orient="records") if not card_lvl_df.empty else [],
                        }
                        with _MEM_CACHE_LOCK:
                            _SALES_LOTS_CACHE.clear()
                            _SALES_LOTS_CACHE[lots_cache_key] = cached_lots
            self._send_json(cached_lots)
            return
        if route == "/api/config/set-cart":
            self._send_json(_read_json_file(SET_CART_JSON_FILE, []))
            return

        if route == "/api/marketplace/overview":
            from Core.collx_messaging import load_collx_messaging_state
            from Core.database import load_inventory_df
            from Core.marketplace_hub import build_marketplace_overview
            from Core.valuation_store import load_valuation_overrides

            inv_df = load_inventory_df()
            inv_records = inv_df.to_dict(orient="records") if (inv_df is not None and not inv_df.empty) else []
            overrides = load_valuation_overrides()
            overview = build_marketplace_overview(inventory_records=inv_records, overrides=overrides)
            collx_state = load_collx_messaging_state()
            collx_summary = dict(collx_state.get("summary") or {})
            overview_summary = dict(overview.get("summary") or {})
            overview_summary["collx_outbox_count"] = int(collx_summary.get("total_outbox", 0))
            overview_summary["collx_pending_approval_count"] = int(collx_summary.get("pending_approval_count", 0))
            overview_summary["collx_approved_count"] = int(collx_summary.get("approved_count", 0))
            overview_summary["collx_sent_today_count"] = int(collx_summary.get("sent_today_count", 0))
            overview_summary["collx_daily_remaining"] = int(collx_summary.get("daily_remaining", 0))
            overview["summary"] = overview_summary
            overview["collx_messaging_summary"] = collx_summary
            self._send_json({"success": True, **overview}, no_cache=True)
            return

        if route == "/api/marketplace/collx/messages":
            from Core.collx_messaging import PLACEHOLDER_TOKENS, load_collx_messaging_state

            state = load_collx_messaging_state()
            self._send_json(
                {"success": True, "placeholder_tokens": list(PLACEHOLDER_TOKENS), **state},
                no_cache=True,
            )
            return

        if route == "/api/security/secrets/status":
            self._send_json(_build_security_secrets_status_payload(), no_cache=True)
            return

        if route == "/api/valuation/policy":
            from Core.pricing_policy import load_pricing_policy

            pol = load_pricing_policy()
            flat_q = {k: v[0] for k, v in query.items() if v}
            preview = _build_policy_live_preview(pol, flat_q)
            self._send_json({"ok": True, "success": True, "policy": pol, "preview": preview}, no_cache=True)
            return

        if route == "/api/valuation/audit" or route.startswith("/api/valuation/audit/"):
            from Core.pricing_policy import (
                calculate_bundle_and_net_profit,
                calculate_grading_ev_and_roi,
                calculate_shipping_tier,
                load_pricing_policy,
            )
            from Core.valuation_engine import detect_rip_card_info, get_card_valuation_audit

            sku_param = ""
            if route.startswith("/api/valuation/audit/"):
                sku_param = route[len("/api/valuation/audit/"):].strip().strip("/")
            if not sku_param:
                sku_param = str((query.get("sku") or [""])[0]).strip()
            batch_q = str((query.get("batch_name") or query.get("batch") or [""])[0]).strip()
            if not sku_param:
                self._send_json({"ok": False, "success": False, "error": "Missing SKU for valuation audit"}, status=400)
                return

            card_row, source_kind, resolved_batch = _resolve_card_by_sku_across_hub(sku_param, batch_name=batch_q)
            audit_raw = get_card_valuation_audit(
                sku_param,
                card_fallback=card_row,
                db_path=_DEFAULT_VALUATION_DB_PATH,
            )
            audit_d = dict(audit_raw or {})

            pol = load_pricing_policy()
            eff_card = dict(card_row or audit_d.get("card") or {"SKU": sku_param})
            is_rip_c, det_rip_st = detect_rip_card_info(eff_card)
            rip_status = str(
                audit_d.get("Rip_Status")
                or audit_d.get("rip_status")
                or eff_card.get("Rip_Status")
                or (det_rip_st if is_rip_c else "")
            ).strip()

            try:
                mkt_val = float(
                    audit_d.get("Market_Value")
                    or audit_d.get("market_value")
                    or eff_card.get("Market_Value")
                    or eff_card.get("Raw_Price")
                    or 0.0
                )
            except Exception:
                mkt_val = 0.0
            try:
                ask_val = float(
                    audit_d.get("Suggested_List_Price")
                    or audit_d.get("suggested_list_price")
                    or eff_card.get("Suggested_List_Price")
                    or eff_card.get("Rec_Sale_Price")
                    or mkt_val
                )
            except Exception:
                ask_val = mkt_val

            ship_info = audit_d.get("shipping") if isinstance(audit_d.get("shipping"), dict) else calculate_shipping_tier(ask_val or mkt_val, card=eff_card, policy=pol)
            profit_info = (
                audit_d.get("bundle_profit_breakdown")
                if isinstance(audit_d.get("bundle_profit_breakdown"), dict)
                else (
                    audit_d.get("profit")
                    if isinstance(audit_d.get("profit"), dict)
                    else calculate_bundle_and_net_profit(ask_val or mkt_val, card=eff_card, policy=pol)
                )
            )
            grading_info = audit_d.get("grading_breakdown") or audit_d.get("grading") or audit_d.get("grading_ev")
            if not isinstance(grading_info, dict):
                try:
                    p9 = float(audit_d.get("Projected_PSA9") or audit_d.get("projected_psa9") or eff_card.get("PSA_9_Price") or 0.0) or None
                except Exception:
                    p9 = None
                try:
                    p10 = float(audit_d.get("Projected_PSA10") or audit_d.get("projected_psa10") or eff_card.get("PSA_10_Price") or 0.0) or None
                except Exception:
                    p10 = None
                grading_info = calculate_grading_ev_and_roi(
                    max(mkt_val, 0.20),
                    projected_psa9=p9,
                    projected_psa10=p10,
                    card=eff_card,
                    policy=pol,
                )

            accepted = audit_d.get("accepted_comps")
            if not isinstance(accepted, list):
                accepted = audit_d.get("comps_used") if isinstance(audit_d.get("comps_used"), list) else []
            vetoed = audit_d.get("vetoed_comps")
            if not isinstance(vetoed, list):
                vetoed = audit_d.get("rejected_comps") if isinstance(audit_d.get("rejected_comps"), list) else (
                    audit_d.get("vetoed_listings") if isinstance(audit_d.get("vetoed_listings"), list) else []
                )

            v2_math = audit_d.get("v2_valuation") if isinstance(audit_d.get("v2_valuation"), dict) else None
            if v2_math is None:
                from Core.pricing_policy import compute_valuation_math

                act_bin_fl = audit_d.get("active_bin_floor") or audit_d.get("active_floor_usd")
                act_list_arg = audit_d.get("active_listings") if isinstance(audit_d.get("active_listings"), list) else (
                    [{"total_price": float(act_bin_fl)}] if act_bin_fl else ()
                )
                fb_anc_arg = audit_d.get("fallback_anchor") if isinstance(audit_d.get("fallback_anchor"), dict) else (
                    {"anchor_usd": mkt_val, "fallback_tier": str(audit_d.get("fallback_tier") or "Model_Scarcity")}
                    if (mkt_val > 0 and not accepted)
                    else None
                )
                v2_math = compute_valuation_math(
                    eff_card,
                    sold_comps=accepted,
                    active_listings=act_list_arg,
                    fallback_anchor=fb_anc_arg,
                    pop_stats={
                        "psa10_pop": audit_d.get("psa10_pop"),
                        "total_pop": audit_d.get("total_pop"),
                        "gem_rate": audit_d.get("gem_rate"),
                    },
                    policy=pol,
                )

            dyn_floor_entry: dict = {}
            try:
                from Core.pricing_policy import compute_portfolio_balanced_floors

                dp_cfg = pol.get("dynamic_portfolio_floor") if isinstance(pol.get("dynamic_portfolio_floor"), dict) else {}
                if bool(dp_cfg.get("enabled", True)):
                    import Core.config as _cfg_val

                    inv_recs = _get_cached_inventory_records() or [eff_card]
                    strat_obj = {}
                    strat_p = _cfg_val.resolve_sandbox_read_path(_cfg_val.EXPENSES_PRICING_CONFIG_FILE)
                    if Path(strat_p).is_file():
                        try:
                            strat_obj = json.loads(Path(strat_p).read_text(encoding="utf-8-sig"))
                        except Exception:
                            strat_obj = {}
                    pf_all = compute_portfolio_balanced_floors(inv_recs, pricing_policy=pol, pricing_strategy=strat_obj)
                    dyn_floor_entry = dict((pf_all.get("per_sku") or {}).get(sku_param) or {})
                    dyn_floor_entry["portfolio_summary"] = pf_all.get("summary") or {}
            except Exception:
                dyn_floor_entry = {}

            thesaurus_trace = audit_d.get("fallback_anchor") if isinstance(audit_d.get("fallback_anchor"), dict) else {}
            comc_floor_out = audit_d.get("comc_floor")
            comc_cal_out = audit_d.get("comc_calibration")
            if comc_floor_out is None or comc_cal_out is None:
                try:
                    from Core.comc_rss_engine import compute_comc_set_calibration, lookup_comc_card_floor

                    if comc_floor_out is None:
                        comc_floor_out = lookup_comc_card_floor(eff_card, db_path=_DEFAULT_VALUATION_DB_PATH, policy=pol)
                    if comc_cal_out is None and eff_card.get("Set"):
                        c_cal = compute_comc_set_calibration(str(eff_card.get("Set") or ""), subset="Base", db_path=_DEFAULT_VALUATION_DB_PATH)
                        comc_cal_out = {
                            "active": bool(c_cal.get("active")),
                            "set_median_net_usd": c_cal.get("set_median_net_usd"),
                            "sample_count": int(c_cal.get("sample_count") or 0),
                        }
                except Exception:
                    pass
            disambig_conf = str(
                audit_d.get("disambiguation_confidence")
                or (audit_d.get("ai_deep_comp") or {}).get("disambiguation_confidence")
                or (audit_d.get("ai_escalation") or {}).get("ai_output", {}).get("disambiguation_confidence")
                or audit_d.get("Comp_Confidence")
                or "HIGH"
            )

            from Core.valuation_engine import _annotate_listings_with_exclusions, build_cross_check_links, build_stack_cache_key
            from Core.valuation_store import (
                build_v2_valuation_source_rows,
                build_values_card_key,
                get_excluded_listing_fingerprints,
                get_valuation_history,
            )

            eff_stack_key = str(audit_d.get("stack_key") or "").strip() or build_stack_cache_key(eff_card)
            excl_act_fps = get_excluded_listing_fingerprints(eff_stack_key, bucket="active", db_path=_DEFAULT_VALUATION_DB_PATH)
            excl_sold_fps = get_excluded_listing_fingerprints(eff_stack_key, bucket="sold", db_path=_DEFAULT_VALUATION_DB_PATH)
            accepted, _, excl_sold_cnt = _annotate_listings_with_exclusions(accepted, excl_sold_fps)
            raw_act_list = audit_d.get("active_listings") if isinstance(audit_d.get("active_listings"), list) else []
            active_listings_ann, _, excl_act_cnt = _annotate_listings_with_exclusions(
                raw_act_list, excl_act_fps, default_source="ebay_browse"
            )
            audit_for_src = {**audit_d, "accepted_comps": accepted, "active_listings": active_listings_ann, "v2_valuation": v2_math}
            v2_source_rows = build_v2_valuation_source_rows(eff_card, audit_for_src)
            val_history = get_valuation_history(sku_param, card_key=build_values_card_key(eff_card))

            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "schema_version": 2,
                    "sku": sku_param,
                    "stack_key": eff_stack_key,
                    "source_kind": source_kind,
                    "batch_name": resolved_batch or batch_q,
                    "card": eff_card,
                    **audit_d,
                    "accepted_comps": accepted,
                    "vetoed_comps": vetoed,
                    "active_listings": active_listings_ann,
                    "user_excluded_active_count": excl_act_cnt,
                    "user_excluded_sold_count": excl_sold_cnt,
                    "v2_source_rows": v2_source_rows,
                    "valuation_history": val_history,
                    "search_provenance": audit_d.get("search_provenance") or {},
                    "cross_check_links": (
                        audit_d.get("cross_check_links")
                        or (audit_d.get("search_provenance") or {}).get("cross_check_links")
                        or build_cross_check_links(eff_card)
                    ),
                    "priced_at_utc": str(
                        audit_d.get("priced_at_utc")
                        or audit_d.get("cached_at")
                        or audit_d.get("audit_updated_at")
                        or ""
                    ).strip(),
                    "is_rip_card": bool(audit_d.get("is_rip_card") or audit_d.get("Is_Rip_Card") or is_rip_c),
                    "rip_status": rip_status,
                    "market_value": round(mkt_val, 2),
                    "suggested_list_price": round(ask_val, 2),
                    "shipping": ship_info,
                    "shipping_tier": ship_info.get("shipping_tier") or ship_info.get("Shipping_Tier"),
                    "profit": profit_info,
                    "net_pocket_profit": profit_info.get("net_pocket_profit"),
                    "grading_ev": grading_info,
                    "v2_valuation": v2_math,
                    "completed_sales_range": v2_math.get("completed_sales_range") or {},
                    "current_listings_range": v2_math.get("current_listings_range") or {},
                    "str_pct": v2_math.get("str_pct"),
                    "liquidity_tier": v2_math.get("liquidity_tier") or "",
                    "recommended_list_prices": v2_math.get("recommended_list_prices") or {},
                    "internal_valuation": v2_math.get("internal_valuation") or {},
                    "ival_usd": v2_math.get("ival_usd"),
                    "gyr_ratio": v2_math.get("gyr_ratio"),
                    "pop_dilution_risk": v2_math.get("pop_dilution_risk") or "",
                    "fallback_tier": audit_d.get("fallback_tier") or v2_math.get("fallback_tier") or "",
                    "thesaurus_trace": thesaurus_trace,
                    "comc_floor": comc_floor_out,
                    "comc_calibration": comc_cal_out or {},
                    "comc_cross_ratio": audit_d.get("comc_cross_ratio"),
                    "comc_ask_ladder": audit_d.get("comc_ask_ladder") or (comc_floor_out.get("active_ask_ladder") if isinstance(comc_floor_out, dict) else []) or [],
                    "audit_flags": audit_d.get("audit_flags") or [],
                    "audit_notes": audit_d.get("audit_notes") or [],
                    "disambiguation_confidence": disambig_conf,
                    "dynamic_floor": dyn_floor_entry,
                    "fees": v2_math.get("fees") or {},
                    "ai_budget_summary": _safe_ai_budget_summary(),
                    **_get_gemini_billing_circuit_fields(),
                    "quotas": _safe_quota_status(),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/v2/portfolio-floor-summary":
            import Core.config as _cfg_pf
            from Core.pricing_policy import compute_portfolio_balanced_floors, load_pricing_policy

            pol = load_pricing_policy()
            dp_cfg = pol.get("dynamic_portfolio_floor") if isinstance(pol.get("dynamic_portfolio_floor"), dict) else {}
            mp_q = str((query.get("marketplace") or ["ebay"])[0]).strip().lower() or "ebay"
            inc_sku = str((query.get("include_per_sku") or ["0"])[0]).strip().lower() in ("1", "true", "yes")
            inv_recs = _get_cached_inventory_records()
            strat_obj = {}
            strat_p = _cfg_pf.resolve_sandbox_read_path(_cfg_pf.EXPENSES_PRICING_CONFIG_FILE)
            if Path(strat_p).is_file():
                try:
                    strat_obj = json.loads(Path(strat_p).read_text(encoding="utf-8-sig"))
                except Exception:
                    strat_obj = {}
            pf_res = compute_portfolio_balanced_floors(
                inv_recs,
                pricing_policy=pol,
                pricing_strategy=strat_obj,
                marketplace=mp_q,
            )
            per_sku_map = pf_res.get("per_sku") or {}
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "enabled": bool(dp_cfg.get("enabled", True)),
                    "summary": pf_res.get("summary") or {},
                    "per_sku_count": len(per_sku_map),
                    "per_sku": per_sku_map if inc_sku else {},
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/v2/quotas":
            self._send_json({"ok": True, "success": True, **_build_v2_quotas_payload()}, no_cache=True)
            return

        if route == "/api/valuation/ebay-quota":
            from Core.market_engine import get_ebay_browse_quota_status
            from Core.valuation_engine import get_tier1_circuit_status, load_130point_cf_cookies

            force_ref_q = str(query.get("refresh", ["0"])[0]).strip().lower() in ("1", "true", "yes")
            q_ebay = get_ebay_browse_quota_status(force_refresh=force_ref_q)
            t1_circ = get_tier1_circuit_status()
            cf_130 = load_130point_cf_cookies()
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "ebay_browse_quota": q_ebay,
                    "tier1_circuits": t1_circ,
                    "cf_130point": {
                        "has_cf_clearance": bool(cf_130.get("has_cf_clearance")),
                        "saved_at_utc": cf_130.get("saved_at_utc") or "",
                    },
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/ai-budget":
            b_sum = _safe_ai_budget_summary()
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    **b_sum,
                    "ai_budget": b_sum,
                    "quotas": _safe_quota_status(),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/active-market" or route.startswith("/api/valuation/active-market/"):
            from Core.valuation_engine import build_active_market_pricing

            sku_param = ""
            if route.startswith("/api/valuation/active-market/"):
                sku_param = route[len("/api/valuation/active-market/"):].strip().strip("/")
            if not sku_param:
                sku_param = str((query.get("sku") or [""])[0]).strip()
            force_q = str((query.get("force") or ["0"])[0]).strip().lower() in ("1", "true", "yes")
            if not sku_param:
                self._send_json({"ok": False, "success": False, "error": "missing_sku", "message": "sku is required"}, status=400, no_cache=True)
                return

            am_res = build_active_market_pricing(
                sku_param,
                force=force_q,
                db_path=_DEFAULT_VALUATION_DB_PATH,
                transport=_DEFAULT_VALUATION_TRANSPORT,
            )
            if am_res.get("error") == "sku_not_found":
                self._send_json({"success": False, **am_res}, status=404, no_cache=True)
                return

            # Enrich with v2 STR & active-vs-sold ratio from existing SQLite audit
            v2_str_pct = None
            v2_liq_tier = ""
            sold_90d = 0
            try:
                from Core.valuation_store import get_v2_audit_summaries_by_skus

                v2_s = (get_v2_audit_summaries_by_skus([sku_param], db_path=_DEFAULT_VALUATION_DB_PATH) or {}).get(sku_param) or {}
                v2_str_pct = v2_s.get("str_pct")
                v2_liq_tier = v2_s.get("liquidity_tier") or ""
                sold_90d = int((am_res.get("pricing") or {}).get("provenance", {}).get("sold_comps_count") or 0)
                act_cnt = int((am_res.get("active") or {}).get("active_count") or 0)
                if v2_str_pct is None and (sold_90d + act_cnt) > 0:
                    v2_str_pct = round(100.0 * sold_90d / (sold_90d + act_cnt), 2)
                if not v2_liq_tier:
                    if sold_90d >= 5 and (v2_str_pct or 0.0) >= 40.0:
                        v2_liq_tier = "HIGH"
                    elif sold_90d >= 2 or (sold_90d >= 1 and act_cnt > 0):
                        v2_liq_tier = "MODERATE"
                    else:
                        v2_liq_tier = "ILLIQUID"
            except Exception:
                pass

            act_med = (am_res.get("active") or {}).get("active_median")
            sold_p75 = (am_res.get("pricing") or {}).get("sold_baseline_p75")
            act_vs_sold = round(float(act_med) / float(sold_p75), 3) if (act_med and sold_p75 and float(sold_p75) > 0) else None
            self._send_json(
                {
                    "success": bool(am_res.get("ok", True)),
                    **am_res,
                    "str_pct": v2_str_pct,
                    "liquidity_tier": v2_liq_tier,
                    "sold_90d_count": sold_90d,
                    "active_vs_sold_ratio": act_vs_sold,
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/thesaurus/status":
            from Core.player_thesaurus import (
                get_player_thesaurus_overrides_path,
                load_player_thesaurus_overrides,
                resolve_three_tier_comp_fallback,
            )
            from Core.valuation_store import _connect_valuation_cache, get_valuation_cache_db_path

            ovr_data = load_player_thesaurus_overrides()
            clusters_count = 0
            benchmarks_count = 0
            sample_clusters: list[dict] = []
            try:
                t_db = get_valuation_cache_db_path(_DEFAULT_VALUATION_DB_PATH)
                if t_db.is_file() and t_db.stat().st_size > 0:
                    with _connect_valuation_cache(t_db, read_only=True) as conn:
                        c_row = conn.execute("SELECT COUNT(*) AS cnt FROM player_thesaurus_clusters").fetchone()
                        b_row = conn.execute("SELECT COUNT(*) AS cnt FROM player_benchmark_medians").fetchone()
                        clusters_count = int(c_row["cnt"] if c_row else 0)
                        benchmarks_count = int(b_row["cnt"] if b_row else 0)
                        s_rows = conn.execute(
                            "SELECT player_norm, display_name, sport, position_group, career_stage, cluster_id, hobby_tier, liquid_anchor_usd, source, updated_at "
                            "FROM player_thesaurus_clusters ORDER BY updated_at DESC LIMIT 20"
                        ).fetchall()
                        sample_clusters = [dict(r) for r in s_rows]
            except Exception:
                pass

            lookup_preview = None
            p_q = str((query.get("player") or [""])[0]).strip()
            if p_q:
                sample_card = {
                    "Player": p_q,
                    "Set": str((query.get("set") or ["2026 Topps Baseball"])[0]).strip(),
                    "Subset": str((query.get("subset") or ["Base"])[0]).strip(),
                    "Position": str((query.get("position") or [""])[0]).strip(),
                    "Print_Run": str((query.get("print_run") or [""])[0]).strip(),
                    "Attributes": str((query.get("attributes") or [""])[0]).strip(),
                }
                try:
                    lookup_preview = resolve_three_tier_comp_fallback(
                        sample_card,
                        sold_comps=(),
                        db_path=_DEFAULT_VALUATION_DB_PATH,
                    )
                except Exception:
                    lookup_preview = None

            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "clusters_count": clusters_count,
                    "benchmarks_count": benchmarks_count,
                    "overrides_count": len(ovr_data.get("players") or {}),
                    "overrides_path": str(get_player_thesaurus_overrides_path()),
                    "sample_clusters": sample_clusters,
                    "lookup_preview": lookup_preview,
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/thesaurus/overrides":
            from Core.player_thesaurus import get_player_thesaurus_overrides_path, load_player_thesaurus_overrides

            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "overrides": load_player_thesaurus_overrides(),
                    "path": str(get_player_thesaurus_overrides_path()),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/comc-feeds":
            from Core.comc_rss_engine import get_comc_set_floors_summary, list_comc_rss_feeds

            feeds = list_comc_rss_feeds(db_path=_DEFAULT_VALUATION_DB_PATH)
            summary = get_comc_set_floors_summary(db_path=_DEFAULT_VALUATION_DB_PATH)
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "feeds": feeds,
                    "summary": summary,
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/comc-floors/summary":
            from Core.comc_rss_engine import get_comc_set_floors_summary

            set_q = str((query.get("set_name") or query.get("set") or [""])[0]).strip()
            summary = get_comc_set_floors_summary(set_q, db_path=_DEFAULT_VALUATION_DB_PATH)
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    **summary,
                },
                no_cache=True,
            )
            return

        if route == "/api/pack-odds/slabsquatch-log":
            from datetime import datetime as _dt_sq, timezone as _tz_sq
            from Core.pack_odds_engine import (
                _parse_pending_timestamp,
                get_slabsquatch_gdrive_dir,
                get_slabsquatch_imports_dir,
            )
            from Core.valuation_store import list_slabsquatch_ingests

            try:
                lim_q = max(1, min(500, int(float((query.get("limit") or ["50"])[0]))))
            except Exception:
                lim_q = 50
            set_q = str((query.get("set_name") or query.get("set") or [""])[0]).strip()
            entries = list_slabsquatch_ingests(limit=lim_q, set_name=set_q, db_path=_DEFAULT_VALUATION_DB_PATH)

            local_dir = get_slabsquatch_imports_dir()
            gd_dir = get_slabsquatch_gdrive_dir()
            pending_stubs: list[dict] = []
            now_utc = _dt_sq.now(_tz_sq.utc)
            url_re = re.compile(r"https?://[^\s\"'<>]+", re.I)

            for s_lbl, sdir in (("local", local_dir), ("gdrive", gd_dir)):
                if sdir is None or not Path(sdir).is_dir():
                    continue
                for stub_p in sorted(Path(sdir).glob("pending_*.json")):
                    try:
                        st_d = json.loads(stub_p.read_text(encoding="utf-8-sig"))
                        if not isinstance(st_d, dict) or st_d.get("resolved") or st_d.get("has_spreadsheet"):
                            continue
                        rec_dt = _parse_pending_timestamp(st_d.get("received_at"), fallback_path=stub_p)
                        age_h = round(max((now_utc - rec_dt).total_seconds() / 3600.0, 0.0), 2) if rec_dt else 0.0
                        links_list = list(st_d.get("detected_links") or []) if isinstance(st_d.get("detected_links"), list) else []
                        if st_d.get("post_url") and st_d["post_url"] not in links_list:
                            links_list.insert(0, str(st_d["post_url"]))
                        if not links_list and st_d.get("body_text"):
                            links_list = url_re.findall(str(st_d["body_text"]))[:10]
                        pending_stubs.append(
                            {
                                "stub_file": stub_p.name,
                                "path": str(stub_p),
                                "source_dir": s_lbl,
                                "set_name": str(st_d.get("set_name") or stub_p.stem.replace("pending_", "")),
                                "post_title": str(st_d.get("post_title") or st_d.get("set_name") or stub_p.stem),
                                "post_url": str(st_d.get("post_url") or (links_list[0] if links_list else "")),
                                "detected_links": links_list,
                                "received_at": str(st_d.get("received_at") or ""),
                                "age_hours": age_h,
                                "reminder_sent_at": str(st_d.get("reminder_sent_at") or ""),
                            }
                        )
                    except Exception:
                        continue

            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "entries": entries,
                    "count": len(entries),
                    "pending_stubs": pending_stubs,
                    "unresolved_pending_count": len(pending_stubs),
                    "imports_dir": str(local_dir),
                    "gdrive_dir": str(gd_dir) if gd_dir else "",
                },
                no_cache=True,
            )
            return

        self._send_json({"ok": False, "error": f"Not found: {route}"}, status=404)

    def do_POST(self):
        t0, route_p, query_s, client_ip = self._begin_request_log_context()
        try:
            self._do_post_inner()
        except Exception as exc:
            if _is_benign_socket_disconnect(exc):
                return
            self._last_http_status = 500
            tb_s = traceback.format_exc()
            traceback.print_exc()
            _log_backend_exception_safe(f"HTTP POST {route_p}", exc, tb_str=tb_s)
            try:
                self._send_json({"ok": False, "success": False, "error": f"Internal server error: {exc}"}, status=500)
            except Exception:
                pass
        finally:
            self._finish_request_log(t0, route_p, query_s, client_ip, default_method="POST")

    def _do_post_inner(self):
        parsed = urlparse(self.path)
        route = unquote(parsed.path)
        query = parse_qs(parsed.query)
        try:
            from Core.maintenance_scheduler import record_user_activity

            record_user_activity(route, source="http")
        except Exception:
            pass
        if route != "/api/security/mobile-session":
            if not self._enforce_remote_bearer_auth():
                return
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except Exception:
            length = 0
        if route == "/api/security/mobile-session" and length > 16384:
            self._send_json({"ok": False, "success": False, "error": "Payload too large"}, status=413)
            return
        if length > 0:
            raw_bytes = self.rfile.read(length)
            ctype_hdr = str(self.headers.get("Content-Type") or "")
            if "multipart/form-data" in ctype_hdr.lower():
                try:
                    from email.parser import BytesParser
                    from email.policy import default as _email_default
                    msg = BytesParser(policy=_email_default).parsebytes(
                        f"Content-Type: {ctype_hdr}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + raw_bytes
                    )
                    payload = {"_multipart_files": {}}
                    if msg.is_multipart():
                        for part in msg.iter_parts():
                            disp = part.get_content_disposition()
                            if disp != "form-data":
                                continue
                            field_name = part.get_param("name", header="content-disposition")
                            file_name = part.get_filename()
                            if not field_name:
                                continue
                            part_bytes = part.get_payload(decode=True) or b""
                            if file_name:
                                payload["_multipart_files"][str(field_name)] = {
                                    "filename": str(file_name),
                                    "bytes": part_bytes,
                                }
                            else:
                                payload[str(field_name)] = part_bytes.decode("utf-8", errors="replace")
                except Exception:
                    self._send_json({"success": False, "error": "Invalid multipart form-data body"}, status=400)
                    return
            else:
                try:
                    raw_body = raw_bytes.decode("utf-8")
                except Exception:
                    self._send_json({"success": False, "error": "Invalid JSON body"}, status=400)
                    return
                if raw_body.strip():
                    try:
                        payload = json.loads(raw_body)
                    except Exception:
                        self._send_json({"success": False, "error": "Invalid JSON body"}, status=400)
                        return
                    _list_ok_routes = {
                        "/api/inventory",
                        "/api/config/tracked-sets",
                        "/api/config/set-cart",
                        "/api/schedules",
                        "/api/scope-filters/preview-count",
                    }
                    if not isinstance(payload, dict) and not (isinstance(payload, list) and route in _list_ok_routes):
                        self._send_json(
                            {"ok": False, "success": False, "error": "Invalid JSON object payload"},
                            status=400,
                        )
                        return
                else:
                    payload = {}
        else:
            payload = {}

        if route == "/api/sandbox/switch-dev":
            pl = payload if isinstance(payload, dict) else {}
            code_sw, body_sw = request_environment_handoff(
                target_env=str(pl.get("target") or pl.get("target_env") or ""),
                confirm=bool(pl.get("confirm", False)),
                port=int(pl["port"]) if pl.get("port") else None,
            )
            self._send_json(body_sw, status=code_sw, no_cache=True)
            return

        if route.startswith("/api/health/fix/") or route in ("/api/sandbox/toggle", "/api/market/active-supply/refresh"):
            # v0.29.0-beta.9 ops routes (C2 / C3 / C7) dispatched via Core.health_checks
            from Core.health_checks import handle_ops_http_request

            ops_res = handle_ops_http_request("POST", route, query, payload if isinstance(payload, dict) else {})
            if ops_res is not None:
                if route == "/api/sandbox/toggle" and int(ops_res[0]) == 200:
                    _bump_revision("status")
                self._send_json(ops_res[1], status=int(ops_res[0]), no_cache=True)
                return

        if route == "/api/security/mobile-session":
            from Core.secret_vault import (
                create_mobile_session_ticket,
                is_loopback_client_ip,
                verify_mobile_bearer_token,
                verify_mobile_session_ticket,
            )

            hdrs = getattr(self, "headers", None)
            auth_hdr = str(hdrs.get("Authorization") or "").strip() if hdrs is not None else ""
            raw_tok = ""
            if auth_hdr.lower().startswith("bearer "):
                raw_tok = auth_hdr[7:].strip()
            if not raw_tok and isinstance(payload, dict):
                raw_tok = str(payload.get("token") or "").strip()
                if raw_tok.lower().startswith("bearer "):
                    raw_tok = raw_tok[7:].strip()

            clear_cookie_hdr = f"{_MOBILE_SESSION_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
            if raw_tok:
                device_meta = verify_mobile_bearer_token(raw_tok)
                if not device_meta:
                    self._send_json(
                        {
                            "ok": False,
                            "success": False,
                            "error": "Unauthorized: invalid or revoked mobile Bearer token",
                        },
                        status=401,
                        no_cache=True,
                        extra_headers={
                            "WWW-Authenticate": 'Bearer realm="TabulasCardHub"',
                            "Set-Cookie": clear_cookie_hdr,
                        },
                    )
                    return
                dev_id = str(device_meta.get("device_id") or "")
                sess_ticket = create_mobile_session_ticket(dev_id)
                set_cookie_hdr = f"{_MOBILE_SESSION_COOKIE_NAME}={sess_ticket}; Path=/; HttpOnly; SameSite=Lax"
                self._authenticated_mobile_device = device_meta
                self._send_json(
                    {
                        "ok": True,
                        "success": True,
                        "device_id": dev_id,
                        "label": str(device_meta.get("label") or "Mobile Device"),
                    },
                    no_cache=True,
                    extra_headers={"Set-Cookie": set_cookie_hdr},
                )
                return

            cookie_hdr = str(hdrs.get("Cookie") or "").strip() if hdrs is not None else ""
            existing_ticket = _extract_mobile_session_cookie(cookie_hdr)
            if existing_ticket:
                existing_meta = verify_mobile_session_ticket(existing_ticket)
                if existing_meta:
                    self._authenticated_mobile_device = existing_meta
                    self._send_json(
                        {
                            "ok": True,
                            "success": True,
                            "device_id": str(existing_meta.get("device_id") or ""),
                            "label": str(existing_meta.get("label") or "Mobile Device"),
                        },
                        no_cache=True,
                    )
                    return

            ca = getattr(self, "client_address", None)
            client_ip = str(ca[0]) if (isinstance(ca, (tuple, list)) and ca) else ""
            if is_loopback_client_ip(client_ip):
                self._send_json(
                    {
                        "ok": True,
                        "success": True,
                        "loopback": True,
                        "device_id": "loopback",
                    },
                    no_cache=True,
                )
                return

            self._send_json(
                {
                    "ok": False,
                    "success": False,
                    "error": "Unauthorized: valid mobile Bearer token required",
                },
                status=401,
                no_cache=True,
                extra_headers={
                    "WWW-Authenticate": 'Bearer realm="TabulasCardHub"',
                    "Set-Cookie": clear_cookie_hdr,
                },
            )
            return

        if route.startswith("/api/scope-filters"):
            try:
                from Core.scope_filters import handle_scope_filter_http_request

                sf_res = handle_scope_filter_http_request(
                    "POST",
                    route,
                    query,
                    payload if isinstance(payload, (dict, list)) else {},
                )
                if sf_res is not None:
                    st_code, st_body = sf_res
                    self._send_json(st_body, status=int(st_code), no_cache=True)
                    return
            except ImportError:
                self._send_json({"success": False, "error": "scope_filters module unavailable"}, status=501)
                return

        if route.startswith("/api/scan-staging/"):
            from Core.scope_staging import (
                assign_batch_scopes,
                pause_scoped_queue,
                reorder_scoped_batches,
                reset_scoped_queue,
                resume_scoped_queue,
                start_scoped_batches,
                unassign_batch_scopes,
            )

            body_obj = payload if isinstance(payload, dict) else {}
            if route == "/api/scan-staging/assign":
                st_code, st_body = assign_batch_scopes(body_obj)
                if st_code == 200:
                    self._send_json_with_etag(st_body, no_cache=True, etag=st_body.get("revision"))
                else:
                    self._send_json(st_body, status=int(st_code))
                return
            if route == "/api/scan-staging/unassign":
                st_code, st_body = unassign_batch_scopes(body_obj)
                if st_code == 200:
                    self._send_json_with_etag(st_body, no_cache=True, etag=st_body.get("revision"))
                else:
                    self._send_json(st_body, status=int(st_code))
                return
            if route == "/api/scan-staging/reorder":
                st_code, st_body = reorder_scoped_batches(body_obj)
                if st_code == 200:
                    self._send_json_with_etag(st_body, no_cache=True, etag=st_body.get("revision"))
                else:
                    self._send_json(st_body, status=int(st_code))
                return
            if route in ("/api/scan-staging/start", "/api/scan-staging/process"):
                eff_start_body = (
                    {**body_obj, "_allow_auto_stage_unassigned": True}
                    if route == "/api/scan-staging/process" and "auto_assign_unassigned" not in body_obj
                    else body_obj
                )
                st_code, st_body = start_scoped_batches(eff_start_body)
                if st_code == 200:
                    _bump_revision("lanes")
                    st_body = dict(st_body)
                    st_body["lanes"] = _get_live_lanes_and_logs()
                    self._send_json_with_etag(st_body, no_cache=True, etag=st_body.get("revision"))
                else:
                    self._send_json(st_body, status=int(st_code))
                return
            if route == "/api/scan-staging/resume":
                st_code, st_body = resume_scoped_queue(body_obj)
                if st_code == 200:
                    _bump_revision("lanes")
                    st_body = dict(st_body)
                    st_body["lanes"] = _get_live_lanes_and_logs()
                    self._send_json_with_etag(st_body, no_cache=True, etag=st_body.get("revision"))
                else:
                    self._send_json(st_body, status=int(st_code))
                return
            if route == "/api/scan-staging/pause":
                st_code, st_body = pause_scoped_queue(body_obj)
                if st_code == 200:
                    _bump_revision("lanes")
                    st_body = dict(st_body)
                    st_body["lanes"] = _get_live_lanes_and_logs()
                    self._send_json_with_etag(st_body, no_cache=True, etag=st_body.get("revision"))
                else:
                    self._send_json(st_body, status=int(st_code))
                return
            if route == "/api/scan-staging/reset-queue":
                st_code, st_body = reset_scoped_queue(body_obj)
                if st_code == 200:
                    _bump_revision("lanes")
                    st_body = dict(st_body)
                    st_body["lanes"] = _get_live_lanes_and_logs()
                    self._send_json_with_etag(st_body, no_cache=True, etag=st_body.get("revision"))
                else:
                    self._send_json(st_body, status=int(st_code))
                return

        if self._maybe_dispatch_undo_memory_route("POST", route, query, payload if isinstance(payload, dict) else {}):
            return

        if route == "/api/updater/action" and isinstance(payload, dict):
            import importlib
            import updater
            act = str(payload.get("action") or "check")

            def _reload_loaded_core_modules():
                for mod_name in (
                    "Core.config",
                    "Core.database",
                    "Core.label_engine",
                    "Core.scraper_engine",
                    "Core.market_engine",
                    "Core.vision_grader",
                    "Core.sales_engine",
                    "cli",
                    "updater",
                ):
                    if mod_name in sys.modules:
                        try:
                            importlib.reload(sys.modules[mod_name])
                        except Exception:
                            pass

            from Core.config import inspect_all_module_versions
            if act == "check":
                res = updater.check_and_apply_pending_updates(auto_apply=False)
                pending_mod_map = updater.get_pending_module_updates(res.get("pending_packages"))
                self._send_json({
                    "success": True,
                    **res,
                    "modules": inspect_all_module_versions(pending_updates_map=pending_mod_map),
                    "changelog_entries": updater.get_unified_changelog_history(),
                    "snapshots": updater.list_available_rollback_versions(include_archived=False),
                    "archived_snapshots_count": updater.count_archived_rollback_snapshots(),
                })
                return
            elif act == "apply":
                res = updater.check_and_apply_pending_updates(auto_apply=True, dry_run=bool(payload.get("dryRun", False)))
                reloaded = False
                restart_required = False
                if res.get("status") == "UPDATED" and not payload.get("dryRun", False):
                    _reload_loaded_core_modules()
                    reloaded = True
                    for ar in res.get("applied_results") or []:
                        if "launch_tabulas_hub.py" in (ar.get("files_modified") or []):
                            restart_required = True
                from Core.config import inspect_all_module_versions as _inspect_mods_fresh
                self._send_json({
                    "success": res.get("status") in ("UPDATED", "UP_TO_DATE"),
                    "reloaded": reloaded,
                    "restartRequired": restart_required,
                    **res,
                    "modules": _inspect_mods_fresh(),
                    "changelog_entries": updater.get_unified_changelog_history(),
                    "snapshots": updater.list_available_rollback_versions(include_archived=False),
                    "archived_snapshots_count": updater.count_archived_rollback_snapshots(),
                })
                return
            elif act == "rollback":
                target_v = str(payload.get("targetVersion") or "").strip()
                res = updater.rollback_to_version(target_v)
                restart_required = False
                if res.get("success"):
                    _reload_loaded_core_modules()
                    restart_required = "launch_tabulas_hub.py" in (res.get("restored_files") or [])
                from Core.config import inspect_all_module_versions as _inspect_mods_fresh
                self._send_json({
                    **res,
                    "reloaded": bool(res.get("success")),
                    "restartRequired": restart_required,
                    "modules": _inspect_mods_fresh(),
                    "changelog_entries": updater.get_unified_changelog_history(),
                    "snapshots": updater.list_available_rollback_versions(include_archived=False),
                    "archived_snapshots_count": updater.count_archived_rollback_snapshots(),
                })
                return

        if route == "/api/updater/config" and isinstance(payload, dict):
            import updater
            try:
                saved = updater.save_updater_config(payload)
                _safe_trigger_settings_snapshot("updater_config")
                self._send_json({
                    "ok": True,
                    "success": True,
                    "config": updater.mask_updater_config(saved),
                    "message": "GitHub updater configuration saved.",
                })
            except Exception as exc:
                self._send_json({"ok": False, "success": False, "error": str(exc)}, status=400)
            return

        if route == "/api/updater/check-github" and isinstance(payload, dict):
            from Core.app_version import APP_VERSION
            import updater
            try:
                cfg = updater.load_updater_config()
                repo_slug = str(payload.get("repo") or "").strip()
                if repo_slug and "/" in repo_slug:
                    parts = [p.strip() for p in repo_slug.split("/", 1)]
                    if len(parts) == 2 and parts[0] and parts[1]:
                        cfg["github_owner"], cfg["github_repo"] = parts[0], parts[1]
                if payload.get("github_owner"):
                    cfg["github_owner"] = str(payload["github_owner"]).strip()
                if payload.get("github_repo"):
                    cfg["github_repo"] = str(payload["github_repo"]).strip()
                if payload.get("channel") in ("stable", "beta"):
                    cfg["channel"] = str(payload["channel"])
                tok_in = str(payload.get("github_token") or "").strip()
                if tok_in and not tok_in.startswith("••••") and not set(tok_in).issubset({"*", "•"}):
                    cfg["github_token"] = tok_in

                current_ver = str(APP_VERSION or "").lstrip("vV")
                rel_info = updater.check_github_release(cfg, current_ver)
                gh_list = None
                if bool(payload.get("include_timeline", True)):
                    try:
                        gh_list = updater.fetch_github_releases_list(cfg, limit=20)
                    except Exception:
                        gh_list = [rel_info] if isinstance(rel_info, dict) and rel_info.get("latest_version") else []
                timeline = updater.build_unified_updater_timeline(
                    cfg=cfg,
                    current_version=current_ver,
                    github_releases=gh_list,
                    include_remote=False,
                )
                self._send_json({
                    "ok": True,
                    "success": True,
                    **rel_info,
                    "releases": timeline.get("releases", []),
                    "timeline": timeline,
                })
            except Exception as exc:
                self._send_json({"ok": False, "success": False, "error": str(exc)}, status=400)
            return

        if route == "/api/updater/apply-github" and isinstance(payload, dict):
            import updater
            try:
                cfg = updater.load_updater_config()
                release_info = payload.get("release_info") if isinstance(payload.get("release_info"), dict) else payload
                res = updater.apply_github_release_update(release_info, APP_DIR, cfg)
                status_code = 200 if res.get("success") else (409 if res.get("aborted") else 400)
                extra_payload = {}
                if res.get("success"):
                    extra_payload["changelog_entries"] = updater.get_unified_changelog_history()
                self._send_json({
                    "ok": bool(res.get("success")),
                    "restartRequired": bool(res.get("restart_required")),
                    "requirementsChanged": bool(res.get("requirements_changed")),
                    **res,
                    **extra_payload,
                }, status=status_code)
            except Exception as exc:
                self._send_json({"ok": False, "success": False, "error": str(exc)}, status=500)
            return

        if route == "/api/set-library/action" and isinstance(payload, dict):
            import cli
            act = str(payload.get("action") or "")
            exec_mode = str(payload.get("executionMode") or "queue")
            set_dir = SET_CHECKLISTS_DIR
            est_sets = len(list(set_dir.glob("*.csv"))) if set_dir.exists() else 64
            try:
                if act == "sync_status":
                    res_j = cli.start_or_queue_background_job(
                        job_type="sync_set_library_status",
                        title="Sync Set Library Download Status",
                        payload={"estimated_total": max(1, est_sets)},
                        lane=None,
                        execution_mode=exec_mode,
                    )
                    if _send_duplicate_job_409(self, res_j, "sync_set_library_status"):
                        return
                    self._send_json({"success": True, **res_j, "asyncJob": True, "message": f"Launched Set Library Status Sync on {res_j.get('lane')}!"})
                elif act == "repair_checklists":
                    res_j = cli.start_or_queue_background_job(
                        job_type="repair_checklists",
                        title=f"Repair Existing Checklist CSVs ({est_sets} sets)",
                        payload={"estimated_total": max(1, est_sets)},
                        lane=None,
                        execution_mode=exec_mode,
                    )
                    if _send_duplicate_job_409(self, res_j, "repair_checklists"):
                        return
                    self._send_json({"success": True, **res_j, "asyncJob": True, "message": f"Launched Checklist CSV Repair ({est_sets} sets) on {res_j.get('lane')}!"})
                elif act == "clean_reference_library":
                    res_j = cli.start_or_queue_background_job(
                        job_type="clean_reference_library",
                        title="Clean Reference Library Folders & Filenames",
                        payload={
                            "dry_run": bool(payload.get("dryRun", False)),
                            "estimated_total": max(1, est_sets),
                        },
                        lane=None,
                        execution_mode=exec_mode,
                    )
                    if _send_duplicate_job_409(self, res_j, "clean_reference_library"):
                        return
                    self._send_json({"success": True, **res_j, "asyncJob": True, "message": f"Launched Reference Library Folder & Filename Cleanup on {res_j.get('lane')}!"})
                elif act == "repair_directory":
                    from Core.scraper_engine import repair_tcdb_set_directory
                    res_dir = repair_tcdb_set_directory(fetch_missing_image_pct=False)
                    with _MEM_CACHE_LOCK:
                        _DIR_MEM_CACHE["mtime"] = -1.0
                    _log_ui_action_to_file("Set Browser", "Repair Set Directory CSV", res_dir.get("message", ""))
                    self._send_json({
                        "success": True,
                        **res_dir,
                        "directoryRows": _get_cached_directory_records(),
                    })
                elif act == "deduplicate_tracked_sets":
                    from Core.scraper_engine import deduplicate_tracked_sets_and_directory
                    res_dedup = deduplicate_tracked_sets_and_directory()
                    with _MEM_CACHE_LOCK:
                        _DIR_MEM_CACHE["mtime"] = -1.0
                    _log_ui_action_to_file(
                        "Maintenance",
                        "Deduplicate Tracked Sets & Directory",
                        f"Tracked {res_dedup['before_tracked']}->{res_dedup['after_tracked']} ({res_dedup['removed_tracked']} removed, {res_dedup['renamed_tracked']} renamed) | Directory -{res_dedup['removed_directory']}",
                    )
                    self._send_json({
                        "success": True,
                        **res_dedup,
                        "trackedSets": _load_tracked_sets_list(),
                        "directoryRows": _get_cached_directory_records(),
                        "message": (
                            f"Cleaned Tracked Sets ({res_dedup['before_tracked']} -> {res_dedup['after_tracked']}: "
                            f"{res_dedup['removed_tracked']} duplicate(s) removed, {res_dedup['renamed_tracked']} standardized) "
                            f"& Directory ({res_dedup['removed_directory']} duplicate(s) removed)."
                        ),
                    })
                else:
                    self._send_json({"success": False, "error": f"Unknown set-library action: {act}"}, status=400)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/expenses" and isinstance(payload, dict):
            from Core.database import load_inventory_df, save_inventory_df
            from Core.sales_engine import apply_pricing_strategy_to_inventory_df, load_expenses_and_pricing_config, save_expenses_and_pricing_config
            curr_cfg = load_expenses_and_pricing_config()
            if isinstance(payload.get("expenses_ledger"), list):
                curr_cfg["expenses_ledger"] = payload["expenses_ledger"]
            if isinstance(payload.get("pricing_strategy"), dict):
                curr_cfg["pricing_strategy"].update(payload["pricing_strategy"])
            save_expenses_and_pricing_config(curr_cfg)
            if payload.get("applyToInventory", False):
                inv_df = load_inventory_df()
                upd_inv, summary = apply_pricing_strategy_to_inventory_df(inv_df, cfg=curr_cfg)
                save_inventory_df(upd_inv)
                self._send_json({"success": True, "config": load_expenses_and_pricing_config(), "summary": summary, "inventoryRows": upd_inv.to_dict(orient="records")})
            else:
                self._send_json({"success": True, "config": load_expenses_and_pricing_config()})
            return

        if route == "/api/inventory" and isinstance(payload, list):
            import pandas as pd
            import cli as _cli_mod
            from Core.database import (
                _normalize_field_for_diff,
                load_inventory_df,
                normalize_set_name,
                save_inventory_df,
                sync_card_attributes_with_checklist,
                sync_inventory_copy_numbers_and_files,
            )
            from Core.valuation_engine import build_stack_cache_key, invalidate_stack_cache_key
            from Core.vision_grader import recalculate_dataframe_multi_grader_roi

            inv_lock = INVENTORY_FILE.with_suffix(".csv.lock")
            meta_revalue_updates: dict[str, dict] = {}
            with interprocess_file_lock(inv_lock, timeout=30.0):
                prev_df = load_inventory_df()
                prev_by_sku: dict[str, dict] = {}
                if not prev_df.empty:
                    for rec_p in prev_df.to_dict(orient="records"):
                        p_sku = str(rec_p.get("SKU") or "").strip()
                        if p_sku:
                            prev_by_sku[p_sku] = rec_p

                in_df = pd.DataFrame(payload)
                if not in_df.empty:
                    if "Set" in in_df.columns:
                        in_df["Set"] = in_df["Set"].map(normalize_set_name)
                    recalc_indices = []
                    manual_price_overrides: dict[int, tuple[str | None, str | None]] = {}
                    val_affecting_fields = (
                        "Set", "Subset", "Card Number", "Player", "Print Run",
                        "Is_Auto", "Auto_Type", "Is_Relic", "Relic_Type", "Is_Rookie", "Attributes",
                    )
                    diff_tracked_fields = val_affecting_fields + (
                        "Team", "Raw_Price", "Rec_Sale_Price", "Manual_Attr_Override", "Manual_Attr_Override_Note",
                    )

                    in_indices = list(in_df.index)
                    in_records = in_df.to_dict(orient="records")
                    for idx_r, row_dict_cur in zip(in_indices, in_records):
                        sku_s = str(row_dict_cur.get("SKU") or "").strip()
                        prev_r = prev_by_sku.get(sku_s)
                        in_raw = _normalize_field_for_diff("Raw_Price", row_dict_cur.get("Raw_Price"))
                        in_rec = _normalize_field_for_diff("Rec_Sale_Price", row_dict_cur.get("Rec_Sale_Price"))

                        if prev_r is None or not in_rec:
                            # Brand new row or missing Rec_Sale_Price -> calculate ROI & pricing
                            recalc_indices.append(idx_r)
                            if in_raw or in_rec:
                                manual_price_overrides[idx_r] = (in_raw if in_raw else None, in_rec if in_rec else None)
                        else:
                            # Auto-sync checklist attributes when Set, Card Number, or Subset changed (unless Manual_Attr_Override confirmed)
                            id_triple_changed = (
                                _normalize_field_for_diff("Set", row_dict_cur.get("Set")) != _normalize_field_for_diff("Set", prev_r.get("Set"))
                                or _normalize_field_for_diff("Subset", row_dict_cur.get("Subset")) != _normalize_field_for_diff("Subset", prev_r.get("Subset"))
                                or _normalize_field_for_diff("Card Number", row_dict_cur.get("Card Number")) != _normalize_field_for_diff("Card Number", prev_r.get("Card Number"))
                            )
                            manual_ovr_confirmed = bool(_normalize_field_for_diff("Manual_Attr_Override", row_dict_cur.get("Manual_Attr_Override")))
                            if id_triple_changed and not manual_ovr_confirmed:
                                sync_res = sync_card_attributes_with_checklist(row_dict_cur, prev_row=prev_r, confirm_deviation=False)
                                if sync_res.get("synced_from_checklist"):
                                    synced_r = sync_res["row"]
                                    for sk_col in (
                                        "Subset", "Print Run", "Is_Auto", "Auto_Type", "Is_Relic",
                                        "Relic_Type", "Is_Rookie", "Attributes", "Player", "Team",
                                        "Manual_Attr_Override", "Manual_Attr_Override_Fields", "Manual_Attr_Override_Note",
                                    ):
                                        if sk_col not in in_df.columns:
                                            in_df[sk_col] = ""
                                        s_val = "" if synced_r.get(sk_col) is None else str(synced_r.get(sk_col))
                                        in_df.at[idx_r, sk_col] = s_val
                                        row_dict_cur[sk_col] = s_val

                            label_fields_changed = (
                                _normalize_field_for_diff("Set", row_dict_cur.get("Set")) != _normalize_field_for_diff("Set", prev_r.get("Set"))
                                or _normalize_field_for_diff("Subset", row_dict_cur.get("Subset")) != _normalize_field_for_diff("Subset", prev_r.get("Subset"))
                                or _normalize_field_for_diff("Card Number", row_dict_cur.get("Card Number")) != _normalize_field_for_diff("Card Number", prev_r.get("Card Number"))
                                or _normalize_field_for_diff("Player", row_dict_cur.get("Player")) != _normalize_field_for_diff("Player", prev_r.get("Player"))
                                or _normalize_field_for_diff("Team", row_dict_cur.get("Team")) != _normalize_field_for_diff("Team", prev_r.get("Team"))
                                or _normalize_field_for_diff("Print Run", row_dict_cur.get("Print Run")) != _normalize_field_for_diff("Print Run", prev_r.get("Print Run"))
                            )
                            id_changed = label_fields_changed or (
                                _normalize_field_for_diff("Hold_Tag", row_dict_cur.get("Hold_Tag")) != _normalize_field_for_diff("Hold_Tag", prev_r.get("Hold_Tag"))
                            )
                            raw_edited = in_raw != _normalize_field_for_diff("Raw_Price", prev_r.get("Raw_Price"))
                            rec_edited = in_rec != _normalize_field_for_diff("Rec_Sale_Price", prev_r.get("Rec_Sale_Price"))

                            # Preserve existing Print Label / Label_Printed on routine updates unless explicitly edited
                            if "Print Label" in row_dict_cur and _normalize_field_for_diff("Print Label", row_dict_cur.get("Print Label")):
                                in_pl = _normalize_field_for_diff("Print Label", row_dict_cur.get("Print Label"))
                                prev_pl = _normalize_field_for_diff("Print Label", prev_r.get("Print Label"))
                                if in_pl != prev_pl:
                                    pl_is_no = in_pl.lower() in ("no", "false", "0", "n")
                                    in_df.at[idx_r, "Print Label"] = "No" if pl_is_no else "Yes"
                                    in_df.at[idx_r, "Label_Printed"] = "True" if pl_is_no else "False"
                            else:
                                prev_lp = _normalize_field_for_diff("Label_Printed", prev_r.get("Label_Printed"))
                                has_lp_col = "Label_Printed" in row_dict_cur
                                in_lp = _normalize_field_for_diff("Label_Printed", row_dict_cur.get("Label_Printed")) if has_lp_col else prev_lp
                                if has_lp_col and in_lp != prev_lp:
                                    lp_true = bool(in_lp)
                                    in_df.at[idx_r, "Print Label"] = "No" if lp_true else "Yes"
                                    in_df.at[idx_r, "Label_Printed"] = "True" if lp_true else "False"
                                else:
                                    if "Print Label" not in in_df.columns:
                                        in_df["Print Label"] = ""
                                    in_df.at[idx_r, "Print Label"] = _normalize_field_for_diff("Print Label", prev_r.get("Print Label"))
                                    if "Label_Printed" not in in_df.columns:
                                        in_df["Label_Printed"] = ""
                                    in_df.at[idx_r, "Label_Printed"] = "True" if prev_lp else "False"
                            if id_changed:
                                recalc_indices.append(idx_r)
                            if raw_edited or rec_edited:
                                manual_price_overrides[idx_r] = (
                                    in_raw if raw_edited else None,
                                    in_rec if rec_edited else None,
                                )

                    if recalc_indices:
                        sub_recalc = recalculate_dataframe_multi_grader_roi(in_df.loc[recalc_indices].copy())
                        for col_c in sub_recalc.columns:
                            if col_c not in in_df.columns:
                                in_df[col_c] = ""
                            in_df.loc[recalc_indices, col_c] = sub_recalc[col_c]

                    # Strictly preserve user-typed Raw_Price and Rec_Sale_Price edits & stamp Valuation_Source='Manual'
                    for idx_r, (keep_raw, keep_rec) in manual_price_overrides.items():
                        if keep_raw is not None:
                            in_df.at[idx_r, "Raw_Price"] = keep_raw
                            try:
                                raw_f = float(re.sub(r"[^0-9.\-]", "", str(keep_raw)) or "0")
                            except Exception:
                                raw_f = 0.0
                            in_df.at[idx_r, "Valuation_Source"] = "Manual" if raw_f > 0 else "Uncomped"
                        if keep_rec is not None:
                            in_df.at[idx_r, "Rec_Sale_Price"] = keep_rec

                    # Field-diff save logging, Auto-Revalue flagging, stack cache invalidation, and training label capture
                    changed_sku_diffs: list[tuple[str, list[str]]] = []
                    keys_to_invalidate: set[str] = set()
                    after_indices = list(in_df.index)
                    after_records = in_df.to_dict(orient="records")
                    for idx_r, row_dict_after in zip(after_indices, after_records):
                        sku_s = str(row_dict_after.get("SKU") or "").strip()
                        prev_r = prev_by_sku.get(sku_s)
                        if not sku_s or prev_r is None:
                            continue
                        diffs_list: list[str] = []
                        val_changed_cols: list[str] = []
                        for df_col in diff_tracked_fields:
                            norm_old = _normalize_field_for_diff(df_col, prev_r.get(df_col))
                            norm_new = _normalize_field_for_diff(df_col, row_dict_after.get(df_col))
                            if norm_old != norm_new:
                                diffs_list.append(f"{df_col}: {norm_old!r} -> {norm_new!r}")
                                if df_col in val_affecting_fields:
                                    val_changed_cols.append(df_col)
                        if diffs_list:
                            changed_sku_diffs.append((sku_s, diffs_list))
                        if val_changed_cols:
                            reason_s = f"Edited: {', '.join(val_changed_cols)}"
                            if "Needs_Revalue" not in in_df.columns:
                                in_df["Needs_Revalue"] = "False"
                            if "Needs_Revalue_Reason" not in in_df.columns:
                                in_df["Needs_Revalue_Reason"] = ""
                            in_df.at[idx_r, "Needs_Revalue"] = "True"
                            in_df.at[idx_r, "Needs_Revalue_Reason"] = reason_s
                            meta_revalue_updates[sku_s] = {
                                "Needs_Revalue": True,
                                "Needs_Revalue_Reason": reason_s,
                            }
                            try:
                                sk_old = build_stack_cache_key(prev_r)
                                sk_new = build_stack_cache_key(row_dict_after)
                                if sk_old:
                                    keys_to_invalidate.add(sk_old)
                                if sk_new:
                                    keys_to_invalidate.add(sk_new)
                            except Exception:
                                pass
                            try:
                                from Core.vision_grader import record_attribute_training_label

                                is_a = bool(_normalize_field_for_diff("Is_Auto", row_dict_after.get("Is_Auto")))
                                is_rel = bool(_normalize_field_for_diff("Is_Relic", row_dict_after.get("Is_Relic")))
                                has_pr = bool(_normalize_field_for_diff("Print Run", row_dict_after.get("Print Run")))
                                if is_a or is_rel or has_pr:
                                    record_attribute_training_label(row_dict_after, source="inventory_edit")
                            except Exception:
                                pass

                    if 1 <= len(changed_sku_diffs) <= 20:
                        for c_sku, c_diffs in changed_sku_diffs:
                            _log_ui_action_to_file("Inventory", f"Saved SKU {c_sku}", ", ".join(c_diffs))
                    elif len(changed_sku_diffs) > 20:
                        sample_desc = "; ".join(f"{s} ({d[0]})" for s, d in changed_sku_diffs[:5])
                        _log_ui_action_to_file(
                            "Inventory",
                            f"Bulk Saved {len(changed_sku_diffs)} SKU(s)",
                            f"Samples: {sample_desc}",
                        )
                    for sk_inv in keys_to_invalidate:
                        try:
                            invalidate_stack_cache_key(sk_inv, db_path=_DEFAULT_VALUATION_DB_PATH)
                        except Exception:
                            pass

                from Core.database import rename_scoped_inventory_card_files, sanitize_inventory_csv_columns

                changed_id_skus: list[str] = []
                legacy_rename_specs: list[dict[str, Any]] = []
                if not in_df.empty:
                    _id_cols = ("Set", "Subset", "Card Number", "Player", "Is_Graded", "Grading_Company", "Graded_Grade")
                    for idx_r, row_dict_chk in zip(list(in_df.index), in_df.to_dict(orient="records")):
                        sku_s = str(row_dict_chk.get("SKU") or "").strip()
                        prev_r = prev_by_sku.get(sku_s)
                        if not sku_s:
                            continue
                        id_diff = (prev_r is None) or any(
                            _normalize_field_for_diff(cf, row_dict_chk.get(cf)) != _normalize_field_for_diff(cf, prev_r.get(cf))
                            for cf in _id_cols
                        )
                        if id_diff:
                            changed_id_skus.append(sku_s)
                            if prev_r is not None:
                                legacy_rename_specs.append({
                                    "sku": sku_s,
                                    "old_set": prev_r.get("Set") or "",
                                    "new_set": row_dict_chk.get("Set") or "",
                                    "subset": row_dict_chk.get("Subset") or "Base",
                                    "card_number": row_dict_chk.get("Card Number") or "0",
                                    "player": row_dict_chk.get("Player") or "Unknown Player",
                                    "front_file": prev_r.get("Front_File") or row_dict_chk.get("Front_File") or "",
                                    "back_file": prev_r.get("Back_File") or row_dict_chk.get("Back_File") or "",
                                    "corners_file": prev_r.get("Corners_File") or row_dict_chk.get("Corners_File") or "",
                                    "Is_Graded": row_dict_chk.get("Is_Graded") or "False",
                                    "Grading_Company": row_dict_chk.get("Grading_Company") or "",
                                    "Graded_Grade": row_dict_chk.get("Graded_Grade") or "",
                                    "identity_changed": True,
                                })

                if changed_id_skus:
                    synced_df, _ = sync_inventory_copy_numbers_and_files(
                        in_df,
                        previous_inv_df=prev_df,
                        scoped_skus=changed_id_skus,
                    )
                else:
                    synced_df = in_df
                saved_df = save_inventory_df(sanitize_inventory_csv_columns(synced_df))
                _update_inventory_mem_caches_after_save(saved_df)
                if meta_revalue_updates:
                    try:
                        _cli_mod.upsert_inventory_valuation_meta(
                            meta_revalue_updates,
                            _cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR),
                        )
                    except Exception:
                        pass
            renamed_cnt = 0
            if legacy_rename_specs:
                renamed_cnt, path_updates = rename_scoped_inventory_card_files(legacy_rename_specs)
                if path_updates:
                    with interprocess_file_lock(inv_lock, timeout=15.0):
                        cur_df2, _ = _get_cached_inventory_df_and_mtime()
                        if cur_df2 is not None and not cur_df2.empty:
                            in_df2 = cur_df2.copy()
                            sku_col2 = in_df2["SKU"].fillna("").astype(str).str.strip()
                            sku_to_idx2 = {sv: idx for idx, sv in zip(in_df2.index, sku_col2.tolist()) if sv}
                            dirty_p2 = False
                            for u_sku, u_cols in path_updates.items():
                                if u_sku not in sku_to_idx2:
                                    continue
                                ir2 = sku_to_idx2[u_sku]
                                for ck, cv in u_cols.items():
                                    if ck not in in_df2.columns:
                                        in_df2[ck] = ""
                                    if str(in_df2.at[ir2, ck] or "") != str(cv or ""):
                                        in_df2.at[ir2, ck] = str(cv or "")
                                        dirty_p2 = True
                            if dirty_p2:
                                saved_df = save_inventory_df(sanitize_inventory_csv_columns(in_df2))
                                _update_inventory_mem_caches_after_save(saved_df)
            self._send_json({"success": True, "count": len(saved_df), "renamedFiles": renamed_cnt, "rows": saved_df.to_dict(orient="records")})
            return

        if route == "/api/inventory/patch-batch" and isinstance(payload, dict):
            raw_patches = payload.get("patches")
            if not isinstance(raw_patches, list):
                self._send_json({"ok": False, "success": False, "error": "'patches' list is required"}, status=400)
                return
            st_pb, res_pb = _apply_inventory_sku_patches(
                raw_patches,
                default_confirm_deviation=bool(payload.get("confirm_deviation", False)),
                default_manual_subset_override=bool(payload.get("manual_subset_override", False)),
                default_confirm_audit=bool(payload.get("confirm_audit", False)),
                require_existing_sku=False,
            )
            self._send_json(res_pb, status=st_pb, no_cache=True)
            return

        if route == "/api/inventory/audit-attributes/dismiss-skus" and isinstance(payload, dict):
            raw_skus = payload.get("skus")
            if not isinstance(raw_skus, list):
                self._send_json({"ok": False, "success": False, "error": "'skus' list is required"}, status=400)
                return
            clean_skus = list(dict.fromkeys(str(s or "").strip() for s in raw_skus if str(s or "").strip()))
            if not clean_skus:
                self._send_json({"ok": False, "success": False, "error": "No valid SKUs supplied"}, status=400)
                return
            mark_confirmed = bool(payload.get("mark_confirmed", True))
            confirmed_ts = ""
            if mark_confirmed:
                from Core.inventory_db import (
                    get_inventory_rows_by_skus,
                    mark_skus_audit_confirmed,
                    schedule_inventory_csv_mirror_flush,
                )

                _, confirmed_ts = mark_skus_audit_confirmed(clean_skus, mark_dirty=True)
                updated_map = get_inventory_rows_by_skus(clean_skus, inv_path=INVENTORY_FILE)
                if updated_map:
                    _patch_inventory_mem_caches_in_place(updated_map)
                schedule_inventory_csv_mirror_flush(5.0, inv_path=INVENTORY_FILE)
            _remove_skus_from_last_attribute_audit_cache(clean_skus)
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "dismissed_skus": clean_skus,
                    "audit_removed": True,
                    "audit_confirmed_at": confirmed_ts,
                },
                no_cache=True,
            )
            return

        if route == "/api/inventory/delete" and isinstance(payload, dict):
            from Core.database import delete_inventory_skus, load_inventory_df
            res_del = delete_inventory_skus([str(s).strip() for s in (payload.get("skus") or []) if str(s).strip()], delete_card_images=bool(payload.get("deleteCardImages", False)))
            self._send_json({"success": True, **res_del, "rows": load_inventory_df().to_dict(orient="records")})
            return

        if route == "/api/checklist/resolve-attributes" and isinstance(payload, dict):
            from Core.database import detect_checklist_attribute_deviations, resolve_checklist_attributes

            set_s = str(payload.get("set") or payload.get("Set") or "").strip()
            cnum_s = str(payload.get("card_number") or payload.get("Card_Number") or payload.get("Card Number") or "").strip()
            sub_s = str(payload.get("subset") or payload.get("Subset") or payload.get("Subset_Parallel") or "").strip()
            chk_attrs = resolve_checklist_attributes(set_s, cnum_s, sub_s)
            cur_card = payload.get("current_card") if isinstance(payload.get("current_card"), dict) else None
            devs = detect_checklist_attribute_deviations(cur_card, chk_attrs) if cur_card else []
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "checklist_attrs": chk_attrs,
                    "deviations": devs,
                },
                no_cache=True,
            )
            return

        if route == "/api/inventory/audit-attributes" and isinstance(payload, dict):
            from Core.database import audit_inventory_attributes_against_checklist
            from Core.maintenance_scheduler import begin_monitored_operation, find_active_background_task

            active_aud = find_active_background_task(job_type="audit_attributes")
            if active_aud is not None:
                self._send_json(
                    {
                        "ok": False,
                        "success": False,
                        "already_running": True,
                        "task_id": active_aud.get("run_id") or active_aud.get("task_id"),
                        "run_id": active_aud.get("run_id"),
                        "job_type": "audit_attributes",
                        "message": "Checklist Attribute Audit is already running.",
                    },
                    status=409,
                    no_cache=True,
                )
                return

            apply_fixes = bool(payload.get("apply_fixes", False))
            if payload.get("dry_run") is True and "apply_fixes" not in payload:
                apply_fixes = False
            async_mode = bool(payload.get("async_mode", True))
            raw_skus = payload.get("skus") if isinstance(payload.get("skus"), list) else None
            skus_arg = [str(s).strip() for s in (raw_skus or []) if str(s or "").strip()] or None
            raw_sets = payload.get("set_names") if isinstance(payload.get("set_names"), list) else None
            sets_arg = [str(s).strip() for s in (raw_sets or []) if str(s or "").strip()] or None
            sub_filter = str(payload.get("subset_filter") or "").strip()
            from Core.label_engine import parse_pos_qr_payload as _parse_qr_audit

            search_q = str(payload.get("search_query") or "").strip()
            _qr_sq = _parse_qr_audit(search_q)
            if _qr_sq.get("is_pos_qr"):
                search_q = str(_qr_sq.get("sku") or "").strip()
            raw_mm_types = payload.get("mismatch_types") if isinstance(payload.get("mismatch_types"), list) else None
            mm_types_arg = [str(t).strip() for t in (raw_mm_types or []) if str(t or "").strip()] or None

            mode_lbl = "Apply" if apply_fixes else "Dry-Run"
            op = begin_monitored_operation(
                "inventory_audit_attributes",
                "audit_attributes",
                f"🔍 Checklist Attribute Audit ({mode_lbl})",
                icon="🔍",
                trigger="manual",
                detail=f"Scanning inventory against checklists ({mode_lbl})...",
                log_slug="inventory_audit",
                cancellable=True,
                mutating=apply_fixes,
            )

            def _run_audit_work() -> dict[str, Any]:
                try:
                    aud_res = audit_inventory_attributes_against_checklist(
                        skus=skus_arg,
                        set_names=sets_arg,
                        subset_filter=sub_filter,
                        search_query=search_q,
                        mismatch_types=mm_types_arg,
                        apply_fixes=apply_fixes,
                        db_path=_DEFAULT_VALUATION_DB_PATH,
                        progress_cb=lambda cur, tot, msg: op.log(msg, current=cur, total=tot),
                        cancel_event=op.cancel_event,
                    )
                    op.log(
                        f"Scanned {aud_res.get('scanned', 0)} SKU(s) across {aud_res.get('sets_scanned', 0)} set(s); "
                        f"mismatches={aud_res.get('mismatch_count', 0)}, fixed={aud_res.get('fixed_count', 0)}, "
                        f"skipped_overridden={aud_res.get('skipped_overridden', 0)}"
                    )
                    for mm in (aud_res.get("mismatches") or [])[:15]:
                        diff_keys = ", ".join(sorted((mm.get("diffs") or {}).keys()))
                        op.log(f"  • SKU {mm.get('sku')} ({mm.get('set')} #{mm.get('card_number')}): {diff_keys}")
                    if not apply_fixes and not aud_res.get("cancelled"):
                        try:
                            import Core.config as _cfg_live

                            lp = Path(_cfg_live.CACHE_SYSTEM_DIR) / "last_attribute_audit.json"
                            lp.parent.mkdir(parents=True, exist_ok=True)
                            atomic_write_text(lp, json.dumps(aud_res, indent=2, ensure_ascii=False), encoding="utf-8")
                        except Exception:
                            pass
                    if apply_fixes and aud_res.get("fixed_count") and not aud_res.get("cancelled"):
                        _log_ui_action_to_file(
                            "Inventory",
                            "Checklist Attribute Audit Sync",
                            f"Synced {aud_res['fixed_count']} SKU(s): {', '.join((aud_res.get('fixed_skus') or [])[:20])}",
                        )
                        with _MEM_CACHE_LOCK:
                            _INV_MEM_CACHE["mtime"] = -1.0
                        _bump_revision("inventory")
                    if aud_res.get("cancelled"):
                        op.finish(status="CANCELLED", detail="Attribute audit cancelled by user.")
                    else:
                        op.finish(
                            status="COMPLETED",
                            detail=f"Scanned {aud_res.get('scanned', 0)} SKU(s) -> {aud_res.get('mismatch_count', 0)} mismatch(es), {aud_res.get('fixed_count', 0)} fixed.",
                        )
                    return aud_res
                except Exception as exc:
                    op.finish(status="FAILED", detail=str(exc), error_msg=str(exc))
                    return {"ok": False, "success": False, "error": str(exc)}
                finally:
                    if apply_fixes:
                        try:
                            import cli as _cli_mod

                            if hasattr(_cli_mod, "drain_queued_jobs_on_idle_lanes"):
                                _cli_mod.drain_queued_jobs_on_idle_lanes()
                        except Exception:
                            pass

            if async_mode:
                threading.Thread(target=_run_audit_work, daemon=True, name="tabulas-audit-attributes").start()
                self._send_json(
                    {
                        "ok": True,
                        "success": True,
                        "async_mode": True,
                        "status": "RUNNING",
                        "task_id": op.run_id,
                        "run_id": op.run_id,
                        "job_type": "audit_attributes",
                        "message": f"Checklist Attribute Audit ({mode_lbl}) started in background.",
                    },
                    no_cache=True,
                )
                return

            aud_res = _run_audit_work()
            self._send_json(aud_res, no_cache=True)
            return

        if route == "/api/checklists/cleanup-redundant-subsets" and isinstance(payload, dict):
            from Core.database import cleanup_redundant_set_prefixes_in_checklists
            from Core.maintenance_scheduler import begin_monitored_operation, find_active_background_task

            active_cln = find_active_background_task(job_type="cleanup_redundant_subsets")
            if active_cln is not None:
                self._send_json(
                    {
                        "ok": False,
                        "success": False,
                        "already_running": True,
                        "task_id": active_cln.get("run_id") or active_cln.get("task_id"),
                        "run_id": active_cln.get("run_id"),
                        "job_type": "cleanup_redundant_subsets",
                        "message": "Redundant Subset Prefix Cleanup is already running.",
                    },
                    status=409,
                    no_cache=True,
                )
                return

            dry_run = bool(payload.get("dry_run", True))
            async_mode = bool(payload.get("async_mode", True))
            raw_sets = payload.get("set_names") if isinstance(payload.get("set_names"), list) else None
            set_names_arg = [str(s).strip() for s in (raw_sets or []) if str(s or "").strip()] or None
            sub_filter = str(payload.get("subset_filter") or "").strip()
            from Core.label_engine import parse_pos_qr_payload as _parse_qr_clean

            search_q = str(payload.get("search_query") or "").strip()
            _qr_sq2 = _parse_qr_clean(search_q)
            if _qr_sq2.get("is_pos_qr"):
                search_q = str(_qr_sq2.get("sku") or "").strip()
            sel_pairs = payload.get("selected_pairs") if isinstance(payload.get("selected_pairs"), list) else None
            sync_inv_refs = bool(payload.get("sync_inventory_and_refs", True))
            mode_lbl = "Dry-Run" if dry_run else "Apply"
            op = begin_monitored_operation(
                "cleanup_redundant_subsets",
                "cleanup_redundant_subsets",
                f"🧹 Redundant Subset Prefix Cleanup ({mode_lbl})",
                icon="🧹",
                trigger="manual",
                detail=f"Scanning checklists for redundant set prefixes ({mode_lbl})...",
                log_slug="subset_cleanup",
                cancellable=True,
                mutating=not dry_run,
            )

            def _run_cleanup_work() -> dict[str, Any]:
                try:
                    res_cln = cleanup_redundant_set_prefixes_in_checklists(
                        dry_run=dry_run,
                        set_names=set_names_arg,
                        subset_filter=sub_filter,
                        search_query=search_q,
                        selected_pairs=sel_pairs,
                        sync_inventory_and_refs=sync_inv_refs,
                        db_path=_DEFAULT_VALUATION_DB_PATH,
                        log_cb=op.log,
                        progress_cb=lambda cur, tot, msg: op.log(msg, current=cur, total=tot),
                        cancel_event=op.cancel_event,
                    )
                    if dry_run and not res_cln.get("cancelled"):
                        try:
                            import Core.config as _cfg_live

                            lp = Path(_cfg_live.CACHE_SYSTEM_DIR) / "last_subset_cleanup_preview.json"
                            lp.parent.mkdir(parents=True, exist_ok=True)
                            atomic_write_text(lp, json.dumps(res_cln, indent=2, ensure_ascii=False), encoding="utf-8")
                        except Exception:
                            pass
                    if not dry_run and not res_cln.get("cancelled") and res_cln.get("total_checklist_rows", 0) > 0:
                        with _MEM_CACHE_LOCK:
                            _INV_MEM_CACHE["mtime"] = -1.0
                            _DIR_MEM_CACHE["mtime"] = -1.0
                            _DIR_ENRICHED_CACHE["sig"] = None
                            _DIR_ENRICHED_CACHE["rows"] = []
                        _invalidate_checklist_ram_cache()
                        _bump_revision("inventory")
                        _bump_revision("batches")
                        _bump_revision("checklist")
                        _bump_revision("status")
                        _log_ui_action_to_file(
                            "ChecklistBuilder",
                            "Redundant Subset Prefix Cleanup",
                            f"Cleaned {res_cln.get('total_checklist_rows', 0)} checklist row(s) across {res_cln.get('sets_affected', 0)} set(s), "
                            f"updated {len(res_cln.get('fixed_skus') or [])} SKU(s), renamed {res_cln.get('renamed_ref_images', 0)} ref image(s).",
                        )
                        aff_sets = list(res_cln.get("affected_sets") or [])
                        if aff_sets and sync_inv_refs:
                            try:
                                import cli as _cli_mod

                                _cli_mod.start_or_queue_background_job(
                                    job_type="visual_db_sync",
                                    title=f"🧬 Visual DB Sync ({len(aff_sets)} cleaned set(s))",
                                    payload={"set_names": aff_sets, "reason": "subset_prefix_cleanup"},
                                    lane=None,
                                    execution_mode="queue",
                                )
                            except Exception:
                                pass
                    if res_cln.get("cancelled"):
                        op.finish(status="CANCELLED", detail="Subset cleanup cancelled by user.")
                    else:
                        op.finish(
                            status="COMPLETED",
                            detail=(
                                f"{mode_lbl}: {res_cln.get('total_diffs', 0)} diff(s), "
                                f"{res_cln.get('total_checklist_rows', 0)} checklist row(s), "
                                f"{res_cln.get('collisions_skipped', 0)} collision(s) skipped."
                            ),
                        )
                    return res_cln
                except Exception as exc:
                    op.finish(status="FAILED", detail=str(exc), error_msg=str(exc))
                    return {"ok": False, "success": False, "error": str(exc)}
                finally:
                    if not dry_run:
                        try:
                            import cli as _cli_mod

                            if hasattr(_cli_mod, "drain_queued_jobs_on_idle_lanes"):
                                _cli_mod.drain_queued_jobs_on_idle_lanes()
                        except Exception:
                            pass

            if async_mode:
                threading.Thread(target=_run_cleanup_work, daemon=True, name="tabulas-subset-cleanup").start()
                self._send_json(
                    {
                        "ok": True,
                        "success": True,
                        "async_mode": True,
                        "status": "RUNNING",
                        "task_id": op.run_id,
                        "run_id": op.run_id,
                        "job_type": "cleanup_redundant_subsets",
                        "message": f"Redundant Subset Prefix Cleanup ({mode_lbl}) started in background.",
                    },
                    no_cache=True,
                )
                return

            res_cln = _run_cleanup_work()
            self._send_json(res_cln, no_cache=True)
            return
            return

        if route == "/api/dev/prototypes/rebuild":
            import cli

            pl = payload if isinstance(payload, dict) else {}
            raw_sets = pl.get("set_names") if "set_names" in pl else pl.get("setNames")
            set_names_list = (
                [str(s).strip() for s in raw_sets if str(s or "").strip()]
                if isinstance(raw_sets, list)
                else None
            )
            inc_flag = bool(pl.get("incremental", True))
            run_sync = bool(pl.get("sync", False))
            if run_sync:
                try:
                    from Core.prototype_composites import rebuild_prototype_composites

                    with _track_inline_task("rebuild_prototypes_sync", "🧬 Rebuild Prototypes (Sync)", icon="🧬", detail="Rebuilding prototype composites...") as _rb_tid:
                        res_rb = rebuild_prototype_composites(
                            set_names=set_names_list,
                            incremental=inc_flag,
                        )
                    self._send_json({"ok": True, "success": True, "sync": True, **(res_rb if isinstance(res_rb, dict) else {})})
                except Exception as exc:
                    self._send_json({"ok": False, "success": False, "error": str(exc)}, status=500)
                return

            title_rb = (
                f"🧬 Rebuild Prototypes ({len(set_names_list)} set(s))"
                if set_names_list
                else ("🧬 Rebuild Prototypes (Incremental)" if inc_flag else "🧬 Rebuild Prototypes (Full)")
            )
            res_job = cli.start_or_queue_background_job(
                job_type="rebuild_prototypes",
                title=title_rb,
                payload={"set_names": set_names_list, "incremental": inc_flag},
                lane=None,
                execution_mode="queue",
            )
            if _send_duplicate_job_409(self, res_job, "rebuild_prototypes"):
                return
            _log_ui_action_to_file("DevTools", title_rb, f"Dispatched to {res_job.get('lane')} (PID {res_job.get('pid')})")
            self._send_json({
                "ok": True,
                "success": True,
                "asyncJob": True,
                "incremental": inc_flag,
                "set_names": set_names_list,
                **res_job,
                "lanes": _fast_lanes_payload_after_dispatch(res_job),
            })
            return

        if route == "/api/batches/stacks/kick-out" and isinstance(payload, dict):
            from Core.review_api_helpers import kick_out_batch_stack_sku

            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            sku_s = str(payload.get("sku") or payload.get("SKU") or "").strip()
            reid_flag = bool(payload.get("reidentify", True))
            st_ko, ko_res = kick_out_batch_stack_sku(
                BATCHES_DIR,
                b_name,
                sku_s,
                reidentify=reid_flag,
            )
            if st_ko == 200:
                _bump_revision("batches")
            self._send_json(ko_res, status=st_ko)
            return

        if route == "/api/batches/stacks/merge" and isinstance(payload, dict):
            from Core.review_api_helpers import merge_batch_stack_skus

            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            leader_sku = str(
                payload.get("target_leader_sku") or payload.get("targetLeaderSku") or payload.get("leader_sku") or ""
            ).strip()
            raw_members = payload.get("member_skus") if "member_skus" in payload else payload.get("memberSkus")
            member_list = [str(s).strip() for s in (raw_members or []) if str(s or "").strip()]
            st_mg, mg_res = merge_batch_stack_skus(
                BATCHES_DIR,
                b_name,
                leader_sku,
                member_list,
            )
            if st_mg == 200:
                _bump_revision("batches")
            self._send_json(mg_res, status=st_mg)
            return

        if route == "/api/batches/stack-selected" and isinstance(payload, dict):
            from Core.review_api_helpers import stack_selected_batch_cards

            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            raw_skus = (
                payload.get("skus")
                if "skus" in payload
                else (payload.get("selected_skus") if "selected_skus" in payload else payload.get("selectedSkus"))
            )
            sku_list = [str(s).strip() for s in (raw_skus or []) if str(s or "").strip()]
            leader_sku = str(
                payload.get("target_leader_sku") or payload.get("targetLeaderSku") or payload.get("leader_sku") or ""
            ).strip()
            expand_stacks = bool(
                payload.get("expand_selected_stacks")
                if "expand_selected_stacks" in payload
                else payload.get("expandSelectedStacks", True)
            )
            db_override = Path(payload["db_path"]) if payload.get("db_path") else None
            st_ss, ss_res = stack_selected_batch_cards(
                BATCHES_DIR,
                b_name,
                sku_list,
                target_leader_sku=leader_sku,
                expand_selected_stacks=expand_stacks,
                db_path=db_override,
            )
            if st_ss == 200:
                _bump_revision("batches")
            self._send_json(ss_res, status=st_ss)
            return

        if route == "/api/batches/stacks/restack" and isinstance(payload, dict):
            from Core.review_api_helpers import restack_batch_skus

            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            db_override = Path(payload["db_path"]) if payload.get("db_path") else None
            st_rs, rs_res = restack_batch_skus(
                BATCHES_DIR,
                b_name,
                db_path=db_override,
            )
            if st_rs == 200:
                _bump_revision("batches")
                _log_ui_action_to_file(
                    "Batch",
                    f"Re-Stack Batch — {rs_res.get('batch_name', b_name)}",
                    f"stack_groups={rs_res.get('stack_groups', 0)}, grouped_duplicates={rs_res.get('grouped_duplicates', 0)}, total_cards={rs_res.get('total_cards', 0)}",
                )
                rs_out = dict(rs_res)
                inc_target = "__ALL__" if b_name == "__ALL__" else str(rs_res.get("batch_name") or b_name)
                rs_out["batches"] = _discover_uncommitted_batches(include_cards_for=inc_target)
                self._send_json(rs_out, status=200)
                return
            self._send_json(rs_res, status=st_rs)
            return

        if route == "/api/batches/cardsight-identify" and isinstance(payload, dict):
            from Core.review_api_helpers import cardsight_identify_batch_skus

            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            raw_skus = payload.get("skus") if isinstance(payload.get("skus"), list) else None
            skus_list = [str(s).strip() for s in raw_skus if str(s or "").strip()] if raw_skus is not None else None
            db_override = Path(payload["db_path"]) if payload.get("db_path") else None
            st_cs, cs_res = cardsight_identify_batch_skus(
                BATCHES_DIR,
                b_name,
                skus=skus_list,
                db_path=db_override,
            )
            if st_cs == 200 and cs_res.get("identified_count", 0):
                _bump_revision("batches")
            self._send_json(cs_res, status=st_cs)
            return

        if route == "/api/batches/reprocess-from-scratch" and isinstance(payload, dict):
            from Core.scope_staging import reprocess_batch_from_scratch

            st_rp, rp_res = reprocess_batch_from_scratch(payload)
            if st_rp == 200:
                _bump_revision("batches")
                _bump_revision("lanes")
                rp_res = dict(rp_res)
                rp_res["lanes"] = _get_live_lanes_and_logs()
                _log_ui_action_to_file(
                    "Batch",
                    f"Reprocess Batch From Scratch — {rp_res.get('batch_name', '')}",
                    f"restored_pairs={rp_res.get('restored_pairs', 0)}, keep_manual_overrides={rp_res.get('keep_manual_overrides', False)}",
                )
            self._send_json(rp_res, status=st_rp, no_cache=True)
            return

        if route == "/api/batches/deep-dive-save" and isinstance(payload, dict):
            from Core.review_api_helpers import fast_deep_dive_save

            sku_v = str(payload.get("sku") or payload.get("SKU") or "").strip()
            sess_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip() or None
            try:
                res_dd = fast_deep_dive_save(sku_v, payload, session_id=sess_id, default_target_type="batch")
                if res_dd.get("success"):
                    _bump_revision("batches")
                    _log_ui_action_to_file(
                        "Batch",
                        f"Fast Deep-Dive Save ({res_dd.get('side', 'Front')}) — SKU {res_dd.get('saved_sku', sku_v)}",
                        f"async_regrade_queued={res_dd.get('async_regrade_queued', False)}",
                    )
                    self._send_json(res_dd, status=200, no_cache=True)
                else:
                    self._send_json(res_dd, status=400, no_cache=True)
            except Exception as e:
                self._send_json({"ok": False, "success": False, "error": str(e)}, status=500, no_cache=True)
            return

        if route == "/api/inventory/backfill-stage2":
            from Core.database import load_inventory_df
            from Core.global_scan_queue import (
                classify_committed_stage2_eligibility,
                enqueue_batch_for_manual_pregrade,
                enqueue_stage2_polish,
                ensure_stage2_polish_workers,
            )

            pl = payload if isinstance(payload, dict) else {}
            force_flag = bool(pl.get("force", False))
            force_uncommitted = bool(pl.get("force_uncommitted", False))
            target_batch_raw = str(pl.get("batch_name") or pl.get("batchName") or "").strip()
            req_skus = {str(s).strip() for s in (pl.get("skus") or []) if str(s or "").strip()}

            # Explicit manual pre-commit batch grading (`force_uncommitted=True` + `batch_name`)
            if force_uncommitted and target_batch_raw:
                man_res = enqueue_batch_for_manual_pregrade(
                    target_batch_raw,
                    skus=sorted(req_skus) if req_skus else None,
                    only_unfinished=bool(pl.get("only_unfinished", False)),
                    force_uncommitted=True,
                    force_workers=force_flag,
                )
                if man_res.get("matched_skus"):
                    _bump_revision("batches")
                    _bump_revision("lanes")
                self._send_json(
                    {
                        "success": True,
                        "ok": True,
                        "batch_name": target_batch_raw,
                        "enqueued": int(man_res.get("enqueued") or 0),
                        "matched": len(man_res.get("matched_skus") or []),
                        "skus": list(man_res.get("matched_skus") or []),
                        "workers_started": int(man_res.get("workers_started") or 0),
                        "dormant": bool(man_res.get("dormant", False)),
                        "force": force_flag,
                        "force_uncommitted": True,
                    }
                )
                return

            min_sku_raw = pl.get("min_sku")
            min_sku_val: Optional[int] = None
            if min_sku_raw is not None and str(min_sku_raw).strip():
                try:
                    min_sku_val = int(str(min_sku_raw).strip())
                except Exception:
                    min_sku_val = None

            inv_df = load_inventory_df()
            matched_skus: list[str] = []
            skipped_missing_image = 0
            if inv_df is not None and not inv_df.empty and "SKU" in inv_df.columns:
                for _, row in inv_df.iterrows():
                    sku_s = str(row.get("SKU") or "").strip()
                    if not sku_s:
                        continue
                    if req_skus:
                        if sku_s not in req_skus:
                            continue
                    elif min_sku_val is not None:
                        try:
                            if int(sku_s) < min_sku_val:
                                continue
                        except Exception:
                            continue
                    elig = classify_committed_stage2_eligibility(row, REVIEWED_CARDS_DIR)
                    if elig == "missing_front_image":
                        skipped_missing_image += 1
                        continue
                    if elig != "eligible":
                        continue
                    matched_skus.append(sku_s)

            total_enqueued = 0
            workers_started = 0
            dormant_s2 = False
            if matched_skus:
                eq_res = enqueue_stage2_polish(
                    "Committed_Inventory",
                    matched_skus,
                    source="inventory_backfill",
                    scope="committed",
                    batch_or_set="_My_Collection",
                    priority=100,
                    out_dir="",
                    start_workers=False,
                    force_requeue=True,
                )
                total_enqueued = int(eq_res.get("enqueued") or 0)
                w_res = ensure_stage2_polish_workers(force=force_flag)
                workers_started = int(w_res.get("workers_started") or 0)
                dormant_s2 = bool(w_res.get("dormant", False))
                _bump_revision("inventory")
                _bump_revision("batches")
                _bump_revision("lanes")
            self._send_json(
                {
                    "success": True,
                    "ok": True,
                    "enqueued": total_enqueued,
                    "matched": len(matched_skus),
                    "skipped_missing_image": skipped_missing_image,
                    "skus": matched_skus,
                    "workers_started": workers_started,
                    "dormant": dormant_s2,
                    "force": force_flag,
                }
            )
            return

        if route == "/api/batches/bulk-update" and isinstance(payload, dict):
            from Core.review_api_helpers import bulk_update_batch_cards

            b_name = str(payload.get("batchName") or payload.get("batch_name") or "").strip()
            b_dir = BATCHES_DIR / b_name
            man_p = b_dir / "Batch_Inventory_Manifest.csv"
            if not b_name or not man_p.exists():
                self._send_json({"ok": False, "success": False, "error": f"Batch manifest not found in {BATCHES_DIR}: {b_name}"}, status=404)
                return
            skus_in = payload.get("skus")
            fields_in = payload.get("fields")
            if not isinstance(skus_in, list) or not skus_in or not isinstance(fields_in, dict):
                self._send_json({"ok": False, "success": False, "error": "Expected non-empty 'skus' list and 'fields' dict."}, status=400)
                return
            raw_apply_stack = (
                payload.get("apply_to_stack")
                if "apply_to_stack" in payload
                else payload.get("applyToStack")
            )
            apply_stack_flag = bool(raw_apply_stack) if not isinstance(raw_apply_stack, str) else raw_apply_stack.strip().lower() in ("1", "true", "yes", "on")
            res_bulk = bulk_update_batch_cards(
                b_dir,
                b_name,
                skus_in,
                fields_in,
                apply_to_stack=apply_stack_flag,
            )
            if res_bulk.get("success"):
                _bump_revision("batches")
                _log_ui_action_to_file(
                    "Batch",
                    f"Bulk updated {res_bulk.get('updatedCount', 0)} card(s) in {b_name}",
                    f"applyToStack={apply_stack_flag}, renamed={res_bulk.get('renamedCount', 0)}",
                )
                self._send_json(res_bulk)
            else:
                self._send_json(res_bulk, status=400)
            return

        if route == "/api/batches/update" and isinstance(payload, dict):
            from Core.review_api_helpers import (
                PRICE_OR_GRADE_FIELDS,
                fast_confirm_batch_cards,
                fast_deferred_batch_update,
            )

            b_name = str(payload.get("batchName") or "").strip()
            b_dir = BATCHES_DIR / b_name
            man_p = b_dir / "Batch_Inventory_Manifest.csv"
            if not b_name or not man_p.exists():
                self._send_json({"success": False, "error": f"Batch manifest not found in {BATCHES_DIR}: {b_name}"}, status=404)
                return

            updates_list = payload.get("cards") or []
            confirm_only = bool(payload.get("confirmOnly", False))
            raw_apply_stack = (
                payload.get("apply_to_stack")
                if "apply_to_stack" in payload
                else payload.get("applyToStack")
            )
            if raw_apply_stack is None:
                apply_to_stack_opt: Optional[bool] = None
            elif isinstance(raw_apply_stack, str):
                apply_to_stack_opt = raw_apply_stack.strip().lower() in ("1", "true", "yes", "on")
            else:
                apply_to_stack_opt = bool(raw_apply_stack)
            explicit_defer = (
                payload.get("deferRenames")
                if "deferRenames" in payload
                else payload.get("defer_renames")
            )
            if explicit_defer is None:
                any_deferred = True
            elif isinstance(explicit_defer, str):
                any_deferred = explicit_defer.strip().lower() not in ("false", "0", "no", "")
            else:
                any_deferred = bool(explicit_defer)

            def _maybe_enqueue_stage2_for_confirmed_skus(confirmed_skus_list: list[str]) -> None:
                # v0.29.0-beta.6: Uncommitted batches stay 100% uncontended during Guided Review.
                # Post-commit auto-grading runs strictly inside `commit_batches()` on committed `_My_Collection` SKUs.
                return

            if confirm_only and updates_list:
                res_confirm = fast_confirm_batch_cards(
                    b_dir,
                    b_name,
                    updates_list,
                    apply_to_stack=apply_to_stack_opt,
                )
                confirmed_skus = list(res_confirm.get("confirmedSkus") or [
                    str(u.get("SKU") or "").strip()
                    for u in updates_list
                    if isinstance(u, dict) and str(u.get("SKU") or "").strip()
                ])
                _maybe_enqueue_stage2_for_confirmed_skus(confirmed_skus)
                _bump_revision("batches")
                _log_ui_action_to_file("Batch", f"Confirmed {res_confirm['confirmedCount']} card(s) correct in {b_name}", "confirmOnly=True")
                self._send_json(res_confirm)
                return

            if any_deferred:
                def _lazy_recalc_roi(sub_df):
                    from Core.vision_grader import recalculate_dataframe_multi_grader_roi
                    return recalculate_dataframe_multi_grader_roi(sub_df)

                res_def = fast_deferred_batch_update(
                    b_dir,
                    b_name,
                    updates_list,
                    get_checklist_df_fn=_get_cached_checklist_df,
                    recalc_roi_fn=_lazy_recalc_roi,
                    apply_to_stack=apply_to_stack_opt,
                )
                confirmed_skus = [
                    str(c.get("SKU") or "").strip()
                    for c in (res_def.get("cards") or [])
                    if isinstance(c, dict)
                    and str(c.get("SKU") or "").strip() in set(res_def.get("updatedSkus") or ())
                    and str(c.get("Needs_Review") or "").strip().lower() == "false"
                ]
                _maybe_enqueue_stage2_for_confirmed_skus(confirmed_skus)
                _bump_revision("batches")
                _log_ui_action_to_file(
                    "Batch",
                    f"Updated {len(updates_list) or len(res_def['cards'])} card(s) in {b_name}",
                    f"deferred=True, overrides={res_def['overridesApplied']}, renamed={res_def['renamedCount']}",
                )
                self._send_json(res_def)
                return

            import pandas as pd
            from Core.database import apply_manifest_overrides_and_rename, normalize_set_name
            from Core.vision_grader import recalculate_dataframe_multi_grader_roi

            full_df = pd.read_csv(man_p, dtype=str, keep_default_na=False)
            target_skus_set: set[str] = set()
            touched_sets: set[str] = set()
            price_or_grade_changed = False

            meta_path = b_dir / "batch_items_metadata.json"
            items_meta: dict[str, dict] = {}
            if meta_path.is_file():
                try:
                    raw_meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                    if isinstance(raw_meta, dict):
                        items_meta = {str(k).strip(): dict(v) for k, v in raw_meta.items() if isinstance(v, dict)}
                except Exception:
                    items_meta = {}

            prev_row_files: dict[str, tuple[str, str]] = {}
            prev_row_map: dict[str, dict] = {}
            if not full_df.empty and "SKU" in full_df.columns:
                for _, pr_row in full_df.iterrows():
                    psku = str(pr_row.get("SKU") or "").strip()
                    if psku:
                        prev_row_files[psku] = (
                            str(pr_row.get("Front_File") or "").strip(),
                            str(pr_row.get("Back_File") or "").strip(),
                        )
                        prev_row_map[psku] = pr_row.to_dict()

            swapped_skus: set[str] = set()
            clean_updates: list[dict] = []
            _META_ONLY_KEYS = {
                "swapFb", "swap_fb", "isFbSwapped", "is_fb_swapped",
                "preview_f_path", "preview_b_path", "id_vis_sim", "parallel_conf",
                "created_at", "queue_order", "pending_rename", "fast_id_only",
                "front_rotation_cw", "back_rotation_cw", "frontRotationCw", "backRotationCw",
                "deferred_front_file", "deferred_back_file", "raw_front_path", "raw_back_path",
                "apply_to_stack", "applyToStack",
                "_BatchName",
            }

            from Core.config import canonical_subset_key, format_print_run
            from Core.review_api_helpers import _is_boolean_override_flag, _is_explicit_print_run_clear, _parse_bool_flag

            # Expand stack identity updates for non-deferred (`deferRenames=False`) saves as well
            if updates_list and prev_row_map:
                expanded_updates: list[dict] = []
                explicit_skus = {str(u.get("SKU") or "").strip() for u in updates_list if isinstance(u, dict) and str(u.get("SKU") or "").strip()}
                for u_item in updates_list:
                    if not isinstance(u_item, dict):
                        continue
                    expanded_updates.append(u_item)
                    u_sku_i = str(u_item.get("SKU") or "").strip()
                    pr_i = prev_row_map.get(u_sku_i) or {}
                    u_app = u_item.get("apply_to_stack") if "apply_to_stack" in u_item else u_item.get("applyToStack")
                    eff_app = apply_to_stack_opt if u_app is None else _parse_bool_flag(u_app)
                    sid_i = str(pr_i.get("Stack_ID") or (items_meta.get(u_sku_i) or {}).get("stack_id") or "").strip()
                    srole_i = str(pr_i.get("Stack_Role") or (items_meta.get(u_sku_i) or {}).get("stack_role") or "").strip()
                    if sid_i and (eff_app is True or (eff_app is None and srole_i == "leader")):
                        id_clone = {
                            k_c: v_c
                            for k_c, v_c in u_item.items()
                            if k_c in (
                                "Set", "Subset_Parallel", "Subset", "Parallel",
                                "Card_Number", "Card Number", "Player", "Team",
                                "Print_Run", "Print Run", "Attributes",
                                "Needs_Review", "Unknown_Card", "Manual_Override",
                            )
                        }
                        if id_clone:
                            for m_sku_c, m_pr in prev_row_map.items():
                                if m_sku_c == u_sku_i or m_sku_c in explicit_skus:
                                    continue
                                m_sid_c = str(m_pr.get("Stack_ID") or (items_meta.get(m_sku_c) or {}).get("stack_id") or "").strip()
                                if m_sid_c != sid_i:
                                    continue
                                if eff_app is not True and (
                                    _parse_bool_flag(m_pr.get("Manual_Override"))
                                    or bool((items_meta.get(m_sku_c) or {}).get("manual_override"))
                                ):
                                    continue
                                expanded_updates.append({"SKU": m_sku_c, **id_clone})
                                explicit_skus.add(m_sku_c)
                updates_list = expanded_updates

            explicit_pr_clear_skus: set[str] = set()
            explicit_pr_value_by_sku: dict[str, str] = {}
            manual_override_skus: set[str] = set()
            prior_manual_skus: set[str] = {
                psku
                for psku, pr_d in prev_row_map.items()
                if _parse_bool_flag(pr_d.get("Manual_Override")) or bool((items_meta.get(psku) or {}).get("manual_override"))
            }

            if updates_list and not full_df.empty:
                full_df["SKU"] = full_df["SKU"].astype(str).str.strip()
                # Clear boolean "True"/"False" strings in `Manual_Override` before `apply_manifest_overrides_and_rename`
                # so legacy CSV text-override logic never treats `"True"` as a subset name!
                if "Manual_Override" in full_df.columns:
                    full_df["Manual_Override"] = full_df["Manual_Override"].map(
                        lambda v: "" if _is_boolean_override_flag(v) else str(v or "")
                    )
                for u_raw in updates_list:
                    if not isinstance(u_raw, dict):
                        continue
                    u_sku = str(u_raw.get("SKU") or "").strip()
                    if u_sku:
                        old_r = prev_row_map.get(u_sku) or {}
                        for pg_k in PRICE_OR_GRADE_FIELDS:
                            if pg_k in u_raw and str(u_raw.get(pg_k) or "").strip() != str(old_r.get(pg_k) or "").strip():
                                price_or_grade_changed = True
                                break
                        m_entry = items_meta.setdefault(u_sku, {"sku": u_sku, "batch_name": b_name})
                        prev_f_fn, prev_b_fn = prev_row_files.get(u_sku, ("", ""))

                        has_pr_k = any(pk in u_raw for pk in ("Print_Run", "Print Run", "print_run", "printRun"))
                        if has_pr_k:
                            raw_pv = next(
                                (u_raw[pk] for pk in ("Print_Run", "Print Run", "print_run", "printRun") if pk in u_raw),
                                "",
                            )
                            if _is_explicit_print_run_clear(raw_pv):
                                explicit_pr_clear_skus.add(u_sku)
                                m_entry["explicit_print_run_cleared"] = True
                            else:
                                explicit_pr_value_by_sku[u_sku] = format_print_run(raw_pv)
                                m_entry["explicit_print_run_cleared"] = False
                            manual_override_skus.add(u_sku)
                            m_entry["manual_override"] = True

                        if any(
                            ik in u_raw
                            for ik in ("Set", "Card_Number", "Card Number", "Player", "Subset_Parallel", "Subset", "Parallel", "Team", "Attributes")
                        ) or _parse_bool_flag(u_raw.get("Manual_Override")):
                            manual_override_skus.add(u_sku)
                            m_entry["manual_override"] = True

                        prev_swapped = bool(m_entry.get("is_fb_swapped", False))
                        req_swap_toggle = bool(u_raw.get("swapFb") or u_raw.get("swap_fb"))
                        has_explicit_swap_bool = ("is_fb_swapped" in u_raw) or ("isFbSwapped" in u_raw)
                        if req_swap_toggle:
                            new_swapped = not prev_swapped
                        elif has_explicit_swap_bool:
                            raw_sw = u_raw.get("is_fb_swapped") if "is_fb_swapped" in u_raw else u_raw.get("isFbSwapped")
                            if isinstance(raw_sw, str):
                                new_swapped = raw_sw.strip().lower() in ("true", "1", "yes")
                            else:
                                new_swapped = bool(raw_sw)
                        else:
                            new_swapped = prev_swapped

                        if new_swapped != prev_swapped or req_swap_toggle:
                            swapped_skus.add(u_sku)
                            if not m_entry.get("raw_front_path") and prev_f_fn and (b_dir / prev_f_fn).is_file():
                                m_entry["raw_front_path"] = str(b_dir / prev_f_fn)
                            if not m_entry.get("raw_back_path") and prev_b_fn and (b_dir / prev_b_fn).is_file():
                                m_entry["raw_back_path"] = str(b_dir / prev_b_fn)
                            m_entry["raw_front_path"], m_entry["raw_back_path"] = (
                                m_entry.get("raw_back_path", ""),
                                m_entry.get("raw_front_path", ""),
                            )
                            m_entry["preview_f_path"], m_entry["preview_b_path"] = (
                                m_entry.get("preview_b_path", ""),
                                m_entry.get("preview_f_path", ""),
                            )
                            m_entry["front_rotation_cw"], m_entry["back_rotation_cw"] = (
                                int(m_entry.get("back_rotation_cw") or 0),
                                int(m_entry.get("front_rotation_cw") or 0),
                            )
                            m_entry["is_fb_swapped"] = bool(new_swapped)
                            m_entry["fb_swap_reason"] = str(m_entry.get("fb_swap_reason") or "guided_review_swap")

                        if "front_rotation_cw" in u_raw or "frontRotationCw" in u_raw:
                            r_f = u_raw.get("front_rotation_cw") if "front_rotation_cw" in u_raw else u_raw.get("frontRotationCw")
                            m_entry["front_rotation_cw"] = int(r_f or 0) % 360
                        if "back_rotation_cw" in u_raw or "backRotationCw" in u_raw:
                            r_b = u_raw.get("back_rotation_cw") if "back_rotation_cw" in u_raw else u_raw.get("backRotationCw")
                            m_entry["back_rotation_cw"] = int(r_b or 0) % 360

                        clean_row = {k: v for k, v in u_raw.items() if k not in _META_ONLY_KEYS}
                        if "Manual_Override" in clean_row and _is_boolean_override_flag(clean_row["Manual_Override"]):
                            clean_row.pop("Manual_Override", None)
                        if u_sku in explicit_pr_clear_skus:
                            clean_row["Print_Run"] = ""
                        elif u_sku in explicit_pr_value_by_sku:
                            clean_row["Print_Run"] = explicit_pr_value_by_sku[u_sku]
                    else:
                        clean_row = {k: v for k, v in u_raw.items() if k not in _META_ONLY_KEYS}
                    clean_updates.append(clean_row)

                upd_df = pd.DataFrame(clean_updates)
                if "SKU" in upd_df.columns:
                    upd_df["SKU"] = upd_df["SKU"].astype(str).str.strip()
                    target_skus_set = {s for s in upd_df["SKU"].tolist() if s}
                    if "Set" in upd_df.columns:
                        upd_df["Set"] = upd_df["Set"].map(normalize_set_name)
                        touched_sets = {s for s in upd_df["Set"].tolist() if s}
                    for col_c in upd_df.columns:
                        if col_c not in full_df.columns:
                            full_df[col_c] = ""
                    idx_full = full_df.set_index("SKU")
                    idx_upd = upd_df.drop_duplicates(subset=["SKU"], keep="last").set_index("SKU")
                    idx_full.update(idx_upd)
                    full_df = idx_full.reset_index()

            cached_chk = _get_cached_checklist_df(next(iter(touched_sets))) if len(touched_sets) == 1 else _get_cached_checklist_df("")
            res_df, ovr_c, ren_c = apply_manifest_overrides_and_rename(
                b_dir,
                df_override=full_df,
                target_skus=target_skus_set if target_skus_set else None,
                master_df_override=cached_chk,
                defer_renames=False,
            )

            # Enforce explicit `Print_Run == ""` clears (never re-hydrated from Master_Checklist!) & `Manual_Override = "True"`
            all_manual_skus = prior_manual_skus | manual_override_skus
            if not res_df.empty and (explicit_pr_clear_skus or explicit_pr_value_by_sku or all_manual_skus):
                if "Manual_Override" not in res_df.columns:
                    res_df["Manual_Override"] = ""
                if "Print_Run" not in res_df.columns:
                    res_df["Print_Run"] = ""
                dirty_post_ovr = False
                for r_i, r_row in res_df.iterrows():
                    s_id = str(r_row.get("SKU") or "").strip()
                    if not s_id:
                        continue
                    if s_id in explicit_pr_clear_skus and str(r_row.get("Print_Run") or "") != "":
                        res_df.at[r_i, "Print_Run"] = ""
                        dirty_post_ovr = True
                    elif s_id in explicit_pr_value_by_sku:
                        s_sub = str(r_row.get("Subset_Parallel") or "Base")
                        s_set = str(r_row.get("Set") or "")
                        exp_v = "" if canonical_subset_key(s_sub, s_set) == "BASE" else explicit_pr_value_by_sku[s_id]
                        if str(r_row.get("Print_Run") or "") != exp_v:
                            res_df.at[r_i, "Print_Run"] = exp_v
                            dirty_post_ovr = True
                    if s_id in all_manual_skus and str(r_row.get("Manual_Override") or "") != "True":
                        res_df.at[r_i, "Manual_Override"] = "True"
                        dirty_post_ovr = True
                if dirty_post_ovr:
                    with interprocess_file_lock(man_p.with_suffix(".csv.lock")):
                        atomic_write_bytes(
                            man_p,
                            lambda tmp_p: res_df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
                        )

            if swapped_skus:
                for sw_sku in swapped_skus:
                    m_e = items_meta.get(sw_sku) or {}
                    old_f_p, old_b_p = prev_row_files.get(sw_sku, ("", ""))
                    if not m_e.get("raw_front_path") and not m_e.get("raw_back_path"):
                        continue
                    r_row = res_df[res_df["SKU"].astype(str).str.strip() == sw_sku]
                    if r_row.empty:
                        continue
                    new_f_fn = str(r_row.iloc[0].get("Front_File") or old_f_p).strip()
                    new_b_fn = str(r_row.iloc[0].get("Back_File") or old_b_p).strip()
                    src_f_p = Path(m_e["raw_front_path"]) if m_e.get("raw_front_path") else None
                    src_b_p = Path(m_e["raw_back_path"]) if m_e.get("raw_back_path") else None
                    if src_f_p and src_f_p.is_file() and src_b_p and src_b_p.is_file() and new_f_fn and new_b_fn:
                        tmp_f = b_dir / f"__tmp_swap_{sw_sku}_F{src_f_p.suffix}"
                        tmp_b = b_dir / f"__tmp_swap_{sw_sku}_B{src_b_p.suffix}"
                        os.replace(str(src_f_p), str(tmp_f))
                        os.replace(str(src_b_p), str(tmp_b))
                        os.replace(str(tmp_f), str(b_dir / new_f_fn))
                        os.replace(str(tmp_b), str(b_dir / new_b_fn))
                        m_e["raw_front_path"] = str(b_dir / new_f_fn)
                        m_e["raw_back_path"] = str(b_dir / new_b_fn)

            if price_or_grade_changed and target_skus_set and not res_df.empty:
                mod_mask = res_df["SKU"].astype(str).isin(target_skus_set)
                if mod_mask.any():
                    sub_roi = recalculate_dataframe_multi_grader_roi(res_df.loc[mod_mask].copy())
                    for col_r in sub_roi.columns:
                        if col_r not in res_df.columns:
                            res_df[col_r] = ""
                        res_df.loc[mod_mask, col_r] = sub_roi[col_r]
                    with interprocess_file_lock(man_p.with_suffix(".csv.lock")):
                        atomic_write_bytes(
                            man_p,
                            lambda tmp_p: res_df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
                        )

            if (swapped_skus or manual_override_skus or explicit_pr_clear_skus or meta_path.is_file()) and not res_df.empty:
                from Core.review_api_helpers import maybe_autoclear_unknown_and_parked_flags

                dirty_autoclear = False
                for i_m, r_m in res_df.iterrows():
                    r_sku = str(r_m.get("SKU") or "").strip()
                    if not r_sku or (target_skus_set and r_sku not in target_skus_set):
                        continue
                    m_e = items_meta.setdefault(r_sku, {"sku": r_sku, "batch_name": b_name})
                    m_e["sku"] = r_sku
                    m_e["batch_name"] = b_name
                    m_e["deferred_front_file"] = str(r_m.get("Front_File") or "").strip()
                    m_e["deferred_back_file"] = str(r_m.get("Back_File") or "").strip()
                    row_d_ac = r_m.to_dict()
                    if maybe_autoclear_unknown_and_parked_flags(row_d_ac, m_e):
                        for ac_col in ("Unknown_Card", "Parked_At", "Parked_Note"):
                            if ac_col in row_d_ac:
                                if ac_col not in res_df.columns:
                                    res_df[ac_col] = ""
                                if str(res_df.at[i_m, ac_col] or "") != str(row_d_ac[ac_col] or ""):
                                    res_df.at[i_m, ac_col] = str(row_d_ac[ac_col] or "")
                                    dirty_autoclear = True
                if dirty_autoclear:
                    with interprocess_file_lock(man_p.with_suffix(".csv.lock")):
                        atomic_write_bytes(
                            man_p,
                            lambda tmp_p: res_df.to_csv(tmp_p, index=False, encoding="utf-8-sig"),
                        )
                try:
                    atomic_write_bytes(
                        meta_path,
                        lambda tmp_p: tmp_p.write_text(json.dumps(items_meta, indent=2), encoding="utf-8"),
                    )
                except Exception:
                    pass
                try:
                    from Core.global_scan_queue import sync_user_card_edits_to_queue

                    upd_rows_sync = {
                        str(r_s.get("SKU") or "").strip(): r_s.to_dict()
                        for _, r_s in res_df.iterrows()
                        if str(r_s.get("SKU") or "").strip() in target_skus_set
                    }
                    sync_user_card_edits_to_queue(b_name, upd_rows_sync, items_meta)
                except Exception:
                    pass

            out_cards = res_df.to_dict(orient="records")
            if items_meta:
                for oc in out_cards:
                    m_e = items_meta.get(str(oc.get("SKU") or "").strip())
                    if isinstance(m_e, dict):
                        for hk in (
                            "is_fb_swapped", "preview_f_path", "preview_b_path",
                            "id_vis_sim", "parallel_conf", "created_at", "queue_order",
                            "pending_rename", "front_rotation_cw", "back_rotation_cw",
                        ):
                            if hk in m_e and m_e[hk] is not None:
                                oc[hk] = m_e[hk]

            confirmed_skus_sync = [
                str(u.get("SKU") or "").strip()
                for u in updates_list
                if isinstance(u, dict)
                and str(u.get("SKU") or "").strip()
                and str(u.get("Needs_Review") or "").strip().lower() == "false"
            ]
            _maybe_enqueue_stage2_for_confirmed_skus(confirmed_skus_sync)
            _bump_revision("batches")
            _log_ui_action_to_file("Batch", f"Updated {len(target_skus_set) or len(res_df)} card(s) in {b_name}", f"overrides={ovr_c}, renamed={ren_c}")
            self._send_json({
                "success": True,
                "deferred": False,
                "overridesApplied": ovr_c,
                "renamedCount": ren_c,
                "cards": out_cards,
            })
            return

        def _maybe_capture_deep_dive_snapshot(t_type: str, sku_val: str, b_name: str = "") -> bool:
            sess_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
            if not sess_id or not sku_val:
                return False
            try:
                from Core.image_deskew import ensure_deep_dive_session_snapshot
                from Core.vision_grader import get_grading_diagnostics_path, resolve_card_row_and_images
                resolved_snap = resolve_card_row_and_images(t_type, sku_val, batch_name=b_name)
                if not resolved_snap.get("success"):
                    return False
                row_snap = resolved_snap.get("row") or {}
                f_snap = resolved_snap.get("front_path")
                b_snap = resolved_snap.get("back_path")
                c_snap = resolved_snap.get("corners_path")
                eff_f_snap = f_snap or b_snap
                diag_snap = get_grading_diagnostics_path(
                    sku=resolved_snap["sku"],
                    target_type=resolved_snap["target_type"],
                    batch_name=resolved_snap["batch_name"],
                    front_file=str(row_snap.get("Front_File") or (eff_f_snap.name if eff_f_snap else "")),
                )
                snap_res = ensure_deep_dive_session_snapshot(
                    sess_id,
                    resolved_snap["sku"],
                    f_snap,
                    b_snap,
                    corner_path=c_snap,
                    diag_path=diag_snap,
                )
                return bool(snap_res.get("has_session_snapshot"))
            except Exception:
                return False

        if route == "/api/batches/rotate-image" and isinstance(payload, dict):
            from Core.review_api_helpers import rotate_batch_card_or_preview
            from Core.vision_grader import rotate_card_image_file

            b_name = str(payload.get("batchName") or payload.get("batch_name") or "").strip()
            file_name = str(payload.get("fileName") or payload.get("file_name") or "").strip()
            sku_hint = str(payload.get("sku") or "").strip()
            side_hint = str(payload.get("side") or "").strip()
            apply_stack_rot = bool(
                payload.get("apply_to_stack") if "apply_to_stack" in payload else payload.get("applyToStack", False)
            )
            raw_deg = payload.get("degrees") if payload.get("degrees") is not None else payload.get("angle", 90)
            try:
                st_code, rot_res = rotate_batch_card_or_preview(
                    BATCHES_DIR,
                    b_name,
                    file_name,
                    raw_deg,
                    sku_hint=sku_hint,
                    side_hint=side_hint,
                    rotate_fn=rotate_card_image_file,
                    snapshot_cb=lambda s_v: _maybe_capture_deep_dive_snapshot("batch", s_v, b_name),
                    apply_to_stack=apply_stack_rot,
                )
                if st_code == 200:
                    _bump_revision("batches")
                    _log_ui_action_to_file(
                        "Batch",
                        f"Rotated {rot_res.get('fileName') or file_name} {rot_res.get('rotatedDegrees', 0)}° CW",
                        f"Batch: {b_name}, deferred={rot_res.get('deferred', False)}",
                    )
                self._send_json(rot_res, status=st_code)
            except ValueError as ve:
                self._send_json({"success": False, "error": str(ve)}, status=400)
            except FileNotFoundError as fnf:
                self._send_json({"success": False, "error": str(fnf)}, status=404)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/batches/bulk-rotate" and isinstance(payload, dict):
            from Core.review_api_helpers import bulk_rotate_batch_cards
            from Core.vision_grader import rotate_card_image_file

            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            raw_skus = payload.get("skus")
            skus_list = [str(s).strip() for s in raw_skus if str(s or "").strip()] if isinstance(raw_skus, list) else None
            target = str(payload.get("target") or "both").strip().lower()
            raw_deg = payload.get("degrees") if payload.get("degrees") is not None else payload.get("angle", 180)
            try:
                st_code, rot_res = bulk_rotate_batch_cards(
                    BATCHES_DIR,
                    b_name,
                    skus_list,
                    target=target,
                    degrees=raw_deg,
                    rotate_fn=rotate_card_image_file,
                )
                if st_code == 200:
                    _bump_revision("batches")
                    _log_ui_action_to_file(
                        "Batch",
                        f"Bulk rotated {rot_res.get('rotatedCount', 0)} card(s) ({target}, {rot_res.get('degrees', 180)}° CW) in {b_name}",
                        f"requeuedStage2={rot_res.get('requeuedStage2Count', 0)}",
                    )
                self._send_json(rot_res, status=st_code)
            except Exception as e:
                self._send_json({"ok": False, "success": False, "error": str(e)}, status=500)
            return

        if route == "/api/batches/swap-fb" and isinstance(payload, dict):
            from Core.review_api_helpers import swap_batch_card_front_back

            b_name = str(payload.get("batchName") or payload.get("batch_name") or "").strip()
            sku_v = str(payload.get("sku") or "").strip()
            reidentify = bool(
                payload.get("reidentify") if "reidentify" in payload else payload.get("re_identify", False)
            )
            apply_stack_swap = bool(
                payload.get("apply_to_stack") if "apply_to_stack" in payload else payload.get("applyToStack", False)
            )
            if not b_name or not sku_v:
                self._send_json({"ok": False, "success": False, "error": "batchName and sku are required."}, status=400)
                return
            st_code, swap_res = swap_batch_card_front_back(
                BATCHES_DIR,
                b_name,
                sku_v,
                apply_to_stack=apply_stack_swap,
            )
            if st_code != 200:
                self._send_json(swap_res, status=st_code)
                return

            if reidentify:
                try:
                    import cli

                    b_dir = BATCHES_DIR / b_name
                    reid_job = cli.start_or_queue_background_job(
                        job_type="reprocess_batch_cards",
                        title=f"Re-ID Swapped SKU {sku_v} ({b_name})",
                        payload={
                            "batch_dir": str(b_dir),
                            "batch_name": b_name,
                            "skus": [sku_v],
                            "fast_id_only": True,
                            "regrade_too": False,
                            "estimated_total": 1,
                        },
                        lane=None,
                        execution_mode="queue",
                    )
                    swap_res["reidentifyJob"] = reid_job
                except Exception as exc:
                    swap_res["reidentifyJob"] = {"success": False, "error": str(exc)}

            _bump_revision("batches")
            _log_ui_action_to_file(
                "Batch",
                f"Swapped Front/Back for SKU {sku_v} in {b_name}",
                f"is_fb_swapped={swap_res.get('is_fb_swapped')}, reidentify={reidentify}",
            )
            self._send_json(swap_res, status=200)
            return

        if route == "/api/review/delete-multifeed" and isinstance(payload, dict):
            from Core.review_api_helpers import delete_multifeed_from_batch

            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            sku_v = str(payload.get("sku") or "").strip()
            perm_del = bool(
                payload.get("permanent_delete")
                if "permanent_delete" in payload
                else payload.get("permanentDelete", False)
            )
            st_code, del_res = delete_multifeed_from_batch(
                BATCHES_DIR,
                b_name,
                sku_v,
                permanent_delete=perm_del,
                allowed_raw_roots=_get_allowed_raw_scan_roots(),
            )
            if st_code == 200:
                _bump_revision("batches")
                q_files = del_res.get("quarantined_files") or del_res.get("deleted_files") or []
                msg_line = (
                    f"[MULTIFEED DELETED] batch={b_name} sku={sku_v} "
                    f"permanent={perm_del} files={len(q_files)} remaining={del_res.get('remaining_count', 0)}"
                )
                _emit_dev_tool_monitor_line(msg_line, tool_slug="multifeed_delete")
                _log_master_safe("MULTIFEED", msg_line, extra={"batch_name": b_name, "sku": sku_v, "files": q_files})
                _log_ui_action_to_file("Review", f"[MULTIFEED DELETED] SKU {sku_v} ({b_name})", f"files={len(q_files)}, permanent={perm_del}")
            self._send_json(del_res, status=st_code)
            return

        if route == "/api/batches/reprocess-card" and isinstance(payload, dict):
            import cli
            b_name = str(payload.get("batchName") or "").strip()
            raw_skus = payload.get("skus") if isinstance(payload.get("skus"), list) else [payload.get("sku")]
            skus_list = [str(s).strip() for s in raw_skus if str(s or "").strip()]
            b_dir = BATCHES_DIR / b_name
            if not b_name or not skus_list or not (b_dir / "Batch_Inventory_Manifest.csv").exists():
                self._send_json({"success": False, "error": f"Invalid batch '{b_name}' or empty SKU list."}, status=400)
                return

            has_snap = _maybe_capture_deep_dive_snapshot("batch", skus_list[0], b_name) if len(skus_list) == 1 else False
            job_title = (
                f"Reprocess Batch SKU {skus_list[0]} ({b_name})"
                if len(skus_list) == 1
                else f"Reprocess {len(skus_list)} Batch Card(s) ({b_name})"
            )
            reproc_payload = _forward_scope_and_fast_id_fields(
                payload,
                {
                    "batch_dir": str(b_dir),
                    "batch_name": b_name,
                    "skus": skus_list,
                    "locked_set": str(payload.get("lockedSet") or "").strip(),
                    "locked_subset": str(payload.get("lockedSubset") or "").strip(),
                    "regrade_too": bool(payload.get("regradeToo", True)),
                    "estimated_total": len(skus_list),
                },
            )
            res_job = cli.start_or_queue_background_job(
                job_type="reprocess_batch_cards",
                title=job_title,
                payload=reproc_payload,
                lane=None,
                execution_mode="queue",
            )
            if _send_duplicate_job_409(self, res_job, "reprocess_batch_cards"):
                return
            _log_ui_action_to_file("Batch", job_title, f"Dispatched to {res_job.get('lane')} (PID {res_job.get('pid')})")
            self._send_json({
                "success": True,
                "asyncJob": True,
                "skus": skus_list,
                **({"has_session_snapshot": True} if has_snap else {}),
                **res_job,
                "lanes": _fast_lanes_payload_after_dispatch(res_job),
            })
            return

        if route == "/api/batches/redetect-parallels" and isinstance(payload, dict):
            import cli
            from Core.review_api_helpers import read_manifest_csv_rows, redetect_batch_parallels

            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            raw_skus = payload.get("skus") if isinstance(payload.get("skus"), list) else []
            skus_list = [str(s).strip() for s in raw_skus if str(s or "").strip()]
            force_flag = bool(payload.get("force", False))
            run_sync = bool(payload.get("sync", False))

            b_dir = (BATCHES_DIR / b_name).resolve() if b_name else None
            if (
                not b_name
                or b_dir is None
                or not b_dir.is_relative_to(BATCHES_DIR.resolve())
                or not (b_dir / "Batch_Inventory_Manifest.csv").is_file()
            ):
                self._send_json({"ok": False, "success": False, "error": f"Batch not found: {b_name}"}, status=404)
                return

            if run_sync:
                st_rp, rp_res = redetect_batch_parallels(
                    BATCHES_DIR,
                    b_name,
                    skus=skus_list or None,
                    force=force_flag,
                    log_cb=lambda m: _emit_dev_tool_monitor_line(m, tool_slug="redetect_parallels"),
                )
                if st_rp == 200:
                    with _MEM_CACHE_LOCK:
                        _BATCHES_MEM_CACHE["sig"] = None
                self._send_json(rp_res, status=st_rp)
                return

            est_total = len(skus_list)
            if not est_total:
                try:
                    _, m_rows = read_manifest_csv_rows(b_dir / "Batch_Inventory_Manifest.csv")
                    est_total = max(1, len(m_rows))
                except Exception:
                    est_total = 1

            job_title = (
                f"Re-Detect Parallels ({len(skus_list)} SKU(s) in {b_name})"
                if skus_list
                else f"Re-Detect Parallels ({b_name})"
            )
            rp_payload = {
                "batch_name": b_name,
                "batch_dir": str(b_dir),
                "skus": skus_list,
                "force": force_flag,
                "estimated_total": max(1, est_total),
            }
            res_job = cli.start_or_queue_background_job(
                job_type="redetect_parallels",
                title=job_title,
                payload=rp_payload,
                lane=None,
                execution_mode="queue",
            )
            if _send_duplicate_job_409(self, res_job, "redetect_parallels"):
                return
            _log_ui_action_to_file("Batch", job_title, f"Dispatched to {res_job.get('lane')} (PID {res_job.get('pid')})")
            self._send_json({
                "ok": True,
                "success": True,
                "asyncJob": True,
                "batch_name": b_name,
                "skus": skus_list,
                **res_job,
                "lanes": _fast_lanes_payload_after_dispatch(res_job),
            })
            return

        if route == "/api/inventory/reprocess" and isinstance(payload, dict):
            import cli
            raw_skus = payload.get("skus") if isinstance(payload.get("skus"), list) else [payload.get("sku")]
            skus_list = [str(s).strip() for s in raw_skus if str(s or "").strip()]
            if not skus_list:
                self._send_json({"success": False, "error": "No SKU(s) provided for reprocessing."}, status=400)
                return

            has_snap = _maybe_capture_deep_dive_snapshot("inventory", skus_list[0]) if len(skus_list) == 1 else False
            job_title = (
                f"Reprocess Inventory SKU {skus_list[0]}"
                if len(skus_list) == 1
                else f"Reprocess {len(skus_list)} Inventory SKU(s)"
            )
            inv_reproc_payload = _forward_scope_and_fast_id_fields(
                payload,
                {
                    "skus": skus_list,
                    "locked_set": str(payload.get("lockedSet") or "").strip(),
                    "locked_subset": str(payload.get("lockedSubset") or "").strip(),
                    "regrade_too": bool(payload.get("regradeToo", True)),
                    "estimated_total": len(skus_list),
                },
            )
            res_job = cli.start_or_queue_background_job(
                job_type="reprocess_inventory_skus",
                title=job_title,
                payload=inv_reproc_payload,
                lane=None,
                execution_mode="queue",
            )
            if _send_duplicate_job_409(self, res_job, "reprocess_inventory_skus"):
                return
            _log_ui_action_to_file("Inventory", job_title, f"Dispatched to {res_job.get('lane')} (PID {res_job.get('pid')})")
            self._send_json({
                "success": True,
                "asyncJob": True,
                "skus": skus_list,
                **({"has_session_snapshot": True} if has_snap else {}),
                **res_job,
                "lanes": _fast_lanes_payload_after_dispatch(res_job),
            })
            return

        if route == "/api/inventory/rotate-image" and isinstance(payload, dict):
            from Core.config import sanitize_filename_part
            from Core.vision_grader import rotate_card_image_file
            set_name = str(payload.get("setName") or "").strip()
            file_name = str(payload.get("fileName") or "").strip()
            raw_deg = payload.get("degrees") if payload.get("degrees") is not None else payload.get("angle", 90)
            if not file_name or ".." in file_name or "/" in file_name or "\\" in file_name:
                self._send_json({"success": False, "error": f"Invalid fileName: {file_name}"}, status=400)
                return

            cand_p = (REVIEWED_CARDS_DIR / sanitize_filename_part(set_name) / file_name) if set_name else None
            img_p = cand_p if (cand_p is not None and cand_p.exists()) else None
            if img_p is None and REVIEWED_CARDS_DIR.exists():
                img_p = next((p for p in REVIEWED_CARDS_DIR.rglob(file_name) if p.is_file()), None)
            if img_p is None or not str(img_p.resolve()).startswith(str(REVIEWED_CARDS_DIR.resolve())):
                self._send_json({"success": False, "error": f"Collection image not found: {file_name}"}, status=404)
                return

            try:
                has_snap = _maybe_capture_deep_dive_snapshot("inventory", str(payload.get("sku") or "").strip())
                rot_res = rotate_card_image_file(img_p, raw_deg)
                if has_snap and isinstance(rot_res, dict):
                    rot_res["has_session_snapshot"] = True
                _log_ui_action_to_file("Inventory", f"Rotated {file_name} {rot_res['rotatedDegrees']}° CW", f"Set: {set_name}")
                self._send_json(rot_res)
            except ValueError as ve:
                self._send_json({"success": False, "error": str(ve)}, status=400)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        def _extract_upload_bytes_and_ext(p_dict: dict, side: str) -> tuple[Optional[bytes], str]:
            mp_files = p_dict.get("_multipart_files") if isinstance(p_dict.get("_multipart_files"), dict) else {}
            mp_entry = mp_files.get(side) or mp_files.get(f"{side}_file") or mp_files.get(f"{side}File")
            if isinstance(mp_entry, dict) and mp_entry.get("bytes"):
                fn = str(mp_entry.get("filename") or f"{side}.png")
                ext = Path(fn).suffix.lower() or ".png"
                if ext not in (".png", ".jpg", ".jpeg", ".webp"):
                    ext = ".png"
                return bytes(mp_entry["bytes"]), ext
            b64_raw = str(
                p_dict.get(f"{side}Base64")
                or p_dict.get(f"{side}_base64")
                or p_dict.get(f"{side}DataUrl")
                or ""
            ).strip()
            if not b64_raw:
                return None, ".png"
            fn_raw = str(p_dict.get(f"{side}FileName") or p_dict.get(f"{side}_filename") or "").strip()
            ext = Path(fn_raw).suffix.lower() if fn_raw else ""
            if "," in b64_raw and b64_raw.lower().startswith("data:"):
                hdr, b64_data = b64_raw.split(",", 1)
                if not ext:
                    if "jpeg" in hdr.lower() or "jpg" in hdr.lower():
                        ext = ".jpg"
                    else:
                        ext = ".png"
            else:
                b64_data = b64_raw
            if ext not in (".png", ".jpg", ".jpeg"):
                ext = ".png"
            try:
                import base64 as _b64
                return _b64.b64decode(b64_data), ext
            except Exception:
                return None, ext

        if route == "/api/inventory/update-images" and isinstance(payload, dict):
            from Core.database import replace_inventory_card_images
            sku_v = str(payload.get("sku") or payload.get("SKU") or "").strip()
            f_bytes, f_ext = _extract_upload_bytes_and_ext(payload, "front")
            b_bytes, b_ext = _extract_upload_bytes_and_ext(payload, "back")
            raw_rerun = payload.get("rerunGrading", payload.get("rerun_grading", True))
            if isinstance(raw_rerun, str):
                rerun_flag = raw_rerun.strip().lower() not in ("false", "0", "no")
            else:
                rerun_flag = bool(raw_rerun)
            res_upd = replace_inventory_card_images(
                sku=sku_v,
                front_bytes=f_bytes,
                back_bytes=b_bytes,
                front_ext=f_ext,
                back_ext=b_ext,
                rerun_grading=rerun_flag,
            )
            if res_upd.get("success"):
                _log_ui_action_to_file(
                    "Inventory",
                    f"Updated {' & '.join(res_upd.get('replaced_sides') or [])} Image(s) — SKU {sku_v}",
                    f"graded={res_upd.get('is_graded')} | skipped_grading={res_upd.get('skipped_grading')}",
                )
                self._send_json(res_upd)
            else:
                self._send_json(res_upd, status=400)
            return

        if route == "/api/graded/lookup-cert" and isinstance(payload, dict):
            from Core.graded_cards import load_graded_settings, lookup_graded_cert
            company_v = str(payload.get("company") or payload.get("gradingCompany") or "PSA").strip()
            cert_v = str(payload.get("certNumber") or payload.get("cert_number") or payload.get("cert") or "").strip()
            tok_v = str(payload.get("apiToken") or payload.get("api_token") or "").strip()
            if not tok_v:
                tok_v = str((load_graded_settings(mask_token=False) or {}).get("psa_api_token") or "").strip()
            res_cert = lookup_graded_cert(company=company_v, cert_number=cert_v, api_token=tok_v)
            self._send_json(res_cert, status=200 if res_cert.get("success") else 400 if not cert_v else 200)
            return

        if route == "/api/graded/settings" and isinstance(payload, dict):
            from Core.graded_cards import load_graded_settings, save_graded_settings
            save_graded_settings(payload)
            masked = load_graded_settings(mask_token=True)
            _log_ui_action_to_file(
                "Settings",
                "Saved Graded Cert Lookup Settings",
                f"has_psa_api_token={bool(masked.get('has_psa_api_token'))}",
            )
            self._send_json({"success": True, "settings": masked})
            return

        if route == "/api/settings/comp-sources" and isinstance(payload, dict):
            from Core.comp_sources import (
                add_comp_source,
                delete_comp_source,
                load_comp_sources,
                reorder_comp_sources,
                reset_default_comp_sources,
                update_comp_source,
            )
            action_s = str(payload.get("action") or "").strip().lower()
            try:
                if action_s == "add":
                    src_in = payload.get("source") if isinstance(payload.get("source"), dict) else payload
                    created = add_comp_source(src_in)
                    _safe_trigger_settings_snapshot("comp_sources")
                    self._send_json({"success": True, "source": created, "sources": load_comp_sources()})
                    return
                if action_s == "update":
                    sid = str(payload.get("id") or payload.get("source_id") or "").strip()
                    updates = payload.get("updates") if isinstance(payload.get("updates"), dict) else payload
                    updated = update_comp_source(sid, updates)
                    _safe_trigger_settings_snapshot("comp_sources")
                    self._send_json({"success": True, "source": updated, "sources": load_comp_sources()})
                    return
                if action_s == "toggle":
                    sid = str(payload.get("id") or payload.get("source_id") or "").strip()
                    cur_list = load_comp_sources()
                    cur_item = next((s for s in cur_list if s.get("id") == sid), None)
                    if cur_item is None:
                        self._send_json({"success": False, "error": f"Comp source not found: {sid}"}, status=404)
                        return
                    new_enabled = (
                        _parse_safe_bool(payload["enabled"], default=True)
                        if "enabled" in payload
                        else (not bool(cur_item.get("enabled", True)))
                    )
                    updated = update_comp_source(sid, {"enabled": new_enabled})
                    _safe_trigger_settings_snapshot("comp_sources")
                    self._send_json({"success": True, "source": updated, "sources": load_comp_sources()})
                    return
                if action_s == "delete":
                    sid = str(payload.get("id") or payload.get("source_id") or "").strip()
                    remaining = delete_comp_source(sid)
                    _safe_trigger_settings_snapshot("comp_sources")
                    self._send_json({"success": True, "sources": remaining})
                    return
                if action_s == "reorder":
                    ordered_ids = payload.get("ordered_ids") or payload.get("ids") or []
                    reordered = reorder_comp_sources([str(x) for x in ordered_ids])
                    _safe_trigger_settings_snapshot("comp_sources")
                    self._send_json({"success": True, "sources": reordered})
                    return
                if action_s == "reset":
                    reset_list = reset_default_comp_sources()
                    _safe_trigger_settings_snapshot("comp_sources")
                    self._send_json({"success": True, "sources": reset_list})
                    return
                self._send_json({"success": False, "error": f"Unknown comp-sources action: {action_s}"}, status=400)
                return
            except ValueError as ve:
                self._send_json({"success": False, "error": str(ve)}, status=400)
                return

        if route == "/api/values-comps/refresh" and isinstance(payload, dict):
            import cli as _cli_mod
            from Core.database import load_inventory_df
            from Core.valuation_store import record_valuation_snapshot

            sku_v = str(payload.get("sku") or payload.get("SKU") or "").strip()
            card_key_v = str(payload.get("card_key") or "").strip()
            inv_df = load_inventory_df()
            if inv_df is None or inv_df.empty:
                self._send_json({"success": False, "error": "Inventory is empty"}, status=404)
                return
            target_idx, card_dict, target_comp_key, target_card_key = _resolve_values_comps_target_row(inv_df, sku_v, card_key_v)
            if target_idx is None:
                self._send_json({"success": False, "error": "Target SKU/card not found in inventory"}, status=404)
                return

            target_sku_s = str(card_dict.get("SKU") or sku_v).strip()
            wf_res = _cli_mod.execute_valuation_pricing_workflow(
                target="inventory",
                skus=[target_sku_s] if target_sku_s else None,
                force_refresh=True,
                offline_only=False,
                apply_to_stack=True,
                meta_sidecar_path=_cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR),
            )
            with _MEM_CACHE_LOCK:
                _INV_MEM_CACHE["mtime"] = -1.0
            _bump_revision("inventory")
            first_pr = (wf_res.get("results") or [{}])[0]
            updated_skus_count = len(wf_res.get("updated_skus") or [])
            raw_f = _cli_mod._safe_pos_float(first_pr.get("Raw_Price"))
            psa9_f = _cli_mod._safe_pos_float(first_pr.get("PSA_9_Price"))
            psa10_f = _cli_mod._safe_pos_float(first_pr.get("PSA_10_Price"))
            val_res = {
                "raw_value": raw_f,
                "psa_value": psa10_f or psa9_f,
                "psa_9_value": psa9_f,
                "psa_10_value": psa10_f,
                "active_value": raw_f,
                "value_kind": "comp",
                "source": str(first_pr.get("Valuation_Source") or "Valuation Engine"),
                "comps_used": list(first_pr.get("accepted_comps") or first_pr.get("comps_used") or []),
                "refreshed_at": first_pr.get("Last_Priced_At"),
            }
            record_valuation_snapshot(
                target_sku_s,
                {
                    "timestamp": val_res.get("refreshed_at"),
                    "raw_value": raw_f,
                    "psa_value": val_res.get("psa_value"),
                    "bgs_value": None,
                    "active_value": raw_f,
                    "value_kind": "comp",
                    "source": val_res["source"],
                    "grade_label": str(card_dict.get("Graded_Grade") or card_dict.get("Est_Grade") or ""),
                    "card_key": target_card_key,
                    "note": f"Refreshed via v0.29 Valuation Engine ({updated_skus_count} SKU(s) updated)",
                },
                force=True,
            )
            inv_after = load_inventory_df()
            records_after = inv_after.to_dict(orient="records") if inv_after is not None and not inv_after.empty else []
            detail = _build_hydrated_values_comps_detail(card_key_v or target_sku_s, records_after)
            self._send_json({
                "success": True,
                "valuation": val_res,
                "detail": detail,
                "updated_skus_count": updated_skus_count,
                "comps_used": val_res["comps_used"],
                "source_links": detail.get("source_links") or [],
            })
            return

        if route == "/api/values-comps/flag-mismatch" and isinstance(payload, dict):
            from datetime import datetime as _dt
            from Core.comp_provenance import (
                add_rejected_comp_url,
                canonical_comp_url_key,
                clear_card_active_provenance,
                clear_pinned_comp_url,
                clear_rejected_comp_urls,
                get_card_provenance,
                get_rejected_comp_urls,
            )
            from Core.database import load_inventory_df, save_inventory_df
            from Core.sales_engine import refresh_single_card_valuation
            from Core.valuation_store import record_valuation_snapshot

            sku_v = str(payload.get("sku") or payload.get("SKU") or "").strip()
            card_key_v = str(payload.get("card_key") or "").strip()
            action_f = str(payload.get("action") or "flag").strip().lower()
            inv_df = load_inventory_df()
            if inv_df is None or inv_df.empty:
                self._send_json({"success": False, "error": "Inventory is empty"}, status=404)
                return
            target_idx, card_dict, target_comp_key, target_card_key = _resolve_values_comps_target_row(inv_df, sku_v, card_key_v)
            if target_idx is None:
                self._send_json({"success": False, "error": "Target SKU/card not found in inventory"}, status=404)
                return

            if action_f == "clear_blocklist":
                cleared = clear_rejected_comp_urls(target_comp_key)
                records_after = inv_df.to_dict(orient="records")
                detail = _build_hydrated_values_comps_detail(card_key_v or str(card_dict.get("SKU") or sku_v), records_after)
                self._send_json({
                    "success": True,
                    "cleared": cleared,
                    "detail": detail,
                    "updated_skus_count": 0,
                })
                return

            prov_curr = get_card_provenance(target_comp_key, card_key=target_card_key) or {}
            bad_url = str(payload.get("url") or prov_curr.get("direct_url") or prov_curr.get("pinned_url") or "").strip()
            if not bad_url:
                comps_idx = _load_market_comps_index_safe()
                c_row = comps_idx.get(target_comp_key) or {}
                bad_url = str(c_row.get("Card_URL") or c_row.get("Source_URL") or "").strip()

            if bad_url:
                add_rejected_comp_url(target_comp_key, bad_url, card_key=target_card_key)
                if prov_curr.get("pinned_url") and canonical_comp_url_key(prov_curr.get("pinned_url")) == canonical_comp_url_key(bad_url):
                    clear_pinned_comp_url(target_comp_key)

            _remove_market_comp_cache_entry(target_comp_key)
            clear_card_active_provenance(target_comp_key, clear_pin=True, card_key=target_card_key)
            rejected_list = get_rejected_comp_urls(target_comp_key, card_key=target_card_key)

            do_research = bool(payload.get("research", True))
            val_res = None
            if do_research:
                val_res = refresh_single_card_valuation(
                    card_dict,
                    allow_live_scp=True,
                    force_refresh=True,
                    rejected_urls=set(rejected_list),
                )
                changed, updated_skus_count = _apply_valuation_to_active_siblings(
                    inv_df, target_idx, card_dict, val_res, force_clear_if_uncomped=True
                )
                if val_res.get("raw_value") is not None and val_res.get("direct_url"):
                    _upsert_market_comp_cache_entry({
                        "Comp_Key": target_comp_key,
                        "Set": str(card_dict.get("Set") or ""),
                        "Subset": str(card_dict.get("Subset") or "Base"),
                        "Card Number": str(card_dict.get("Card Number") or "").lstrip("#"),
                        "Player": str(card_dict.get("Player") or ""),
                        "Print Run": str(card_dict.get("Print Run") or ""),
                        "Ungraded": f"{float(val_res['raw_value']):.2f}",
                        "Grade_9": f"{float(val_res['psa_9_value']):.2f}" if val_res.get("psa_9_value") is not None else "",
                        "BGS_9_5": f"{float(val_res['bgs_9_5_value']):.2f}" if val_res.get("bgs_9_5_value") is not None else "",
                        "PSA_10": f"{float(val_res['psa_10_value']):.2f}" if val_res.get("psa_10_value") is not None else "",
                        "Valuation_Source": str(val_res.get("source") or "Verified SCP Exact"),
                        "Comp_Count": str(len(val_res.get("comps_used") or [])),
                        "Comp_Confidence": "High" if len(val_res.get("comps_used") or []) >= 3 else "Medium",
                        "Card_URL": str(val_res.get("direct_url") or ""),
                        "Source_URL": str(val_res.get("direct_url") or ""),
                        "Last_Updated": _dt.now().strftime("%Y-%m-%d %H:%M"),
                    })
            else:
                changed, updated_skus_count = _apply_valuation_to_active_siblings(
                    inv_df, target_idx, card_dict, None, force_clear_if_uncomped=True
                )

            if changed:
                save_inventory_df(inv_df)

            record_valuation_snapshot(
                str(card_dict.get("SKU") or sku_v),
                {
                    "timestamp": (val_res or {}).get("refreshed_at") or _dt.now().isoformat(timespec="seconds"),
                    "raw_value": (val_res or {}).get("raw_value"),
                    "psa_value": (val_res or {}).get("psa_value"),
                    "bgs_value": (val_res or {}).get("bgs_value"),
                    "active_value": (val_res or {}).get("active_value"),
                    "value_kind": (val_res or {}).get("value_kind") or "comp",
                    "source": (val_res or {}).get("source") or "Uncomped",
                    "grade_label": str(card_dict.get("Graded_Grade") or card_dict.get("Est_Grade") or ""),
                    "card_key": target_card_key,
                    "note": f"Flagged bad match ({bad_url}) and re-searched ({updated_skus_count} SKU(s) updated)",
                },
                force=True,
            )

            records_after = inv_df.to_dict(orient="records")
            detail = _build_hydrated_values_comps_detail(card_key_v or str(card_dict.get("SKU") or sku_v), records_after)
            self._send_json({
                "success": True,
                "flagged_url": bad_url,
                "rejected_urls": rejected_list,
                "valuation": val_res,
                "detail": detail,
                "updated_skus_count": updated_skus_count,
            })
            return

        if route == "/api/values-comps/bind-url" and isinstance(payload, dict):
            from Core.comp_provenance import clear_pinned_comp_url
            from Core.database import load_inventory_df

            sku_v = str(payload.get("sku") or payload.get("SKU") or "").strip()
            card_key_v = str(payload.get("card_key") or "").strip()
            action_b = str(payload.get("action") or "bind").strip().lower()

            if action_b != "unpin":
                self._send_json(
                    {
                        "ok": False,
                        "success": False,
                        "retired": True,
                        "error": "SportsCardsPro automated scraping is retired in v0.29. Use /api/valuation/price-cards or /api/valuation/ai-deep-comp instead.",
                    },
                    status=410,
                )
                return

            inv_df = load_inventory_df()
            if inv_df is None or inv_df.empty:
                self._send_json({"success": False, "error": "Inventory is empty"}, status=404)
                return
            target_idx, card_dict, target_comp_key, _ = _resolve_values_comps_target_row(inv_df, sku_v, card_key_v)
            if target_idx is None:
                self._send_json({"success": False, "error": "Target SKU/card not found in inventory"}, status=404)
                return

            unpinned = clear_pinned_comp_url(target_comp_key)
            records_after = inv_df.to_dict(orient="records")
            detail = _build_hydrated_values_comps_detail(card_key_v or str(card_dict.get("SKU") or sku_v), records_after)
            self._send_json({
                "success": True,
                "unpinned": unpinned,
                "detail": detail,
                "updated_skus_count": 0,
            })
            return

        if route == "/api/values-comps/remove-match" and isinstance(payload, dict):
            from datetime import datetime as _dt
            from Core.comp_provenance import clear_card_active_provenance, get_card_provenance
            from Core.database import load_inventory_df, save_inventory_df
            from Core.valuation_store import record_valuation_snapshot

            sku_v = str(payload.get("sku") or payload.get("SKU") or "").strip()
            card_key_v = str(payload.get("card_key") or "").strip()
            blacklist_url = bool(payload.get("blacklist_url", False))
            inv_df = load_inventory_df()
            if inv_df is None or inv_df.empty:
                self._send_json({"success": False, "error": "Inventory is empty"}, status=404)
                return
            target_idx, card_dict, target_comp_key, target_card_key = _resolve_values_comps_target_row(inv_df, sku_v, card_key_v)
            if target_idx is None:
                self._send_json({"success": False, "error": "Target SKU/card not found in inventory"}, status=404)
                return

            prov_curr = get_card_provenance(target_comp_key, card_key=target_card_key) or {}
            curr_url = str(payload.get("url") or prov_curr.get("direct_url") or prov_curr.get("pinned_url") or "").strip()
            if not curr_url:
                comps_idx = _load_market_comps_index_safe()
                c_row = comps_idx.get(target_comp_key) or {}
                curr_url = str(c_row.get("Card_URL") or c_row.get("Source_URL") or "").strip()

            _remove_market_comp_cache_entry(target_comp_key)
            clear_card_active_provenance(
                target_comp_key,
                clear_pin=True,
                add_rejected_url=curr_url if blacklist_url else "",
                card_key=target_card_key,
            )

            changed, updated_skus_count = _apply_valuation_to_active_siblings(
                inv_df, target_idx, card_dict, None, force_clear_if_uncomped=True
            )
            if changed:
                save_inventory_df(inv_df)

            record_valuation_snapshot(
                str(card_dict.get("SKU") or sku_v),
                {
                    "timestamp": _dt.now().isoformat(timespec="seconds"),
                    "raw_value": None,
                    "psa_value": None,
                    "bgs_value": None,
                    "active_value": None,
                    "value_kind": "comp",
                    "source": "Uncomped",
                    "grade_label": str(card_dict.get("Graded_Grade") or card_dict.get("Est_Grade") or ""),
                    "card_key": target_card_key,
                    "note": f"Removed match ({updated_skus_count} SKU(s) reset to Uncomped)",
                },
                force=True,
            )

            records_after = inv_df.to_dict(orient="records")
            detail = _build_hydrated_values_comps_detail(card_key_v or str(card_dict.get("SKU") or sku_v), records_after)
            self._send_json({
                "success": True,
                "removed": True,
                "blacklisted_url": curr_url if blacklist_url else "",
                "detail": detail,
                "updated_skus_count": updated_skus_count,
            })
            return

        if route == "/api/values-comps/manual-value" and isinstance(payload, dict):
            from Core.database import load_inventory_df
            from Core.valuation_store import (
                build_values_card_key,
                clear_manual_value,
                set_manual_value,
            )
            sku_v = str(payload.get("sku") or payload.get("SKU") or "").strip()
            card_key_v = str(payload.get("card_key") or "").strip()
            action_m = str(payload.get("action") or "set").strip().lower()
            apply_all = bool(payload.get("apply_to_all_copies", False))
            if not sku_v:
                self._send_json({"success": False, "error": "sku is required"}, status=400)
                return
            inv_df = load_inventory_df()
            records = inv_df.to_dict(orient="records") if (inv_df is not None and not inv_df.empty) else []
            card_rec = next((r for r in records if str(r.get("SKU") or "").strip().upper() == sku_v.upper()), None)
            propagate_skus = None
            if apply_all and card_rec is not None:
                ck_match = build_values_card_key(card_rec)
                propagate_skus = [
                    str(r.get("SKU") or "").strip()
                    for r in records
                    if str(r.get("Status") or "").strip().lower() != "sold"
                    and build_values_card_key(r) == ck_match
                    and str(r.get("SKU") or "").strip()
                ]
            try:
                if action_m == "clear":
                    if propagate_skus:
                        for p_sku in propagate_skus:
                            ov_res = clear_manual_value(p_sku)
                    else:
                        ov_res = clear_manual_value(sku_v)
                else:
                    amt = float(payload.get("amount"))
                    grade_ctx = str(payload.get("grade_context") or "raw").strip()
                    note_s = str(payload.get("note") or "").strip()
                    ov_res = set_manual_value(
                        sku_v,
                        amt,
                        grade_context=grade_ctx,
                        note=note_s,
                        card_record=card_rec,
                        propagate_skus=propagate_skus,
                    )
            except (TypeError, ValueError) as ve:
                self._send_json({"success": False, "error": str(ve)}, status=400)
                return
            detail = _build_hydrated_values_comps_detail(card_key_v or sku_v, records)
            self._send_json({"success": True, "override": ov_res, "detail": detail})
            return

        if route == "/api/values-comps/set-comp" and isinstance(payload, dict):
            from Core.database import load_inventory_df
            from Core.valuation_store import (
                build_values_card_key,
                clear_custom_comp_card,
                set_custom_comp_card,
            )
            sku_v = str(payload.get("sku") or payload.get("SKU") or "").strip()
            card_key_v = str(payload.get("card_key") or "").strip()
            action_c = str(payload.get("action") or "set").strip().lower()
            apply_all = bool(payload.get("apply_to_all_copies", False))
            if not sku_v:
                self._send_json({"success": False, "error": "sku is required"}, status=400)
                return
            inv_df = load_inventory_df()
            records = inv_df.to_dict(orient="records") if (inv_df is not None and not inv_df.empty) else []
            card_rec = next((r for r in records if str(r.get("SKU") or "").strip().upper() == sku_v.upper()), None)
            propagate_skus = None
            if apply_all and card_rec is not None:
                ck_match = build_values_card_key(card_rec)
                propagate_skus = [
                    str(r.get("SKU") or "").strip()
                    for r in records
                    if str(r.get("Status") or "").strip().lower() != "sold"
                    and build_values_card_key(r) == ck_match
                    and str(r.get("SKU") or "").strip()
                ]
            try:
                if action_c == "clear":
                    if propagate_skus:
                        for p_sku in propagate_skus:
                            ov_res = clear_custom_comp_card(p_sku)
                    else:
                        ov_res = clear_custom_comp_card(sku_v)
                else:
                    comp_spec = payload.get("comp_spec") if isinstance(payload.get("comp_spec"), dict) else payload
                    ov_res = set_custom_comp_card(
                        sku_v,
                        comp_spec,
                        card_record=card_rec,
                        propagate_skus=propagate_skus,
                    )
            except (TypeError, ValueError) as ve:
                self._send_json({"success": False, "error": str(ve)}, status=400)
                return
            detail = _build_hydrated_values_comps_detail(card_key_v or sku_v, records)
            self._send_json({"success": True, "override": ov_res, "detail": detail})
            return

        if route == "/api/values-comps/direct-edit" and isinstance(payload, dict):
            from datetime import timezone as _tz
            import cli as _cli_mod
            from Core.database import load_inventory_df, sanitize_inventory_csv_columns, save_inventory_df
            from Core.pricing_policy import (
                calculate_bundle_and_net_profit,
                calculate_grading_ev_and_roi,
                calculate_shipping_tier,
                load_pricing_policy,
            )
            from Core.valuation_engine import (
                _write_stack_cache,
                build_full_valuation_payload,
                get_card_valuation_audit,
                normalize_card_input,
                record_card_valuation_audit,
            )
            from Core.valuation_store import (
                build_v2_valuation_source_rows,
                build_values_card_key,
                clear_manual_value,
                get_valuation_history,
                make_listing_fingerprint,
                record_v2_valuation_history_snapshot,
                set_manual_value,
            )

            sku_v = str(payload.get("sku") or payload.get("SKU") or "").strip()
            card_key_v = str(payload.get("card_key") or "").strip()
            apply_all = bool(payload.get("apply_to_all_copies", False))
            if not sku_v:
                self._send_json({"ok": False, "success": False, "error": "sku is required"}, status=400, no_cache=True)
                return

            inv_df = load_inventory_df()
            if inv_df is None or inv_df.empty:
                self._send_json({"ok": False, "success": False, "error": "Inventory is empty"}, status=404, no_cache=True)
                return

            records = inv_df.to_dict(orient="records")
            target_row = next((r for r in records if str(r.get("SKU") or "").strip().upper() == sku_v.upper()), None)
            if target_row is None:
                self._send_json({"ok": False, "success": False, "error": f"SKU {sku_v} not found in Inventory"}, status=404, no_cache=True)
                return

            target_skus = [sku_v]
            if apply_all:
                ck_match = build_values_card_key(target_row)
                target_skus = [
                    str(r.get("SKU") or "").strip()
                    for r in records
                    if str(r.get("Status") or "").strip().lower() != "sold"
                    and build_values_card_key(r) == ck_match
                    and str(r.get("SKU") or "").strip()
                ] or [sku_v]

            pol = load_pricing_policy()
            from datetime import datetime as _dt_utc
            now_utc_iso = _dt_utc.now(_tz.utc).isoformat(timespec="seconds")
            norm_card = normalize_card_input(target_row)
            existing_audit = get_card_valuation_audit(sku_v, card_fallback=target_row, db_path=_DEFAULT_VALUATION_DB_PATH) or {}
            acc_comps = [dict(c) for c in (existing_audit.get("accepted_comps") or []) if isinstance(c, dict)]
            act_list = [dict(a) for a in (existing_audit.get("active_listings") or []) if isinstance(a, dict)]
            vet_list = [dict(v) for v in (existing_audit.get("vetoed_comps") or []) if isinstance(v, dict)]

            # Optional manual comp addition
            manual_comp = payload.get("manual_comp") if isinstance(payload.get("manual_comp"), dict) else None
            added_comp_note = ""
            if manual_comp and (manual_comp.get("price_usd") is not None or manual_comp.get("price") is not None):
                try:
                    c_price = round(float(manual_comp.get("price_usd") if manual_comp.get("price_usd") is not None else manual_comp.get("price")), 2)
                except Exception:
                    c_price = 0.0
                try:
                    c_ship = max(0.0, round(float(manual_comp.get("shipping_usd") or manual_comp.get("shipping_price") or 0.0), 2))
                except Exception:
                    c_ship = 0.0
                if c_price > 0:
                    c_bucket = str(manual_comp.get("bucket") or "sold").strip().lower()
                    c_site = str(manual_comp.get("source_site") or manual_comp.get("source") or "manual_comp").strip()
                    c_title = str(manual_comp.get("title") or f"{norm_card['Set']} #{norm_card['Card_Number']} {norm_card['Player']}").strip()
                    c_url = str(manual_comp.get("url") or "").strip()
                    c_date = str(manual_comp.get("sale_date") or manual_comp.get("date") or now_utc_iso[:10]).strip()
                    new_comp = {
                        "title": c_title,
                        "item_price": c_price,
                        "shipping_price": c_ship,
                        "total_price": round(c_price + c_ship, 2),
                        "sale_date": c_date,
                        "fetched_at": now_utc_iso,
                        "url": c_url,
                        "source": c_site,
                        "venue": c_site,
                        "qty": 1,
                        "recency_weight": 2.0,
                        "manual_verified_comp": True,
                    }
                    new_comp["listing_fingerprint"] = make_listing_fingerprint(new_comp)
                    if c_bucket == "active":
                        act_list.append(new_comp)
                    else:
                        acc_comps.append(new_comp)
                    added_comp_note = f"Added manual {c_bucket} comp ${c_price:.2f} ({c_site})"

            # Parse direct numeric overrides
            def _opt_float(val):
                if val is None or str(val).strip() == "":
                    return None
                try:
                    return round(float(str(val).replace("$", "").replace(",", "").strip()), 2)
                except Exception:
                    return None

            in_mkt = _opt_float(payload.get("market_value") if "market_value" in payload else payload.get("Raw_Price"))
            in_rec = _opt_float(payload.get("rec_sale_price") if "rec_sale_price" in payload else payload.get("Rec_Sale_Price"))
            in_ovr = _opt_float(payload.get("manual_price_override") if "manual_price_override" in payload else payload.get("Manual_Price_Override"))
            clear_ovr = bool(payload.get("clear_manual_override", False))
            apply_tier = str(payload.get("apply_tier") or "").strip()
            note_s = str(payload.get("note") or added_comp_note or "Direct Values & Comps edit").strip()

            rebuilt = build_full_valuation_payload(
                norm_card,
                accepted_comps=acc_comps,
                vetoed_comps=vet_list,
                fallback_market_value=in_mkt if in_mkt is not None else _opt_float(target_row.get("Raw_Price")),
                comp_source_label=(
                    "Manual Override"
                    if in_ovr is not None
                    else (
                        f"✓ Verified Sold ({len(acc_comps)})"
                        if acc_comps
                        else (str(existing_audit.get("Valuation_Source") or target_row.get("Valuation_Source") or "Manual"))
                    )
                ),
                comp_confidence="manual_override" if (in_ovr is not None or in_mkt is not None) else str(existing_audit.get("Comp_Confidence") or "manual_edit"),
                active_bin_floor=min((float(a.get("total_price") or a.get("item_price") or 0) for a in act_list if float(a.get("total_price") or a.get("item_price") or 0) > 0), default=existing_audit.get("active_bin_floor")),
                active_bin_count=len(act_list) if act_list else int(existing_audit.get("active_bin_count") or 0),
                psa10_pop=existing_audit.get("psa10_pop"),
                total_pop=existing_audit.get("total_pop"),
                gem_rate=existing_audit.get("gem_rate"),
                policy=pol,
                extra_fields={
                    "active_listings": act_list,
                    "search_provenance": existing_audit.get("search_provenance") or {},
                    "cross_check_links": existing_audit.get("cross_check_links") or [],
                    "priced_at_utc": now_utc_iso,
                },
            )

            eff_mkt = in_ovr if in_ovr is not None else (in_mkt if in_mkt is not None else _opt_float(rebuilt.get("Market_Value")) or 0.0)
            if apply_tier and rebuilt.get("v2_valuation"):
                rt = (rebuilt["v2_valuation"].get("recommended_list_prices") or {})
                tier_map = {
                    "tier_a": rt.get("quick_liquidation_usd"),
                    "quick_liquidation_usd": rt.get("quick_liquidation_usd"),
                    "tier_b": rt.get("market_clearing_bin_obo_usd"),
                    "market_clearing_bin_obo_usd": rt.get("market_clearing_bin_obo_usd"),
                    "tier_c": rt.get("patient_breakout_ask_usd"),
                    "patient_breakout_ask_usd": rt.get("patient_breakout_ask_usd"),
                }
                if tier_map.get(apply_tier) is not None:
                    in_rec = round(float(tier_map[apply_tier]), 2)
            eff_rec = in_rec if in_rec is not None else (_opt_float(rebuilt.get("Rec_Sale_Price")) or eff_mkt)

            grading_ev = calculate_grading_ev_and_roi(
                max(eff_mkt, 0.20),
                projected_psa9=_opt_float(rebuilt.get("Projected_PSA9")),
                projected_psa10=_opt_float(rebuilt.get("Projected_PSA10")),
                projected_bgs95=_opt_float(rebuilt.get("BGS_9_5_Price")),
                card=norm_card,
                psa10_pop=rebuilt.get("psa10_pop"),
                total_pop=rebuilt.get("total_pop"),
                gem_rate=rebuilt.get("gem_rate"),
                policy=pol,
            )
            ship_inf = calculate_shipping_tier(max(eff_rec, 0.20), card=norm_card, policy=pol)
            prof_inf = calculate_bundle_and_net_profit(max(eff_rec, 0.20), card=norm_card, policy=pol)

            rebuilt["Raw_Price"] = round(eff_mkt, 2)
            rebuilt["Market_Value"] = round(eff_mkt, 2)
            rebuilt["Est_Value"] = round(eff_mkt, 2)
            rebuilt["Rec_Sale_Price"] = round(eff_rec, 2)
            rebuilt["Suggested_List_Price"] = round(eff_rec, 2)
            rebuilt["PSA_9_Price"] = grading_ev["PSA_9_Price"]
            rebuilt["BGS_9_5_Price"] = grading_ev["BGS_9_5_Price"]
            rebuilt["PSA_10_Price"] = grading_ev["PSA_10_Price"]
            rebuilt["Est_Graded_PSA"] = grading_ev["Est_Graded_PSA"]
            rebuilt["Est_Graded_BGS"] = grading_ev["Est_Graded_BGS"]
            rebuilt["EV_PSA"] = grading_ev["EV_PSA"]
            rebuilt["EV_BGS"] = grading_ev["EV_BGS"]
            rebuilt["Best_Grader"] = grading_ev["Best_Grader"]
            rebuilt["Max_Net_Gain"] = grading_ev["Max_Net_Gain"]
            rebuilt["Recommended_Action"] = grading_ev["Recommended_Action"]
            rebuilt["Grading_Net_EV"] = grading_ev["Grading_Net_EV"]
            rebuilt["Grading_Net_Gain"] = grading_ev["Grading_Net_Gain"]
            rebuilt["Grading_ROI_Pct"] = grading_ev["Grading_ROI_Pct"]
            rebuilt["Shipping_Tier"] = ship_inf["shipping_tier"]
            rebuilt["Net_Pocket_Profit"] = prof_inf["net_pocket_profit"]
            rebuilt["priced_at_utc"] = now_utc_iso
            rebuilt["cached_at"] = now_utc_iso
            if in_ovr is not None:
                rebuilt["Valuation_Source"] = "Manual"
                rebuilt["Comp_Source"] = "Manual"
            elif in_mkt is not None and not acc_comps:
                rebuilt["Valuation_Source"] = "Manual"
                rebuilt["Comp_Source"] = "Manual"

            if clear_ovr:
                for p_sku in target_skus:
                    clear_manual_value(p_sku)
            elif in_ovr is not None:
                set_manual_value(
                    sku_v,
                    in_ovr,
                    grade_context="raw",
                    note=note_s,
                    card_record=target_row,
                    propagate_skus=target_skus if len(target_skus) > 1 else None,
                )

            field_diffs: list[str] = []
            inv_lock = Path(INVENTORY_FILE).with_suffix(".csv.lock")
            meta_updates: dict[str, dict] = {}
            target_set = {s.upper() for s in target_skus}
            updated_card_out: dict = {}
            with interprocess_file_lock(inv_lock, timeout=30.0):
                fresh_df = load_inventory_df()
                fresh_df = sanitize_inventory_csv_columns(fresh_df)
                for idx_r, r_i in fresh_df.iterrows():
                    s_cur = str(r_i.get("SKU") or "").strip()
                    if s_cur.upper() not in target_set:
                        continue
                    prev_raw_s = str(r_i.get("Raw_Price") or "").strip()
                    prev_rec_s = str(r_i.get("Rec_Sale_Price") or "").strip()
                    csv_u, ext_u = _cli_mod.normalize_priced_card_fields(r_i.to_dict(), rebuilt)
                    csv_u["Raw_Price"] = f"{eff_mkt:.2f}"
                    csv_u["Rec_Sale_Price"] = f"{eff_rec:.2f}"
                    if apply_tier:
                        ext_u["applied_tier"] = apply_tier
                        ext_u["applied_tier_price"] = round(eff_rec, 2)
                        ext_u["manual_tier_override"] = True
                    ext_u["Needs_Revalue"] = False
                    ext_u["Needs_Revalue_Reason"] = ""
                    ext_u["Last_Priced_At"] = now_utc_iso
                    for ck, cv in csv_u.items():
                        if isinstance(cv, (dict, list)):
                            continue
                        if ck not in fresh_df.columns:
                            fresh_df[ck] = ""
                        fresh_df.at[idx_r, ck] = str(cv)
                    if "Needs_Revalue" in fresh_df.columns:
                        fresh_df.at[idx_r, "Needs_Revalue"] = "False"
                    if "Needs_Revalue_Reason" in fresh_df.columns:
                        fresh_df.at[idx_r, "Needs_Revalue_Reason"] = ""
                    meta_updates[s_cur] = ext_u
                    if s_cur.upper() == sku_v.upper():
                        if prev_raw_s != csv_u["Raw_Price"]:
                            field_diffs.append(f"Raw_Price: {prev_raw_s!r} -> {csv_u['Raw_Price']!r}")
                        if prev_rec_s != csv_u["Rec_Sale_Price"]:
                            field_diffs.append(f"Rec_Sale_Price: {prev_rec_s!r} -> {csv_u['Rec_Sale_Price']!r}")
                        updated_card_out = {**r_i.to_dict(), **csv_u, **ext_u}
                save_inventory_df(fresh_df)

            _cli_mod.upsert_inventory_valuation_meta(meta_updates, _cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR))
            _write_stack_cache(norm_card, rebuilt, db_path=_DEFAULT_VALUATION_DB_PATH)
            for t_sku in target_skus:
                sku_aud = {**rebuilt, "SKU": t_sku}
                record_card_valuation_audit(t_sku, sku_aud, db_path=_DEFAULT_VALUATION_DB_PATH)
                record_v2_valuation_history_snapshot(t_sku, target_row, sku_aud, note=note_s, force=True)

            if added_comp_note:
                field_diffs.append(added_comp_note)
            if field_diffs:
                _log_ui_action_to_file("Values & Comps", f"Direct Edit SKU {sku_v}", "; ".join(field_diffs))

            with _MEM_CACHE_LOCK:
                _INV_MEM_CACHE["mtime"] = -1.0
            _bump_revision("inventory")

            inv_after = load_inventory_df()
            records_after = inv_after.to_dict(orient="records") if inv_after is not None and not inv_after.empty else []
            detail_out = _build_hydrated_values_comps_detail(card_key_v or sku_v, records_after)
            rebuilt["v2_source_rows"] = build_v2_valuation_source_rows(target_row, rebuilt)
            rebuilt["valuation_history"] = get_valuation_history(sku_v, card_key=build_values_card_key(target_row))
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "sku": sku_v,
                    "updated_skus": target_skus,
                    "field_diffs": field_diffs,
                    "detail": detail_out,
                    "audit": rebuilt,
                    "updated_card": updated_card_out,
                },
                no_cache=True,
            )
            return

        if route == "/api/inventory/grading-info" and isinstance(payload, dict):
            from Core.database import apply_grading_info_to_sku
            sku_v = str(payload.get("sku") or payload.get("SKU") or "").strip()
            f_bytes, f_ext = _extract_upload_bytes_and_ext(payload, "front")
            b_bytes, b_ext = _extract_upload_bytes_and_ext(payload, "back")
            subgrades_in = payload.get("subgrades") if "subgrades" in payload else payload.get("Graded_Subgrades")
            if isinstance(subgrades_in, str) and subgrades_in.strip().startswith("{"):
                try:
                    subgrades_in = json.loads(subgrades_in)
                except Exception:
                    pass
            grading_info = {
                "Grading_Company": payload.get("company") or payload.get("gradingCompany") or payload.get("Grading_Company") or "",
                "Graded_Grade": payload.get("grade") or payload.get("gradedGrade") or payload.get("Graded_Grade") or "",
                "Cert_Number": payload.get("certNumber") or payload.get("cert_number") or payload.get("Cert_Number") or "",
                "Graded_Subgrades": subgrades_in if subgrades_in is not None else "",
                "Cert_Lookup_URL": payload.get("certUrl") or payload.get("cert_url") or payload.get("Cert_Lookup_URL") or "",
                "Slab_Verified": payload.get("slabVerified", payload.get("Slab_Verified", False)),
                "Estimated_Value": payload.get("estimatedValue") or payload.get("estimated_value") or payload.get("Raw_Price") or "",
            }
            res_gr = apply_grading_info_to_sku(
                sku=sku_v,
                grading_info=grading_info,
                front_bytes=f_bytes,
                back_bytes=b_bytes,
                front_ext=f_ext,
                back_ext=b_ext,
            )
            if res_gr.get("success"):
                _log_ui_action_to_file(
                    "Inventory",
                    f"Applied Grading Info — SKU {sku_v}",
                    f"{grading_info['Grading_Company']} {grading_info['Graded_Grade']} #{grading_info['Cert_Number']}",
                )
                self._send_json(res_gr)
            else:
                self._send_json(res_gr, status=400)
            return

        if route in ("/api/inventory/replace-images", "/api/batches/replace-images") and isinstance(payload, dict):
            from Core.database import load_inventory_df, replace_inventory_card_images
            from Core.graded_cards import is_card_graded
            from Core.vision_grader import replace_card_images_from_bytes
            t_type = "inventory" if route == "/api/inventory/replace-images" else "batch"
            sku_v = str(payload.get("sku") or "").strip()
            b_name = str(payload.get("batchName") or "").strip()
            # Guard graded inventory SKUs so corner imaging & raw pre-grading are always skipped
            if t_type == "inventory" and sku_v and not str(payload.get("pdfBase64") or "").strip():
                inv_chk = load_inventory_df()
                hit_rows = inv_chk[inv_chk["SKU"].astype(str).str.strip() == sku_v] if not inv_chk.empty else inv_chk
                if not hit_rows.empty and is_card_graded(hit_rows.iloc[0].to_dict()):
                    f_bytes, f_ext = _extract_upload_bytes_and_ext(payload, "front")
                    b_bytes, b_ext = _extract_upload_bytes_and_ext(payload, "back")
                    res_rep = replace_inventory_card_images(
                        sku=sku_v,
                        front_bytes=f_bytes,
                        back_bytes=b_bytes,
                        front_ext=f_ext,
                        back_ext=b_ext,
                        rerun_grading=False,
                    )
                    self._send_json(res_rep, status=200 if res_rep.get("success") else 400)
                    return
            res_rep = replace_card_images_from_bytes(
                target_type=t_type,
                sku=sku_v,
                batch_name=b_name,
                front_b64=str(payload.get("frontBase64") or ""),
                front_filename=str(payload.get("frontFileName") or ""),
                back_b64=str(payload.get("backBase64") or ""),
                back_filename=str(payload.get("backFileName") or ""),
                pdf_b64=str(payload.get("pdfBase64") or ""),
                pdf_filename=str(payload.get("pdfFileName") or ""),
                auto_orient=bool(payload.get("autoOrient", True)),
                regrade_too=bool(payload.get("regradeToo", True)),
            )
            if res_rep.get("success"):
                _log_ui_action_to_file(
                    "Inventory" if t_type == "inventory" else "Batch",
                    f"Replaced {' & '.join(res_rep.get('replacedSides') or [])} Image(s) — SKU {sku_v}",
                    f"Front ↻{res_rep.get('frontRotated', 0)}° | Back ↻{res_rep.get('backRotated', 0)}° | PSA {res_rep.get('oldPSA')}->{res_rep.get('newPSA')}",
                )
                self._send_json(res_rep)
            else:
                self._send_json(res_rep, status=400)
            return

        if route == "/api/grading/inspect-card" and isinstance(payload, dict):
            from Core.image_deskew import has_deep_dive_session_snapshot
            from Core.vision_grader import inspect_card_grading_diagnostics
            t_type = str(payload.get("targetType") or "inventory").strip().lower()
            sku_v = str(payload.get("sku") or "").strip()
            b_name = str(payload.get("batchName") or "").strip()
            force_r = bool(payload.get("forceRecompute", False))
            reset_ov = bool(payload.get("resetOverrides", False))
            sess_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip() or None
            try:
                res_insp = inspect_card_grading_diagnostics(
                    target_type=t_type,
                    sku=sku_v,
                    batch_name=b_name,
                    force_recompute=force_r,
                    reset_overrides=reset_ov,
                )
                if res_insp.get("success") and sess_id:
                    res_insp["has_session_snapshot"] = has_deep_dive_session_snapshot(sess_id, res_insp.get("sku") or sku_v)
                self._send_json(res_insp, status=200 if res_insp.get("success") else 404)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/grading/deep-dive-save" and isinstance(payload, dict):
            from Core.review_api_helpers import fast_deep_dive_save

            sku_v = str(payload.get("sku") or payload.get("SKU") or "").strip()
            sess_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip() or None
            try:
                res_dd = fast_deep_dive_save(sku_v, payload, session_id=sess_id, default_target_type="inventory")
                if res_dd.get("success"):
                    t_type_dd = str(payload.get("targetType") or payload.get("target_type") or "").strip().lower()
                    if t_type_dd == "batch" or payload.get("batchName") or payload.get("batch_name"):
                        _bump_revision("batches")
                    else:
                        _bump_revision("inventory")
                    side_lbl = str(res_dd.get("side") or payload.get("side") or "Front")
                    applied_s = ",".join(res_dd.get("applied_sides") or [])
                    _log_ui_action_to_file(
                        "Grading",
                        f"Deep-Dive Save ({side_lbl}) — SKU {res_dd.get('saved_sku', sku_v)}",
                        f"applied={applied_s or 'geometry'} | async_regrade={res_dd.get('async_regrade_queued', False)}",
                    )
                    self._send_json(res_dd, status=200, no_cache=True)
                else:
                    self._send_json(res_dd, status=400, no_cache=True)
            except Exception as e:
                self._send_json({"ok": False, "success": False, "error": str(e)}, status=500, no_cache=True)
            return

        if route == "/api/grading/assisted-edge-snap" and isinstance(payload, dict):
            from Core.vision_grader import run_assisted_edge_snap_for_sku
            t_type = str(payload.get("targetType") or payload.get("target_type") or "inventory").strip().lower()
            sku_v = str(payload.get("sku") or "").strip()
            b_name = str(payload.get("batchName") or payload.get("batch_name") or "").strip()
            side_v = str(payload.get("side") or "Front").strip()
            rough_norm = payload.get("rough_outer_rect_norm")
            if rough_norm is None:
                rough_norm = payload.get("roughOuterRectNorm")
            rect_fmt = str(payload.get("rect_format") or payload.get("rectFormat") or "auto").strip().lower()
            if rough_norm is None and payload.get("outer_card_rect") is not None:
                rough_norm = payload.get("outer_card_rect")
                if rect_fmt == "auto":
                    rect_fmt = "xywh"
            try:
                s_deg = float(payload.get("straighten_deg") if payload.get("straighten_deg") is not None else (payload.get("straightenDeg") or 0.0))
            except Exception:
                s_deg = 0.0
            try:
                b_ratio = float(payload.get("band_ratio") if payload.get("band_ratio") is not None else (payload.get("bandRatio") or 0.028))
            except Exception:
                b_ratio = 0.028
            c_fmt = payload.get("card_format") or payload.get("cardFormat") or payload.get("card_size") or payload.get("cardSize")
            if c_fmt is not None:
                c_fmt = str(c_fmt).strip().lower() or None
            try:
                res_snap = run_assisted_edge_snap_for_sku(
                    sku_v,
                    side_v,
                    rough_norm,
                    straighten_deg=s_deg,
                    band_ratio=b_ratio,
                    card_format=c_fmt,
                    target_type=t_type,
                    batch_name=b_name,
                    rect_format=rect_fmt,
                )
                self._send_json(res_snap, status=200 if res_snap.get("success") else 400)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/grading/revert-session" and isinstance(payload, dict):
            from Core.vision_grader import revert_deep_dive_session_for_sku
            t_type = str(payload.get("targetType") or payload.get("target_type") or "inventory").strip().lower()
            sku_v = str(payload.get("sku") or "").strip()
            b_name = str(payload.get("batchName") or payload.get("batch_name") or "").strip()
            sess_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip()
            try:
                res_rev_s = revert_deep_dive_session_for_sku(
                    sku_v,
                    sess_id,
                    target_type=t_type,
                    batch_name=b_name,
                )
                if res_rev_s.get("success"):
                    _log_ui_action_to_file(
                        "Grading",
                        f"Revert Session — SKU {sku_v}",
                        f"restored={len(res_rev_s.get('restored_files') or [])} file(s)",
                    )
                    self._send_json(res_rev_s, status=200)
                else:
                    self._send_json(res_rev_s, status=400)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/grading/flag-error" and isinstance(payload, dict):
            from Core.vision_grader import flag_grading_error_and_reevaluate
            t_type = str(payload.get("targetType") or "inventory").strip().lower()
            sku_v = str(payload.get("sku") or "").strip()
            b_name = str(payload.get("batchName") or "").strip()
            flag_payload = dict(payload)
            flag_payload["reprocess"] = bool(payload.get("reprocess", False))
            try:
                res_flag = flag_grading_error_and_reevaluate(
                    target_type=t_type,
                    sku=sku_v,
                    batch_name=b_name,
                    payload=flag_payload,
                )
                if res_flag.get("success"):
                    gb = res_flag.get("gradesBefore") or {}
                    ga = res_flag.get("gradesAfter") or {}
                    _log_ui_action_to_file(
                        "Grading",
                        f"Flag Error ({payload.get('errorType', 'feedback')}) — SKU {sku_v}",
                        f"PSA {gb.get('Est_PSA', '?')}->{ga.get('Est_PSA', '?')} | BGS {gb.get('Est_BGS', '?')}->{ga.get('Est_BGS', '?')}",
                    )
                    self._send_json(res_flag, status=200)
                else:
                    self._send_json(res_flag, status=400)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/grading/update-geometry" and isinstance(payload, dict):
            from Core.vision_grader import update_card_grading_geometry
            t_type = str(payload.get("targetType") or "inventory").strip().lower()
            sku_v = str(payload.get("sku") or "").strip()
            b_name = str(payload.get("batchName") or "").strip()
            geom_payload = dict(payload)
            geom_payload["reprocess"] = bool(payload.get("reprocess", False))
            try:
                res_geom = update_card_grading_geometry(
                    target_type=t_type,
                    sku=sku_v,
                    batch_name=b_name,
                    payload=geom_payload,
                )
                if res_geom.get("success"):
                    gb = res_geom.get("gradesBefore") or {}
                    ga = res_geom.get("gradesAfter") or {}
                    skew_info = f" | skew={payload.get('skew_deg')}°" if payload.get("skew_deg") is not None else ""
                    fmt_info = f" | fmt={payload.get('card_format')}" if payload.get("card_format") else ""
                    _log_ui_action_to_file(
                        "Grading",
                        f"Manual Geometry ({payload.get('side', 'Front')}) — SKU {sku_v}",
                        f"PSA {gb.get('Est_PSA', '?')}->{ga.get('Est_PSA', '?')} | BGS {gb.get('Est_BGS', '?')}->{ga.get('Est_BGS', '?')}{skew_info}{fmt_info}",
                    )
                    self._send_json(res_geom, status=200)
                else:
                    self._send_json(res_geom, status=400)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/grading/auto-inner-box" and isinstance(payload, dict):
            from Core.vision_grader import auto_place_inner_box_for_card
            t_type = str(payload.get("targetType") or "inventory").strip().lower()
            sku_v = str(payload.get("sku") or "").strip()
            b_name = str(payload.get("batchName") or "").strip()
            side_v = str(payload.get("side") or "Front").strip()
            outer_rect = payload.get("outer_card_rect")
            c_size = str(payload.get("card_size") or payload.get("cardSize") or "auto").strip().lower()
            save_v = bool(payload.get("save", True))
            sess_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip() or None
            try:
                res_ib = auto_place_inner_box_for_card(
                    target_type=t_type,
                    sku=sku_v,
                    batch_name=b_name,
                    side=side_v,
                    outer_card_rect=outer_rect,
                    card_size=c_size,
                    save=save_v,
                    session_id=sess_id,
                )
                if res_ib.get("success"):
                    _log_ui_action_to_file(
                        "Grading",
                        f"Auto-Place Inner Box ({side_v}) — SKU {sku_v}",
                        f"outer={res_ib.get('outer_card_rect')} -> inner={res_ib.get('inner_design_rect')}",
                    )
                    self._send_json(res_ib, status=200)
                else:
                    self._send_json(res_ib, status=400)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/grading/apply-uniform-crop" and isinstance(payload, dict):
            from Core.image_deskew import apply_grading_uniform_crop
            t_type = str(payload.get("targetType") or "inventory").strip().lower()
            sku_v = str(payload.get("sku") or "").strip()
            b_name = str(payload.get("batchName") or "").strip()
            side_v = str(payload.get("side") or "Both").strip()
            c_size = str(payload.get("card_size") or payload.get("cardSize") or "auto").strip().lower()
            outer_rect = payload.get("outer_card_rect")
            sess_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip() or None
            try:
                res_crop = apply_grading_uniform_crop(
                    target_type=t_type,
                    sku=sku_v,
                    batch_name=b_name,
                    side=side_v,
                    card_size=c_size,
                    outer_card_rect=outer_rect,
                    session_id=sess_id,
                )
                if res_crop.get("success"):
                    _log_ui_action_to_file(
                        "Grading",
                        f"Uniform Crop ({side_v}, {res_crop.get('cardSize', c_size)}) — SKU {sku_v}",
                        f"has_raw_original={res_crop.get('has_raw_original')}",
                    )
                    self._send_json(res_crop, status=200)
                else:
                    self._send_json(res_crop, status=400)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/grading/revert-raw-image" and isinstance(payload, dict):
            from Core.image_deskew import revert_grading_card_raw_image
            t_type = str(payload.get("targetType") or "inventory").strip().lower()
            sku_v = str(payload.get("sku") or "").strip()
            b_name = str(payload.get("batchName") or "").strip()
            side_v = str(payload.get("side") or "Both").strip()
            sess_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip() or None
            try:
                res_rev = revert_grading_card_raw_image(
                    target_type=t_type,
                    sku=sku_v,
                    batch_name=b_name,
                    side=side_v,
                    session_id=sess_id,
                )
                if res_rev.get("success"):
                    _log_ui_action_to_file(
                        "Grading",
                        f"Revert Raw Image ({side_v}) — SKU {sku_v}",
                        f"reverted={res_rev.get('revertedSides')}",
                    )
                    self._send_json(res_rev, status=200)
                else:
                    self._send_json(res_rev, status=400)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/grading/micro-rotate-image" and isinstance(payload, dict):
            from Core.image_deskew import apply_grading_micro_rotation
            t_type = str(payload.get("targetType") or "inventory").strip().lower()
            sku_v = str(payload.get("sku") or "").strip()
            b_name = str(payload.get("batchName") or "").strip()
            side_v = str(payload.get("side") or "Front").strip()
            raw_angle = payload.get("angle_deg")
            if raw_angle is None:
                raw_angle = payload.get("angleDeg")
            if raw_angle is None:
                self._send_json({"success": False, "error": "Missing angle_deg parameter."}, status=400)
                return
            outer_rect = payload.get("outer_card_rect")
            inner_rect = payload.get("inner_design_rect")
            if inner_rect is None:
                inner_rect = payload.get("inner_frame_rect")
            recrop_v = bool(payload.get("recrop", True))
            mirror_raw = payload.get("mirror_opposite_side")
            if mirror_raw is None:
                mirror_raw = payload.get("mirrorOppositeSide", True)
            mirror_v = bool(mirror_raw)
            uniform_crop_v = bool(payload.get("apply_uniform_crop", payload.get("applyUniformCrop", False)))
            c_size_v = str(payload.get("card_size") or payload.get("cardSize") or "auto").strip().lower()
            sess_id = str(payload.get("session_id") or payload.get("sessionId") or "").strip() or None
            try:
                res_mrot = apply_grading_micro_rotation(
                    target_type=t_type,
                    sku=sku_v,
                    batch_name=b_name,
                    side=side_v,
                    angle_deg=raw_angle,
                    outer_card_rect=outer_rect,
                    inner_design_rect=inner_rect,
                    recrop=recrop_v,
                    mirror_opposite_side=mirror_v,
                    apply_uniform_crop=uniform_crop_v,
                    card_size=c_size_v,
                    session_id=sess_id,
                )
                if res_mrot.get("success"):
                    gb = res_mrot.get("gradesBefore") or {}
                    ga = res_mrot.get("gradesAfter") or {}
                    ang_applied = res_mrot.get("angleDeg", 0.0)
                    mir_txt = f" | mirrored {res_mrot.get('mirroredSide')} {res_mrot.get('mirroredAngleDeg', 0.0):+.2f}°" if res_mrot.get("mirrored") else ""
                    _log_ui_action_to_file(
                        "Grading",
                        f"Micro-Rotate ({res_mrot.get('side', side_v)} {ang_applied:+.2f}°{mir_txt}) — SKU {sku_v}",
                        f"PSA {gb.get('Est_PSA', '?')}->{ga.get('Est_PSA', '?')} | BGS {gb.get('Est_BGS', '?')}->{ga.get('Est_BGS', '?')}",
                    )
                    self._send_json(res_mrot, status=200)
                else:
                    self._send_json(res_mrot, status=400)
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/batches/commit" and isinstance(payload, dict):
            from Core.database import commit_batches
            from Core.review_api_helpers import PARKED_UNKNOWNS_BATCH_NAME
            try:
                move_imgs = bool(payload.get("moveImages", True))
                raw_names = payload.get("batchNames") if isinstance(payload.get("batchNames"), list) else []
                single_name = str(payload.get("batchName") or payload.get("batch_name") or "").strip()
                commit_all = bool(payload.get("commitAll", False))
                auto_park_holdouts = bool(
                    payload.get("auto_park_holdouts")
                    if "auto_park_holdouts" in payload
                    else payload.get("autoParkHoldouts", False)
                )
                commit_ready_only = bool(
                    payload.get("commit_ready_only")
                    if "commit_ready_only" in payload
                    else payload.get("commitReadyOnly", False)
                )

                if commit_all:
                    discovered_now = _discover_uncommitted_batches()
                    target_names = [
                        b["batchName"]
                        for b in discovered_now
                        if b["batchName"] != PARKED_UNKNOWNS_BATCH_NAME
                    ]
                elif raw_names:
                    target_names = [str(n).strip() for n in raw_names if str(n or "").strip() and str(n).strip() != "__ALL__"]
                elif single_name and single_name != "__ALL__":
                    target_names = [single_name]
                else:
                    discovered_now = _discover_uncommitted_batches()
                    target_names = [
                        b["batchName"]
                        for b in discovered_now
                        if b["batchName"] != PARKED_UNKNOWNS_BATCH_NAME
                    ]

                valid_names = [bn for bn in target_names if (BATCHES_DIR / bn / "Batch_Inventory_Manifest.csv").exists()]
                if not valid_names:
                    self._send_json({"success": False, "error": "No valid uncommitted batch(es) found to commit."}, status=400)
                    return

                wait_phase2 = bool(
                    payload.get("waitPhase2")
                    if "waitPhase2" in payload
                    else (payload.get("wait_phase2") if "wait_phase2" in payload else payload.get("sync", False))
                )
                recalc_strat = bool(
                    payload.get("recalculateSalesStrategy")
                    if "recalculateSalesStrategy" in payload
                    else payload.get("recalculate_sales_strategy", True)
                )

                res_commit = commit_batches(
                    valid_names,
                    move_images=move_imgs,
                    wait_phase2=wait_phase2,
                    recalculate_sales_strategy=recalc_strat,
                    auto_park_holdouts=auto_park_holdouts,
                    commit_ready_only=commit_ready_only,
                )

                if res_commit.get("locked_batches") or res_commit.get("error_code") == "contains_unknown_cards":
                    self._send_json(res_commit, status=409)
                    return

                if not res_commit.get("success"):
                    self._send_json(res_commit, status=400)
                    return

                _bump_revision("batches")
                _bump_revision("commit_status")
                s3_post_res: dict = dict(res_commit.get("stage3_grading") or {}) if isinstance(res_commit.get("stage3_grading"), dict) else {}
                if not s3_post_res and res_commit.get("skus"):
                    try:
                        from Core.global_scan_queue import enqueue_committed_skus_for_stage3

                        s3_post_res = enqueue_committed_skus_for_stage3(
                            skus=res_commit.get("skus") or [],
                            batch_name="Committed_Inventory",
                        )
                    except Exception:
                        s3_post_res = {}
                _log_ui_action_to_file(
                    "Batch",
                    f"Committed {res_commit.get('committed_batches', len(valid_names))} batch(es)",
                    f"cards={res_commit.get('committed_cards', 0)} | parked={res_commit.get('parked_cards', 0)} | remaining_parked={res_commit.get('remaining_parked', 0)} | phase2_detached={res_commit.get('phase2_detached', False)}",
                )
                self._send_json({
                    "success": True,
                    "asyncJob": False,
                    "batchNames": res_commit.get("batch_names") or valid_names,
                    "committed_batches": int(res_commit.get("committed_batches") or 0),
                    "committed_cards": int(res_commit.get("committed_cards") or 0),
                    "parked_cards": int(res_commit.get("parked_cards") or 0),
                    "parked_skus": res_commit.get("parked_skus") or [],
                    "remaining_parked": int(res_commit.get("remaining_parked") or 0),
                    "skipped_duplicate_skus": int(res_commit.get("skipped_duplicate_skus") or 0),
                    "moved_images": int(res_commit.get("moved_images") or 0),
                    "skus": res_commit.get("skus") or [],
                    "stage3_grading": s3_post_res,
                    "phase2_detached": bool(res_commit.get("phase2_detached", False)),
                    "phase2_pid": int(res_commit.get("phase2_pid") or 0),
                    "phase2_manifest": str(res_commit.get("phase2_manifest") or ""),
                    "archived": bool(res_commit.get("archived", False)),
                    "archive_paths": res_commit.get("archive_paths") or {},
                    "archive_warning": str(res_commit.get("archive_warning") or ""),
                    "batches": _discover_uncommitted_batches(),
                })
            except Exception as e:
                import traceback
                traceback.print_exc()
                _log_ui_action_to_file("Batch", "Commit Dispatch Error", str(e))
                self._send_json({"success": False, "error": f"Commit dispatch failed: {e}"}, status=500)
            return

        if route == "/api/batches/park-cards" and isinstance(payload, dict):
            from Core.review_api_helpers import park_batch_cards

            try:
                bn_p = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
                raw_skus = payload.get("skus")
                if not isinstance(raw_skus, list):
                    single_sku = str(payload.get("sku") or "").strip()
                    raw_skus = [single_sku] if single_sku else []
                park_all_unk = bool(
                    payload.get("park_all_unknowns")
                    if "park_all_unknowns" in payload
                    else payload.get("parkAllUnknowns", False)
                )
                park_all_unconf = bool(
                    payload.get("park_all_unconfirmed")
                    if "park_all_unconfirmed" in payload
                    else payload.get("parkAllUnconfirmed", False)
                )
                note_p = str(payload.get("note") or "").strip()
                apply_stack_raw = (
                    payload.get("apply_to_stack")
                    if "apply_to_stack" in payload
                    else payload.get("applyToStack")
                )
                apply_stack_val = None if apply_stack_raw is None else bool(apply_stack_raw)

                with _track_inline_task("batch_park_cards", f"Parking Cards ({bn_p or 'Batch'})", icon="🅿️"):
                    st_park, res_park = park_batch_cards(
                        BATCHES_DIR,
                        bn_p,
                        skus=[str(s).strip() for s in raw_skus if str(s or "").strip()],
                        park_all_unknowns=park_all_unk,
                        park_all_unconfirmed=park_all_unconf,
                        note=note_p,
                        apply_to_stack=apply_stack_val,
                    )

                if st_park == 200 and res_park.get("success"):
                    _bump_revision("batches")
                    _log_ui_action_to_file(
                        "Batch",
                        f"Parked {res_park.get('parked_count', 0)} card(s) from {bn_p}",
                        f"SKUs: {', '.join(res_park.get('parked_skus') or [])[:200]} | note={note_p[:80]}",
                    )
                    view_batch = str(payload.get("activeBatchName") or bn_p)
                    if res_park.get("source_batch_removed"):
                        view_batch = ""
                    out_park = {
                        **res_park,
                        "batches": _discover_uncommitted_batches(include_cards_for=view_batch),
                    }
                    self._send_json(out_park, status=200, no_cache=True)
                else:
                    self._send_json(res_park, status=st_park, no_cache=True)
            except Exception as e:
                self._send_json({"ok": False, "success": False, "error": f"Park cards failed: {e}"}, status=500)
            return

        if route == "/api/batches/unpark" and isinstance(payload, dict):
            from Core.review_api_helpers import PARKED_UNKNOWNS_BATCH_NAME, unpark_batch_cards

            try:
                bn_u = str(payload.get("batch_name") or payload.get("batchName") or PARKED_UNKNOWNS_BATCH_NAME).strip() or PARKED_UNKNOWNS_BATCH_NAME
                raw_skus = payload.get("skus")
                if not isinstance(raw_skus, list):
                    single_sku = str(payload.get("sku") or "").strip()
                    raw_skus = [single_sku] if single_sku else []
                skus_u = [str(s).strip() for s in raw_skus if str(s or "").strip()]

                st_unp, res_unp = unpark_batch_cards(BATCHES_DIR, bn_u, skus_u)
                if st_unp == 200 and res_unp.get("success"):
                    _bump_revision("batches")
                    _log_ui_action_to_file(
                        "Batch",
                        f"Unparked {res_unp.get('unparked_count', 0)} card(s) in {bn_u}",
                        f"SKUs: {', '.join(res_unp.get('unparked_skus') or [])[:200]}",
                    )
                    out_unp = {
                        **res_unp,
                        "batches": _discover_uncommitted_batches(include_cards_for=bn_u),
                    }
                    self._send_json(out_unp, status=200, no_cache=True)
                else:
                    self._send_json(res_unp, status=st_unp, no_cache=True)
            except Exception as e:
                self._send_json({"ok": False, "success": False, "error": f"Unpark cards failed: {e}"}, status=500)
            return

        if route == "/api/batches/delete-cards" and isinstance(payload, dict):
            from Core.database import remove_cards_from_batch
            try:
                with _track_inline_task("batch_delete_cards", "Removing Batch Card(s)", icon="🗑️"):
                    delete_files = bool(payload.get("deleteFiles", True))
                    grouped: dict[str, list[str]] = {}
                    if isinstance(payload.get("items"), list) and payload["items"]:
                        for it in payload["items"]:
                            if not isinstance(it, dict):
                                continue
                            bn = str(it.get("batchName") or "").strip()
                            sk = str(it.get("sku") or "").strip()
                            if bn and sk:
                                grouped.setdefault(bn, []).append(sk)
                    else:
                        bn = str(payload.get("batchName") or "").strip()
                        sks = payload.get("skus") if isinstance(payload.get("skus"), list) else [payload.get("sku")]
                        clean_sks = [str(s).strip() for s in sks if str(s or "").strip()]
                        if bn and clean_sks:
                            grouped[bn] = clean_sks

                    if not grouped:
                        self._send_json({"success": False, "error": "No batch card SKU(s) provided to delete."}, status=400)
                        return

                    total_removed = 0
                    removed_skus_all: list[str] = []
                    last_cards = None
                    for bn, sk_list in grouped.items():
                        res_del = remove_cards_from_batch(BATCHES_DIR / bn, sk_list, delete_files=delete_files)
                        if res_del.get("success"):
                            removed_skus_bn = res_del.get("removedSkus") or sk_list
                            try:
                                from Core.global_scan_queue import tombstone_deleted_skus
                                tombstone_deleted_skus(bn, removed_skus_bn, out_dir=BATCHES_DIR / bn)
                            except Exception:
                                pass
                            total_removed += int(res_del.get("removedCount", 0))
                            removed_skus_all.extend(res_del.get("removedSkus") or [])
                            last_cards = res_del.get("cards")
                            _log_ui_action_to_file("Batch", f"Removed {res_del.get('removedCount', 0)} card(s) from {bn}", f"SKUs: {', '.join(res_del.get('removedSkus') or [])[:200]}")

                    _bump_revision("batches")
                    view_batch = str(payload.get("activeBatchName") or (next(iter(grouped.keys())) if len(grouped) == 1 else "__ALL__"))
                    self._send_json({
                        "success": True,
                        "removedCount": total_removed,
                        "removedSkus": removed_skus_all,
                        "cards": last_cards,
                        "batches": _discover_uncommitted_batches(include_cards_for=view_batch),
                    })
            except Exception as e:
                self._send_json({"success": False, "error": f"Delete card failed: {e}"}, status=500)
            return

        if route == "/api/incoming-scans/refresh":
            scans = _discover_incoming_scans(force_refresh=True)
            self._send_json({"success": True, "incomingScans": scans, "count": len(scans)}, no_cache=True)
            return

        if route == "/api/batches/clear" and isinstance(payload, dict):
            from Core.config import sanitize_filename_part
            from Core.database import clear_uncommitted_batch
            from Core.scope_staging import clear_scope_staging_caches

            b_name = str(payload.get("batchName") or payload.get("batch_name") or "").strip()
            b_dir = None
            if b_name:
                b_dir = BATCHES_DIR / b_name
                if not b_dir.exists():
                    b_san = sanitize_filename_part(b_name)
                    if b_san and (BATCHES_DIR / b_san).exists():
                        b_dir = BATCHES_DIR / b_san
            with _track_inline_task("batch_clear", f"Clearing Batch ({b_name or 'ALL'})", icon="🧹"):
                res_clr = clear_uncommitted_batch(
                    batch_dir=b_dir,
                    clear_all=bool(payload.get("clearAll", False)),
                    restore_raw_scans_from_archive=True,
                )
            clear_scope_staging_caches()
            _bump_revision("batches")
            _bump_revision("lanes")
            _log_ui_action_to_file("Batch", f"Cleared {b_name or 'ALL'}", f"restored_pdfs={res_clr.get('restored_pdfs', 0)}")
            self._send_json({"success": True, **res_clr, "batches": _discover_uncommitted_batches()})
            return

        if route == "/api/batches/pair-orphans" and isinstance(payload, dict):
            from Core.orphan_matcher import pair_orphan_scans
            b_name = str(payload.get("batch") or payload.get("batchName") or payload.get("batch_name") or "").strip()
            pairs_in = payload.get("pairs")
            front_only_in = payload.get("front_only") if "front_only" in payload else payload.get("frontOnly")
            if not b_name:
                self._send_json({"ok": False, "success": False, "error": "batchName is required."}, status=400)
                return
            if pairs_in is not None and not isinstance(pairs_in, list):
                self._send_json({"ok": False, "success": False, "error": "pairs must be a list of {front, back} objects."}, status=400)
                return
            if front_only_in is not None and not isinstance(front_only_in, list):
                self._send_json({"ok": False, "success": False, "error": "front_only must be a list of filenames."}, status=400)
                return
            try:
                res = pair_orphan_scans(
                    b_name,
                    pairs=pairs_in or [],
                    front_only=front_only_in or [],
                    input_root=INPUT_PATH,
                    batches_root=BATCHES_DIR,
                )
                for item in res.get("remaining_orphans") or []:
                    fname = str(item.get("filename") or "")
                    item["preview_url"] = (
                        f"/api/batches/orphan-image?batch={_url_quote(res['batch_name'], safe='')}"
                        f"&file={_url_quote(fname, safe='')}"
                    )
                _bump_revision("batches")
                _log_ui_action_to_file(
                    "OrphanPairing",
                    f"Paired orphans in {res['batch_name']}",
                    f"paired={len(res.get('paired_units') or [])}, front_only={len(res.get('front_only_units') or [])}, remaining={res.get('remaining_orphan_count', 0)}",
                )
                self._send_json({
                    "ok": True,
                    **res,
                    "incomingScans": _discover_incoming_scans(force_refresh=True),
                    "batches": _discover_uncommitted_batches(include_cards_for=res["batch_name"]),
                })
            except ValueError as exc:
                self._send_json({"ok": False, "success": False, "error": str(exc)}, status=400)
            except FileNotFoundError as exc:
                self._send_json({"ok": False, "success": False, "error": str(exc)}, status=404)
            except FileExistsError as exc:
                self._send_json({"ok": False, "success": False, "error": str(exc)}, status=409)
            except Exception as exc:
                self._send_json({"ok": False, "success": False, "error": str(exc)}, status=500)
            return

        if route == "/api/multifeeds/restore" and isinstance(payload, dict):
            from Core.global_scan_queue import restore_quarantined_multifeeds

            ids_in = payload.get("ids")
            if not isinstance(ids_in, list):
                self._send_json({"ok": False, "error": "ids must be a list of quarantined item IDs."}, status=400)
                return
            try:
                res_rest = restore_quarantined_multifeeds(
                    ids_in,
                    batches_dir=BATCHES_DIR,
                    input_dir=INPUT_PATH,
                    inventory_path=INVENTORY_FILE,
                    start_workers=True,
                )
                _bump_revision("batches")
                _log_ui_action_to_file(
                    "MultifeedQuarantine",
                    f"Restored {res_rest.get('restored_count', 0)} quarantined scan pair(s)",
                    f"targets={res_rest.get('target_batches', [])}",
                )
                self._send_json(
                    {
                        "ok": bool(res_rest.get("ok", True)),
                        "succeeded": int(res_rest.get("succeeded") or res_rest.get("restored_count") or 0),
                        "failed": int(res_rest.get("failed") or 0),
                        "errors": list(res_rest.get("errors") or []),
                        "restored_count": int(res_rest.get("restored_count") or 0),
                        "target_batches": list(res_rest.get("target_batches") or []),
                        "reserved_skus": list(res_rest.get("reserved_skus") or []),
                    }
                )
            except Exception as exc_r:
                self._send_json({"ok": False, "error": str(exc_r)}, status=500)
            return

        if route == "/api/multifeeds/delete" and isinstance(payload, dict):
            from Core.global_scan_queue import delete_quarantined_multifeeds

            ids_in = payload.get("ids")
            if not isinstance(ids_in, list):
                self._send_json({"ok": False, "error": "ids must be a list of quarantined item IDs."}, status=400)
                return
            try:
                res_del = delete_quarantined_multifeeds(
                    ids_in,
                    batches_dir=BATCHES_DIR,
                    archive_dir=ARCHIVE_DIR,
                )
                _bump_revision("batches")
                _log_ui_action_to_file(
                    "MultifeedQuarantine",
                    f"Deleted/archived {res_del.get('deleted_count', 0)} confirmed multifeed(s)",
                    f"ids={len(ids_in)}",
                )
                self._send_json(
                    {
                        "ok": bool(res_del.get("ok", True)),
                        "succeeded": int(res_del.get("succeeded") or res_del.get("deleted_count") or 0),
                        "failed": int(res_del.get("failed") or 0),
                        "errors": list(res_del.get("errors") or []),
                        "deleted_count": int(res_del.get("deleted_count") or 0),
                    }
                )
            except Exception as exc_d:
                self._send_json({"ok": False, "error": str(exc_d)}, status=500)
            return

        if route == "/api/batches/flip-orphan-side" and isinstance(payload, dict):
            from Core.orphan_matcher import flip_orphan_side
            b_name = str(payload.get("batch") or payload.get("batchName") or payload.get("batch_name") or "").strip()
            fname = str(payload.get("filename") or payload.get("file") or "").strip()
            target_side = payload.get("targetSide") if "targetSide" in payload else payload.get("target_side")
            if not b_name or not fname:
                self._send_json({"ok": False, "success": False, "error": "batchName and filename are required."}, status=400)
                return
            try:
                res_flip = flip_orphan_side(
                    b_name,
                    fname,
                    target_side=str(target_side).strip().lower() if target_side else None,
                    input_root=INPUT_PATH,
                    batches_root=BATCHES_DIR,
                )
                for item in res_flip.get("orphans") or []:
                    fn_i = str(item.get("filename") or "")
                    item["preview_url"] = (
                        f"/api/batches/orphan-image?batch={_url_quote(res_flip['batch_name'], safe='')}"
                        f"&file={_url_quote(fn_i, safe='')}"
                    )
                self._send_json({"ok": True, **res_flip})
            except ValueError as exc:
                self._send_json({"ok": False, "success": False, "error": str(exc)}, status=400)
            except FileNotFoundError as exc:
                self._send_json({"ok": False, "success": False, "error": str(exc)}, status=404)
            except Exception as exc:
                self._send_json({"ok": False, "success": False, "error": str(exc)}, status=500)
            return

        if route == "/api/batches/split-flatbed" and isinstance(payload, dict):
            from Core.database import find_unarchived_scan_batches
            from Core.flatbed_splitter import stage_flatbed_pdfs_for_review
            from Core.vision_grader import expand_flatbed_pdfs_in_batch_folder
            target_name = str(payload.get("batchName") or "ALL").strip()
            flip_mode = str(payload.get("flipMode") or "auto").strip()
            immediate = bool(payload.get("immediate", False))
            task_title = f"Splitting Flatbed PDFs ({target_name})" if immediate else f"Staging Flatbed PDFs ({target_name})"
            with _track_inline_task("split_flatbed", task_title, icon="✂️"):
                discovered = find_unarchived_scan_batches()
                if immediate:
                    total_split = 0
                    for b_name, b_path, b_pdfs in discovered:
                        if target_name in ("", "ALL") or b_name == target_name:
                            _, cnt = expand_flatbed_pdfs_in_batch_folder(
                                b_path, pdf_files=b_pdfs, flip_mode=flip_mode, stage_for_review=False
                            )
                            total_split += cnt
                    _log_ui_action_to_file("Scan", "Flatbed Split", f"Created {total_split} individual card PDF(s) for {target_name}")
                    self._send_json({"success": True, "createdCount": total_split, "incomingScans": _discover_incoming_scans()})
                    return
                staged_all = []
                for b_name, b_path, b_pdfs in discovered:
                    if target_name in ("", "ALL") or b_name == target_name:
                        staged_all.extend(
                            stage_flatbed_pdfs_for_review(b_path, pdf_files=b_pdfs, flip_mode=flip_mode)
                        )
                _log_ui_action_to_file("Scan", "Flatbed Stage", f"Staged {len(staged_all)} multi-card page pair(s) for review ({target_name})")
                self._send_json({
                    "success": True,
                    "status": "PENDING_REVIEW",
                    "stagedItems": staged_all,
                    "pendingCount": len(staged_all),
                    "incomingScans": _discover_incoming_scans(),
                })
                return

        if route == "/api/splitter/commit" and isinstance(payload, dict):
            from Core.flatbed_splitter import commit_staged_splitter_review, list_pending_splitter_reviews
            stage_id = str(payload.get("stageId") or payload.get("stage_id") or "").strip()
            front_boxes = payload.get("front_boxes") if isinstance(payload.get("front_boxes"), list) else (payload.get("frontBoxes") or [])
            back_boxes = payload.get("back_boxes") if isinstance(payload.get("back_boxes"), list) else (payload.get("backBoxes") or [])
            if not stage_id:
                self._send_json({"success": False, "error": "Missing stageId."}, status=400)
                return
            try:
                with _track_inline_task("splitter_commit", f"Committing Flatbed Split ({stage_id})", icon="✂️"):
                    res = commit_staged_splitter_review(
                        stage_id=stage_id,
                        front_boxes=list(front_boxes),
                        back_boxes=list(back_boxes),
                    )
            except FileNotFoundError as exc:
                self._send_json({"success": False, "error": str(exc)}, status=404)
                return
            except ValueError as exc:
                self._send_json({"success": False, "error": str(exc)}, status=400)
                return
            _log_ui_action_to_file("Scan", "Splitter Commit", f"Committed {stage_id}: {res.get('createdCount', 0)} file(s)")
            self._send_json({
                **res,
                "pending": list_pending_splitter_reviews(),
            })
            return

        if route == "/api/config/tracked-sets" and isinstance(payload, (list, dict)):
            from Core.scraper_engine import TrackedSetsBulkShrinkError, load_tracked_sets_meta

            if isinstance(payload, list):
                items_in = payload
                allow_shrink_flag = False
                deleted_urls_in: list[str] = []
            else:
                raw_items = payload.get("items")
                if raw_items is None:
                    raw_items = payload.get("trackedSets")
                items_in = raw_items if isinstance(raw_items, list) else []
                allow_shrink_flag = bool(payload.get("allow_shrink") or payload.get("allowShrink") or False)
                raw_del = payload.get("deleted_urls") or payload.get("deletedUrls") or []
                deleted_urls_in = list(raw_del) if isinstance(raw_del, list) else []
                if raw_items is None and not deleted_urls_in:
                    self._send_json({"success": False, "error": "Expected list or {items: [...], allow_shrink, deleted_urls}."}, status=400)
                    return

            try:
                save_res = _save_tracked_sets_list(
                    items_in,
                    allow_shrink=allow_shrink_flag,
                    deleted_urls=deleted_urls_in,
                )
            except TrackedSetsBulkShrinkError as exc:
                self._send_json(
                    {
                        "success": False,
                        "code": "BULK_SHRINK_BLOCKED",
                        "error": str(exc),
                        "existingCount": exc.existing_count,
                        "proposedCount": exc.proposed_count,
                    },
                    status=409,
                )
                return
            except ValueError as exc:
                ex_cnt = len(load_tracked_sets_meta(prioritize=False))
                self._send_json(
                    {
                        "success": False,
                        "code": "BULK_SHRINK_BLOCKED",
                        "error": str(exc),
                        "existingCount": ex_cnt,
                        "proposedCount": len(items_in),
                    },
                    status=409,
                )
                return

            self._send_json({
                "success": True,
                "trackedSets": _load_tracked_sets_list(),
                "removedDuplicates": save_res.get("removed_duplicates", 0),
                "skippedDuplicates": save_res.get("skipped_duplicates", 0),
                "message": save_res.get("message", ""),
            })
            return

        if route == "/api/tracked-sets/recover":
            from Core.scraper_engine import recover_tracked_sets_from_checkpoints
            rec_res = recover_tracked_sets_from_checkpoints()
            with _MEM_CACHE_LOCK:
                _DIR_MEM_CACHE["mtime"] = -1.0
            self._send_json({
                "success": True,
                "recoveredCount": rec_res.get("recovered_count", 0),
                "existingCount": rec_res.get("existing_count", 0),
                "totalCount": rec_res.get("total_count", 0),
                "unresolved": rec_res.get("unresolved", []),
                "message": rec_res.get("message", ""),
                "trackedSets": _load_tracked_sets_list(),
            })
            return

        if route == "/api/config/set-cart":
            if isinstance(payload, dict) and payload.get("action") == "commit":
                from Core.scraper_engine import commit_set_cart_to_tracked, save_set_cart
                if isinstance(payload.get("cart"), list):
                    save_set_cart(payload["cart"])
                res = commit_set_cart_to_tracked()
                with _MEM_CACHE_LOCK:
                    _DIR_MEM_CACHE["mtime"] = -1.0
                self._send_json({
                    "success": True,
                    "committedCount": res.get("committed_count", 0),
                    "skippedDuplicates": res.get("skipped_duplicates", 0),
                    "skippedItems": res.get("skipped_items", []),
                    "message": res.get("message", ""),
                    "trackedSets": _load_tracked_sets_list(),
                })
                return
            elif isinstance(payload, list):
                from Core.scraper_engine import load_tracked_sets_meta, save_set_cart
                from Core.tcdb_directory import filter_new_tracked_sets

                valid_cart = [x for x in payload if isinstance(x, dict)]
                trk_meta = load_tracked_sets_meta(prioritize=False)
                accepted_cart, skipped_dups, filter_msg = filter_new_tracked_sets(trk_meta, valid_cart)
                saved_cart = save_set_cart(accepted_cart)
                with _MEM_CACHE_LOCK:
                    _DIR_MEM_CACHE["mtime"] = -1.0
                self._send_json({
                    "success": True,
                    "cart": saved_cart,
                    "skippedDuplicates": len(skipped_dups),
                    "skippedItems": skipped_dups,
                    "message": filter_msg if skipped_dups else f"Staged {len(saved_cart)} set(s) in cart.",
                })
                return
            self._send_json({"success": False, "error": "Expected cart array or {action: 'commit'}."}, status=400)
            return

        if route in ("/api/jobs/start", "/api/jobs/start-batch-fanout") and isinstance(payload, dict):
            import cli
            job_type_str = "scan_ingest" if route == "/api/jobs/start-batch-fanout" else str(payload.get("jobType") or "tcdb_scrape")
            job_payload = dict(payload.get("payload") or {"estimated_total": 10})
            if "card_size" in payload and "card_size" not in job_payload:
                job_payload["card_size"] = payload.get("card_size")
            if "card_size" in job_payload:
                _cs_norm = str(job_payload.get("card_size") or "auto").strip().lower()
                job_payload["card_size"] = _cs_norm if _cs_norm in ("auto", "standard", "mini", "oversized", "graded") else "auto"
            if "apply_uniform_crop" in payload and "apply_uniform_crop" not in job_payload:
                job_payload["apply_uniform_crop"] = bool(payload.get("apply_uniform_crop"))
            elif "applyUniformCrop" in payload and "apply_uniform_crop" not in job_payload:
                job_payload["apply_uniform_crop"] = bool(payload.get("applyUniformCrop"))
            elif "applyUniformCrop" in job_payload and "apply_uniform_crop" not in job_payload:
                job_payload["apply_uniform_crop"] = bool(job_payload.get("applyUniformCrop"))
            if job_type_str == "scan_ingest" and "apply_uniform_crop" not in job_payload:
                from Core.config import RUNTIME_CONFIG as _rc
                job_payload["apply_uniform_crop"] = bool(_rc.get("batch_apply_uniform_crop", True))
            for _val_flag in ("unvalued_only", "force_refresh", "set_filter", "stale_days"):
                if _val_flag in payload and _val_flag not in job_payload:
                    job_payload[_val_flag] = payload.get(_val_flag)
            _forward_scope_and_fast_id_fields(payload, job_payload)

            want_fanout = (
                route == "/api/jobs/start-batch-fanout"
                or (
                    job_type_str == "scan_ingest"
                    and bool(
                        payload.get("fan_out_all_batches")
                        or payload.get("fanOutAllBatches")
                        or job_payload.get("fan_out_all_batches")
                        or job_payload.get("fanOutAllBatches")
                    )
                )
            )
            if want_fanout:
                res_job = cli.start_batch_scan_fanout(
                    payload=job_payload,
                    title_prefix="Batch Scan Processing",
                )
            else:
                res_job = cli.start_or_queue_background_job(
                    job_type=job_type_str,
                    title=str(payload.get("title") or "Background Job"),
                    payload=job_payload,
                    lane=payload.get("lane") or None,
                    execution_mode=str(payload.get("executionMode") or "queue"),
                )
                if _send_duplicate_job_409(self, res_job, job_type_str):
                    return
            lanes_payload = _fast_lanes_payload_after_dispatch(res_job)
            _log_worker_event_safe(
                "job_dispatched",
                lane=str(res_job.get("lane") or payload.get("lane") or ""),
                job_type=job_type_str,
                pid=res_job.get("pid"),
                details={"fanout": want_fanout, "title": payload.get("title")},
            )
            self._send_json({
                "success": True,
                **res_job,
                "lanes": lanes_payload,
            })
            return

        if route == "/api/scraper/plan-preview" and isinstance(payload, dict):
            from Core.scraper_engine import build_scraper_execution_plan
            res = build_scraper_execution_plan(
                target_queue=payload.get("target_queue") or None,
                mode_key=str(payload.get("mode") or "checklist_only"),
                force_refresh=bool(payload.get("force_refresh", False)),
                all_modes=True,
            )
            self._send_json({
                "success": True,
                "plan": res["plan"],
                "plans_by_mode": res["plans_by_mode"],
            })
            return

        if route == "/api/cf/skip" and isinstance(payload, dict):
            from Core.cf_clearance_manager import skip_cf_domain

            dom_arg = str(payload.get("domain") or "").strip()
            try:
                cd_arg = int(payload.get("cooldown_seconds") if payload.get("cooldown_seconds") is not None else 3600)
            except (TypeError, ValueError):
                cd_arg = 3600
            self._send_json(skip_cf_domain(domain=dom_arg, cooldown_seconds=cd_arg), no_cache=True)
            return

        if route == "/api/activity/ping" and isinstance(payload, dict):
            from Core.idle_governor import record_activity as ig_record_activity
            from Core.maintenance_scheduler import record_user_activity

            src_p = str(payload.get("source") or "ui").strip()
            rt_p = str(payload.get("route") or "").strip()
            now_ep = time.time()
            record_user_activity(rt_p or src_p, source=src_p, now_epoch=now_ep)
            ig_record_activity(source=src_p, route=rt_p, now_epoch=now_ep)
            self._send_json({
                "ok": True,
                "success": True,
                "recorded": True,
                "last_user_activity_at": round(now_ep, 3),
            }, no_cache=True)
            return

        if route == "/api/idle-governor/run-now" and isinstance(payload, dict):
            from Core.idle_governor import request_manual_run_now

            tid_arg = str(payload.get("task_id") or "").strip()
            self._send_json(request_manual_run_now(task_id=tid_arg), no_cache=True)
            return

        if route == "/api/notifications" and isinstance(payload, dict):
            from datetime import datetime
            from Core.config import NOTIFICATIONS_CSV_COLUMNS
            notif_csv = _live_notifications_csv()
            notif_cols = list(NOTIFICATIONS_CSV_COLUMNS)
            for _extra_c in ("Toast_Only", "Inbox", "Unread_Badge"):
                if _extra_c not in notif_cols:
                    notif_cols.append(_extra_c)
            existing = _read_csv_records(notif_csv, max_rows=10000)
            new_id = str(payload.get("Notification_ID") or f"NTF-{int(time.time() * 1000)}")
            sev_val = str(payload.get("Severity") or "info").strip()
            sev_low = sev_val.lower()
            imp_low = str(payload.get("importance") or payload.get("Importance") or "").strip().lower()
            high_imp_flag = _parse_safe_bool(payload.get("high_importance") if "high_importance" in payload else payload.get("highImportance"), default=False)
            unread_badge_bool = (
                sev_low in ("error", "warning", "high", "urgent")
                or imp_low in ("high", "urgent")
                or high_imp_flag
            )
            raw_toast_only = payload.get("toast_only")
            if raw_toast_only is None:
                raw_toast_only = payload.get("toastOnly")
            if raw_toast_only is None:
                raw_toast_only = payload.get("Toast_Only")
            if isinstance(raw_toast_only, str):
                toast_only_flag = raw_toast_only.strip().lower() == "true"
            elif raw_toast_only is not None:
                toast_only_flag = bool(raw_toast_only)
            else:
                raw_inbox = payload.get("inbox")
                if raw_inbox is None:
                    raw_inbox = payload.get("Inbox")
                if isinstance(raw_inbox, str):
                    toast_only_flag = raw_inbox.strip().lower() == "false"
                elif raw_inbox is not None:
                    toast_only_flag = not bool(raw_inbox)
                else:
                    toast_only_flag = False
            # Errors and warnings always route to the inbox/bell regardless of toast_only
            if sev_low in ("error", "warning", "high", "urgent"):
                toast_only_flag = False
            inbox_flag = not toast_only_flag
            rec = {
                "Notification_ID": new_id,
                "Timestamp": str(payload.get("Timestamp") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                "Category": str(payload.get("Category") or "System"),
                "Title": str(payload.get("Title") or "Notification"),
                "Message": str(payload.get("Message") or ""),
                "Severity": sev_val,
                "Cleared": "False",
                "Toast_Only": "True" if toast_only_flag else "False",
                "Inbox": "True" if inbox_flag else "False",
                "Unread_Badge": "True" if unread_badge_bool else "False",
            }
            existing.append(rec)
            _write_csv_records(notif_csv, existing, explicit_cols=notif_cols)
            _log_ui_action_to_file(rec["Category"], rec["Title"], rec["Message"])
            resp_rec = {**rec, "unread_badge": unread_badge_bool}
            self._send_json({"success": True, "notification": resp_rec, "unread_badge": unread_badge_bool})
            return

        if route == "/api/notifications/clear" and isinstance(payload, dict):
            from Core.config import NOTIFICATIONS_CSV_COLUMNS
            notif_csv = _live_notifications_csv()
            notif_cols = list(NOTIFICATIONS_CSV_COLUMNS)
            for _extra_c in ("Toast_Only", "Inbox", "Unread_Badge"):
                if _extra_c not in notif_cols:
                    notif_cols.append(_extra_c)
            existing = _read_csv_records(notif_csv, max_rows=10000)
            clear_all = _parse_safe_bool(payload.get("clearAll"), default=False)
            target_id = str(payload.get("notificationId") or "").strip()
            cleared_cnt = 0
            for r in existing:
                if clear_all or (target_id and r.get("Notification_ID") == target_id):
                    if str(r.get("Cleared", "False")).lower() != "true":
                        r["Cleared"] = "True"
                        cleared_cnt += 1
            _write_csv_records(notif_csv, existing, explicit_cols=notif_cols)
            visible_history = [n for n in existing if str(n.get("Cleared", "False")).lower() != "true"]
            visible_history.reverse()
            inbox_notifs = [
                n for n in visible_history
                if str(n.get("Toast_Only", "False")).lower() != "true"
                and str(n.get("Inbox", "True")).lower() != "false"
            ]
            self._send_json({
                "success": True,
                "clearedCount": cleared_cnt,
                "notifications": inbox_notifs,
                "history": visible_history,
            })
            return

        if route == "/api/sold-cards" and isinstance(payload, dict):
            from datetime import datetime
            from Core.config import SOLD_CARDS_CSV_COLUMNS
            sold_csv = _live_sold_cards_csv()
            existing = _read_csv_records(sold_csv, max_rows=20000)
            sale_price = _parse_safe_float(payload.get("Sale_Price"), 0.0)
            ship_col = _parse_safe_float(payload.get("Shipping_Collected"), 0.0)
            fees = _parse_safe_float(payload.get("Marketplace_Fees"), 0.0)
            ship_cost = _parse_safe_float(payload.get("Shipping_Cost"), 0.0)
            seller_paid_ship = _parse_safe_bool(payload.get("Seller_Paid_Shipping"), default=False)
            cost_basis = _parse_safe_float(payload.get("Cost_Basis"), 0.0)
            effective_ship_deduction = ship_cost if seller_paid_ship else 0.0
            net_profit = round((sale_price + ship_col) - (fees + effective_ship_deduction + cost_basis), 2)
            from Core.label_engine import extract_sku_from_scan

            sku_val = extract_sku_from_scan(payload.get("SKU") or "")

            max_sale_num = 0
            for ex_r in existing:
                m_sid = re.search(r"(\d+)$", str(ex_r.get("Sale_ID") or "").strip())
                if m_sid:
                    max_sale_num = max(max_sale_num, int(m_sid.group(1)))

            new_rec = {
                "Sale_ID": str(payload.get("Sale_ID") or f"SALE-{max_sale_num + 1:05d}"),
                "Sale_Date": str(payload.get("Sale_Date") or datetime.now().strftime("%Y-%m-%d")),
                "SKU": sku_val,
                "Set": str(payload.get("Set") or "").strip(),
                "Subset": str(payload.get("Subset") or "Base").strip(),
                "Card_Number": str(payload.get("Card_Number") or "").strip().lstrip("#"),
                "Player": str(payload.get("Player") or "").strip(),
                "Platform": str(payload.get("Platform") or "eBay").strip(),
                "Sale_Price": f"{sale_price:.2f}",
                "Shipping_Collected": f"{ship_col:.2f}",
                "Marketplace_Fees": f"{fees:.2f}",
                "Shipping_Cost": f"{ship_cost:.2f}",
                "Seller_Paid_Shipping": "True" if seller_paid_ship else "False",
                "Cost_Basis": f"{cost_basis:.2f}",
                "Net_Profit": f"{net_profit:.2f}",
                "Notes": str(payload.get("Notes") or "").strip(),
            }
            existing.append(new_rec)
            _write_csv_records(sold_csv, existing, explicit_cols=SOLD_CARDS_CSV_COLUMNS)

            if sku_val and _parse_safe_bool(payload.get("markInventorySold"), default=True):
                try:
                    from Core.database import update_inventory_df_atomic

                    def _mark_sold(inv_df_cur):
                        if not inv_df_cur.empty and sku_val in set(inv_df_cur["SKU"].astype(str).str.strip()):
                            inv_df_cur.loc[inv_df_cur["SKU"].astype(str).str.strip() == sku_val, "Status"] = "Sold"
                        return inv_df_cur

                    update_inventory_df_atomic(_mark_sold)
                except Exception:
                    pass

            existing.reverse()
            self._send_json({"success": True, "sale": new_rec, "rows": existing})
            return

        if route == "/api/sold-cards/delete" and isinstance(payload, dict):
            from Core.config import SOLD_CARDS_CSV_COLUMNS
            sold_csv = _live_sold_cards_csv()
            target_sale_id = str(payload.get("Sale_ID") or payload.get("saleId") or "").strip()
            revert_inv = _parse_safe_bool(payload.get("revertInventoryStatus"), default=True)
            existing = _read_csv_records(sold_csv, max_rows=20000)
            removed_rec = next((r for r in existing if str(r.get("Sale_ID") or "").strip() == target_sale_id), None)
            kept = [r for r in existing if str(r.get("Sale_ID") or "").strip() != target_sale_id]
            _write_csv_records(sold_csv, kept, explicit_cols=SOLD_CARDS_CSV_COLUMNS)

            if removed_rec and revert_inv:
                sku_rev = str(removed_rec.get("SKU") or "").strip()
                if sku_rev:
                    try:
                        from Core.database import update_inventory_df_atomic

                        def _revert_stock(inv_df_cur):
                            if not inv_df_cur.empty and sku_rev in set(inv_df_cur["SKU"].astype(str).str.strip()):
                                inv_df_cur.loc[inv_df_cur["SKU"].astype(str).str.strip() == sku_rev, "Status"] = "In Stock"
                            return inv_df_cur

                        update_inventory_df_atomic(_revert_stock)
                    except Exception:
                        pass

            kept.reverse()
            self._send_json({"success": True, "deletedSaleId": target_sale_id, "rows": kept})
            return

        if route == "/api/labels/generate" and isinstance(payload, dict):
            from Core.database import load_inventory_df
            from Core.label_engine import (
                _resolve_live_labels_output_dir,
                generate_alignment_test_pdf,
                generate_labels_pdf,
                render_label_pdf_page_to_png_bytes,
            )
            tpl_key = str(payload.get("templateKey") or "R037L")
            custom_spec = payload.get("customSpec") if isinstance(payload.get("customSpec"), dict) else None
            out_fmt = str(payload.get("outputFormat") or payload.get("format") or "pdf").strip().lower()
            x_off = _parse_safe_float(payload.get("xOffsetMm"), 0.0)
            y_off = _parse_safe_float(payload.get("yOffsetMm"), 0.0)
            s_row = max(1, _parse_safe_int(payload.get("startRow"), 1))
            s_col = max(1, _parse_safe_int(payload.get("startCol"), 1))
            used_cells = [tuple(c) for c in (payload.get("usedCellsPage1") or [])]
            mode = str(payload.get("mode") or "production")
            live_lbl_dir = _resolve_live_labels_output_dir()
            live_lbl_dir.mkdir(parents=True, exist_ok=True)

            def _maybe_attach_png(pdf_file: Path) -> dict:
                if out_fmt != "png" or not pdf_file.exists():
                    return {}
                png_bytes = render_label_pdf_page_to_png_bytes(pdf_file, page_index=0, dpi=max(72, _parse_safe_int(payload.get("dpi"), 203)))
                png_path = pdf_file.with_suffix(".png")
                atomic_write_bytes(png_path, lambda tp: tp.write_bytes(png_bytes))
                return {"pngName": png_path.name, "pngUrl": f"/static/labels/{png_path.name}"}

            if mode == "alignment":
                pdf_p = generate_alignment_test_pdf(
                    template_key=tpl_key,
                    custom_spec=custom_spec,
                    x_offset_mm=x_off,
                    y_offset_mm=y_off,
                    used_cells_page1=used_cells,
                    start_row=s_row,
                    start_col=s_col,
                )
                self._send_json({"success": True, "pdfName": pdf_p.name, "pdfUrl": f"/static/labels/{pdf_p.name}", **_maybe_attach_png(pdf_p)})
                return

            import pandas as pd
            if mode == "sample":
                sample_card = dict(payload.get("sampleCard") or {
                    "SKU": "1000001", "Set": "2026 Topps Baseball", "Card Number": "1",
                    "Player": "Aaron Judge", "Team": "New York Yankees", "Subset": "Gold Foil", "Print Run": "50",
                })
                res_lbl = generate_labels_pdf(
                    pd.DataFrame([sample_card]),
                    template_key=tpl_key,
                    custom_spec=custom_spec,
                    start_row=s_row,
                    start_col=s_col,
                    used_cells_page1=used_cells,
                    x_offset_mm=x_off,
                    y_offset_mm=y_off,
                    draw_cell_outlines=True,
                )
                pdf_p = Path(res_lbl["output_pdf_path"])
                self._send_json({"success": True, "pdfName": pdf_p.name, "pdfUrl": f"/static/labels/{pdf_p.name}", **_maybe_attach_png(pdf_p), "cardsPrinted": 1, "pagesRendered": 1, "printedSkus": []})
                return

            from Core.database import load_inventory_df, set_inventory_print_label
            from Core.graded_cards import is_card_graded
            from Core.label_engine import extract_sku_from_scan, resolve_template_spec
            inv_df = load_inventory_df()
            reprint_mode = str(payload.get("reprintMode") or "unprinted_only")
            source_batch = str(payload.get("sourceBatch") or "").strip()
            exact_skus = [extract_sku_from_scan(s) for s in (payload.get("exactSkus") or []) if extract_sku_from_scan(s)]
            reprint_skus = _expand_sku_tokens(payload.get("reprintSkus") or payload.get("skus") or [])
            include_graded = bool(payload.get("includeGraded") or payload.get("include_graded") or False)
            auto_mark_printed = (
                bool(payload.get("markPrinted", True))
                and (payload.get("mark_printed") is not False)
            )

            skipped_graded_count = 0
            if exact_skus and not inv_df.empty:
                inv_by_sku = inv_df.drop_duplicates(subset=["SKU"], keep="first").set_index("SKU")
                ordered_hits = [s for s in exact_skus if s in inv_by_sku.index]
                target_df = inv_by_sku.loc[ordered_hits].reset_index() if ordered_hits else inv_df.iloc[0:0].copy()
            else:
                scoped_inv = inv_df.copy()
                if source_batch and source_batch != "All Intake Batches" and "Source_Batch" in scoped_inv.columns:
                    scoped_inv = scoped_inv[scoped_inv["Source_Batch"].astype(str).str.strip() == source_batch].copy()

                if "Print Label" in scoped_inv.columns:
                    pl_yes_mask = scoped_inv["Print Label"].astype(str).str.strip().str.lower() == "yes"
                elif "Label_Printed" in scoped_inv.columns:
                    pl_yes_mask = scoped_inv["Label_Printed"].astype(str).str.strip().str.lower() != "true"
                else:
                    pl_yes_mask = pd.Series([True] * len(scoped_inv), index=scoped_inv.index, dtype=bool)

                if include_graded and not scoped_inv.empty:
                    graded_mask_scoped = scoped_inv.apply(lambda rs: is_card_graded(rs.to_dict()), axis=1)
                    unprinted_df = scoped_inv[pl_yes_mask | graded_mask_scoped].copy()
                else:
                    unprinted_df = scoped_inv[pl_yes_mask].copy()

                reprint_match_set = set(reprint_skus)
                for _rs in reprint_skus:
                    if _rs.isdigit():
                        reprint_match_set.add(_rs.zfill(7))
                        reprint_match_set.add(str(int(_rs)))
                if reprint_mode == "intake_batch_all":
                    target_df = scoped_inv.copy()
                elif reprint_mode == "reprint_only" and reprint_skus:
                    target_df = inv_df[inv_df["SKU"].isin(reprint_match_set)].copy()
                elif reprint_mode == "append_reprints" and reprint_skus:
                    reprint_df = inv_df[inv_df["SKU"].isin(reprint_match_set)].copy()
                    target_df = pd.concat([unprinted_df, reprint_df], ignore_index=True).drop_duplicates(subset=["SKU"], keep="first")
                elif reprint_skus:
                    target_df = inv_df[inv_df["SKU"].isin(reprint_match_set)].copy()
                else:
                    target_df = unprinted_df

                if not include_graded and reprint_mode == "unprinted_only" and not scoped_inv.empty:
                    skipped_graded_count = int(scoped_inv.apply(lambda rs: is_card_graded(rs.to_dict()), axis=1).sum())

            if not include_graded and not target_df.empty:
                def _should_skip_label_row(r_series) -> bool:
                    rd = r_series.to_dict()
                    if is_card_graded(rd):
                        return True
                    return str(rd.get("Skip_Label") or "").strip().lower() in ("true", "1", "yes")
                skip_mask = target_df.apply(_should_skip_label_row, axis=1)
                extra_skipped = int(skip_mask.sum())
                if extra_skipped > 0:
                    skipped_graded_count = max(skipped_graded_count, extra_skipped)
                    target_df = target_df[~skip_mask].copy()

            if target_df.empty and skipped_graded_count > 0:
                self._send_json({
                    "success": True,
                    "pdfName": "",
                    "pdfUrl": "",
                    "cardsPrinted": 0,
                    "pagesRendered": 0,
                    "printedSkus": [],
                    "skippedGradedCount": skipped_graded_count,
                    "skipped_graded_count": skipped_graded_count,
                    "message": f"{skipped_graded_count} graded card(s) excluded (cert-numbered).",
                })
                return

            used_by_page_raw = payload.get("usedCellsByPage") if isinstance(payload.get("usedCellsByPage"), dict) else {}
            has_multipage_skips = any(int(k) > 1 and len(v or []) > 0 for k, v in used_by_page_raw.items() if str(k).isdigit())

            if not has_multipage_skips:
                p1_skips = [tuple(c) for c in (used_by_page_raw.get("1") or used_cells)]
                res_lbl = generate_labels_pdf(
                    target_df,
                    template_key=tpl_key,
                    custom_spec=custom_spec,
                    start_row=s_row,
                    start_col=s_col,
                    used_cells_page1=p1_skips,
                    x_offset_mm=x_off,
                    y_offset_mm=y_off,
                    draw_cell_outlines=bool(payload.get("drawOutlines", False)),
                )
                pdf_p = Path(res_lbl["output_pdf_path"])
                printed_list = list(res_lbl.get("printed_skus") or [])
                marked_printed_cnt = 0
                if auto_mark_printed and printed_list:
                    try:
                        mark_res = set_inventory_print_label(print_label="No", skus=printed_list)
                        marked_printed_cnt = int(mark_res.get("updated_count") or 0)
                    except Exception:
                        marked_printed_cnt = 0
                self._send_json({
                    "success": True,
                    "pdfName": pdf_p.name,
                    "pdfUrl": f"/static/labels/{pdf_p.name}",
                    **_maybe_attach_png(pdf_p),
                    "cardsPrinted": res_lbl["cards_printed"],
                    "pagesRendered": res_lbl["pages_rendered"],
                    "printedSkus": printed_list,
                    "markedPrintedCount": marked_printed_cnt,
                    "marked_printed_count": marked_printed_cnt,
                    "skippedGradedCount": skipped_graded_count,
                    "skipped_graded_count": skipped_graded_count,
                })
                return

            # Multi-Page Per-Sheet Skip PDF Stitcher (supports unique skipped sticker maps on Page 1, 2, 3...)
            import pymupdf
            geom = resolve_template_spec(tpl_key, custom_spec=custom_spec)
            cells_per_page = int(geom["rows"]) * int(geom["cols"])
            rem_df = target_df.reset_index(drop=True)
            cursor_idx = 0
            page_num = 1
            temp_pdfs: list[Path] = []
            all_printed_skus: list[str] = []
            stitch_uid = uuid.uuid4().hex[:8]

            while cursor_idx < len(rem_df) and page_num <= 60:
                raw_p_skips = used_by_page_raw.get(str(page_num)) or ([] if page_num > 1 else used_cells)
                valid_skips = list({
                    (int(rc[0]), int(rc[1]))
                    for rc in raw_p_skips
                    if len(rc) == 2 and 1 <= int(rc[0]) <= int(geom["rows"]) and 1 <= int(rc[1]) <= int(geom["cols"])
                })
                avail_slots = cells_per_page - len(valid_skips)
                if avail_slots <= 0:
                    page_num += 1
                    continue
                slice_df = rem_df.iloc[cursor_idx : cursor_idx + avail_slots].copy()
                cursor_idx += len(slice_df)
                page_tmp_pdf = live_lbl_dir / f"_tmp_stitch_{stitch_uid}_p{page_num:03d}.pdf"
                r_page = generate_labels_pdf(
                    slice_df,
                    output_pdf_path=page_tmp_pdf,
                    template_key=tpl_key,
                    custom_spec=custom_spec,
                    start_row=1,
                    start_col=1,
                    used_cells_page1=valid_skips,
                    x_offset_mm=x_off,
                    y_offset_mm=y_off,
                    draw_cell_outlines=bool(payload.get("drawOutlines", False)),
                )
                temp_pdfs.append(Path(r_page["output_pdf_path"]))
                all_printed_skus.extend(r_page.get("printed_skus") or [])
                page_num += 1

            ts_lbl = f"{time.strftime('%Y%m%d_%H%M%S')}_{stitch_uid[:4]}"
            merged_pdf_path = live_lbl_dir / f"Tabulas_Labels_{geom['key']}_MultiPage_{ts_lbl}.pdf"
            merged_doc = pymupdf.open()
            for tp in temp_pdfs:
                if tp.exists():
                    src_d = pymupdf.open(str(tp))
                    merged_doc.insert_pdf(src_d)
                    src_d.close()
                    try:
                        tp.unlink()
                    except Exception:
                        pass
            merged_doc.save(str(merged_pdf_path))
            pages_cnt = len(merged_doc)
            merged_doc.close()

            marked_printed_cnt = 0
            if auto_mark_printed and all_printed_skus:
                try:
                    mark_res = set_inventory_print_label(print_label="No", skus=all_printed_skus)
                    marked_printed_cnt = int(mark_res.get("updated_count") or 0)
                except Exception:
                    marked_printed_cnt = 0

            self._send_json({
                "success": True,
                "pdfName": merged_pdf_path.name,
                "pdfUrl": f"/static/labels/{merged_pdf_path.name}",
                **_maybe_attach_png(merged_pdf_path),
                "cardsPrinted": len(all_printed_skus),
                "pagesRendered": pages_cnt,
                "printedSkus": all_printed_skus,
                "markedPrintedCount": marked_printed_cnt,
                "marked_printed_count": marked_printed_cnt,
                "skippedGradedCount": skipped_graded_count,
                "skipped_graded_count": skipped_graded_count,
            })
            return

        if route == "/api/labels/mark-printed" and isinstance(payload, dict):
            from Core.database import load_inventory_df, set_inventory_print_label
            raw_skus = payload.get("skus") or []
            skus = _expand_sku_tokens(raw_skus if isinstance(raw_skus, list) else [raw_skus])
            unmark = bool(payload.get("unmark", False))
            target_pl = "Yes" if unmark else "No"
            printed_val = "False" if unmark else "True"
            marked_cnt = 0
            if skus:
                res_pl = set_inventory_print_label(print_label=target_pl, skus=skus)
                marked_cnt = int(res_pl.get("updated_count") or 0)
            inv_df = load_inventory_df()
            _log_ui_action_to_file("Labels", f"Set Print Label={target_pl} (Label_Printed={printed_val})", f"Updated {marked_cnt} SKU(s)")
            self._send_json({
                "success": True,
                "print_label": target_pl,
                "printLabel": target_pl,
                "markedCount": marked_cnt,
                "rows": inv_df.to_dict(orient="records") if not inv_df.empty else [],
            })
            return

        if route in ("/api/labels/set-print-label", "/api/inventory/print-label") and isinstance(payload, dict):
            from Core.database import load_inventory_df, set_inventory_print_label
            raw_pl = payload.get("print_label") if "print_label" in payload else payload.get("printLabel")
            if raw_pl is None or str(raw_pl).strip() == "":
                self._send_json({"success": False, "error": "Missing required field: print_label ('Yes' or 'No')."}, status=400)
                return
            raw_skus = payload.get("skus")
            if isinstance(raw_skus, list):
                skus_exp = _expand_sku_tokens(raw_skus)
            elif raw_skus is not None and str(raw_skus).strip():
                skus_exp = _expand_sku_tokens([str(raw_skus)])
            else:
                skus_exp = []
            min_sku = payload.get("min_sku") if "min_sku" in payload else (payload.get("minSku") if "minSku" in payload else (payload.get("sku_gte") if "sku_gte" in payload else payload.get("skuGte")))
            max_sku = payload.get("max_sku") if "max_sku" in payload else (payload.get("maxSku") if "maxSku" in payload else (payload.get("sku_lte") if "sku_lte" in payload else payload.get("skuLte")))
            cutoff_sku = payload.get("cutoff_sku") if "cutoff_sku" in payload else payload.get("cutoffSku")
            source_batch = payload.get("source_batch") if "source_batch" in payload else payload.get("sourceBatch")
            try:
                res_bulk = set_inventory_print_label(
                    print_label=str(raw_pl),
                    skus=skus_exp,
                    min_sku=min_sku,
                    max_sku=max_sku,
                    cutoff_sku=cutoff_sku,
                    source_batch=source_batch,
                )
            except ValueError as ve:
                self._send_json({"success": False, "error": str(ve)}, status=400)
                return
            inv_df = load_inventory_df()
            _log_ui_action_to_file(
                "Labels",
                f"Bulk Set Print Label={res_bulk['print_label']}",
                f"Updated {res_bulk['updated_count']} SKU(s)",
            )
            self._send_json({
                "success": True,
                "print_label": res_bulk["print_label"],
                "printLabel": res_bulk["print_label"],
                "updatedCount": res_bulk["updated_count"],
                "updated_count": res_bulk["updated_count"],
                "updatedSkus": res_bulk["updated_skus"],
                "rows": inv_df.to_dict(orient="records") if not inv_df.empty else [],
            })
            return

        if route == "/api/market/action" and isinstance(payload, dict):
            from Core.database import load_inventory_df, save_inventory_df
            from Core.market_engine import (
                purge_mismatched_comps_and_recalculate_inventory,
                refresh_dugout_vault_grading_tiers,
                save_market_alert_settings,
            )
            act = str(payload.get("action") or "")
            if act == "refresh_tiers":
                with _track_inline_task("market_refresh_tiers", "📊 Refresh Grading Tiers", icon="📊", detail="Refreshing Dugout Vault grading tiers..."):
                    tiers = refresh_dugout_vault_grading_tiers()
                self._send_json({"success": True, "tiers": tiers})
                return
            elif act == "purge_comps":
                with _track_inline_task("market_purge_comps", "🧹 Purge Mismatched Comps", icon="🧹", detail="Purging mismatched comps & recalculating inventory..."):
                    inv_df = load_inventory_df()
                    cleaned, rst = purge_mismatched_comps_and_recalculate_inventory(inv_df)
                    save_inventory_df(cleaned)
                self._send_json({"success": True, "resetCount": rst, "rows": cleaned.to_dict(orient="records")})
                return
            elif act == "save_alert_settings":
                saved = save_market_alert_settings(dict(payload.get("settings") or {}))
                _safe_trigger_settings_snapshot("market_alerts")
                self._send_json({"success": True, "settings": saved})
                return
            elif act == "test_alert":
                from Core.market_engine import load_market_alert_settings, send_market_alert_email
                cfg_s = dict(payload.get("settings") or load_market_alert_settings())
                sample = [{
                    "alert_type": "TEST_ALERT",
                    "sku": "1000001",
                    "card_desc": "2026 Topps Baseball #1 Aaron Judge [Base]",
                    "old_action": "LIST RAW ($2.00)",
                    "new_action": "GRADE PSA (+$22.50)",
                    "old_price": "2.00",
                    "new_price": "3.50",
                }]
                ok_em, msg_em = send_market_alert_email(sample, settings=cfg_s)
                self._send_json({"success": ok_em, "message": msg_em})
                return

        if route == "/api/inventory/card-level/update" and isinstance(payload, dict):
            from Core.database import load_inventory_df, save_inventory_df
            from Core.sales_engine import (
                auto_allocate_pc_and_sale_copies,
                build_card_level_inventory_df,
                build_unique_card_key,
                load_card_level_targets,
                save_card_level_targets,
            )

            updates_list = payload.get("updates") if isinstance(payload.get("updates"), list) else [payload]
            inv_df = load_inventory_df()
            targets_map = load_card_level_targets()
            updated_skus_cnt = 0
            reallocate = bool(payload.get("reallocateHoldTags", False))

            upd_by_key = {}
            for u_item in updates_list:
                ck = str(u_item.get("Card_Key") or "").strip()
                if not ck:
                    continue
                upd_by_key[ck] = u_item
                if "Target_Retain_Qty" in u_item and u_item["Target_Retain_Qty"] is not None:
                    try:
                        targets_map[ck] = {"target_retain_qty": max(0, int(float(u_item["Target_Retain_Qty"])))}
                    except Exception:
                        pass

            save_card_level_targets(targets_map)

            if not inv_df.empty and (upd_by_key or reallocate):
                if upd_by_key:
                    for r_idx, row in inv_df.iterrows():
                        if str(row.get("Status") or "").strip().lower() == "sold":
                            continue
                        ck_r = build_unique_card_key(
                            row.get("Set", ""),
                            row.get("Subset", "Base"),
                            row.get("Card Number", ""),
                            row.get("Player", ""),
                        )
                        if ck_r in upd_by_key:
                            u_d = upd_by_key[ck_r]
                            if u_d.get("Unit_Raw_Price") not in (None, ""):
                                raw_u_f = max(0.0, _parse_safe_float(u_d["Unit_Raw_Price"], 0.0))
                                inv_df.at[r_idx, "Raw_Price"] = f"{raw_u_f:.2f}"
                                inv_df.at[r_idx, "Valuation_Source"] = "Manual" if raw_u_f > 0 else "Uncomped"
                            if u_d.get("Unit_Rec_Sale_Price") not in (None, ""):
                                rec_u_f = max(0.0, _parse_safe_float(u_d["Unit_Rec_Sale_Price"], 0.0))
                                inv_df.at[r_idx, "Rec_Sale_Price"] = f"{rec_u_f:.2f}"
                            updated_skus_cnt += 1

                if reallocate:
                    inv_df, _ = auto_allocate_pc_and_sale_copies(inv_df, default_retain_qty=1)
                save_inventory_df(inv_df)

            cl_df = build_card_level_inventory_df(inv_df, default_retain_qty=1)
            _log_ui_action_to_file("Inventory", "Card-Level Price / Retain Update", f"Updated {len(upd_by_key)} unique card(s) across {updated_skus_cnt} physical SKU(s)")
            self._send_json({
                "success": True,
                "updatedCards": len(upd_by_key),
                "updatedSkus": updated_skus_cnt,
                "cardLevelRows": cl_df.to_dict(orient="records") if not cl_df.empty else [],
                "inventoryRows": inv_df.to_dict(orient="records") if not inv_df.empty else [],
            })
            return

        if route == "/api/sales/set-blurb" and isinstance(payload, dict):
            from Core.sales_engine import save_custom_set_blurb
            saved_b = save_custom_set_blurb(
                set_name=str(payload.get("set") or "").strip(),
                blurb_text=str(payload.get("blurb") or "").strip(),
            )
            self._send_json({"success": True, **saved_b})
            return

        if route == "/api/sales/recalculate-strategy":
            from Core.sales_engine import load_expenses_and_pricing_config, recalculate_sales_strategy_from_cache
            try:
                with _track_inline_task("sales_recalc_strategy", "💰 Recalculate Sales Strategy", icon="💰", detail="Recalculating COGS, comps & lot strategy..."):
                    res_rec = recalculate_sales_strategy_from_cache(save_inventory=True, trigger_source="manual")
                upd_df = res_rec.get("inventory_df")
                _log_ui_action_to_file(
                    "Sales Strategy",
                    "Manual Recalculate Sales Strategy",
                    f"Updated {res_rec.get('updated_cards', 0)} cards | Verified=${res_rec.get('total_verified_market_value', 0.0):,.2f} | Lots={res_rec.get('lots_count', 0)}",
                )
                self._send_json({
                    "success": True,
                    "updatedCards": res_rec.get("updated_cards", 0),
                    "summary": res_rec.get("summary", {}),
                    "recommendations": res_rec.get("recommendations", []),
                    "config": load_expenses_and_pricing_config(),
                    "inventoryRows": upd_df.to_dict(orient="records") if upd_df is not None else [],
                    "lotsCount": res_rec.get("lots_count", 0),
                    "lastRecalculatedAt": res_rec.get("last_recalculated_at", ""),
                    "triggerSource": res_rec.get("last_recalc_trigger", "manual"),
                    "total_verified_market_value": res_rec.get("total_verified_market_value", 0.0),
                    "total_projected_listing_value": res_rec.get("total_projected_listing_value", 0.0),
                    "comped_cards_count": res_rec.get("comped_cards_count", 0),
                    "uncomped_cards_count": res_rec.get("uncomped_cards_count", 0),
                })
            except Exception as e:
                self._send_json({"success": False, "error": str(e)}, status=500)
            return

        if route == "/api/sales/action" and isinstance(payload, dict):
            from datetime import datetime
            import pandas as pd
            from Core.database import load_inventory_df, save_inventory_df
            from Core.sales_engine import (
                auto_allocate_pc_and_sale_copies,
                generate_card_listing_copy,
                load_listing_drafts_df,
                recalculate_sales_strategy_from_cache,
                save_listing_drafts_df,
            )
            act = str(payload.get("action") or "")
            if act == "recalculate_strategy":
                res_rec = recalculate_sales_strategy_from_cache(save_inventory=True, trigger_source="manual")
                upd_df = res_rec.get("inventory_df")
                self._send_json({
                    "success": True,
                    "updatedCards": res_rec.get("updated_cards", 0),
                    "summary": res_rec.get("summary", {}),
                    "recommendations": res_rec.get("recommendations", []),
                    "inventoryRows": upd_df.to_dict(orient="records") if upd_df is not None else [],
                    "lotsCount": res_rec.get("lots_count", 0),
                    "lastRecalculatedAt": res_rec.get("last_recalculated_at", ""),
                    "triggerSource": res_rec.get("last_recalc_trigger", "manual"),
                    "total_verified_market_value": res_rec.get("total_verified_market_value", 0.0),
                    "total_projected_listing_value": res_rec.get("total_projected_listing_value", 0.0),
                    "comped_cards_count": res_rec.get("comped_cards_count", 0),
                    "uncomped_cards_count": res_rec.get("uncomped_cards_count", 0),
                })
                return
            elif act == "auto_allocate":
                inv_df = load_inventory_df()
                upd_inv, stats = auto_allocate_pc_and_sale_copies(inv_df, default_retain_qty=max(0, _parse_safe_int(payload.get("defaultRetainQty"), 1)))
                save_inventory_df(upd_inv)
                self._send_json({"success": True, "stats": stats, "rows": upd_inv.to_dict(orient="records")})
                return
            elif act == "generate_listing":
                from Core.label_engine import extract_sku_from_scan

                inv_df = load_inventory_df()
                sku_v = extract_sku_from_scan(payload.get("sku") or "")
                hit = inv_df[inv_df["SKU"] == sku_v]
                if hit.empty:
                    self._send_json({"success": False, "error": f"SKU {sku_v} not found"}, status=404)
                    return
                card_row = hit.iloc[0].to_dict()
                copy_res = generate_card_listing_copy(
                    card_row,
                    platform=str(payload.get("platform") or "eBay & CollX"),
                    include_pregrade_notes=bool(payload.get("includePregrade", True)),
                    extract_back_ocr_blurb=bool(payload.get("includeBio", True)),
                    force_web_refresh=bool(payload.get("forceRefreshBio", False)),
                    content_options=payload.get("contentOptions") if isinstance(payload.get("contentOptions"), dict) else None,
                    custom_set_blurb=str(payload.get("customSetBlurb") or "").strip() or None,
                )
                if bool(payload.get("saveDraft", False)):
                    custom_title = str(payload.get("customTitle") or "").strip()
                    custom_price = str(payload.get("customPrice") or "").strip()
                    custom_desc = str(payload.get("customDescription") or "").strip()
                    if custom_title:
                        copy_res["SEO_Title_80Char"] = custom_title
                    if custom_price:
                        copy_res["Recommended_Price"] = custom_price
                    if custom_desc:
                        copy_res["Description_Body"] = custom_desc
                    curr_d = load_listing_drafts_df()
                    new_d = pd.DataFrame([{
                        "Draft_ID": f"DRF-{sku_v}",
                        "Listing_Type": "Single Card",
                        "SKU_or_Lot_ID": sku_v,
                        "Set": card_row.get("Set", ""),
                        "Subset": card_row.get("Subset", "Base"),
                        "Card_Number": card_row.get("Card Number", ""),
                        "Player_or_Bundle": card_row.get("Player", ""),
                        "Team": card_row.get("Team", ""),
                        "Quantity": "1",
                        "Recommended_Price": copy_res["Recommended_Price"],
                        "Platform_Target": str(payload.get("platform") or "eBay & CollX"),
                        "SEO_Title_80Char": copy_res["SEO_Title_80Char"],
                        "Description_Body": copy_res["Description_Body"],
                        "Front_File": card_row.get("Front_File", ""),
                        "Back_File": card_row.get("Back_File", ""),
                        "Created_At": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    }])
                    save_listing_drafts_df(new_d if curr_d.empty else pd.concat([curr_d, new_d], ignore_index=True))
                self._send_json({"success": True, **copy_res})
                return
            elif act == "generate_lot_listing":
                from Core.sales_engine import generate_lot_listing_copy
                lot_row = dict(payload.get("lot") or {})
                inv_df = load_inventory_df()
                lot_copy = generate_lot_listing_copy(lot_row, inv_df)
                curr_d = load_listing_drafts_df()
                lot_id = str(lot_row.get("Lot_ID") or f"LOT-{int(time.time())}")
                new_d = pd.DataFrame([{
                    "Draft_ID": f"DRF-{lot_id}",
                    "Listing_Type": str(lot_row.get("Lot_Category") or "Lot"),
                    "SKU_or_Lot_ID": lot_id,
                    "Set": str(lot_row.get("Set") or ""),
                    "Subset": str(lot_row.get("Lot_Category") or "Lot"),
                    "Card_Number": f"{lot_row.get('Total_Cards', 1)} Cards",
                    "Player_or_Bundle": str(lot_row.get("Lot_Title") or "Card Lot"),
                    "Team": "Multi",
                    "Quantity": str(lot_row.get("Total_Cards") or "1"),
                    "Recommended_Price": lot_copy["Recommended_Price"],
                    "Platform_Target": "eBay & CollX",
                    "SEO_Title_80Char": lot_copy["SEO_Title_80Char"],
                    "Description_Body": lot_copy["Description_Body"],
                    "Front_File": "",
                    "Back_File": "",
                    "Created_At": datetime.now().strftime("%Y-%m-%d %H:%M"),
                }])
                save_listing_drafts_df(new_d if curr_d.empty else pd.concat([curr_d, new_d], ignore_index=True))
                self._send_json({"success": True, "draftId": f"DRF-{lot_id}", **lot_copy})
                return
            elif act == "export_listing_images":
                from Core.sales_engine import stage_listing_upload_images

                skus_raw = payload.get("skus")
                if isinstance(skus_raw, list) and skus_raw:
                    sku_list = [str(s).strip() for s in skus_raw if str(s or "").strip()]
                else:
                    single_sku = str(payload.get("sku") or "").strip()
                    sku_list = [single_sku] if single_sku else []
                if not sku_list:
                    self._send_json({"success": False, "error": "No SKU provided for listing image export."}, status=400)
                    return
                t_type = str(payload.get("targetType") or "inventory").strip().lower()
                b_name = str(payload.get("batchName") or "").strip()
                fmt_v = str(payload.get("format") or "JPEG").strip().upper()
                out_dir_raw = str(payload.get("outputDir") or "").strip() or None
                results = []
                for sku_item in sku_list:
                    try:
                        results.append(
                            stage_listing_upload_images(
                                sku=sku_item,
                                target_type=t_type,
                                batch_name=b_name,
                                output_dir=out_dir_raw,
                                image_format=fmt_v,
                            )
                        )
                    except Exception as ex_err:
                        results.append({"success": False, "sku": sku_item, "error": str(ex_err)})
                self._send_json({
                    "success": any(r.get("success") for r in results),
                    "exportedCount": sum(1 for r in results if r.get("success")),
                    "results": results,
                })
                return
            elif act in ("delete_draft", "delete_drafts"):
                from Core.sales_engine import delete_listing_draft, delete_listing_drafts_bulk
                raw_ids = payload.get("draft_ids")
                single_id = str(payload.get("draft_id") or payload.get("Draft_ID") or "").strip()
                if isinstance(raw_ids, list):
                    clean_ids = [str(x or "").strip() for x in raw_ids if str(x or "").strip()]
                    if not clean_ids:
                        self._send_json({"success": False, "error": "No draft_ids provided."}, status=400)
                        return
                    res_del = delete_listing_drafts_bulk(clean_ids)
                    status_code = 200 if res_del.get("deleted_count", 0) > 0 else 404
                    if status_code == 404:
                        res_del.setdefault("not_found", True)
                        res_del.setdefault("error", "No matching listing drafts found.")
                    res_del["drafts"] = load_listing_drafts_df().to_dict(orient="records")
                    self._send_json(res_del, status=status_code)
                    return
                if not single_id:
                    self._send_json({"success": False, "error": "Missing draft_id or draft_ids."}, status=400)
                    return
                res_del = delete_listing_draft(single_id)
                status_code = 200 if res_del.get("success") else 404
                res_del["drafts"] = load_listing_drafts_df().to_dict(orient="records")
                self._send_json(res_del, status=status_code)
                return
            else:
                self._send_json({"success": False, "error": f"Unknown sales action: {act}"}, status=400)
                return

        if route == "/api/schedules" and isinstance(payload, list):
            import cli
            synced, msgs = cli.save_and_sync_all_scheduled_jobs(payload)
            _safe_trigger_settings_snapshot("task_schedules")
            self._send_json({"success": True, "schedules": synced, "messages": msgs})
            return

        if route == "/api/maintenance/schedule" and isinstance(payload, dict):
            from Core.maintenance_scheduler import update_maintenance_schedule
            saved_ms = update_maintenance_schedule(payload)
            _safe_trigger_settings_snapshot("maintenance_schedule")
            self._send_json({"success": True, "schedule": saved_ms})
            return

        if route == "/api/maintenance/idle-config" and isinstance(payload, dict):
            from Core.maintenance_scheduler import get_idle_maintenance_status, update_idle_maintenance_config

            update_idle_maintenance_config(payload)
            _safe_trigger_settings_snapshot("idle_maintenance_config")
            self._send_json(get_idle_maintenance_status(), no_cache=True)
            return

        if route == "/api/maintenance/idle-run-now":
            from Core.maintenance_scheduler import (
                IDLE_TASK_DEFINITIONS,
                load_maintenance_schedule,
                run_idle_maintenance_task,
            )

            p_dict = payload if isinstance(payload, dict) else {}
            req_tid = str(p_dict.get("task_id") or "").strip()
            sync_flag = bool(p_dict.get("sync", False))
            if not req_tid:
                cfg_cur = load_maintenance_schedule()
                idle_tasks = ((cfg_cur.get("idle_maintenance") or {}).get("tasks")) or {}
                for cand_tid in IDLE_TASK_DEFINITIONS:
                    if bool((idle_tasks.get(cand_tid) or {}).get("enabled", True)):
                        req_tid = cand_tid
                        break
            if not req_tid or req_tid not in IDLE_TASK_DEFINITIONS:
                self._send_json({"ok": False, "success": False, "error": f"Unknown idle task_id: {req_tid}"}, status=400, no_cache=True)
                return
            if sync_flag:
                res_idle = run_idle_maintenance_task(req_tid, manual=True)
                self._send_json(res_idle, no_cache=True)
                return
            threading.Thread(
                target=run_idle_maintenance_task,
                args=(req_tid,),
                kwargs={"manual": True},
                name=f"tabulas-idle-manual-{req_tid}",
                daemon=True,
            ).start()
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "started": True,
                    "task_id": req_tid,
                    "message": f"Started [IDLE] {IDLE_TASK_DEFINITIONS[req_tid]['label']}.",
                },
                no_cache=True,
            )
            return

        if route == "/api/internal/invalidate-reference-cache":
            p_dict = payload if isinstance(payload, dict) else {}
            skip_bump = bool(p_dict.get("skip_bump", False))
            changed_sets = p_dict.get("changed_sets") if isinstance(p_dict.get("changed_sets"), list) else None
            reason_s = str(p_dict.get("reason") or "internal_invalidate")
            with _MEM_CACHE_LOCK:
                _DIR_MEM_CACHE["mtime"] = -1.0
                _DIR_ENRICHED_CACHE["sig"] = None
                _DIR_ENRICHED_CACHE["rows"] = []
            _invalidate_checklist_ram_cache()
            try:
                from Core.review_api_helpers import bump_reference_cache_generation, clear_review_api_caches

                if skip_bump:
                    clear_review_api_caches()
                else:
                    bump_reference_cache_generation(changed_sets=changed_sets, reason=reason_s)
            except Exception:
                pass
            _bump_revision("directory")
            _bump_revision("checklist")
            _bump_revision("status")
            self._send_json({"ok": True, "success": True, "invalidated": True, "reason": reason_s}, no_cache=True)
            return

        if route == "/api/maintenance/release-dates/start":
            from Core.release_date_sync import (
                DEFAULT_MIN_YEAR,
                VALID_ERA_MODES,
                get_release_date_sync_status,
                normalize_era_mode,
                normalize_min_year,
                normalize_sync_scope,
                start_release_date_sync_job,
            )
            p_dict = payload if isinstance(payload, dict) else {}

            raw_era_in = p_dict.get("era_mode")
            if raw_era_in is not None and str(raw_era_in).strip():
                era_low = str(raw_era_in).strip().lower()
                if era_low not in VALID_ERA_MODES:
                    self._send_json(
                        {
                            "ok": False,
                            "success": False,
                            "error": f"Invalid era_mode {raw_era_in!r}; allowed: {', '.join(VALID_ERA_MODES)}",
                        },
                        status=400,
                    )
                    return

            force_refresh = bool(p_dict.get("force_refresh", False))
            scope = normalize_sync_scope(p_dict.get("scope"), default="tracked")
            vintage_flag = bool(p_dict.get("vintage_pre_1952", False))
            era_mode = normalize_era_mode(raw_era_in, vintage_pre_1952=vintage_flag, default="modern")
            include_on_demand = bool(p_dict.get("include_on_demand", False))

            def _parse_str_list(val) -> Optional[list[str]]:
                if val is None or val == "":
                    return None
                if isinstance(val, str):
                    items = [x.strip() for x in val.split(",") if x.strip()]
                    return items or None
                if isinstance(val, list):
                    items = [str(x).strip() for x in val if str(x).strip()]
                    return items or None
                return None

            manufacturers = _parse_str_list(p_dict.get("manufacturers"))
            sports = _parse_str_list(p_dict.get("sports"))
            release_types = _parse_str_list(p_dict.get("release_types"))

            raw_min = p_dict.get("min_year")
            raw_max = p_dict.get("max_year")
            min_year: Optional[int] = None
            max_year: Optional[int] = None
            try:
                if raw_min is not None and str(raw_min).strip() != "":
                    min_year = normalize_min_year(raw_min, default=DEFAULT_MIN_YEAR)
                elif era_mode == "modern" and scope == "modern_directory":
                    min_year = DEFAULT_MIN_YEAR
                if raw_max is not None and str(raw_max).strip() != "":
                    max_year = int(str(raw_max).strip())
            except Exception:
                self._send_json(
                    {"ok": False, "success": False, "error": "min_year and max_year must be valid integers."},
                    status=400,
                )
                return

            if min_year is not None and max_year is not None and min_year > max_year:
                self._send_json(
                    {
                        "ok": False,
                        "success": False,
                        "error": f"min_year ({min_year}) cannot exceed max_year ({max_year}).",
                    },
                    status=400,
                )
                return

            cur_st = get_release_date_sync_status()
            if cur_st.get("running"):
                cur_st["already_running"] = True
                self._send_json({"success": True, **cur_st})
                return

            if era_mode == "pre_1952_vintage":
                scope_lbl = "Pre-1952 / Vintage Era"
            elif scope == "tracked":
                scope_lbl = "Tracked & Cart"
            elif scope == "modern_directory":
                scope_lbl = f"Modern >= {min_year or DEFAULT_MIN_YEAR}"
            else:
                scope_lbl = "Modern Directory"
            task_id = _begin_inline_task(
                "release_date_sync",
                f"Sync Set Release Dates ({scope_lbl})",
                icon="📅",
                detail="Queued...",
            )
            _update_inline_task(
                task_id,
                processed=0,
                total=0,
                current=0,
                percent=0,
                current_set="",
                current_item="",
                scope=scope,
                era_mode=era_mode,
                min_year=min_year,
                max_year=max_year,
                include_on_demand=include_on_demand,
                active_filters={
                    "manufacturers": manufacturers or [],
                    "sports": sports or [],
                    "release_types": release_types or [],
                    "min_year": min_year,
                    "max_year": max_year,
                    "include_on_demand": include_on_demand,
                    "era_mode": era_mode,
                },
                logs=[],
                stoppable=True,
                stop_endpoint="/api/maintenance/release-dates/stop",
            )

            def _on_progress(st_prog: dict):
                tot = int(st_prog.get("total") or 0)
                proc = int(st_prog.get("processed") or 0)
                pct = min(100, int(round((proc / tot) * 100))) if tot > 0 else 0
                cur_set = str(st_prog.get("current_set") or "")
                detail_txt = f"{proc}/{tot}" + (f" • {cur_set}" if cur_set else "")
                _update_inline_task(
                    task_id,
                    processed=proc,
                    total=tot,
                    current=proc,
                    percent=pct,
                    current_set=cur_set,
                    current_item=cur_set,
                    detail=detail_txt,
                    updated=int(st_prog.get("updated") or 0),
                    skipped=int(st_prog.get("skipped") or 0),
                    skipped_on_demand=int(st_prog.get("skipped_on_demand") or 0),
                    skipped_pre_modern=int(st_prog.get("skipped_pre_modern") or 0),
                    skipped_sport_era=int(st_prog.get("skipped_sport_era") or 0),
                    skipped_by_filters=int(st_prog.get("skipped_by_filters") or 0),
                    not_found=int(st_prog.get("not_found") or 0),
                    errors=int(st_prog.get("errors") or 0),
                    logs=list(st_prog.get("logs") or []),
                )

            def _on_complete(_st=None):
                with _MEM_CACHE_LOCK:
                    _DIR_MEM_CACHE["mtime"] = -1.0
                _end_inline_task(task_id)

            st = start_release_date_sync_job(
                force_refresh=force_refresh,
                scope=scope,
                min_year=min_year,
                max_year=max_year,
                manufacturers=manufacturers,
                sports=sports,
                release_types=release_types,
                include_on_demand=include_on_demand,
                era_mode=era_mode,
                on_progress=_on_progress,
                on_complete=_on_complete,
            )
            if st.get("already_running"):
                _end_inline_task(task_id)
            self._send_json({"success": True, **st})
            return

        if route == "/api/maintenance/release-dates/stop":
            from Core.release_date_sync import stop_release_date_sync_job
            st = stop_release_date_sync_job()
            if not st.get("running"):
                _end_inline_tasks_by_type("release_date_sync")
            self._send_json({"success": True, **st})
            return

        if route == "/api/maintenance/reconcile-downloads" and isinstance(payload, dict):
            apply_fixes = bool(payload.get("apply", False)) or (
                payload.get("dry_run") is not None and not bool(payload.get("dry_run"))
            )
            set_filter = str(payload.get("set_filter") or payload.get("set") or "").strip() or None
            include_reviewed = bool(payload.get("include_reviewed", True))
            cp_id_arg = str(payload.get("checkpoint_id") or "").strip()
            try:
                started = _start_async_reconcile_job(
                    apply_fixes=apply_fixes,
                    set_filter=set_filter,
                    include_reviewed=include_reviewed,
                    checkpoint_id=cp_id_arg,
                )
                self._send_json(started)
            except Exception as e:
                self._send_json({"success": False, "ok": False, "error": str(e)}, status=500)
            return

        if route == "/api/maintenance/repair-inventory-names" and isinstance(payload, dict):
            try:
                skus_in = payload.get("skus") if isinstance(payload.get("skus"), list) else []
                repair_all = bool(payload.get("all", False))
                cat_filter = str(payload.get("category") or "all").strip()
                with _track_inline_task("repair_inventory_names", "Repairing Inventory Player Names", icon="🔧"):
                    res_rep = _repair_inventory_names_from_checklist(
                        skus=skus_in,
                        repair_all=repair_all,
                        category=cat_filter,
                    )
                self._send_json(res_rep)
            except ValueError as exc:
                self._send_json({"success": False, "error": str(exc)}, status=400)
            except Exception as exc:
                self._send_json({"success": False, "error": str(exc)}, status=500)
            return

        if route == "/api/maintenance/normalize-inventory-sets" and isinstance(payload, dict):
            from Core.database import normalize_inventory_set_names
            try:
                dry_run_flag = bool(payload.get("dry_run", False))
                with _track_inline_task("normalize_inventory_sets", "Normalizing Inventory Set Names", icon="🧹"):
                    res_norm = normalize_inventory_set_names(
                        inventory_path=INVENTORY_FILE,
                        dry_run=dry_run_flag,
                    )
                if res_norm.get("applied"):
                    with _MEM_CACHE_LOCK:
                        _INV_MEM_CACHE["mtime"] = -1.0
                    _log_ui_action_to_file(
                        "Maintenance",
                        "Normalize Inventory Set Names",
                        f"Updated {res_norm.get('rows_changed', 0)} row(s) ({res_norm.get('unique_sets_before', 0)} -> {res_norm.get('unique_sets_after', 0)} unique sets)",
                    )
                self._send_json(res_norm)
            except Exception as exc:
                self._send_json({"success": False, "error": str(exc)}, status=500)
            return

        if route == "/api/maintenance/migrate-raw-originals" and isinstance(payload, dict):
            from Core.image_deskew import migrate_legacy_raw_originals_to_archive
            try:
                dry_run_flag = bool(payload.get("dry_run", True))
                task_label = (
                    "Previewing Legacy _Raw_Originals Migration"
                    if dry_run_flag
                    else "Moving Legacy _Raw_Originals to Archive"
                )
                with _track_inline_task("migrate_raw_originals", task_label, icon="📦"):
                    res_mig = migrate_legacy_raw_originals_to_archive(dry_run=dry_run_flag)
                if not dry_run_flag:
                    _log_ui_action_to_file(
                        "Maintenance",
                        "Migrate Legacy _Raw_Originals to Archive",
                        f"Moved {res_mig.get('files_moved', 0)} file(s), deduplicated {res_mig.get('files_deduplicated', 0)}, freed {res_mig.get('mb_freed', 0)} MB -> {res_mig.get('archive_root', '')}",
                    )
                self._send_json(res_mig)
            except Exception as exc:
                self._send_json({"success": False, "error": str(exc)}, status=500)
            return

        if route == "/api/maintenance/task/cancel" and isinstance(payload, dict):
            from Core.maintenance_scheduler import cancel_background_task

            tid = str(payload.get("task_id") or payload.get("run_id") or "").strip()
            res_c = cancel_background_task(tid)
            _bump_revision("lanes")
            wake_lanes_snapshot_refresher()
            self._send_json(res_c, status=200 if res_c.get("cancelled") else 404, no_cache=True)
            return

        if route == "/api/maintenance/run-now" and isinstance(payload, dict):
            from Core.maintenance_scheduler import (
                TASK_DEFINITIONS,
                is_worker_pool_busy,
                load_maintenance_schedule,
                run_maintenance_task,
            )
            task_id = str(payload.get("task_id") or "").strip()
            if task_id not in TASK_DEFINITIONS:
                self._send_json({"success": False, "error": f"Unknown maintenance task: {task_id}"}, status=400)
                return
            force_run = bool(payload.get("force", False))
            sync_run = bool(payload.get("sync", False))
            target_date = str(payload.get("target_date") or "").strip() or None
            if not force_run:
                busy, reason = is_worker_pool_busy()
                if busy:
                    def_res = run_maintenance_task(task_id, manual=True, respect_idle_guard=True, target_date=target_date)
                    self._send_json(def_res)
                    return
            if sync_run:
                res = run_maintenance_task(task_id, manual=True, respect_idle_guard=not force_run, target_date=target_date)
                self._send_json(res)
                return
            threading.Thread(
                target=run_maintenance_task,
                args=(task_id,),
                kwargs={"manual": True, "respect_idle_guard": not force_run, "target_date": target_date},
                name=f"tabulas-maint-{task_id}",
                daemon=True,
            ).start()
            self._send_json({
                "success": True,
                "started": True,
                "task_id": task_id,
                "message": f"Started '{TASK_DEFINITIONS[task_id]['label']}' in background.",
                "schedule": load_maintenance_schedule(),
            })
            return

        if route == "/api/logs/digest/run" and isinstance(payload, dict):
            from Core.log_digest import run_daily_log_digest
            from Core.maintenance_scheduler import load_maintenance_schedule
            sched = load_maintenance_schedule()
            t_cfg = (sched.get("tasks") or {}).get("daily_log_digest") or {}
            mode = str(payload.get("mode") or "today").strip() or "today"
            target_date = str(payload.get("target_date") or "").strip() or None
            sync_drive = bool(payload.get("sync_to_gdrive", t_cfg.get("sync_to_gdrive", True)))
            drive_dir = payload.get("gdrive_sync_dir") if "gdrive_sync_dir" in payload else t_cfg.get("gdrive_sync_dir")
            res_dig = run_daily_log_digest(
                mode=mode,
                target_date=target_date,
                sync_to_gdrive=sync_drive,
                gdrive_sync_dir=drive_dir,
                force=True,
            )
            self._send_json({"success": bool(res_dig.get("ok", True)), **res_dig})
            return

        if route == "/api/sales/drafts/update" and isinstance(payload, dict):
            from Core.sales_engine import load_listing_drafts_df, save_listing_drafts_df
            draft_id = str(payload.get("Draft_ID") or "").strip()
            df_d = load_listing_drafts_df()
            if draft_id and not df_d.empty and draft_id in set(df_d["Draft_ID"].astype(str)):
                for fld in ("SEO_Title_80Char", "Description_Body", "Recommended_Price", "Platform_Target"):
                    if fld in payload:
                        df_d.loc[df_d["Draft_ID"] == draft_id, fld] = str(payload[fld])
                saved_d = save_listing_drafts_df(df_d)
                self._send_json({"success": True, "drafts": saved_d.to_dict(orient="records")})
                return
            self._send_json({"success": False, "error": "Draft not found"}, status=404)
            return

        if route == "/api/sales/drafts/delete" and isinstance(payload, dict):
            from Core.sales_engine import (
                delete_listing_draft,
                delete_listing_drafts_bulk,
                load_listing_drafts_df,
            )
            raw_ids = payload.get("draft_ids")
            single_id = str(payload.get("draft_id") or payload.get("Draft_ID") or "").strip()
            if isinstance(raw_ids, list):
                clean_ids = [str(x or "").strip() for x in raw_ids if str(x or "").strip()]
                if not clean_ids:
                    self._send_json({"success": False, "error": "Missing draft_ids."}, status=400)
                    return
                res_del = delete_listing_drafts_bulk(clean_ids)
                status_code = 200 if res_del.get("deleted_count", 0) > 0 else 404
                if status_code == 404:
                    res_del.setdefault("not_found", True)
                    res_del.setdefault("error", "No matching listing drafts found.")
                res_del["drafts"] = load_listing_drafts_df().to_dict(orient="records")
                self._send_json(res_del, status=status_code)
                return
            if not single_id:
                self._send_json({"success": False, "error": "Missing draft_id or draft_ids."}, status=400)
                return
            res_del = delete_listing_draft(single_id)
            status_code = 200 if res_del.get("success") else 404
            res_del["drafts"] = load_listing_drafts_df().to_dict(orient="records")
            self._send_json(res_del, status=status_code)
            return

        if route == "/api/marketplace/config":
            if not isinstance(payload, dict):
                self._send_json({"success": False, "error": "Invalid JSON object payload."}, status=400)
                return
            from Core.marketplace_hub import (
                add_custom_marketplace,
                build_marketplace_overview,
                delete_custom_marketplace,
                update_marketplace_config,
            )

            act = str(payload.get("action") or "update").strip().lower()
            try:
                if act == "add_custom":
                    platform = add_custom_marketplace(payload)
                    overview = build_marketplace_overview()
                    self._send_json({"success": True, "platform": platform, "overview": overview}, no_cache=True)
                    return
                if act == "delete_custom":
                    pid = str(payload.get("platform_id") or payload.get("id") or "").strip()
                    if not pid:
                        raise ValueError("platform_id is required to delete a custom marketplace.")
                    del_res = delete_custom_marketplace(pid)
                    overview = build_marketplace_overview()
                    self._send_json({"success": True, **del_res, "overview": overview}, no_cache=True)
                    return
                if act in ("update", ""):
                    pid = str(payload.get("platform_id") or payload.get("id") or "").strip()
                    if not pid:
                        raise ValueError("platform_id is required to update marketplace configuration.")
                    if isinstance(payload.get("patch"), dict):
                        patch = dict(payload["patch"])
                    else:
                        patch = {
                            k: v
                            for k, v in payload.items()
                            if k not in ("action", "platform_id", "id")
                        }
                    if not patch:
                        raise ValueError("No configuration fields provided to update.")
                    platform = update_marketplace_config(pid, patch)
                    overview = build_marketplace_overview()
                    self._send_json({"success": True, "platform": platform, "overview": overview}, no_cache=True)
                    return
                raise ValueError(f"Unsupported marketplace config action: {act!r}")
            except ValueError as exc:
                self._send_json({"success": False, "error": str(exc)}, status=400)
                return

        if route == "/api/marketplace/queue":
            if not isinstance(payload, dict):
                self._send_json({"success": False, "error": "Invalid JSON object payload."}, status=400)
                return
            from Core.marketplace_hub import (
                approve_queue_items,
                build_marketplace_overview,
                cancel_queue_items,
                delete_queue_items,
                enqueue_marketplace_actions,
                pause_queue_items,
                run_dry_run_dispatch,
            )

            act = str(payload.get("action") or "").strip().lower()
            try:
                if act == "enqueue":
                    raw_items = payload.get("items")
                    if raw_items is None and isinstance(payload.get("item"), dict):
                        raw_items = [payload["item"]]
                    elif raw_items is None and (payload.get("sku") or payload.get("card_title")):
                        single_item = {
                            "action": payload.get("queue_action") or payload.get("listing_action") or "post",
                            "platform_id": payload.get("platform_id") or "ebay",
                            "sku": payload.get("sku") or "",
                            "card_title": payload.get("card_title") or "",
                            "current_price": payload.get("current_price"),
                            "target_price": payload.get("target_price"),
                            "scheduled_for": payload.get("scheduled_for"),
                            "notes": payload.get("notes") or "",
                        }
                        raw_items = [single_item]
                    if not isinstance(raw_items, list) or not raw_items:
                        raise ValueError("items must be a non-empty list of queue action objects.")
                    res_q = enqueue_marketplace_actions(raw_items)
                    overview = build_marketplace_overview()
                    self._send_json({"success": True, **res_q, "overview": overview}, no_cache=True)
                    return

                def _extract_item_ids(body: dict) -> list[str]:
                    raw = body.get("item_ids")
                    if isinstance(raw, list):
                        ids = [str(x or "").strip() for x in raw if str(x or "").strip()]
                    else:
                        single = str(body.get("item_id") or body.get("id") or "").strip()
                        ids = [single] if single else []
                    if not ids:
                        raise ValueError("item_ids must contain at least one queue item ID.")
                    return ids

                if act == "approve":
                    res_q = approve_queue_items(_extract_item_ids(payload))
                    overview = build_marketplace_overview()
                    self._send_json({"success": True, **res_q, "overview": overview}, no_cache=True)
                    return
                if act == "pause":
                    res_q = pause_queue_items(_extract_item_ids(payload))
                    overview = build_marketplace_overview()
                    self._send_json({"success": True, **res_q, "overview": overview}, no_cache=True)
                    return
                if act == "cancel":
                    res_q = cancel_queue_items(_extract_item_ids(payload))
                    overview = build_marketplace_overview()
                    self._send_json({"success": True, **res_q, "overview": overview}, no_cache=True)
                    return
                if act == "delete":
                    res_q = delete_queue_items(_extract_item_ids(payload))
                    overview = build_marketplace_overview()
                    self._send_json({"success": True, **res_q, "overview": overview}, no_cache=True)
                    return
                if act == "simulate_dispatch":
                    pid_filter = str(payload.get("platform_id") or "").strip() or None
                    now_iso = str(payload.get("now_iso") or "").strip() or None
                    report = run_dry_run_dispatch(platform_id=pid_filter, now_iso=now_iso)
                    overview = build_marketplace_overview()
                    self._send_json(
                        {"success": True, "dispatch_report": report, **report, "overview": overview},
                        no_cache=True,
                    )
                    return
                raise ValueError(f"Unsupported marketplace queue action: {act!r}")
            except ValueError as exc:
                self._send_json({"success": False, "error": str(exc)}, status=400)
                return

        if route == "/api/marketplace/reprice-preview":
            if not isinstance(payload, dict):
                self._send_json({"success": False, "error": "Invalid JSON object payload."}, status=400)
                return
            from Core.database import load_inventory_df
            from Core.marketplace_hub import evaluate_reprice_candidates
            from Core.valuation_store import load_valuation_overrides

            pid = str(payload.get("platform_id") or "ebay").strip() or "ebay"
            rules_override = payload.get("rules_override") if isinstance(payload.get("rules_override"), dict) else None
            if rules_override is None:
                inline_rules = {}
                for rk in ("markup_pct", "min_floor_price", "min_reprice_delta_pct", "refresh_interval_days", "max_daily_posts"):
                    if rk in payload and payload[rk] is not None and payload[rk] != "":
                        inline_rules[rk] = payload[rk]
                if inline_rules:
                    rules_override = inline_rules
            try:
                inv_df = load_inventory_df()
                inv_records = inv_df.to_dict(orient="records") if (inv_df is not None and not inv_df.empty) else []
                overrides = load_valuation_overrides()
                res_rep = evaluate_reprice_candidates(
                    inv_records,
                    overrides=overrides,
                    platform_id=pid,
                    rules_override=rules_override,
                )
                self._send_json({"success": True, **res_rep}, no_cache=True)
                return
            except ValueError as exc:
                self._send_json({"success": False, "error": str(exc)}, status=400)
                return

        if route == "/api/marketplace/collx/messages":
            if not isinstance(payload, dict):
                self._send_json({"success": False, "error": "Invalid JSON object payload."}, status=400)
                return
            from Core.collx_messaging import (
                PLACEHOLDER_TOKENS,
                CooldownBlockedError,
                approve_collx_messages,
                delete_collx_messages,
                delete_template,
                enqueue_collx_message,
                export_collx_companion_batch,
                load_collx_messaging_state,
                mark_collx_message_sent,
                reject_collx_messages,
                reset_default_templates,
                save_template,
                simulate_collx_dispatch,
                update_collx_settings,
            )

            act = str(payload.get("action") or "").strip().lower()

            def _extract_msg_ids(body: dict) -> list[str]:
                raw = body.get("msg_ids") or body.get("message_ids")
                if isinstance(raw, list):
                    ids = [str(x or "").strip() for x in raw if str(x or "").strip()]
                else:
                    single = str(body.get("msg_id") or body.get("id") or "").strip()
                    ids = [single] if single else []
                if not ids:
                    raise ValueError("msg_ids must contain at least one message ID.")
                return ids

            try:
                if act == "save_settings":
                    patch = payload.get("settings") if isinstance(payload.get("settings"), dict) else {
                        k: v for k, v in payload.items() if k != "action"
                    }
                    updated_settings = update_collx_settings(patch)
                    state = load_collx_messaging_state()
                    self._send_json(
                        {"success": True, "settings": updated_settings, "placeholder_tokens": list(PLACEHOLDER_TOKENS), **state},
                        no_cache=True,
                    )
                    return
                if act == "save_template":
                    tpl_data = payload.get("template") if isinstance(payload.get("template"), dict) else payload
                    saved_tpl = save_template(tpl_data)
                    state = load_collx_messaging_state()
                    self._send_json(
                        {"success": True, "template": saved_tpl, "placeholder_tokens": list(PLACEHOLDER_TOKENS), **state},
                        no_cache=True,
                    )
                    return
                if act == "delete_template":
                    tid = str(payload.get("template_id") or payload.get("id") or "").strip()
                    del_res = delete_template(tid)
                    state = load_collx_messaging_state()
                    self._send_json(
                        {"success": True, **del_res, "placeholder_tokens": list(PLACEHOLDER_TOKENS), **state},
                        no_cache=True,
                    )
                    return
                if act == "reset_templates":
                    rst_res = reset_default_templates()
                    state = load_collx_messaging_state()
                    self._send_json(
                        {"success": True, "reset_count": rst_res.get("reset_count", 0), "placeholder_tokens": list(PLACEHOLDER_TOKENS), **state},
                        no_cache=True,
                    )
                    return
                if act == "enqueue":
                    item = enqueue_collx_message(
                        buyer_handle=str(payload.get("buyer_handle") or ""),
                        template_id=str(payload.get("template_id") or ""),
                        context=payload.get("context") if isinstance(payload.get("context"), dict) else {},
                        sku=str(payload.get("sku") or ""),
                        custom_body=payload.get("custom_body"),
                        force=bool(payload.get("force", False)),
                        now_iso=str(payload.get("now_iso") or "").strip() or None,
                    )
                    state = load_collx_messaging_state()
                    self._send_json(
                        {"success": True, "message": item, "placeholder_tokens": list(PLACEHOLDER_TOKENS), **state},
                        no_cache=True,
                    )
                    return
                if act == "approve":
                    res_a = approve_collx_messages(_extract_msg_ids(payload))
                    state = load_collx_messaging_state()
                    self._send_json(
                        {"success": True, **res_a, "placeholder_tokens": list(PLACEHOLDER_TOKENS), **state},
                        no_cache=True,
                    )
                    return
                if act == "reject":
                    res_r = reject_collx_messages(_extract_msg_ids(payload), note=str(payload.get("note") or ""))
                    state = load_collx_messaging_state()
                    self._send_json(
                        {"success": True, **res_r, "placeholder_tokens": list(PLACEHOLDER_TOKENS), **state},
                        no_cache=True,
                    )
                    return
                if act == "mark_sent":
                    mid = str(payload.get("msg_id") or payload.get("id") or "").strip()
                    if not mid:
                        raise ValueError("msg_id is required.")
                    sent_item = mark_collx_message_sent(
                        mid,
                        note=str(payload.get("note") or ""),
                        now_iso=str(payload.get("now_iso") or "").strip() or None,
                    )
                    state = load_collx_messaging_state()
                    self._send_json(
                        {"success": True, "message": sent_item, "placeholder_tokens": list(PLACEHOLDER_TOKENS), **state},
                        no_cache=True,
                    )
                    return
                if act == "delete":
                    res_d = delete_collx_messages(_extract_msg_ids(payload))
                    state = load_collx_messaging_state()
                    self._send_json(
                        {"success": True, **res_d, "placeholder_tokens": list(PLACEHOLDER_TOKENS), **state},
                        no_cache=True,
                    )
                    return
                if act == "simulate_dispatch":
                    now_iso = str(payload.get("now_iso") or "").strip() or None
                    report = simulate_collx_dispatch(now_iso=now_iso)
                    state = load_collx_messaging_state()
                    self._send_json(
                        {"success": True, "dispatch_report": report, "placeholder_tokens": list(PLACEHOLDER_TOKENS), **state},
                        no_cache=True,
                    )
                    return
                if act == "export_companion":
                    raw_ids = payload.get("msg_ids")
                    msg_ids = (
                        [str(x or "").strip() for x in raw_ids if str(x or "").strip()]
                        if isinstance(raw_ids, list)
                        else None
                    )
                    export_payload = export_collx_companion_batch(msg_ids=msg_ids)
                    self._send_json({"success": True, "companion_export": export_payload}, no_cache=True)
                    return
                raise ValueError(f"Unsupported CollX messaging action: {act!r}")
            except CooldownBlockedError as exc:
                self._send_json(
                    {
                        "success": False,
                        "blocked_by_cooldown": True,
                        "error": str(exc),
                        "details": exc.details,
                    },
                    status=409,
                )
                return
            except ValueError as exc:
                self._send_json({"success": False, "error": str(exc)}, status=400)
                return

        if route in ("/api/devtools/sync-logs-now", "/api/dev/sync-logs", "/api/backup/sync-logs"):
            from Core.maintenance_scheduler import begin_monitored_operation
            from Core.settings_backup import sync_daily_logs_to_gdrive

            p_dict = payload if isinstance(payload, dict) else {}
            date_arg = str(p_dict.get("date_str") or p_dict.get("date") or "").strip() or None
            with begin_monitored_operation(
                "devtools_sync_logs_now",
                "sync_logs_now",
                "☁️ Instant Daily Log Sync",
                icon="☁️",
                trigger="manual",
                detail=f"Syncing daily logs ({date_arg or 'today'}) to Google Drive...",
                log_slug="log_sync",
            ) as op:
                sync_res = sync_daily_logs_to_gdrive(date_str=date_arg)
                op.log(str(sync_res.get("message") or sync_res.get("error") or "Log sync finished"))
                if sync_res.get("already_running"):
                    op.finish(status="DEFERRED", detail="Log sync already running.")
                    self._send_json(sync_res, status=409, no_cache=True)
                    return
                if not sync_res.get("ok"):
                    op.finish(status="FAILED", detail=str(sync_res.get("message") or sync_res.get("error") or "Failed"))
                    _log_ui_action_to_file("DevTools", "Sync Logs Now Failed", str(sync_res.get("message") or sync_res.get("error") or ""))
                    self._send_json(sync_res, status=500, no_cache=True)
                    return
                op.finish(status="COMPLETED", detail=str(sync_res.get("message") or "Synced daily logs."))
            _log_ui_action_to_file("DevTools", "Sync Logs Now", str(sync_res.get("message") or ""))
            self._send_json(sync_res, no_cache=True)
            return

        if route == "/api/devtools/refresh-pack-odds":
            from Core.pack_odds_engine import refresh_all_pack_odds
            p_dict = payload if isinstance(payload, dict) else {}
            fetch_online_flag = bool(p_dict.get("fetch_online") or p_dict.get("fetchOnline") or False)
            set_names_arg = p_dict.get("set_names") or p_dict.get("setNames")
            for _it in _get_active_inline_tasks() or []:
                if (
                    isinstance(_it, dict)
                    and str(_it.get("job_type") or "") == "refresh_pack_odds"
                    and str(_it.get("status") or "").upper() in ("STARTING", "RUNNING")
                ):
                    self._send_json(
                        {
                            "ok": False,
                            "success": False,
                            "already_running": True,
                            "existing_lane": str(_it.get("task_id") or "refresh_pack_odds"),
                            "existing_pid": 0,
                            "job_type": "refresh_pack_odds",
                            "message": "Refresh Pack Odds is already running.",
                        },
                        status=409,
                        no_cache=True,
                    )
                    return
            with _track_inline_task("refresh_pack_odds", "🎲 Refresh Pack Odds", icon="🎲", detail="Refreshing pack odds store..."):
                res = refresh_all_pack_odds(
                    set_names=set_names_arg if isinstance(set_names_arg, list) else None,
                    fetch_online=fetch_online_flag,
                )
            self._send_json({
                "success": bool(res.get("success", True)),
                "setsProcessed": int(res.get("setsProcessed", 0)),
                "subsetsRanked": int(res.get("subsetsRanked", 0)),
                "updatedAt": str(res.get("updatedAt") or ""),
                "message": str(res.get("message") or ""),
            })
            return

        if route in ("/api/pack-odds/upload", "/api/pack-odds/slabsquatch-ingest") and isinstance(payload, dict):
            import base64 as _b64
            import html as _html_mod
            from Core.pack_odds_engine import ingest_pack_odds_file, ingest_uploaded_pdf

            mp_files = payload.get("_multipart_files") if isinstance(payload.get("_multipart_files"), dict) else {}
            mp_entry = None
            for cand_k in ("file", "pdf", "spreadsheet", "document", "upload"):
                if isinstance(mp_files.get(cand_k), dict):
                    mp_entry = mp_files[cand_k]
                    break
            if mp_entry is None and mp_files:
                first_v = next(iter(mp_files.values()), None)
                if isinstance(first_v, dict):
                    mp_entry = first_v

            raw_bytes: Optional[bytes] = None
            filename = str(payload.get("filename") or payload.get("fileName") or "").strip()
            if isinstance(mp_entry, dict) and mp_entry.get("bytes"):
                raw_bytes = bytes(mp_entry["bytes"])
                if not filename:
                    filename = str(mp_entry.get("filename") or "").strip()
            else:
                b64_raw = str(
                    payload.get("content_base64")
                    or payload.get("contentBase64")
                    or payload.get("pdf_base64")
                    or payload.get("pdfBase64")
                    or ""
                ).strip()
                if b64_raw:
                    if "," in b64_raw and b64_raw.lower().startswith("data:"):
                        b64_raw = b64_raw.split(",", 1)[1]
                    try:
                        raw_bytes = _b64.b64decode(b64_raw)
                    except Exception as exc:
                        self._send_json({"success": False, "error": f"Invalid base64 payload: {exc}"}, status=400)
                        return

            raw_text_in = str(
                payload.get("raw_text")
                or payload.get("pasted_text")
                or payload.get("text")
                or payload.get("html")
                or ""
            ).strip()
            if raw_bytes is None and raw_text_in:
                cleaned_txt = raw_text_in
                if "<" in cleaned_txt and ">" in cleaned_txt and re.search(r"<(?:tr|td|th|p|div|li|br|table|html|body)\b", cleaned_txt, re.I):
                    cleaned_txt = re.sub(r"</(?:tr|p|div|li|h[1-6])>", "\n", cleaned_txt, flags=re.I)
                    cleaned_txt = re.sub(r"<br\s*/?>", "\n", cleaned_txt, flags=re.I)
                    cleaned_txt = re.sub(r"</(?:td|th)>", " | ", cleaned_txt, flags=re.I)
                    cleaned_txt = re.sub(r"<[^>]+>", " ", cleaned_txt)
                    cleaned_txt = _html_mod.unescape(cleaned_txt)
                    cleaned_txt = "\n".join(" ".join(ln.split()) for ln in cleaned_txt.splitlines() if ln.strip())
                raw_bytes = cleaned_txt.encode("utf-8")
                if not filename:
                    filename = "pasted_slabsquatch.txt"

            if not raw_bytes:
                self._send_json({"success": False, "error": "Missing file, content_base64, or raw_text."}, status=400)
                return

            set_name_arg = str(payload.get("set_name") or payload.get("setName") or "").strip()
            source_type_arg = str(payload.get("source_type") or payload.get("sourceType") or "auto").strip()
            force_arg = bool(payload.get("force", False))
            ext_f = Path(filename).suffix.lower() if filename else ""

            if route == "/api/pack-odds/upload" and ext_f == ".pdf" and not raw_text_in:
                res = ingest_uploaded_pdf(
                    raw_bytes,
                    filename=filename,
                    set_name=set_name_arg,
                    source_type=source_type_arg,
                )
            else:
                res = ingest_pack_odds_file(
                    raw_bytes,
                    filename=filename or f"{set_name_arg or 'slabsquatch'}.txt",
                    set_name=set_name_arg,
                    source_type=source_type_arg,
                    db_path=_DEFAULT_VALUATION_DB_PATH,
                    force=force_arg,
                )

            self._send_json({
                "ok": bool(res.get("success", True)),
                "success": bool(res.get("success", True)),
                "skipped_duplicate": bool(res.get("skipped_duplicate", False)),
                "source_hash": str(res.get("source_hash") or ""),
                "set_name": str(res.get("set_name") or set_name_arg),
                "setName": str(res.get("set_name") or set_name_arg),
                "sourceType": str(res.get("source_type") or source_type_arg),
                "subsets_updated": int(res.get("subsets_updated", 0)),
                "subsetsUpdated": int(res.get("subsets_updated", 0)),
                "anchors_derived": int(res.get("anchors_derived", 0)),
                "format_ev": res.get("format_ev") or {},
                "sample": list(res.get("sample") or []),
                "message": str(res.get("message") or ""),
            })
            return

        if route == "/api/pack-odds/slabsquatch-scan":
            import cli as _cli_mod
            from Core.pack_odds_engine import DEFAULT_PENDING_REMINDER_HOURS, scan_and_ingest_slabsquatch_folder
            from Core.pricing_policy import load_pricing_policy

            p_in = payload if isinstance(payload, dict) else {}
            pol = load_pricing_policy()
            sq_cfg = pol.get("slabsquatch_automation") if isinstance(pol.get("slabsquatch_automation"), dict) else {}
            rem_h = float(p_in.get("pending_reminder_hours") or sq_cfg.get("pending_reminder_hours") or DEFAULT_PENDING_REMINDER_HOURS)
            gd_dir_arg = p_in.get("gdrive_dir")

            if bool(p_in.get("background", False)):
                res_job = _cli_mod.start_or_queue_background_job(
                    job_type="slab_squatch_etl",
                    title="SlabSquatch Folder Scan",
                    payload={
                        "imports_dir": p_in.get("imports_dir"),
                        "gdrive_dir": gd_dir_arg,
                        "include_gdrive": bool(p_in.get("include_gdrive", True)),
                        "force": bool(p_in.get("force", False)),
                        "pending_reminder_hours": rem_h,
                    },
                    lane=None,
                    execution_mode="queue",
                )
                if _send_duplicate_job_409(self, res_job, "slab_squatch_etl"):
                    return
                self._send_json({"ok": True, "success": True, "mode": "background", "asyncJob": True, **res_job}, no_cache=True)
                return

            scan_res = scan_and_ingest_slabsquatch_folder(
                imports_dir=p_in.get("imports_dir"),
                gdrive_dir=gd_dir_arg,
                include_gdrive=bool(p_in.get("include_gdrive", True)),
                db_path=_DEFAULT_VALUATION_DB_PATH,
                force=bool(p_in.get("force", False)),
                pending_reminder_hours=rem_h,
            )
            self._send_json({"ok": bool(scan_res.get("success", True)), "mode": "instant", **scan_res}, no_cache=True)
            return

        if route == "/api/pack-odds/slabsquatch-rss":
            import Core.config as _cfg_rss
            from Core.pack_odds_engine import check_slabsquatch_rss_feed
            from Core.pricing_policy import load_pricing_policy

            p_in = payload if isinstance(payload, dict) else {}
            pol = load_pricing_policy()
            sq_cfg = pol.get("slabsquatch_automation") if isinstance(pol.get("slabsquatch_automation"), dict) else {}
            feed_url = str(p_in.get("feed_url") or sq_cfg.get("rss_feed_url") or "https://slabsquatch.substack.com/feed").strip()
            rss_state = _cfg_rss.resolve_sandbox_write_path(CACHE_SYSTEM_DIR / "slabsquatch_rss_state.json")
            try:
                rss_res = check_slabsquatch_rss_feed(
                    feed_url=feed_url,
                    known_links=p_in.get("known_links") if isinstance(p_in.get("known_links"), list) else None,
                    state_path=rss_state,
                    transport=_DEFAULT_SLABSQUATCH_RSS_TRANSPORT,
                )
                self._send_json({"ok": bool(rss_res.get("ok", True)), "success": bool(rss_res.get("ok", True)), **rss_res}, no_cache=True)
            except Exception as exc:
                self._send_json({"ok": False, "success": False, "error": str(exc), "entries": [], "new_entries": [], "alerts": []}, status=200, no_cache=True)
            return

        if route == "/api/devtools/action" and isinstance(payload, dict):
            import ast
            from Core.undo_memory_routes import _create_dev_tool_logger

            act = str(payload.get("action") or "")
            dlog, end_inline = _create_dev_tool_logger(
                f"devtools_{act or 'unknown'}",
                f"Dev Tool: {act or 'unknown'}",
                _build_undo_memory_server_context(),
            )
            try:
                dlog.emit(f"Executing /api/devtools/action action={act!r}")
                if act == "ast_audit":
                    results = []
                    for rel in (
                        "Core/config.py",
                        "Core/database.py",
                        "Core/batch_processor.py",
                        "Core/tcdb_directory.py",
                        "Core/label_engine.py",
                        "Core/scraper_engine.py",
                        "Core/proxy_manager.py",
                        "Core/library_reconciler.py",
                        "Core/maintenance_scheduler.py",
                        "Core/rate_learner.py",
                        "Core/release_date_sync.py",
                        "Core/job_checkpoints.py",
                        "Core/compute_backend.py",
                        "Core/neural_vision.py",
                        "Core/color_calibration.py",
                        "Core/parallel_inference.py",
                        "Core/card_geometry.py",
                        "Core/image_deskew.py",
                        "Core/flatbed_splitter.py",
                        "Core/surface_defect_engine.py",
                        "Core/obb_dataset_tools.py",
                        "Core/vision_grader.py",
                        "Core/market_engine.py",
                        "Core/sales_engine.py",
                        "Core/bookkeeping_assets.py",
                        "Core/pack_odds_engine.py",
                        "cli.py",
                        "launch_tabulas_hub.py",
                        "updater.py",
                    ):
                        fp = (_SCRIPT_DIR / rel) if (_SCRIPT_DIR / rel).exists() else ((APP_DIR / rel) if (APP_DIR / rel).exists() else (HUB_DIR / rel))
                        if not fp.exists():
                            results.append({"file": rel, "ok": False, "message": "Missing"})
                            dlog.emit(f"MISSING {rel}")
                            continue
                        try:
                            ast.parse(fp.read_text(encoding="utf-8-sig", errors="replace"), filename=rel)
                            msg_ok = f"AST OK ({fp.stat().st_size / 1024:.1f} KB)"
                            results.append({"file": rel, "ok": True, "message": msg_ok})
                            dlog.emit(f"OK {rel}: {msg_ok}")
                        except SyntaxError as se:
                            msg_err = f"Line {se.lineno}: {se.msg}"
                            results.append({"file": rel, "ok": False, "message": msg_err})
                            dlog.emit(f"SYNTAX ERROR {rel}: {msg_err}", level="ERROR")
                    log_p = dlog.finish(ok=all(r.get("ok") for r in results), summary={"checked": len(results)})
                    self._send_json({"success": True, "results": results, "dev_log_path": str(log_p)})
                    return
                elif act == "clear_cache":
                    import Core.config as _cfg_cc

                    eff_cache = _get_effective_hub_base_dir() / "Cache"
                    init_base = getattr(_cfg_cc, "_INITIAL_BASE_DIR", None)
                    chk_cache = Path(getattr(_cfg_cc, "CHECKLIST_CACHE_FILE", eff_cache / "Checklists" / "checklist_cache.pkl"))
                    feat_cache = Path(getattr(_cfg_cc, "FEATURE_CACHE_FILE", eff_cache / "System" / "feature_cache.pkl"))
                    if init_base is not None and _get_effective_hub_base_dir() != Path(init_base):
                        if chk_cache.is_relative_to(Path(init_base)):
                            chk_cache = eff_cache / chk_cache.relative_to(Path(init_base) / "Cache")
                        if feat_cache.is_relative_to(Path(init_base)):
                            feat_cache = eff_cache / feat_cache.relative_to(Path(init_base) / "Cache")
                    chk_cache = _cfg_cc.resolve_sandbox_write_path(chk_cache)
                    feat_cache = _cfg_cc.resolve_sandbox_write_path(feat_cache)
                    removed = []
                    for cf in (chk_cache, feat_cache):
                        if cf.exists():
                            cf.unlink()
                            removed.append(cf.name)
                            dlog.emit(f"Removed cache file: {cf}")
                    msg_c = f"Cleared {len(removed)} cache file(s): {', '.join(removed) or 'none present'}."
                    dlog.emit(msg_c)
                    log_p = dlog.finish(ok=True, summary={"removed": removed})
                    self._send_json({"success": True, "message": msg_c, "dev_log_path": str(log_p)})
                    return
                elif act == "cleanup_drivers":
                    from Core.scraper_engine import cleanup_orphaned_drivers
                    cleanup_orphaned_drivers()
                    msg_d = "Cleaned up orphaned Chrome/UC drivers."
                    dlog.emit(msg_d)
                    log_p = dlog.finish(ok=True)
                    self._send_json({"success": True, "message": msg_d, "dev_log_path": str(log_p)})
                    return
                elif act == "check_cardsight":
                    import Core.config as _cfg_cs
                    from Core.secret_vault import has_secret

                    has_vault_key = bool(has_secret("CARDSIGHT_API_KEY"))
                    legacy_cfg_key = str(getattr(_cfg_cs, "CARDSIGHT_API_KEY", "") or "").strip()
                    has_key = bool(has_vault_key or legacy_cfg_key)
                    msg_k = (
                        "CARDSIGHT_API_KEY is configured in the DPAPI Private Key Vault."
                        if has_vault_key
                        else ("CARDSIGHT_API_KEY is configured." if has_key else "CARDSIGHT_API_KEY is not configured in Private Key Vault or environment.")
                    )
                    dlog.emit(msg_k)
                    log_p = dlog.finish(ok=True, summary={"has_key": has_key, "configured_in_vault": has_vault_key})
                    self._send_json({"success": True, "has_key": has_key, "configured": has_key, "message": msg_k, "dev_log_path": str(log_p)})
                    return
                elif act == "reset_rate_learner":
                    from Core.rate_learner import get_rate_learner
                    summary = get_rate_learner().reset_all()
                    msg_r = "Reset Adaptive Rate Learner to clean defaults."
                    dlog.emit(msg_r)
                    log_p = dlog.finish(ok=True, summary=summary)
                    self._send_json({"success": True, "message": msg_r, "rateLearner": summary, "dev_log_path": str(log_p)})
                    return
                elif act == "prototype_bank_stats":
                    from Core.color_calibration import LocalScannerPrototypeBank
                    import Core.config as _cfg_pb

                    init_base = getattr(_cfg_pb, "_INITIAL_BASE_DIR", None)
                    cfg_cdir = Path(getattr(_cfg_pb, "CACHE_DIR", _get_effective_hub_base_dir() / "Cache"))
                    if init_base is not None and _get_effective_hub_base_dir() != Path(init_base) and cfg_cdir == Path(init_base) / "Cache":
                        cfg_cdir = _get_effective_hub_base_dir() / "Cache"
                    proto_dir = _cfg_pb.resolve_sandbox_read_path(cfg_cdir / "Scanner_Prototypes")
                    bank = LocalScannerPrototypeBank(storage_dir=proto_dir)
                    entries = list(getattr(bank, "_meta", []) or [])
                    sets_seen = sorted({str(e.get("set_name") or "") for e in entries if e.get("set_name")})
                    total_samples = sum(int(e.get("sample_count") or 0) for e in entries)
                    msg_pb = (
                        f"Scanner Prototype Bank: {len(entries)} prototype(s) across {len(sets_seen)} set(s) "
                        f"({total_samples} confirmed sample(s))."
                    )
                    dlog.emit(msg_pb)
                    log_p = dlog.finish(ok=True, summary={"prototype_count": len(entries), "set_count": len(sets_seen)})
                    self._send_json({
                        "success": True,
                        "storage_dir": str(proto_dir),
                        "prototype_count": len(entries),
                        "set_count": len(sets_seen),
                        "total_samples": total_samples,
                        "sets": sets_seen[:25],
                        "message": msg_pb,
                        "dev_log_path": str(log_p),
                    })
                    return
                elif act == "refresh_template_cache":
                    with _MEM_CACHE_LOCK:
                        _CHK_MASTER_CACHE["mtime"] = -1.0
                        _CHK_SET_CACHE.clear()
                        _DIR_MEM_CACHE["mtime"] = -1.0
                        _INV_MEM_CACHE["mtime"] = -1.0
                    _bump_revision("checklist")
                    _bump_revision("status")
                    msg_rt = "Invalidated in-memory checklist, template, directory & inventory caches — next read will reload fresh from disk."
                    dlog.emit(msg_rt)
                    log_p = dlog.finish(ok=True)
                    self._send_json({"success": True, "message": msg_rt, "dev_log_path": str(log_p)})
                    return
                elif act == "neural_index_stats":
                    import Core.config as _cfg_ni

                    init_base = getattr(_cfg_ni, "_INITIAL_BASE_DIR", None)
                    cdir = Path(getattr(_cfg_ni, "CACHE_DIR", _get_effective_hub_base_dir() / "Cache"))
                    cdir = _cfg_ni.resolve_sandbox_read_path(cdir)
                    idx_files = []
                    if cdir.exists():
                        for pat in ("*neural*", "*dinov2*", "*embed*", "*.npz", "*.pkl"):
                            for p in cdir.glob(pat):
                                if p.is_file():
                                    idx_files.append({
                                        "name": p.name,
                                        "size_mb": round(p.stat().st_size / (1024 * 1024), 2),
                                    })
                    uniq = {f["name"]: f for f in idx_files}
                    items = sorted(uniq.values(), key=lambda x: x["name"])
                    msg_ni = (
                        f"Neural & Visual Cache: {len(items)} cache file(s) ("
                        + (", ".join(f"{f['name']} {f['size_mb']}MB" for f in items[:6]) or "none built yet")
                        + ")."
                    )
                    dlog.emit(msg_ni)
                    log_p = dlog.finish(ok=True, summary={"files": len(items)})
                    self._send_json({
                        "success": True,
                        "cache_dir": str(cdir),
                        "files": items,
                        "message": msg_ni,
                        "dev_log_path": str(log_p),
                    })
                    return
                dlog.finish(ok=False, error=f"Unknown devtools action: {act}")
                self._send_json({"success": False, "error": f"Unknown devtools action: {act}"}, status=400)
                return
            finally:
                end_inline()
        if route == "/api/jobs/stop" and isinstance(payload, dict):
            lane_arg = str(payload.get("lane") or "").strip()
            task_id_arg = str(payload.get("task_id") or "").strip()
            job_id_arg = str(payload.get("job_id") or "").strip()
            job_type_arg = str(payload.get("job_type") or "").strip()
            if (
                lane_arg == "release_date_sync"
                or job_type_arg == "release_date_sync"
                or (task_id_arg and _is_inline_task_type(task_id_arg, "release_date_sync"))
            ):
                from Core.release_date_sync import stop_release_date_sync_job
                st_stop = stop_release_date_sync_job()
                if not st_stop.get("running"):
                    _end_inline_tasks_by_type("release_date_sync")
                self._send_json({"success": True, "lanes": _get_live_lanes_and_logs()})
                return
            if (
                lane_arg == "reconcile_downloads"
                or job_type_arg == "reconcile_downloads"
                or (task_id_arg and _is_inline_task_type(task_id_arg, "reconcile_downloads"))
                or job_id_arg.startswith("rec_")
            ):
                _stop_reconcile_job(job_id=job_id_arg, task_id=task_id_arg)
                self._send_json({"success": True, "lanes": _get_live_lanes_and_logs()})
                return
            import cli
            from Core.health_checks import resolve_job_lane

            if lane_arg.lower() == "all":
                all_states = cli.get_all_lanes_state() or {}
                for l_nm, st_l in all_states.items():
                    if isinstance(st_l, dict) and str(st_l.get("status") or "").upper() in ("RUNNING", "PAUSED", "STARTING", "QUEUED"):
                        cli.stop_active_job(lane=l_nm, wait_timeout=1.5)
                target_lane_stop = "all"
            else:
                target_lane_stop = resolve_job_lane(payload, cli_mod=cli)
                cli.stop_active_job(lane=target_lane_stop, wait_timeout=1.5)
            _bump_revision("lanes")
            _bump_revision("checkpoints")
            wake_lanes_snapshot_refresher()
            _log_worker_event_safe("job_stop", lane=target_lane_stop)
            self._send_json({"ok": True, "success": True, "lane": target_lane_stop, "lanes": _get_live_lanes_and_logs()})
            return

        if route == "/api/jobs/pause" and isinstance(payload, dict):
            import cli
            from Core.health_checks import get_job_for_lane, resolve_job_lane

            target_lane_pause = resolve_job_lane(payload)
            pause_reason = str(payload.get("reason") or "")
            cli.pause_active_job(
                lane=target_lane_pause,
                reason=pause_reason,
            )
            _bump_revision("lanes")
            _bump_revision("checkpoints")
            _log_worker_event_safe("job_pause", lane=target_lane_pause, details={"reason": pause_reason})
            self._send_json({
                "ok": True,
                "success": True,
                "lane": target_lane_pause,
                "job": get_job_for_lane(target_lane_pause, cli_mod=cli),
                "lanes": _get_live_lanes_and_logs(),
            })
            return

        if route == "/api/jobs/resume" and isinstance(payload, dict):
            import cli
            from Core.health_checks import get_job_for_lane, resolve_job_lane

            target_lane_res = resolve_job_lane(payload)
            st_before = cli.get_active_job_state(lane=target_lane_res) or {}
            cli.resume_active_job(lane=target_lane_res)
            dismissed_cp_ids = _dismiss_resumable_checkpoints_for_lane(
                target_lane_res,
                checkpoint_id=str(payload.get("checkpoint_id") or st_before.get("checkpoint_id") or ""),
                job_type=str(payload.get("job_type") or st_before.get("job_type") or ""),
            )
            _bump_revision("lanes")
            _bump_revision("checkpoints")
            _log_worker_event_safe("job_resume", lane=target_lane_res)
            self._send_json({
                "ok": True,
                "success": True,
                "lane": target_lane_res,
                "dismissed_checkpoint_ids": dismissed_cp_ids,
                "checkpoints": _list_active_resumable_checkpoints(),
                "job": get_job_for_lane(target_lane_res, cli_mod=cli),
                "lanes": _get_live_lanes_and_logs(),
            })
            return

        if route == "/api/jobs/resume-checkpoint" and isinstance(payload, dict):
            from Core.job_checkpoints import load_job_checkpoint, mark_checkpoint_resumed
            import cli

            cp_id = str(payload.get("checkpoint_id") or "").strip()
            if not cp_id:
                self._send_json({"success": False, "error": "checkpoint_id is required."}, status=400)
                return
            cp = load_job_checkpoint(cp_id)
            if cp is None:
                self._send_json({"success": False, "error": f"Checkpoint '{cp_id}' not found."}, status=404)
                return

            cp_lane = str(cp.get("lane") or "").strip()
            cp_job_type = str(cp.get("job_type") or "task").strip()
            cp_label = str(cp.get("label") or cp_job_type).strip()
            cp_payload = dict(cp.get("payload") or {})
            cp_completed = list(cp.get("completed_keys") or [])

            # If the paused worker is still alive on that lane, unpause it in place
            if cp_lane and cp_lane in cli.PROCESS_LANES:
                st_cur = cli.get_active_job_state(lane=cp_lane)
                pid_cur = int(st_cur.get("pid", 0) or 0)
                if st_cur.get("status") == "PAUSED" and pid_cur > 0 and cli._is_pid_running(pid_cur):
                    cli.resume_active_job(lane=cp_lane)
                    _dismiss_resumable_checkpoints_for_lane(cp_lane, checkpoint_id=cp_id, job_type=cp_job_type)
                    _bump_revision("checkpoints")
                    _bump_revision("lanes")
                    _log_worker_event_safe(
                        "checkpoint_resumed",
                        lane=cp_lane,
                        job_type=cp_job_type,
                        pid=pid_cur,
                        details={"checkpoint_id": cp_id, "in_place": True},
                    )
                    self._send_json({
                        "success": True,
                        "resumed": True,
                        "in_place": True,
                        "checkpoint_id": cp_id,
                        "dismissed_checkpoint_id": cp_id,
                        "checkpoints": _list_active_resumable_checkpoints(),
                        "lane": cp_lane,
                        "lanes": _get_live_lanes_and_logs(),
                    })
                    return

            if cp_job_type == "reconcile_downloads":
                apply_f = bool(cp_payload.get("apply", False)) or (
                    cp_payload.get("dry_run") is not None and not bool(cp_payload.get("dry_run"))
                )
                set_f = str(cp_payload.get("set_filter") or cp_payload.get("set") or "").strip() or None
                inc_rev = bool(cp_payload.get("include_reviewed", True))
                started_rec = _start_async_reconcile_job(
                    apply_fixes=apply_f,
                    set_filter=set_f,
                    include_reviewed=inc_rev,
                    checkpoint_id=cp_id,
                )
                mark_checkpoint_resumed(cp_id)
                _bump_revision("checkpoints")
                _bump_revision("lanes")
                _log_worker_event_safe(
                    "checkpoint_resumed",
                    lane="reconcile_downloads",
                    job_type=cp_job_type,
                    details={"checkpoint_id": cp_id},
                )
                self._send_json({
                    "success": True,
                    "resumed": True,
                    "checkpoint_id": cp_id,
                    "dismissed_checkpoint_id": cp_id,
                    "checkpoints": _list_active_resumable_checkpoints(),
                    **started_rec,
                    "lanes": _get_live_lanes_and_logs(),
                })
                return

            resume_payload = dict(cp_payload)
            resume_payload["_checkpoint_id"] = cp_id
            resume_payload["_completed_keys"] = cp_completed
            cp_started = cp.get("started_epoch")
            if cp_started is not None and float(cp_started or 0.0) > 0.0:
                prior_paused = max(0.0, float(cp.get("total_paused_seconds") or 0.0))
                cp_paused_at = cp.get("paused_at_epoch") or cp.get("saved_epoch")
                extra_paused = max(0.0, time.time() - float(cp_paused_at)) if (cp_paused_at is not None and float(cp_paused_at or 0.0) > 0.0) else 0.0
                resume_payload["_resume_started_epoch"] = float(cp_started)
                resume_payload["_resume_total_paused_seconds"] = round(prior_paused + extra_paused, 3)
            res_job = cli.start_or_queue_background_job(
                job_type=cp_job_type,
                title=cp_label,
                payload=resume_payload,
                lane=None,
                execution_mode="queue",
            )
            mark_checkpoint_resumed(cp_id)
            _bump_revision("checkpoints")
            _bump_revision("lanes")
            _log_worker_event_safe(
                "checkpoint_resumed",
                lane=str(res_job.get("lane") or cp_lane or ""),
                job_type=cp_job_type,
                pid=res_job.get("pid"),
                details={"checkpoint_id": cp_id},
            )
            self._send_json({
                "success": True,
                "resumed": True,
                "checkpoint_id": cp_id,
                "dismissed_checkpoint_id": cp_id,
                "checkpoints": _list_active_resumable_checkpoints(),
                **res_job,
                "lanes": _get_live_lanes_and_logs(),
            })
            return

        if route == "/api/jobs/discard-checkpoint" and isinstance(payload, dict):
            from Core.job_checkpoints import delete_job_checkpoint

            cp_id = str(payload.get("checkpoint_id") or "").strip()
            if not cp_id:
                self._send_json({"success": False, "error": "checkpoint_id is required."}, status=400)
                return
            deleted = delete_job_checkpoint(cp_id)
            _bump_revision("checkpoints")
            _bump_revision("lanes")
            self._send_json({
                "success": True,
                "deleted": bool(deleted),
                "checkpoint_id": cp_id,
                "checkpoints": _list_active_resumable_checkpoints(),
                "lanes": _get_live_lanes_and_logs(),
            })
            return

        if route == "/api/lanes/clear" and isinstance(payload, dict):
            import cli
            lane_k = str(payload.get("lane") or "slot_1")
            cli.clear_lane_monitor_log(lane=lane_k)
            self._send_json({"success": True, "lanes": _get_live_lanes_and_logs()})
            return

        if route == "/api/logs/open-folder":
            try:
                DAILY_LOGS_ROOT.mkdir(parents=True, exist_ok=True)
                if os.name == "nt":
                    os.startfile(str(DAILY_LOGS_ROOT))
                else:
                    subprocess.Popen(["xdg-open", str(DAILY_LOGS_ROOT)])
                self._send_json({"success": True, "path": str(DAILY_LOGS_ROOT)})
            except Exception as e:
                self._send_json({"success": False, "error": str(e), "path": str(DAILY_LOGS_ROOT)}, status=500)
            return

        if route == "/api/system/maintenance":
            import cli
            res_m = cli.run_startup_maintenance()
            self._send_json({"success": True, **res_m})
            return

        if route == "/api/system/restart":
            force_restart = bool(payload.get("force", False)) if isinstance(payload, dict) else False
            res_r = request_clean_server_restart(force=force_restart)
            status_code = 200 if res_r.get("success") else (409 if res_r.get("aborted") else 500)
            self._send_json(res_r, status=status_code)
            return

        if route == "/api/system/hard-refresh":
            port = int(_ACTIVE_SERVER_PORT or os.environ.get("TABULAS_PORT", 5000) or 5000)
            raw_path = str((payload or {}).get("path") or "/").strip() if isinstance(payload, dict) else "/"
            rel_path = raw_path if (raw_path.startswith("/") and not raw_path.startswith("//")) else "/"
            sep = "&" if "?" in rel_path else "?"
            refresh_url = f"http://localhost:{port}{rel_path}{sep}_hard_refresh={int(time.time() * 1000)}"
            win = _ACTIVE_WEBVIEW_WINDOW
            if win is not None:
                def _reload_webview():
                    try:
                        time.sleep(0.05)
                        win.load_url(refresh_url)
                    except Exception:
                        pass
                threading.Thread(target=_reload_webview, daemon=True, name="tabulas-webview-hard-refresh").start()
                _log_ui_action_to_file("System", "Hard Refresh UI", "mode=pywebview")
                self._send_json(
                    {
                        "ok": True,
                        "success": True,
                        "mode": "pywebview",
                        "reloaded": True,
                        "url": refresh_url,
                    },
                    status=200,
                    no_cache=True,
                )
                return
            _log_ui_action_to_file("System", "Hard Refresh UI", "mode=client_reload")
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "mode": "client_reload",
                    "reloaded": False,
                    "url": refresh_url,
                },
                status=200,
                no_cache=True,
            )
            return

        if route == "/api/compute/settings" and isinstance(payload, dict):
            from Core.compute_backend import probe_system_hardware, save_compute_settings
            saved_cs = save_compute_settings(payload)
            _log_ui_action_to_file(
                "Compute",
                f"Saved GPU Settings (mode={saved_cs['compute_mode']})",
                f"ocr_gpu={saved_cs['enable_ocr_gpu']}, opencl={saved_cs['enable_opencl_cv']}, max_gpu_workers={saved_cs['max_concurrent_gpu_workers']}",
            )
            _safe_trigger_settings_snapshot("compute_settings")
            self._send_json({"success": True, "settings": saved_cs, "status": probe_system_hardware(force_refresh=True, wait=False)})
            return

        if route == "/api/scraper/settings" and isinstance(payload, dict):
            from Core.proxy_manager import save_proxy_rotation_settings
            saved_sc = save_proxy_rotation_settings(payload)
            _log_ui_action_to_file(
                "Settings",
                "Saved Scraper Proxy Pool",
                f"proxies={len(saved_sc.get('scraper_proxy_pool') or [])}, include_direct={saved_sc.get('include_direct_in_rotation', True)}",
            )
            _safe_trigger_settings_snapshot("scraper_settings")
            try:
                from Core.scraper_engine import initialize_configured_proxy
                pool_now = saved_sc.get("scraper_proxy_pool") or []
                if pool_now or saved_sc.get("include_direct_in_rotation", True):
                    threading.Thread(
                        target=initialize_configured_proxy,
                        args=(pool_now,),
                        kwargs={
                            "launch_local": False,
                            "reason": "scraper settings updated",
                            "include_direct": bool(saved_sc.get("include_direct_in_rotation", True)),
                        },
                        daemon=True,
                    ).start()
            except Exception:
                pass
            self._send_json({"success": True, "settings": saved_sc})
            return

        if route == "/api/scraper/proxies/restart":
            from Core.proxy_manager import (
                clear_proxy_quarantine,
                ensure_proxies_ready,
                get_proxies_status,
                load_proxy_rotation_settings,
            )
            from Core.scraper_engine import get_live_scraper_monitor_meta, initialize_configured_proxy
            if isinstance(payload, dict) and payload.get("clear_quarantine"):
                clear_proxy_quarantine()
            rot_cfg = load_proxy_rotation_settings()
            pool = rot_cfg.get("scraper_proxy_pool") or []
            include_direct = bool(rot_cfg.get("include_direct_in_rotation", True))
            res_launch = ensure_proxies_ready(pool, force_relaunch=True)
            st = get_proxies_status(
                pool,
                include_direct=include_direct,
                check_capabilities=True,
                force_capability_refresh=True,
            )
            initialize_configured_proxy(
                pool,
                launch_local=False,
                reason="manual proxy restart",
                include_direct=include_direct,
            )
            healthy = st.get("healthy_proxies", [])
            _log_ui_action_to_file(
                "Settings",
                "Restarted & Validated Local Proxies",
                f"healthy={len(healthy)}/{len(pool)}",
            )
            self._send_json({
                "success": True,
                "configured_pool": pool,
                "include_direct_in_rotation": bool(st.get("include_direct_in_rotation", include_direct)),
                "healthy_proxies": healthy,
                "results": st.get("results", []),
                "relaunched": bool(res_launch.get("relaunched")),
                "quarantine": st.get("quarantine", {}),
                "all_quarantined": bool(st.get("all_quarantined", False)),
                "all_web_quarantined": bool(st.get("all_web_quarantined", False)),
                "all_images_quarantined": bool(st.get("all_images_quarantined", False)),
                "min_cooldown_remaining_s": int(st.get("min_cooldown_remaining_s") or 0),
                "active_profile": get_live_scraper_monitor_meta(),
            })
            return

        if route == "/api/compute/benchmark":
            from Core.compute_backend import probe_system_hardware, run_compute_benchmark
            bench_res = run_compute_benchmark()
            _log_ui_action_to_file(
                "Compute",
                "Ran CPU vs GPU Benchmark",
                f"OpenCL: {bench_res.get('opencl_cpu_ms')}ms vs {bench_res.get('opencl_gpu_ms')}ms ({bench_res.get('opencl_speedup')}x) | "
                f"OCR: {bench_res.get('ocr_cpu_ms')}ms vs {bench_res.get('ocr_gpu_ms')}ms ({bench_res.get('ocr_speedup')}x)",
            )
            self._send_json({"success": True, "benchmark": bench_res, "status": probe_system_hardware(force_refresh=True)})
            return

        if route in ("/api/logs/client-error", "/api/client-error") and isinstance(payload, dict):
            stage = str(payload.get("type") or payload.get("stage") or "client")
            msg = str(payload.get("message") or "Unknown error")
            snippet = str(payload.get("snippet") or "")
            stack = str(payload.get("stack") or "")
            ca = getattr(self, "client_address", None)
            client_ip = str(ca[0]) if (isinstance(ca, (tuple, list)) and ca) else ""
            _log_client_error_safe(payload, client_ip=client_ip)
            _log_ui_action_to_file("UI_Error", stage, f"{msg} | {snippet[:300]}")
            if route == "/api/client-error":
                print(f"\n[UI ERROR - {stage}] {msg}", flush=True)
                if snippet:
                    print(snippet, flush=True)
                if stack:
                    print(stack[:1200], flush=True)
            self._send_json({"ok": True, "success": True})
            return

        if route == "/api/jobs/queue/remove" and isinstance(payload, dict):
            import cli
            lane_k = str(payload.get("lane") or "slot_1")
            q_id = str(payload.get("queueId") or "").strip()
            cli.remove_queued_job(lane_k, q_id)
            self._send_json({"success": True, "lanes": _get_live_lanes_and_logs()})
            return

        if route == "/api/jobs/queue/clear" and isinstance(payload, dict):
            import cli
            lane_k = str(payload.get("lane") or "slot_1")
            cli.clear_lane_job_queue(lane_k)
            self._send_json({"success": True, "lanes": _get_live_lanes_and_logs()})
            return

        if route == "/api/security/secrets" and isinstance(payload, dict):
            from Core.secret_vault import (
                canonicalize_secret_key,
                migrate_legacy_plaintext_keys,
                set_secret,
            )

            act_sec = str(payload.get("action") or "").strip().lower()
            if act_sec == "migrate_legacy":
                try:
                    mig_res = migrate_legacy_plaintext_keys(base_dir=_get_effective_hub_base_dir())
                except Exception as exc:
                    self._send_json({"ok": False, "success": False, "error": str(exc)}, status=400)
                    return
                safe_mig = {
                    "migrated_keys": list(mig_res.get("migrated_keys") or []),
                    "scrubbed_files": list(mig_res.get("scrubbed_files") or []),
                    "migrated_count": int(mig_res.get("migrated_count") or 0),
                }
                _log_ui_action_to_file("Security", "Migrated Legacy API Keys to DPAPI Vault", f"migrated_count={safe_mig['migrated_count']}")
                self._send_json({**_build_security_secrets_status_payload(), "migration": safe_mig}, no_cache=True)
                return

            updated_keys: list[str] = []
            try:
                if isinstance(payload.get("secrets"), dict):
                    for raw_k, raw_v in payload["secrets"].items():
                        val_s = str(raw_v if raw_v is not None else "").strip()
                        if not val_s:
                            continue
                        canon_k = canonicalize_secret_key(str(raw_k))
                        set_secret(canon_k, val_s)
                        updated_keys.append(canon_k)
                else:
                    prov_k = str(payload.get("provider") or payload.get("key_name") or payload.get("key") or "").strip()
                    val_s = str(payload.get("value") if payload.get("value") is not None else (payload.get("secret") or "")).strip()
                    if not prov_k or not val_s:
                        self._send_json(
                            {"ok": False, "success": False, "error": "Both 'provider' and non-empty 'value' are required"},
                            status=400,
                        )
                        return
                    canon_k = canonicalize_secret_key(prov_k)
                    set_secret(canon_k, val_s)
                    updated_keys.append(canon_k)
            except ValueError as ve:
                self._send_json({"ok": False, "success": False, "error": str(ve)}, status=400)
                return

            _log_ui_action_to_file("Security", "Saved API Secret(s) to Vault", f"keys={','.join(updated_keys)}")
            self._send_json({**_build_security_secrets_status_payload(), "updated_keys": updated_keys}, no_cache=True)
            return

        if route == "/api/security/mobile-devices" and isinstance(payload, dict):
            from Core.secret_vault import create_mobile_device_token

            label_s = str(payload.get("label") or "").strip() or "Mobile Device"
            created = create_mobile_device_token(label_s)
            _log_ui_action_to_file("Security", f"Paired Mobile Device ({created.get('label')})", f"device_id={created.get('device_id')}")
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "device": {k: v for k, v in created.items() if k != "token"},
                    "token": created.get("token"),
                    **created,
                    "mobile_devices": _safe_public_mobile_devices(),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/policy" and isinstance(payload, dict):
            from Core.pricing_policy import (
                _apply_flat_policy_aliases,
                _deep_merge_dict,
                load_pricing_policy,
                save_pricing_policy,
                validate_pricing_policy_updates,
            )

            updates_obj = payload.get("policy") if isinstance(payload.get("policy"), dict) else {
                k: v for k, v in payload.items() if k not in ("preview_only", "preview_params")
            }
            is_valid, val_err = validate_pricing_policy_updates(updates_obj)
            if not is_valid:
                self._send_json({"ok": False, "success": False, "error": val_err or "Invalid valuation policy."}, status=400, no_cache=True)
                return
            preview_params = payload.get("preview_params") if isinstance(payload.get("preview_params"), dict) else payload
            if bool(payload.get("preview_only", False)):
                cand_pol = _deep_merge_dict(load_pricing_policy(), updates_obj)
                _apply_flat_policy_aliases(cand_pol, updates_obj)
                self._send_json(
                    {
                        "ok": True,
                        "success": True,
                        "preview_only": True,
                        "policy": cand_pol,
                        "preview": _build_policy_live_preview(cand_pol, preview_params),
                    },
                    no_cache=True,
                )
                return

            saved_pol = save_pricing_policy(updates_obj)
            _log_ui_action_to_file("Valuation", "Updated Storefront Pricing & Shipping Policy")
            _safe_trigger_settings_snapshot("pricing_policy")
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "policy": saved_pol,
                    "preview": _build_policy_live_preview(saved_pol, preview_params),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/price-cards" and isinstance(payload, dict):
            import cli as _cli_mod

            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            raw_skus = payload.get("skus") if isinstance(payload.get("skus"), list) else (
                [payload["sku"]] if payload.get("sku") else (
                    [payload["SKU"]] if payload.get("SKU") else None
                )
            )
            skus_list = [str(s).strip() for s in (raw_skus or []) if str(s or "").strip()] or None
            ad_hoc_cards: list[dict] | None = None
            if isinstance(payload.get("cards"), list):
                ad_hoc_cards = [dict(c) for c in payload["cards"] if isinstance(c, dict)]
            elif isinstance(payload.get("card"), dict):
                ad_hoc_cards = [dict(payload["card"])]

            force_ref = bool(payload.get("force_refresh", False))
            val_mode = str(payload.get("mode") or "").strip()
            include_all_inv = bool(payload.get("include_all_inventory", False))
            bypass_ttl = bool(payload.get("bypass_ttl_cache", False))
            needs_reval_only = bool(payload.get("needs_revalue_only", False))
            if val_mode.lower() == "revalue_all" or bypass_ttl:
                force_ref = True
            offline_only = bool(payload.get("offline_only", False))
            unvalued_only = bool(payload.get("unvalued_only", False)) or str(payload.get("scope") or "").strip().lower() == "unvalued_only"
            if val_mode.lower() == "revalue_all":
                unvalued_only = False
                include_all_inv = True
                bypass_ttl = True
            set_filter = str(payload.get("set_filter") or payload.get("set_name") or "").strip()
            rip_status_ovr = str(payload.get("rip_status") or payload.get("Rip_Status") or "").strip() or None
            apply_to_stack = bool(payload.get("apply_to_stack", True))
            persist_flag = bool(payload.get("persist", payload.get("persist_csv", True)))
            allow_neon = bool(payload.get("allow_neon_escalation", False))
            manual_deep_ai = bool(payload.get("manual_deep_ai", False))
            enable_auction_houses = bool(payload.get("enable_auction_houses", False))
            enable_thesaurus = bool(payload.get("enable_thesaurus", True))
            force_bg = bool(payload.get("background", False))
            instant_opt = payload.get("instant")

            if instant_opt is True or ad_hoc_cards is not None:
                run_instant = True
            elif force_bg or instant_opt is False:
                run_instant = False
            elif skus_list is not None and len(skus_list) <= 5:
                run_instant = True
            else:
                run_instant = False

            if run_instant:
                from Core.maintenance_scheduler import begin_monitored_operation

                t_reval_0 = time.monotonic()
                scope_desc = f"{len(skus_list)} SKU(s)" if skus_list else (f"{len(ad_hoc_cards)} card(s)" if ad_hoc_cards else (set_filter or "Selection"))
                with begin_monitored_operation(
                    "valuation_revalue_instant",
                    "valuation_revalue",
                    f"💰 Revalue ({scope_desc})",
                    icon="💰",
                    trigger="manual",
                    detail=f"Running valuation refresh ({scope_desc}, force={force_ref})...",
                    log_slug="valuation_revalue",
                ) as op:
                    target_arg = "batch" if b_name else str(payload.get("target") or "inventory")
                    wf_res = _cli_mod.execute_valuation_pricing_workflow(
                        target=target_arg,
                        batch_name=b_name,
                        batches_dir=BATCHES_DIR,
                        inventory_file=None if target_arg != "batch" else (INVENTORY_FILE if INVENTORY_FILE.exists() else None),
                        meta_sidecar_path=_cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR),
                        skus=skus_list,
                        cards=ad_hoc_cards,
                        unvalued_only=unvalued_only,
                        set_filter=set_filter,
                        force_refresh=force_ref,
                        offline_only=offline_only,
                        rip_status=rip_status_ovr,
                        apply_to_stack=apply_to_stack,
                        persist=persist_flag,
                        transport=_DEFAULT_VALUATION_TRANSPORT,
                        db_path=_DEFAULT_VALUATION_DB_PATH,
                        allow_neon_escalation=allow_neon,
                        manual_deep_ai=manual_deep_ai,
                        enable_auction_houses=enable_auction_houses,
                        enable_thesaurus=enable_thesaurus,
                        mode=val_mode,
                        include_all_inventory=include_all_inv,
                        bypass_ttl_cache=bypass_ttl,
                        needs_revalue_only=needs_reval_only,
                        log_cb=op.log,
                    )
                    el_ms = int(round((time.monotonic() - t_reval_0) * 1000))
                    for r_card in (wf_res.get("results") or []):
                        if not isinstance(r_card, dict):
                            continue
                        sku_s = str(r_card.get("SKU") or r_card.get("sku") or "-")
                        c_ident = f"{r_card.get('Set', '')} #{r_card.get('Card_Number', r_card.get('Card Number', ''))} {r_card.get('Player', '')} [{r_card.get('Subset_Parallel', r_card.get('Subset', 'Base'))}]".strip()
                        sites_q = r_card.get("sites_queried") or r_card.get("Valuation_Sources") or r_card.get("sources") or []
                        q_used = r_card.get("search_query") or r_card.get("query") or ""
                        sold_n = r_card.get("sold_count", r_card.get("Sold_Count", 0))
                        act_n = r_card.get("active_count", r_card.get("Active_Count", 0))
                        fmv_v = r_card.get("Raw_Price") or r_card.get("fmv") or r_card.get("Market_Value") or "0"
                        op.log(
                            f"SKU {sku_s} | {c_ident} | sites={sites_q} | query={q_used!r} | "
                            f"sold={sold_n} active={act_n} | FMV=${fmv_v} ({el_ms}ms)"
                        )
                    if not wf_res.get("ok", True):
                        op.finish(status="FAILED", detail=str(wf_res.get("error") or "Revalue failed"))
                        self._send_json(wf_res, status=404, no_cache=True)
                        return
                    op.finish(
                        status="COMPLETED",
                        detail=f"Revalued {len(wf_res.get('results') or [])} card(s) in {el_ms}ms.",
                    )
                if persist_flag and wf_res.get("updated_skus"):
                    if target_arg != "batch":
                        try:
                            from Core.inventory_db import get_inventory_rows_by_skus

                            fresh_rows = get_inventory_rows_by_skus(
                                list(wf_res.get("updated_skus") or []),
                                inv_path=INVENTORY_FILE,
                            )
                            if fresh_rows:
                                _patch_inventory_mem_caches_in_place(fresh_rows)
                        except Exception:
                            with _MEM_CACHE_LOCK:
                                _INV_MEM_CACHE["mtime"] = -1.0
                    else:
                        with _MEM_CACHE_LOCK:
                            _INV_MEM_CACHE["mtime"] = -1.0
                    _bump_revision("inventory")
                    _bump_revision("batches")
                results_arr = wf_res.get("results") or []
                self._send_json(
                    {
                        **wf_res,
                        "mode": "instant",
                        "result": results_arr[0] if len(results_arr) == 1 else None,
                        "quotas": _safe_quota_status(),
                        "ai_budget": _safe_ai_budget_summary(),
                    },
                    no_cache=True,
                )
                return

            job_title = (
                f"Price Cards ({len(skus_list)} SKU(s) in {b_name or 'Inventory'})"
                if skus_list
                else f"Price Cards ({b_name or 'Inventory'})"
            )
            bg_payload = {
                "target": "batch" if b_name else str(payload.get("target") or "inventory"),
                "batch_name": b_name,
                "skus": skus_list or [],
                "scope": str(payload.get("scope") or "all"),
                "unvalued_only": unvalued_only,
                "set_filter": set_filter,
                "force_refresh": force_ref,
                "offline_only": offline_only,
                "rip_status": rip_status_ovr,
                "apply_to_stack": apply_to_stack,
                "allow_neon_escalation": allow_neon,
                "manual_deep_ai": manual_deep_ai,
                "enable_auction_houses": enable_auction_houses,
                "enable_thesaurus": enable_thesaurus,
                "mode": val_mode,
                "include_all_inventory": include_all_inv,
                "bypass_ttl_cache": bypass_ttl,
                "needs_revalue_only": needs_reval_only,
            }
            res_job = _cli_mod.start_or_queue_background_job(
                job_type="price_cards",
                title=job_title,
                payload=bg_payload,
                lane=None,
                execution_mode="queue",
            )
            if _send_duplicate_job_409(self, res_job, "price_cards"):
                return
            lanes_payload = _fast_lanes_payload_after_dispatch(res_job)
            _log_ui_action_to_file("Valuation", job_title, f"Dispatched to {res_job.get('lane')} (PID {res_job.get('pid')})")
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "mode": "background",
                    "asyncJob": True,
                    **res_job,
                    "lanes": lanes_payload,
                    "quotas": _safe_quota_status(),
                    "ai_budget": _safe_ai_budget_summary(),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/listing-exclusion" and isinstance(payload, dict):
            from Core.valuation_engine import (
                build_stack_cache_key,
                get_card_valuation_audit,
                recalculate_card_valuation_from_audit,
            )
            from Core.valuation_store import (
                build_v2_valuation_source_rows,
                build_values_card_key,
                get_valuation_history,
                set_listing_exclusion,
            )
            import cli as _cli_mod

            sku_s = str(payload.get("sku") or payload.get("SKU") or "").strip()
            if not sku_s:
                self._send_json({"ok": False, "success": False, "error": "SKU is required."}, status=400, no_cache=True)
                return
            bucket_s = str(payload.get("bucket") or "active").strip().lower()
            if bucket_s not in ("active", "sold"):
                self._send_json({"ok": False, "success": False, "error": f"Invalid bucket {bucket_s!r}; expected 'active' or 'sold'."}, status=400, no_cache=True)
                return

            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            listing_in = payload.get("listing") if isinstance(payload.get("listing"), dict) else {}
            if not listing_in:
                listing_in = {
                    "listing_fingerprint": payload.get("listing_fingerprint") or "",
                    "url": payload.get("url") or "",
                    "title": payload.get("title") or "",
                    "source": payload.get("source") or "",
                    "total_price": payload.get("total_price") if payload.get("total_price") is not None else payload.get("price_usd"),
                    "item_price": payload.get("item_price") if payload.get("item_price") is not None else payload.get("price_usd"),
                }
            excluded_flag = bool(payload.get("excluded", True))
            from_vetoed_flag = bool(payload.get("from_vetoed", False))
            reason_s = str(payload.get("reason") or ("user_included_vetoed" if (not excluded_flag and from_vetoed_flag) else ("user_excluded" if excluded_flag else "user_included"))).strip()

            card_row, source_kind, resolved_batch = _resolve_card_by_sku_across_hub(sku_s, batch_name=b_name)
            eff_batch = resolved_batch or b_name
            stack_key_s = str(payload.get("stack_key") or "").strip()
            if not stack_key_s:
                existing_aud = get_card_valuation_audit(sku_s, card_fallback=card_row, db_path=_DEFAULT_VALUATION_DB_PATH) or {}
                stack_key_s = str(existing_aud.get("stack_key") or "").strip()
                if not stack_key_s and card_row:
                    stack_key_s = build_stack_cache_key(card_row)
            if not stack_key_s:
                self._send_json({"ok": False, "success": False, "error": f"Could not resolve stack_key for SKU {sku_s}"}, status=404, no_cache=True)
                return

            excl_rec = set_listing_exclusion(
                stack_key_s,
                listing_in,
                bucket=bucket_s,
                excluded=excluded_flag,
                reason=reason_s,
                from_vetoed=from_vetoed_flag,
                db_path=_DEFAULT_VALUATION_DB_PATH,
            )
            recalc = recalculate_card_valuation_from_audit(
                sku_s,
                db_path=_DEFAULT_VALUATION_DB_PATH,
                inventory_file=INVENTORY_FILE if INVENTORY_FILE.exists() else None,
                meta_sidecar_path=_cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR),
                batch_name=eff_batch if source_kind == "batch" else "",
                batches_dir=BATCHES_DIR,
            )
            if not recalc.get("ok"):
                self._send_json(recalc, status=404, no_cache=True)
                return

            with _MEM_CACHE_LOCK:
                _INV_MEM_CACHE["mtime"] = -1.0
            _bump_revision("inventory")
            if eff_batch:
                _bump_revision("batches")

            aud_out = dict(recalc.get("audit") or {})
            eff_c = card_row or recalc.get("updated_card") or {"SKU": sku_s}
            aud_out["v2_source_rows"] = build_v2_valuation_source_rows(eff_c, aud_out)
            aud_out["valuation_history"] = get_valuation_history(sku_s, card_key=build_values_card_key(eff_c))
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "sku": sku_s,
                    "stack_key": stack_key_s,
                    "bucket": bucket_s,
                    "exclusion": excl_rec,
                    "excluded_count": int(recalc.get("excluded_count") or 0),
                    "user_excluded_active_count": int(recalc.get("user_excluded_active_count") or 0),
                    "user_excluded_sold_count": int(recalc.get("user_excluded_sold_count") or 0),
                    "audit": aud_out,
                    "updated_card": recalc.get("updated_card"),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/clear-130point-cf" and isinstance(payload, dict):
            from Core.maintenance_scheduler import (
                begin_monitored_operation,
                find_active_background_task,
            )
            from Core.valuation_engine import (
                launch_130point_cf_clearance_browser,
                reset_tier1_circuit_breakers,
                save_130point_cf_cookies,
            )

            cookies_in = payload.get("cookies") if isinstance(payload.get("cookies"), dict) else None
            if cookies_in is not None:
                ua_in = str(payload.get("user_agent") or "").strip()
                res_save = save_130point_cf_cookies(cookies_in, ua_in)
                reset_tier1_circuit_breakers()
                self._send_json({"ok": True, "success": True, **res_save}, no_cache=True)
                return

            if str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip():
                reset_tier1_circuit_breakers()
                self._send_json(
                    {
                        "ok": True,
                        "success": True,
                        "skipped_in_test": True,
                        "message": "130point CF clearance browser skipped in isolated test mode.",
                    },
                    no_cache=True,
                )
                return

            active_cf = find_active_background_task(job_type="clear_130point_cf")
            if active_cf is not None:
                self._send_json(
                    {
                        "ok": False,
                        "success": False,
                        "already_running": True,
                        "task_id": active_cf.get("run_id"),
                        "message": "130point Cloudflare clearance browser is already open.",
                    },
                    status=409,
                    no_cache=True,
                )
                return

            op_cf = begin_monitored_operation(
                "clear_130point_cf",
                "clear_130point_cf",
                "🛡️ Clear 130point Cloudflare",
                icon="🛡️",
                trigger="manual",
                detail="Opening 130point.com/sales/ in Stealth Browser...",
                log_slug="clear_130point_cf",
            )

            def _run_cf_clear() -> None:
                try:
                    res_br = launch_130point_cf_clearance_browser(timeout_seconds=int(payload.get("timeout_seconds") or 120))
                    if res_br.get("ok"):
                        reset_tier1_circuit_breakers()
                        op_cf.finish(status="COMPLETED", detail="Saved 130point cf_clearance cookie and reset cooldown.")
                    else:
                        op_cf.finish(status="FAILED", detail=str(res_br.get("error") or "CF clearance failed"))
                except Exception as exc:
                    op_cf.finish(status="FAILED", detail=str(exc), error_msg=str(exc))

            threading.Thread(target=_run_cf_clear, daemon=True, name="tabulas-clear-130point-cf").start()
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "async_mode": True,
                    "task_id": op_cf.run_id,
                    "message": "Stealth Browser launched for 130point.com/sales/ — solve Cloudflare once to save session cookie.",
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/ai-reset-circuit":
            from Core.vision_grader import reset_billing_circuit

            p_in = payload if isinstance(payload, dict) else {}
            provider_arg = str(p_in.get("provider") or "gemini").strip().lower() or "gemini"
            if provider_arg in ("all", "*"):
                reset_billing_circuit(None)
            elif provider_arg in ("gemini", "cardsight"):
                reset_billing_circuit(provider_arg)
            else:
                reset_billing_circuit("gemini")
                provider_arg = "gemini"

            cb_fields = _get_gemini_billing_circuit_fields()
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "provider": provider_arg,
                    **cb_fields,
                    "ai_budget": _safe_ai_budget_summary(),
                    "message": f"Reset HTTP 402 billing circuit-breaker for '{provider_arg}'.",
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/ai-deep-comp" and isinstance(payload, dict):
            import cli as _cli_mod
            from Core.ai_comp_analyst import SUPPORTED_AI_COMP_MODELS, run_ai_deep_comp
            from Core.pricing_policy import load_pricing_policy
            import traceback as _tb
            from Core.secret_vault import scrub_secrets_from_text
            from Core.valuation_ai_pipeline import (
                SUPPORTED_V2_AI_MODELS,
                VALID_THINKING_LEVELS,
                _safe_int,
                run_valuation_ai_pipeline,
            )
            from Core.valuation_engine import get_card_valuation_audit, record_card_valuation_audit
            from Core.vision_grader import BillingPaymentRequiredError

            pol = load_pricing_policy()
            v2_cfg = pol.get("valuation_v2") if isinstance(pol.get("valuation_v2"), dict) else {}
            sku_s = str(payload.get("sku") or payload.get("SKU") or "").strip()
            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            model_id = str(payload.get("model_id") or v2_cfg.get("default_ai_model") or "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
            raw_think = str(payload.get("thinking_level") or "").strip().lower()
            if raw_think:
                thinking_level = raw_think
            elif model_id == "gemini-4-neon":
                from Core.pricing_policy import extract_print_run_int

                tmp_card = dict(payload.get("card") or {})
                pr_i = extract_print_run_int(tmp_card) if tmp_card else None
                thinking_level = "xhigh" if (pr_i is not None and 0 < pr_i <= 5) else "high"
            else:
                thinking_level = str(v2_cfg.get("default_thinking_level") or "medium").strip().lower() or "medium"
            persist_flag = bool(payload.get("persist", payload.get("persist_csv", True)))

            if model_id not in SUPPORTED_AI_COMP_MODELS:
                self._send_json(
                    {
                        "ok": False,
                        "success": False,
                        "error": f"Unsupported AI comp model {model_id!r}. Supported: {', '.join(SUPPORTED_AI_COMP_MODELS)}",
                    },
                    status=400,
                )
                return

            if model_id in SUPPORTED_V2_AI_MODELS and thinking_level not in VALID_THINKING_LEVELS:
                self._send_json(
                    {
                        "ok": False,
                        "success": False,
                        "error": f"Invalid thinking_level {thinking_level!r} for {model_id}. Expected one of: {', '.join(VALID_THINKING_LEVELS)}",
                    },
                    status=400,
                )
                return

            resolved_card, source_kind, resolved_batch = _resolve_card_by_sku_across_hub(sku_s, batch_name=b_name) if sku_s else (None, "", "")
            card_in = dict(resolved_card or {})
            if isinstance(payload.get("card"), dict):
                card_in.update(payload["card"])
            if sku_s and not card_in.get("SKU"):
                card_in["SKU"] = sku_s
            if not card_in:
                self._send_json({"ok": False, "success": False, "error": "Card or valid SKU required for AI Deep-Comp"}, status=404)
                return

            if model_id in SUPPORTED_V2_AI_MODELS:
                existing_audit = get_card_valuation_audit(sku_s, db_path=_DEFAULT_VALUATION_DB_PATH) if sku_s else {}
                sold_in = existing_audit.get("accepted_comps") if isinstance(existing_audit.get("accepted_comps"), list) else ()
                act_in = existing_audit.get("active_listings") if isinstance(existing_audit.get("active_listings"), list) else ()
                try:
                    pipe_res = run_valuation_ai_pipeline(
                        card_in,
                        model_id=model_id,
                        thinking_level=thinking_level,
                        sold_comps=sold_in,
                        active_listings=act_in,
                        pop_stats={
                            "psa10_pop": existing_audit.get("psa10_pop"),
                            "total_pop": existing_audit.get("total_pop"),
                            "gem_rate": existing_audit.get("gem_rate"),
                        },
                        daily_cap_usd=float(v2_cfg.get("ai_daily_budget_usd") or 5.00),
                        monthly_cap_usd=float(v2_cfg.get("ai_monthly_budget_usd") or 50.00),
                        bypass_gate=bool(payload.get("bypass_gate", True)),
                        manual_trigger=True,
                        transport=_DEFAULT_AI_COMP_TRANSPORT,
                        db_path=_DEFAULT_VALUATION_DB_PATH,
                        policy=pol,
                    )
                except BillingPaymentRequiredError as exc:
                    cb_fields = _get_gemini_billing_circuit_fields()
                    self._send_json(
                        {
                            "ok": False,
                            "success": False,
                            "http_status": 402,
                            "error_code": "billing_payment_required",
                            "error": str(exc),
                            "billing_circuit_open": True,
                            "billing_circuit_reason": cb_fields.get("billing_circuit_reason") or str(exc),
                            "quotas": _safe_quota_status(),
                        },
                        status=402,
                        no_cache=True,
                    )
                    return
                except Exception as exc:
                    safe_err = scrub_secrets_from_text(str(exc))
                    safe_tb = scrub_secrets_from_text(_tb.format_exc())
                    _log_master_safe(
                        "VALUATION_AI",
                        f"POST /api/valuation/ai-deep-comp (v2 {model_id}) failed for SKU={sku_s or '?'}: {safe_err}\n{safe_tb}",
                        level="ERROR",
                    )
                    self._send_json({"ok": False, "success": False, "error": safe_err, "quotas": _safe_quota_status()}, status=400, no_cache=True)
                    return

                local_math = dict(pipe_res.get("local_math") or {})
                ai_out = dict(pipe_res.get("ai_output") or {})
                usage_d = dict(pipe_res.get("usage") or {})
                from Core.valuation_engine import classify_cache_ttl_tier as _classify_ttl

                _ttl_tier_ai, _ = _classify_ttl(
                    card_in,
                    market_value=float(local_math.get("fmv_usd") or 0.0),
                    policy=pol,
                )
                _fees_ai = local_math.get("fees") if isinstance(local_math.get("fees"), dict) else {}
                _ship_tier_ai = str(
                    _fees_ai.get("shipping_tier") or card_in.get("Shipping_Tier") or ""
                ).strip()
                ai_d = {
                    "ok": bool(pipe_res.get("ok", True)),
                    "status": str(pipe_res.get("status") or "completed"),
                    "fallback_used": bool(pipe_res.get("fallback_used", False)),
                    "model_id": model_id,
                    "thinking_level": thinking_level,
                    "interaction_id": str(pipe_res.get("interaction_id") or ""),
                    "usage": usage_d,
                    "grounding_queries": _safe_int(usage_d.get("grounding_queries"), 0),
                    "cached_tokens": _safe_int(usage_d.get("cached_tokens"), 0),
                    "input_tokens": _safe_int(usage_d.get("input_tokens"), 0),
                    "cached_hit_rate_pct": float(pipe_res.get("cached_hit_rate_pct") or 0.0),
                    "est_cost_usd": float(pipe_res.get("est_cost_usd") or 0.0),
                    "ai_output": ai_out,
                    "disambiguation_confidence": ai_out.get("disambiguation_confidence") or "HIGH",
                    "rationale": str(ai_out.get("comp_audit_notes") or ""),
                    "Comp_Source": f"🧠 AI ({model_id})",
                    "Valuation_Source": f"🧠 AI ({model_id})",
                    "Shipping_Tier": _ship_tier_ai,
                    "Cache_TTL_Tier": str(card_in.get("Cache_TTL_Tier") or _ttl_tier_ai).strip(),
                    "v2_valuation": local_math,
                    **local_math,
                    "Market_Value": local_math.get("fmv_usd"),
                    "Suggested_List_Price": (local_math.get("recommended_list_prices") or {}).get("market_clearing_bin_obo_usd"),
                }
            else:
                try:
                    ai_res = run_ai_deep_comp(
                        card_in,
                        model_id=model_id,
                        transport=_DEFAULT_AI_COMP_TRANSPORT,
                        db_path=_DEFAULT_VALUATION_DB_PATH,
                    )
                except BillingPaymentRequiredError as exc:
                    cb_fields = _get_gemini_billing_circuit_fields()
                    self._send_json(
                        {
                            "ok": False,
                            "success": False,
                            "http_status": 402,
                            "error_code": "billing_payment_required",
                            "error": str(exc),
                            "billing_circuit_open": True,
                            "billing_circuit_reason": cb_fields.get("billing_circuit_reason") or str(exc),
                            "quotas": _safe_quota_status(),
                        },
                        status=402,
                        no_cache=True,
                    )
                    return
                except Exception as exc:
                    safe_err = scrub_secrets_from_text(str(exc))
                    safe_tb = scrub_secrets_from_text(_tb.format_exc())
                    _log_master_safe(
                        "VALUATION_AI",
                        f"POST /api/valuation/ai-deep-comp (legacy {model_id}) failed for SKU={sku_s or '?'}: {safe_err}\n{safe_tb}",
                        level="ERROR",
                    )
                    self._send_json({"ok": False, "success": False, "error": safe_err, "quotas": _safe_quota_status()}, status=400, no_cache=True)
                    return
                ai_d = dict(ai_res or {})
                if not ai_d.get("Comp_Source") and not ai_d.get("Valuation_Source"):
                    ai_d["Comp_Source"] = "AI Grounded Comp"

            try:
                csv_u, ext_u = _cli_mod.normalize_priced_card_fields(card_in, ai_d)
                updated_skus: list[str] = []

                existing_tier_ovr = str(
                    (existing_audit.get("applied_tier") if model_id in SUPPORTED_V2_AI_MODELS else "")
                    or card_in.get("applied_tier")
                    or ""
                ).strip()
                has_manual_tier_ovr = bool(existing_tier_ovr or card_in.get("manual_tier_override"))
                preserved_tier_override = False
                if has_manual_tier_ovr and not bool(payload.get("overwrite_tier_override", False)):
                    prev_rec_s = str(
                        card_in.get("applied_tier_price")
                        or card_in.get("Rec_Sale_Price")
                        or card_in.get("Suggested_List_Price")
                        or ""
                    ).strip()
                    try:
                        prev_rec_f = round(float(prev_rec_s.replace("$", "").replace(",", "")), 2)
                    except Exception:
                        prev_rec_f = 0.0
                    if prev_rec_f > 0.0:
                        csv_u["Rec_Sale_Price"] = f"{prev_rec_f:.2f}"
                        ext_u["Suggested_List_Price"] = prev_rec_f
                        if existing_tier_ovr:
                            ext_u["applied_tier"] = existing_tier_ovr
                        ext_u["applied_tier_price"] = prev_rec_f
                        ext_u["manual_tier_override"] = True
                        preserved_tier_override = True

                if persist_flag and sku_s and ai_d.get("ok", True) is not False and csv_u.get("Raw_Price"):
                    if source_kind == "batch" and resolved_batch:
                        b_dir = BATCHES_DIR / resolved_batch
                        man_p = b_dir / "Batch_Inventory_Manifest.csv"
                        meta_p = b_dir / "batch_items_metadata.json"
                        if man_p.is_file():
                            import pandas as pd

                            with interprocess_file_lock(b_dir / ".manifest_flush.lock"):
                                df_m = pd.read_csv(man_p, dtype=str, keep_default_na=False)
                                for i_r, r_m in df_m.iterrows():
                                    if str(r_m.get("SKU") or "").strip() == sku_s:
                                        for ck, cv in csv_u.items():
                                            if ck not in df_m.columns:
                                                df_m[ck] = ""
                                            df_m.at[i_r, ck] = str(cv)
                                        updated_skus.append(sku_s)
                                if updated_skus:
                                    atomic_write_text(man_p, df_m.to_csv(index=False), encoding="utf-8-sig")
                                fm = {}
                                if meta_p.is_file():
                                    try:
                                        rm2 = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                                        if isinstance(rm2, dict):
                                            fm = {str(k).strip(): dict(v) for k, v in rm2.items() if isinstance(v, dict)}
                                    except Exception:
                                        fm = {}
                                cur_m = dict(fm.get(sku_s) or {})
                                cur_m.update(ext_u)
                                cur_m["ai_deep_comp"] = ai_d
                                fm[sku_s] = cur_m
                                atomic_write_text(meta_p, json.dumps(fm, indent=2, ensure_ascii=False), encoding="utf-8")
                            _bump_revision("batches")
                    elif source_kind == "inventory" and INVENTORY_FILE.exists():
                        import pandas as pd
                        from Core.database import sanitize_inventory_csv_columns

                        inv_lock = INVENTORY_FILE.with_suffix(".csv.lock")
                        with interprocess_file_lock(inv_lock):
                            df_i = pd.read_csv(INVENTORY_FILE, dtype=str, keep_default_na=False)
                            df_i = sanitize_inventory_csv_columns(df_i)
                            for i_r, r_i in df_i.iterrows():
                                if str(r_i.get("SKU") or "").strip() == sku_s:
                                    for ck, cv in csv_u.items():
                                        if ck == "ai_deep_comp":
                                            continue
                                        if ck in df_i.columns:
                                            df_i.at[i_r, ck] = str(cv)
                                    updated_skus.append(sku_s)
                            if updated_skus:
                                atomic_write_text(INVENTORY_FILE, df_i.to_csv(index=False), encoding="utf-8-sig")
                        meta_u = {**ext_u, "ai_deep_comp": ai_d}
                        _cli_mod.upsert_inventory_valuation_meta(
                            {sku_s: meta_u},
                            _cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR),
                        )
                        with _MEM_CACHE_LOCK:
                            _INV_MEM_CACHE["mtime"] = -1.0
                        _bump_revision("inventory")

                    try:
                        record_card_valuation_audit(sku_s, {**card_in, **ai_d, **csv_u, **ext_u}, db_path=_DEFAULT_VALUATION_DB_PATH)
                    except Exception:
                        pass
                    try:
                        from Core.valuation_store import record_v2_valuation_history_snapshot

                        record_v2_valuation_history_snapshot(
                            sku_s,
                            card_in,
                            {**ai_d, **csv_u, **ext_u},
                            source_override=f"Gemini 4 ({model_id})",
                            note=f"AI Deep-Comp ({thinking_level})",
                            force=True,
                        )
                    except Exception:
                        pass

                self._send_json(
                    {
                        "ok": bool(ai_d.get("ok", True)),
                        "success": bool(ai_d.get("success", ai_d.get("ok", True))),
                        "sku": sku_s,
                        "batch_name": resolved_batch or b_name,
                        "model_id": model_id,
                        "thinking_level": thinking_level,
                        "preserved_tier_override": preserved_tier_override,
                        "analysis": ai_d,
                        **ai_d,
                        **csv_u,
                        **ext_u,
                        "updated_skus": updated_skus,
                        "ai_budget": _safe_ai_budget_summary(),
                        "quotas": _safe_quota_status(),
                    },
                    no_cache=True,
                )
            except Exception as exc:
                safe_err = scrub_secrets_from_text(str(exc))
                safe_tb = scrub_secrets_from_text(traceback.format_exc())
                _log_master_safe(
                    "VALUATION_AI",
                    f"POST /api/valuation/ai-deep-comp post-process failed for SKU={sku_s or '?'}: {safe_err}\n{safe_tb}",
                    level="ERROR",
                )
                self._send_json({"ok": False, "success": False, "error": safe_err, "quotas": _safe_quota_status()}, status=500, no_cache=True)
            return

        if route == "/api/valuation/v2/apply-tier" and isinstance(payload, dict):
            from Core.pricing_policy import compute_valuation_math, load_pricing_policy
            from Core.valuation_engine import get_card_valuation_audit, record_card_valuation_audit
            from Core.valuation_store import record_valuation_snapshot

            sku_s = str(payload.get("sku") or payload.get("SKU") or "").strip()
            b_name = str(payload.get("batch_name") or payload.get("batchName") or "").strip()
            raw_tier = str(payload.get("tier") or "").strip().lower()
            tier_map = {
                "quick_liquidation_usd": "quick_liquidation_usd",
                "tier_a": "quick_liquidation_usd",
                "a": "quick_liquidation_usd",
                "market_clearing_bin_obo_usd": "market_clearing_bin_obo_usd",
                "tier_b": "market_clearing_bin_obo_usd",
                "b": "market_clearing_bin_obo_usd",
                "patient_breakout_ask_usd": "patient_breakout_ask_usd",
                "tier_c": "patient_breakout_ask_usd",
                "c": "patient_breakout_ask_usd",
            }
            canon_tier = tier_map.get(raw_tier)
            if not sku_s or not canon_tier:
                self._send_json({"ok": False, "success": False, "error": "Valid 'sku' and 'tier' (quick_liquidation_usd | market_clearing_bin_obo_usd | patient_breakout_ask_usd) are required."}, status=400, no_cache=True)
                return

            card_row, source_kind, resolved_batch = _resolve_card_by_sku_across_hub(sku_s, batch_name=b_name)
            if not card_row:
                self._send_json({"ok": False, "success": False, "error": f"SKU not found: {sku_s}"}, status=404, no_cache=True)
                return

            pol = load_pricing_policy()
            audit_d = get_card_valuation_audit(sku_s, db_path=_DEFAULT_VALUATION_DB_PATH) or {}
            v2_math = audit_d.get("v2_valuation") if isinstance(audit_d.get("v2_valuation"), dict) else compute_valuation_math(card_row, policy=pol)
            rec_prices = v2_math.get("recommended_list_prices") or {}

            explicit_p = payload.get("price")
            try:
                applied_price = round(float(explicit_p), 2) if explicit_p is not None else round(float(rec_prices.get(canon_tier) or 0.0), 2)
            except Exception:
                applied_price = 0.0
            if applied_price <= 0.0:
                self._send_json({"ok": False, "success": False, "error": f"No valid positive price for tier {canon_tier}"}, status=400, no_cache=True)
                return

            import pandas as pd
            updated_csv = False
            if source_kind == "batch" and resolved_batch:
                b_dir = BATCHES_DIR / resolved_batch
                man_p = b_dir / "Batch_Inventory_Manifest.csv"
                if man_p.is_file():
                    with interprocess_file_lock(b_dir / ".manifest_flush.lock"):
                        df_m = pd.read_csv(man_p, dtype=str, keep_default_na=False)
                        if "Rec_Sale_Price" not in df_m.columns:
                            df_m["Rec_Sale_Price"] = ""
                        for i_r, r_m in df_m.iterrows():
                            if str(r_m.get("SKU") or "").strip() == sku_s:
                                df_m.at[i_r, "Rec_Sale_Price"] = f"{applied_price:.2f}"
                                updated_csv = True
                        if updated_csv:
                            atomic_write_text(man_p, df_m.to_csv(index=False), encoding="utf-8-sig")
                        meta_p = b_dir / "batch_items_metadata.json"
                        try:
                            fm_t: dict[str, dict] = {}
                            if meta_p.is_file():
                                rm_t = json.loads(meta_p.read_text(encoding="utf-8-sig"))
                                if isinstance(rm_t, dict):
                                    fm_t = {str(k).strip(): dict(v) for k, v in rm_t.items() if isinstance(v, dict)}
                            cur_mt = dict(fm_t.get(sku_s) or {})
                            cur_mt.update({
                                "applied_tier": canon_tier,
                                "applied_tier_price": applied_price,
                                "manual_tier_override": True,
                                "Suggested_List_Price": applied_price,
                            })
                            fm_t[sku_s] = cur_mt
                            atomic_write_text(meta_p, json.dumps(fm_t, indent=2, ensure_ascii=False), encoding="utf-8")
                        except Exception:
                            pass
                    _bump_revision("batches")
            elif source_kind == "inventory" and INVENTORY_FILE.exists():
                import cli as _cli_mod

                with interprocess_file_lock(INVENTORY_FILE.with_suffix(".csv.lock")):
                    df_i = pd.read_csv(INVENTORY_FILE, dtype=str, keep_default_na=False)
                    if "Rec_Sale_Price" not in df_i.columns:
                        df_i["Rec_Sale_Price"] = ""
                    for i_r, r_i in df_i.iterrows():
                        if str(r_i.get("SKU") or "").strip() == sku_s:
                            df_i.at[i_r, "Rec_Sale_Price"] = f"{applied_price:.2f}"
                            updated_csv = True
                    if updated_csv:
                        atomic_write_text(INVENTORY_FILE, df_i.to_csv(index=False), encoding="utf-8-sig")
                _cli_mod.upsert_inventory_valuation_meta(
                    {
                        sku_s: {
                            "applied_tier": canon_tier,
                            "applied_tier_price": applied_price,
                            "manual_tier_override": True,
                            "Suggested_List_Price": applied_price,
                        }
                    },
                    _cli_mod.get_inventory_valuation_meta_path(CACHE_SYSTEM_DIR),
                )
                with _MEM_CACHE_LOCK:
                    _INV_MEM_CACHE["mtime"] = -1.0
                _bump_revision("inventory")

            raw_p = card_row.get("Raw_Price") or v2_math.get("fmv_usd")
            snap_entry = record_valuation_snapshot(
                sku_s,
                {
                    "raw_value": raw_p,
                    "psa_value": card_row.get("PSA_10_Price"),
                    "bgs_value": card_row.get("BGS_9_5_Price"),
                    "active_value": applied_price,
                    "value_kind": "value",
                    "source": f"v2_tier:{canon_tier}",
                    "note": f"Applied {canon_tier} (${applied_price:.2f})",
                },
                force=True,
            )
            try:
                updated_audit = dict(audit_d) if audit_d else dict(card_row)
                updated_audit["Rec_Sale_Price"] = applied_price
                updated_audit["Suggested_List_Price"] = applied_price
                updated_audit["applied_tier"] = canon_tier
                updated_audit["v2_valuation"] = v2_math
                record_card_valuation_audit(sku_s, updated_audit, db_path=_DEFAULT_VALUATION_DB_PATH)
            except Exception:
                pass

            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "sku": sku_s,
                    "tier": canon_tier,
                    "applied_price_usd": applied_price,
                    "source_kind": source_kind,
                    "batch_name": resolved_batch,
                    "updated_csv": updated_csv,
                    "history_snapshot": snap_entry,
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/thesaurus/overrides" and isinstance(payload, dict):
            from Core.player_thesaurus import (
                get_player_thesaurus_overrides_path,
                load_player_thesaurus_overrides,
                normalize_player_key,
                save_player_thesaurus_overrides,
            )

            if isinstance(payload.get("players"), dict):
                saved_p = save_player_thesaurus_overrides({"players": payload["players"]})
            else:
                curr_ovr = load_player_thesaurus_overrides()
                players_map = dict(curr_ovr.get("players") or {})
                p_name = str(payload.get("player") or "").strip()
                act = str(payload.get("action") or "upsert").strip().lower()
                if not p_name:
                    self._send_json({"ok": False, "success": False, "error": "Provide 'players' dict or 'player' name."}, status=400, no_cache=True)
                    return
                if act == "delete":
                    p_norm = normalize_player_key(p_name)
                    for k_ex in [k for k in players_map if normalize_player_key(k) == p_norm or k == p_name]:
                        players_map.pop(k_ex, None)
                else:
                    entry = payload.get("entry") if isinstance(payload.get("entry"), dict) else {
                        k: v for k, v in payload.items() if k not in ("player", "action")
                    }
                    players_map[p_name] = entry
                saved_p = save_player_thesaurus_overrides({"players": players_map})

            _safe_trigger_settings_snapshot("player_thesaurus_overrides")
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "overrides": load_player_thesaurus_overrides(),
                    "path": str(saved_p or get_player_thesaurus_overrides_path()),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/thesaurus/refresh":
            import cli as _cli_mod
            from Core.player_thesaurus import refresh_player_benchmark_medians, refresh_player_thesaurus_from_records

            p_in = payload if isinstance(payload, dict) else {}
            if bool(p_in.get("background", False)):
                res_job = _cli_mod.start_or_queue_background_job(
                    job_type="thesaurus_refresh",
                    title="Refresh Player Comps Thesaurus",
                    payload=p_in,
                    lane=None,
                    execution_mode="queue",
                )
                if _send_duplicate_job_409(self, res_job, "thesaurus_refresh"):
                    return
                self._send_json({"ok": True, "success": True, "mode": "background", "asyncJob": True, **res_job}, no_cache=True)
                return

            recs = _get_cached_inventory_records()
            th_res = refresh_player_thesaurus_from_records(recs, db_path=_DEFAULT_VALUATION_DB_PATH)
            bm_res = refresh_player_benchmark_medians(recs, db_path=_DEFAULT_VALUATION_DB_PATH)
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "mode": "instant",
                    "clusters_written": int(th_res.get("clusters_written") or 0),
                    "benchmarks_written": int(bm_res.get("benchmarks_written") or 0),
                    "overrides_loaded": int(th_res.get("overrides_loaded") or 0),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/comc-feeds" and isinstance(payload, dict):
            from Core.comc_rss_engine import add_or_update_comc_rss_feed, get_comc_set_floors_summary, list_comc_rss_feeds

            raw_url = str(payload.get("url") or payload.get("feed_url") or payload.get("source_url") or "").strip()
            if not raw_url:
                self._send_json({"ok": False, "success": False, "error": "Missing COMC feed URL."}, status=400)
                return
            try:
                feed = add_or_update_comc_rss_feed(
                    raw_url,
                    set_name=str(payload.get("set_name") or "").strip(),
                    subset_hint=str(payload.get("subset_hint") or "").strip(),
                    ttl_minutes=int(float(payload.get("ttl_minutes") or 60)),
                    enabled=bool(payload.get("enabled", True)),
                    db_path=_DEFAULT_VALUATION_DB_PATH,
                )
            except ValueError as ve:
                self._send_json({"ok": False, "success": False, "error": str(ve)}, status=400)
                return
            _safe_trigger_settings_snapshot("comc_rss_feeds_updated")
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "feed": feed,
                    "feeds": list_comc_rss_feeds(db_path=_DEFAULT_VALUATION_DB_PATH),
                    "summary": get_comc_set_floors_summary(db_path=_DEFAULT_VALUATION_DB_PATH),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/comc-feeds/discover":
            import cli as _cli_mod
            from Core.comc_rss_engine import (
                discover_comc_feeds_for_tracked_sets,
                get_comc_set_floors_summary,
                list_comc_rss_feeds,
            )

            p_in = payload if isinstance(payload, dict) else {}
            set_names = p_in.get("set_names") if isinstance(p_in.get("set_names"), list) else (
                [str(p_in["set_name"]).strip()] if p_in.get("set_name") else None
            )
            force_disc = bool(p_in.get("force", False))
            if bool(p_in.get("background", False)):
                res_job = _cli_mod.start_or_queue_background_job(
                    job_type="comc_rss_discover",
                    title="Auto-Discover COMC Feeds for Tracked Sets",
                    payload={"set_names": set_names, "force": force_disc},
                    lane=None,
                    execution_mode="queue",
                )
                if _send_duplicate_job_409(self, res_job, "comc_rss_discover"):
                    return
                self._send_json({"ok": True, "success": True, "mode": "background", "asyncJob": True, **res_job}, no_cache=True)
                return

            disc_res = discover_comc_feeds_for_tracked_sets(
                set_names=set_names,
                force=force_disc,
                transport=_DEFAULT_COMC_RSS_TRANSPORT,
                db_path=_DEFAULT_VALUATION_DB_PATH,
            )
            self._send_json(
                {
                    **disc_res,
                    "success": True,
                    "mode": "instant",
                    "feeds": list_comc_rss_feeds(db_path=_DEFAULT_VALUATION_DB_PATH),
                    "summary": get_comc_set_floors_summary(db_path=_DEFAULT_VALUATION_DB_PATH),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/comc-feeds/sync":
            import cli as _cli_mod
            from Core.comc_rss_engine import (
                format_comc_sync_summary_message,
                get_comc_set_floors_summary,
                list_comc_rss_feeds,
                sync_all_comc_rss_feeds,
            )

            p_in = payload if isinstance(payload, dict) else {}
            feed_ids = p_in.get("feed_ids") if isinstance(p_in.get("feed_ids"), list) else (
                [str(p_in["feed_id"]).strip()] if p_in.get("feed_id") else None
            )
            force_sync = bool(p_in.get("force", False))
            if bool(p_in.get("background", False)):
                res_job = _cli_mod.start_or_queue_background_job(
                    job_type="comc_rss_sync",
                    title="Sync COMC RSS Level-1 Floors",
                    payload={"feed_ids": feed_ids, "force": force_sync},
                    lane=None,
                    execution_mode="queue",
                )
                if _send_duplicate_job_409(self, res_job, "comc_rss_sync"):
                    return
                self._send_json({"ok": True, "success": True, "mode": "background", "asyncJob": True, **res_job}, no_cache=True)
                return

            sync_res = sync_all_comc_rss_feeds(
                feed_ids=feed_ids,
                force=force_sync,
                transport=_DEFAULT_COMC_RSS_TRANSPORT,
                db_path=_DEFAULT_VALUATION_DB_PATH,
            )
            self._send_json(
                {
                    **sync_res,
                    "message": str(sync_res.get("message") or format_comc_sync_summary_message(sync_res)),
                    "success": True,
                    "mode": "instant",
                    "feeds": list_comc_rss_feeds(db_path=_DEFAULT_VALUATION_DB_PATH),
                    "summary": get_comc_set_floors_summary(db_path=_DEFAULT_VALUATION_DB_PATH),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/comc-feeds/upload" and isinstance(payload, dict):
            import base64 as _b64
            from Core.comc_rss_engine import get_comc_set_floors_summary, ingest_comc_rss_file

            mp_files = payload.get("_multipart_files") if isinstance(payload.get("_multipart_files"), dict) else {}
            mp_entry = None
            for cand_k in ("file", "rss", "xml", "document", "upload"):
                if isinstance(mp_files.get(cand_k), dict):
                    mp_entry = mp_files[cand_k]
                    break
            if mp_entry is None and mp_files:
                first_v = next(iter(mp_files.values()), None)
                if isinstance(first_v, dict):
                    mp_entry = first_v

            raw_bytes: Optional[bytes] = None
            filename = str(payload.get("filename") or payload.get("fileName") or "").strip()
            if isinstance(mp_entry, dict) and mp_entry.get("bytes"):
                raw_bytes = bytes(mp_entry["bytes"])
                if not filename:
                    filename = str(mp_entry.get("filename") or "").strip()
            elif payload.get("content_base64") or payload.get("contentBase64"):
                b64_raw = str(payload.get("content_base64") or payload.get("contentBase64") or "").strip()
                if "," in b64_raw and b64_raw.lower().startswith("data:"):
                    b64_raw = b64_raw.split(",", 1)[1]
                try:
                    raw_bytes = _b64.b64decode(b64_raw)
                except Exception as exc:
                    self._send_json({"ok": False, "success": False, "error": f"Invalid base64 payload: {exc}"}, status=400)
                    return
            elif payload.get("xml") or payload.get("raw_xml") or payload.get("raw_text"):
                raw_bytes = str(payload.get("xml") or payload.get("raw_xml") or payload.get("raw_text") or "").encode("utf-8")

            if not raw_bytes:
                self._send_json({"ok": False, "success": False, "error": "Missing .rss/.xml file, content_base64, or xml payload."}, status=400)
                return

            try:
                ing_res = ingest_comc_rss_file(
                    raw_bytes,
                    filename=filename or "uploaded_feed.rss",
                    set_name_hint=str(payload.get("set_name") or "").strip(),
                    subset_hint=str(payload.get("subset_hint") or "").strip(),
                    db_path=_DEFAULT_VALUATION_DB_PATH,
                )
            except ValueError as ve:
                self._send_json({"ok": False, "success": False, "error": str(ve)}, status=400)
                return
            self._send_json(
                {
                    **ing_res,
                    "success": True,
                    "summary": get_comc_set_floors_summary(db_path=_DEFAULT_VALUATION_DB_PATH),
                },
                no_cache=True,
            )
            return

        if route == "/api/settings/ui-prefs" and isinstance(payload, dict):
            from Core.settings_backup import save_ui_preferences
            saved_ui = save_ui_preferences(payload)
            _safe_trigger_settings_snapshot("ui_prefs_saved")
            self._send_json({"success": True, "prefs": saved_ui}, no_cache=True)
            return

        if route == "/api/settings/backups/create":
            try:
                from Core.sqlite_store import flush_inventory_csv_mirror

                flush_inventory_csv_mirror(force=True)
            except Exception:
                pass
            from Core.settings_backup import create_snapshot, list_snapshots, save_backup_prefs
            p_in = payload if isinstance(payload, dict) else {}
            if "sync_to_gdrive" in p_in or "gdrive_backup_dir" in p_in:
                pref_patch = {}
                if "sync_to_gdrive" in p_in:
                    pref_patch["sync_to_gdrive"] = bool(p_in["sync_to_gdrive"])
                if "gdrive_backup_dir" in p_in:
                    pref_patch["gdrive_backup_dir"] = str(p_in["gdrive_backup_dir"] or "").strip()
                save_backup_prefs(pref_patch)
            snap_res = create_snapshot(reason=str(p_in.get("reason") or "manual"))
            self._send_json({"success": True, "snapshot": snap_res, "backups": list_snapshots()}, no_cache=True)
            return

        if route == "/api/settings/backups/diff" and isinstance(payload, dict):
            from Core.settings_backup import collect_current_settings, diff_settings, load_snapshot, sanitize_settings_payload
            try:
                cur = collect_current_settings()
                if isinstance(payload.get("payload"), dict):
                    env_p = payload["payload"]
                    if not isinstance(env_p.get("sections"), dict):
                        raise ValueError("Snapshot payload missing 'sections'")
                    tgt_sections = sanitize_settings_payload(env_p["sections"])
                    meta = {
                        "snapshot_id": str(env_p.get("snapshot_id") or "import"),
                        "created_at": str(env_p.get("created_at") or ""),
                        "app_version": str(env_p.get("app_version") or ""),
                        "reason": str(env_p.get("reason") or "import"),
                    }
                else:
                    sid = str(payload.get("snapshot_id") or "latest").strip()
                    snap_obj = load_snapshot(sid)
                    tgt_sections = snap_obj.get("sections") or {}
                    meta = {
                        "snapshot_id": str(snap_obj.get("snapshot_id") or sid),
                        "created_at": str(snap_obj.get("created_at") or ""),
                        "app_version": str(snap_obj.get("app_version") or ""),
                        "reason": str(snap_obj.get("reason") or ""),
                    }
                diff_rows = diff_settings(cur, tgt_sections)
                self._send_json({
                    "success": True,
                    "diff": diff_rows,
                    "changed_count": len(diff_rows),
                    "snapshot_meta": meta,
                }, no_cache=True)
            except (FileNotFoundError, ValueError) as exc:
                self._send_json({"success": False, "error": str(exc)}, status=404 if isinstance(exc, FileNotFoundError) else 400)
            return

        if route == "/api/settings/backups/restore" and isinstance(payload, dict):
            from Core.settings_backup import list_snapshots, restore_snapshot
            try:
                sid = str(payload.get("snapshot_id") or "latest").strip()
                secs = payload.get("sections") if isinstance(payload.get("sections"), list) else None
                res = restore_snapshot(sid, sections_filter=secs)
                self._send_json({**res, "backups": list_snapshots()}, no_cache=True)
            except (FileNotFoundError, ValueError) as exc:
                self._send_json({"success": False, "error": str(exc)}, status=404 if isinstance(exc, FileNotFoundError) else 400)
            return

        if route == "/api/settings/backups/import" and isinstance(payload, dict):
            from Core.settings_backup import import_snapshot, list_snapshots
            try:
                raw_snap = payload.get("snapshot") if isinstance(payload.get("snapshot"), dict) else payload
                apply_flag = bool(payload.get("apply", False))
                res = import_snapshot(raw_snap, apply=apply_flag)
                self._send_json({**res, "backups": list_snapshots()}, no_cache=True)
            except ValueError as exc:
                self._send_json({"success": False, "error": str(exc)}, status=400)
            return

        self._send_json({"success": False, "error": f"Not found: {route}"}, status=404)

    def do_PATCH(self):
        t0, route_p, query_s, client_ip = self._begin_request_log_context()
        try:
            self._do_patch_inner()
        except Exception as exc:
            if _is_benign_socket_disconnect(exc):
                return
            self._last_http_status = 500
            tb_s = traceback.format_exc()
            traceback.print_exc()
            _log_backend_exception_safe(f"HTTP PATCH {route_p}", exc, tb_str=tb_s)
            try:
                self._send_json({"ok": False, "success": False, "error": f"Internal server error: {exc}"}, status=500)
            except Exception:
                pass
        finally:
            self._finish_request_log(t0, route_p, query_s, client_ip, default_method="PATCH")

    def _do_patch_inner(self):
        if not self._enforce_remote_bearer_auth():
            return
        parsed = urlparse(self.path)
        route = unquote(parsed.path)
        try:
            from Core.maintenance_scheduler import record_user_activity

            record_user_activity(route, source="http")
        except Exception:
            pass
        payload = {}
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except Exception:
            length = 0
        if length > 0:
            try:
                raw_body = self.rfile.read(length).decode("utf-8")
                if raw_body.strip():
                    payload = json.loads(raw_body)
            except Exception:
                self._send_json({"ok": False, "success": False, "error": "Invalid JSON body"}, status=400)
                return
        if not isinstance(payload, dict):
            self._send_json({"ok": False, "success": False, "error": "JSON object body required"}, status=400)
            return

        if route.startswith("/api/inventory/"):
            sku_seg = route[len("/api/inventory/") :].strip("/")
            if sku_seg and "/" not in sku_seg:
                updates_obj = payload.get("updates") if isinstance(payload.get("updates"), dict) else payload
                confirm_audit_flag = bool(payload.get("confirm_audit", False))
                st_p, res_p = _apply_inventory_sku_patches(
                    [{
                        "sku": sku_seg,
                        "updates": updates_obj,
                        "confirm_deviation": bool(payload.get("confirm_deviation", False)),
                        "manual_subset_override": bool(payload.get("manual_subset_override", False)),
                        "confirm_audit": confirm_audit_flag,
                    }],
                    default_confirm_deviation=bool(payload.get("confirm_deviation", False)),
                    default_manual_subset_override=bool(payload.get("manual_subset_override", False)),
                    default_confirm_audit=confirm_audit_flag,
                    require_existing_sku=True,
                )
                if st_p == 200 and res_p.get("rows"):
                    row_out = res_p["rows"][0]
                    self._send_json({
                        "ok": True,
                        "success": True,
                        "sku": sku_seg,
                        "row": row_out,
                        "warnings": res_p.get("warnings") or [],
                        "renamed_files": int(res_p.get("renamed_files") or 0),
                        "renamedFiles": int(res_p.get("renamed_files") or 0),
                        "elapsed_ms": res_p.get("elapsed_ms", 0.0),
                        "csv_flush_queued": bool(res_p.get("csv_flush_queued", True)),
                        "audit_removed": bool(res_p.get("audit_removed", False)),
                        "audit_confirmed_at": str(res_p.get("audit_confirmed_at") or ""),
                    }, status=200, no_cache=True)
                    return
                self._send_json(res_p, status=st_p, no_cache=True)
                return

        self._send_json({"ok": False, "success": False, "error": f"Not found: {route}"}, status=404)

    def do_PUT(self):
        t0, route_p, query_s, client_ip = self._begin_request_log_context()
        try:
            self._do_put_inner()
        except Exception as exc:
            if _is_benign_socket_disconnect(exc):
                return
            self._last_http_status = 500
            tb_s = traceback.format_exc()
            traceback.print_exc()
            _log_backend_exception_safe(f"HTTP PUT {route_p}", exc, tb_str=tb_s)
            try:
                self._send_json({"ok": False, "success": False, "error": f"Internal server error: {exc}"}, status=500)
            except Exception:
                pass
        finally:
            self._finish_request_log(t0, route_p, query_s, client_ip, default_method="PUT")

    def _do_put_inner(self):
        if not self._enforce_remote_bearer_auth():
            return
        parsed = urlparse(self.path)
        route = unquote(parsed.path)
        query = parse_qs(parsed.query)
        try:
            from Core.maintenance_scheduler import record_user_activity

            record_user_activity(route, source="http")
        except Exception:
            pass
        payload = {}
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except Exception:
            length = 0
        if length > 0:
            try:
                raw_body = self.rfile.read(length).decode("utf-8")
                if raw_body.strip():
                    payload = json.loads(raw_body)
            except Exception:
                self._send_json({"ok": False, "success": False, "error": "Invalid JSON body"}, status=400)
                return
            _list_ok_put = {
                "/api/inventory",
                "/api/config/tracked-sets",
                "/api/config/set-cart",
                "/api/schedules",
                "/api/scope-filters/preview-count",
            }
            if not isinstance(payload, dict) and not (isinstance(payload, list) and route in _list_ok_put):
                self._send_json({"ok": False, "success": False, "error": "Invalid JSON object payload"}, status=400)
                return

        if route.startswith("/api/scope-filters"):
            try:
                from Core.scope_filters import handle_scope_filter_http_request

                sf_res = handle_scope_filter_http_request(
                    "PUT", route, query, payload if isinstance(payload, (dict, list)) else {}
                )
                if sf_res is not None:
                    st_code, st_body = sf_res
                    self._send_json(st_body, status=int(st_code), no_cache=True)
                    return
            except ImportError:
                self._send_json({"ok": False, "success": False, "error": "scope_filters module unavailable"}, status=501)
                return

        if self._maybe_dispatch_undo_memory_route("PUT", route, query, payload if isinstance(payload, dict) else {}):
            return

        if route == "/api/valuation/policy" and isinstance(payload, dict):
            from Core.pricing_policy import (
                _apply_flat_policy_aliases,
                _deep_merge_dict,
                load_pricing_policy,
                save_pricing_policy,
                validate_pricing_policy_updates,
            )

            updates_obj = payload.get("policy") if isinstance(payload.get("policy"), dict) else {
                k: v for k, v in payload.items() if k not in ("preview_only", "preview_params")
            }
            is_valid, val_err = validate_pricing_policy_updates(updates_obj)
            if not is_valid:
                self._send_json({"ok": False, "success": False, "error": val_err or "Invalid valuation policy."}, status=400, no_cache=True)
                return
            preview_params = payload.get("preview_params") if isinstance(payload.get("preview_params"), dict) else payload
            if bool(payload.get("preview_only", False)):
                cand_pol = _deep_merge_dict(load_pricing_policy(), updates_obj)
                _apply_flat_policy_aliases(cand_pol, updates_obj)
                self._send_json(
                    {
                        "ok": True,
                        "success": True,
                        "preview_only": True,
                        "policy": cand_pol,
                        "preview": _build_policy_live_preview(cand_pol, preview_params),
                    },
                    no_cache=True,
                )
                return
            saved_pol = save_pricing_policy(updates_obj)
            _safe_trigger_settings_snapshot("pricing_policy")
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "policy": saved_pol,
                    "preview": _build_policy_live_preview(saved_pol, preview_params),
                },
                no_cache=True,
            )
            return

        self._send_json({"ok": False, "success": False, "error": f"Not found: {route}"}, status=404)

    def do_DELETE(self):
        t0, route_p, query_s, client_ip = self._begin_request_log_context()
        try:
            self._do_delete_inner()
        except Exception as exc:
            if _is_benign_socket_disconnect(exc):
                return
            self._last_http_status = 500
            tb_s = traceback.format_exc()
            traceback.print_exc()
            _log_backend_exception_safe(f"HTTP DELETE {route_p}", exc, tb_str=tb_s)
            try:
                self._send_json({"ok": False, "success": False, "error": f"Internal server error: {exc}"}, status=500)
            except Exception:
                pass
        finally:
            self._finish_request_log(t0, route_p, query_s, client_ip, default_method="DELETE")

    def _do_delete_inner(self):
        parsed = urlparse(self.path)
        route = unquote(parsed.path)
        query = parse_qs(parsed.query)
        try:
            from Core.maintenance_scheduler import record_user_activity

            record_user_activity(route, source="http")
        except Exception:
            pass
        if route == "/api/security/mobile-session":
            from Core.secret_vault import delete_mobile_session_ticket

            hdrs = getattr(self, "headers", None)
            cookie_hdr = str(hdrs.get("Cookie") or "").strip() if hdrs is not None else ""
            sess_ticket = _extract_mobile_session_cookie(cookie_hdr)
            deleted = delete_mobile_session_ticket(sess_ticket) if sess_ticket else False
            clear_cookie_hdr = f"{_MOBILE_SESSION_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
            self._send_json(
                {"ok": True, "success": True, "cleared": True, "deleted": bool(deleted)},
                no_cache=True,
                extra_headers={"Set-Cookie": clear_cookie_hdr},
            )
            return
        if not self._enforce_remote_bearer_auth():
            return
        payload = {}
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except Exception:
            length = 0
        if length > 0:
            try:
                raw_body = self.rfile.read(length).decode("utf-8")
                if raw_body.strip():
                    payload = json.loads(raw_body)
            except Exception:
                self._send_json({"success": False, "error": "Invalid JSON body"}, status=400)
                return
            if not isinstance(payload, dict):
                self._send_json({"ok": False, "success": False, "error": "Invalid JSON object payload"}, status=400)
                return

        if route.startswith("/api/security/secrets/"):
            from Core.secret_vault import canonicalize_secret_key, delete_secret

            raw_prov = route[len("/api/security/secrets/"):].strip().strip("/")
            try:
                canon_k = canonicalize_secret_key(raw_prov)
            except ValueError as ve:
                self._send_json({"ok": False, "success": False, "error": str(ve)}, status=400)
                return
            deleted = delete_secret(canon_k)
            _log_ui_action_to_file("Security", f"Deleted API Secret ({canon_k})", f"deleted={deleted}")
            self._send_json(
                {
                    **_build_security_secrets_status_payload(),
                    "provider": canon_k,
                    "deleted": bool(deleted),
                },
                no_cache=True,
            )
            return

        if route.startswith("/api/security/mobile-devices/"):
            from Core.secret_vault import revoke_mobile_device

            dev_id = route[len("/api/security/mobile-devices/"):].strip().strip("/")
            if not dev_id:
                self._send_json({"ok": False, "success": False, "error": "Missing device_id"}, status=400)
                return
            revoked = revoke_mobile_device(dev_id)
            if not revoked:
                self._send_json(
                    {
                        "ok": False,
                        "success": False,
                        "error": f"Mobile device not found: {dev_id}",
                        "mobile_devices": _safe_public_mobile_devices(),
                    },
                    status=404,
                    no_cache=True,
                )
                return
            _log_ui_action_to_file("Security", f"Revoked Mobile Device ({dev_id})")
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "device_id": dev_id,
                    "revoked": True,
                    "mobile_devices": _safe_public_mobile_devices(),
                },
                no_cache=True,
            )
            return

        if route == "/api/valuation/comc-feeds" or route.startswith("/api/valuation/comc-feeds/"):
            from Core.comc_rss_engine import delete_comc_rss_feed, get_comc_set_floors_summary, list_comc_rss_feeds

            fid = ""
            if route.startswith("/api/valuation/comc-feeds/"):
                fid = route[len("/api/valuation/comc-feeds/"):].strip().strip("/")
            if not fid:
                fid = str((query.get("feed_id") or [""])[0] or (payload.get("feed_id") if isinstance(payload, dict) else "") or "").strip()
            if not fid:
                self._send_json({"ok": False, "success": False, "error": "Missing feed_id"}, status=400)
                return
            deleted = delete_comc_rss_feed(fid, db_path=_DEFAULT_VALUATION_DB_PATH)
            _safe_trigger_settings_snapshot("comc_rss_feeds_deleted")
            self._send_json(
                {
                    "ok": True,
                    "success": True,
                    "feed_id": fid,
                    "deleted": bool(deleted),
                    "feeds": list_comc_rss_feeds(db_path=_DEFAULT_VALUATION_DB_PATH),
                    "summary": get_comc_set_floors_summary(db_path=_DEFAULT_VALUATION_DB_PATH),
                },
                no_cache=True,
            )
            return

        if route.startswith("/api/scope-filters"):
            try:
                from Core.scope_filters import handle_scope_filter_http_request

                sf_res = handle_scope_filter_http_request(
                    "DELETE", route, query, payload if isinstance(payload, dict) else {}
                )
                if sf_res is not None:
                    st_code, st_body = sf_res
                    self._send_json(st_body, status=int(st_code))
                    return
            except ImportError:
                self._send_json({"success": False, "error": "scope_filters module unavailable"}, status=501)
                return

        if self._maybe_dispatch_undo_memory_route("DELETE", route, query, payload if isinstance(payload, dict) else {}):
            return

        self._send_json({"success": False, "error": f"Not found: {route}"}, status=404)


def _find_edge_executable() -> str | None:
    """Finds Microsoft Edge executable for standalone chromeless --app desktop window fallback."""
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"),
    ]
    for cand in candidates:
        if cand and os.path.exists(cand):
            return cand
    return shutil.which("msedge")


def _bind_http_server_with_retry(
    host: str,
    port: int,
    handler_cls,
    *,
    timeout_seconds: float = 8.0,
    initial_backoff: float = 0.15,
    max_backoff: float = 0.75,
    server_cls=_QuietThreadingHTTPServer,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
):
    """Bind the HTTP server, retrying briefly on EADDRINUSE during a restart handoff."""
    deadline = monotonic_fn() + max(0.0, float(timeout_seconds))
    backoff = max(0.05, float(initial_backoff))
    attempt = 0
    while True:
        attempt += 1
        try:
            return server_cls((host, port), handler_cls)
        except OSError as exc:
            is_addr_in_use = (
                exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", 10048))
                or getattr(exc, "winerror", None) in (10048, 10013)
            )
            now = monotonic_fn()
            if not is_addr_in_use or now >= deadline:
                raise
            if attempt == 1:
                print(
                    f"  [Startup] Port {port} busy; waiting up to {timeout_seconds:.1f}s "
                    "for previous instance to release it...",
                    flush=True,
                )
            sleep_for = min(backoff, max(0.0, deadline - now))
            if sleep_for > 0:
                sleep_fn(sleep_for)
            backoff = min(float(max_backoff), backoff * 1.5)


def launch_zero_node_python_react_server(
    port: int = 5000,
    force_browser: bool = False,
    open_window: bool = True,
    wait_port_release: float = 0.0,
):
    global _ACTIVE_HTTP_SERVER, _ACTIVE_SERVER_PORT, _ACTIVE_FORCE_BROWSER, _ACTIVE_OPEN_WINDOW, _ACTIVE_WEBVIEW_WINDOW
    url = f"http://localhost:{port}"
    eff_wait = max(8.0, float(wait_port_release or os.environ.get("TABULAS_WAIT_PORT_RELEASE") or 0.0))
    if float(wait_port_release or 0.0) > 0:
        wait_for_port_available("127.0.0.1", port, timeout_s=float(wait_port_release))
    server = _bind_http_server_with_retry("127.0.0.1", port, _TabulasPythonApiAndReactHandler, timeout_seconds=eff_wait)
    _ACTIVE_HTTP_SERVER = server
    _ACTIVE_SERVER_PORT = int(port)
    _ACTIVE_FORCE_BROWSER = bool(force_browser)
    _ACTIVE_OPEN_WINDOW = bool(open_window)

    mode_banner = "SANDBOX" if _sandbox_active_safe() else "PROD"
    print("\n" + "=" * _PREFLIGHT_WIDTH)
    print(f"🚀 TABULAS CARD HUB (DESKTOP APP + FULL PYTHON REST API) IS LIVE! [{mode_banner}]")
    print(f"   Local API   : {url}")
    print(f"   Hub Dir     : {HUB_DIR}")
    print(f"   Set Library : {SET_LIBRARY_DIR}")
    print(f"   Logs Dir    : {DAILY_LOGS_ROOT}")
    print("=" * _PREFLIGHT_WIDTH)
    _log_master_safe(
        "STARTUP",
        f"Tabulas Card Hub server listening on {url}",
        extra={
            "port": int(port),
            "app_mode": _current_app_mode_safe(),
            "hub_dir": str(HUB_DIR),
            "set_library_dir": str(SET_LIBRARY_DIR),
            "daily_logs_root": str(DAILY_LOGS_ROOT),
            "open_window": bool(open_window),
            "force_browser": bool(force_browser),
        },
    )

    # Start live-lanes/jobs snapshot refresher before pre-warm so /api/jobs/live is non-blocking from t=0
    _ensure_lanes_snapshot_refresher_started()
    # Pre-warm Master Checklist, Set Directory, Inventory & Vendor JS caches asynchronously while window opens
    _start_background_cache_prewarm()
    _start_background_vendor_js_prewarm()
    _start_background_proxy_bootstrap()
    try:
        from Core.market_engine import warmup_ebay_oauth_async

        warmup_ebay_oauth_async()
    except Exception:
        pass
    try:
        from Core.compute_backend import trigger_background_hardware_probe
        trigger_background_hardware_probe(force=False)
    except Exception:
        pass
    try:
        from Core.health_checks import start_startup_health_sweep

        start_startup_health_sweep()
    except Exception:
        pass
    try:
        from Core.memory_manager import register_graceful_shutdown_hooks

        register_graceful_shutdown_hooks(server_context_provider=_build_undo_memory_server_context)
    except ImportError:
        pass
    except Exception:
        pass
    try:
        from Core.maintenance_scheduler import start_maintenance_scheduler_daemon
        start_maintenance_scheduler_daemon(poll_seconds=60, shutdown_event=_SHUTDOWN_EVENT)
    except Exception:
        pass
    try:
        wake_lanes_snapshot_refresher()
    except Exception:
        pass
    try:
        def _startup_settings_snapshot_worker():
            try:
                from Core.compute_backend import wait_for_hardware_probe
                wait_for_hardware_probe(timeout=15.0)
            except Exception:
                pass
            try:
                from Core.settings_backup import create_snapshot_if_changed
                create_snapshot_if_changed(reason="startup")
            except Exception:
                pass
        threading.Thread(
            target=_startup_settings_snapshot_worker,
            name="tabulas-startup-settings-snapshot",
            daemon=True,
        ).start()
    except Exception:
        pass

    def _teardown_resources(reason: str = "server_teardown"):
        try:
            from Core.sqlite_store import flush_inventory_csv_mirror, shutdown_sqlite_store

            flush_inventory_csv_mirror(force=True)
            shutdown_sqlite_store(flush_csv=True)
        except Exception:
            pass
        try:
            from Core.memory_manager import shutdown_all_resources

            shutdown_all_resources(
                server_context=_build_undo_memory_server_context(),
                reason=reason,
                exit_process=False,
            )
        except ImportError:
            pass
        except Exception:
            pass

    if not open_window:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            _teardown_resources()
        return

    if not force_browser:
        # Mode 1: Native Desktop App Window via pywebview (zero Chrome/browser tabs!)
        try:
            import webview
            set_windows_app_user_model_id()
            srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
            srv_thread.start()
            print("  [Window] Opening Native Desktop Window (pywebview)...")
            win = webview.create_window(
                "Tabulas Card Management Hub",
                url,
                width=1600,
                height=960,
                min_size=(1120, 720),
                background_color="#020617",
            )
            _ACTIVE_WEBVIEW_WINDOW = win

            def _on_window_closing():
                try:
                    from Core.sqlite_store import flush_inventory_csv_mirror

                    flush_inventory_csv_mirror(force=True)
                except Exception:
                    pass
                _signal_background_shutdown()

            def _on_window_closed():
                _signal_background_shutdown()

                def _force_exit_if_not_restarting():
                    if not _RESTART_IN_PROGRESS:
                        os._exit(0)

                t_wd = threading.Timer(2.0, _force_exit_if_not_restarting)
                t_wd.daemon = True
                t_wd.name = "tabulas-winclose-watchdog"
                t_wd.start()

            try:
                win_events = getattr(win, "events", None)
                if win_events is not None:
                    win_events.closing += _on_window_closing
                    win_events.closed += _on_window_closed
            except Exception:
                pass

            try:
                webview.start(func=lambda: _apply_pywebview_windows_icon(win))
            finally:
                _ACTIVE_WEBVIEW_WINDOW = None
            _signal_background_shutdown()
            _ACTIVE_HTTP_SERVER = None
            _close_http_server_bounded(server, timeout_s=1.2)
            _teardown_resources(reason="window_closed")
            if not _RESTART_IN_PROGRESS:
                os._exit(0)
            return
        except Exception as e:
            print(f"  [Window] pywebview unavailable ({e}); trying standalone Edge Desktop App window...")
            _log_master_safe(
                "WEBVIEW_INIT_ERROR",
                f"pywebview unavailable: {e}",
                level="WARNING",
                extra={"error": str(e), "traceback": traceback.format_exc()[-1500:]},
            )

        # Mode 2: Standalone Chromeless Desktop Window via MS Edge --app (not Chrome!)
        edge_exe = _find_edge_executable()
        if edge_exe:
            profile_dir = RUNTIME_DIR / ".desktop_app_profile"
            profile_dir.mkdir(parents=True, exist_ok=True)
            print(f"  [Window] Opening Standalone Desktop App Window via Edge --app ({edge_exe})...")
            edge_proc = subprocess.Popen(
                [
                    edge_exe,
                    f"--app={url}",
                    "--window-size=1600,960",
                    f"--user-data-dir={profile_dir}",
                    "--no-first-run",
                    "--disable-extensions",
                ],
                cwd=str(HUB_DIR),
            )
            try:
                from Core.memory_manager import register_frontend_pid

                register_frontend_pid(edge_proc.pid)
            except Exception:
                pass
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
                _teardown_resources()
            return

    # Mode 3: Explicit --browser flag or last-resort fallback
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        _teardown_resources()


def main():
    os.environ.setdefault("ORT_LOG_SEVERITY_LEVEL", "3")
    os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
    set_windows_app_user_model_id()
    clear_terminal_if_tty()
    setup_startup_logging()
    parser = argparse.ArgumentParser(description="Launch Tabulas Card Management Hub")
    parser.add_argument("--browser", action="store_true", help="Open in default web browser instead of standalone desktop window")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("TABULAS_PORT", 5000)),
        help="Port to bind the local server (default: TABULAS_PORT env or 5000)",
    )
    parser.add_argument("--no-open", "--no-window", dest="no_open", action="store_true", help="Start server without launching a new browser/desktop window")
    parser.add_argument("--dev-sandbox", action="store_true", help="Run App_Sandbox in Hybrid Dev/Sandbox mode (read-only Prod reference assets, Sandbox_Data writes)")
    parser.add_argument("--sandbox", action="store_true", help="Run with isolated Sandbox_Data writes")
    parser.add_argument("--wait-port-release", type=float, default=0.0, help="Seconds to wait for port release during environment handoff")
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()

    if not run_health_check():
        sys.exit(1)
    if args.check_only:
        cli_p = (
            (APP_DIR / "cli.py")
            if (APP_DIR / "cli.py").exists()
            else ((HUB_DIR / "cli.py") if (HUB_DIR / "cli.py").exists() else (_SCRIPT_DIR / "cli.py"))
        )
        subprocess.run([sys.executable, str(cli_p), "--version"], cwd=str(HUB_DIR))
        return
    launch_zero_node_python_react_server(
        port=args.port,
        force_browser=bool(args.browser),
        open_window=not bool(args.no_open),
        wait_port_release=float(args.wait_port_release or 0.0),
    )


if __name__ == "__main__":
    main()