from __future__ import annotations

"""
Core/master_logger.py — Thread-Safe & Multi-Process-Safe Daily Master Logger & Dev Tool Run Logger.

Writes structured events to:
  - Daily Master Log: `<DAILY_LOGS_ROOT>/<YYYY-MM-DD>/<YYYYMMDD>_master.log`
  - Per-Run Dev Tool Logs: `<DAILY_LOGS_ROOT>/<YYYY-MM-DD>/<YYYYMMDD>_<HHMMSS>_dev_<slug>.log`
  (v0.29.0-beta.9: `DAILY_LOGS_ROOT` == `<BASE_DIR>/Logs`, ISO day folders; legacy `Logs/Logs/YYYYMMDD` is read-only.)

Design invariants:
  1. Resolves `DAILY_LOGS_ROOT` dynamically at call time from explicit `logs_root`,
     monkeypatched `Core.config.DAILY_LOGS_ROOT` / `Core.config.BASE_DIR`, or
     `os.environ["CARDS_BASE_DIR"]` so `%TEMP%` test isolation is 100% respected.
  2. Guards in-process writes with `threading.RLock()` and retries transient Windows
     `PermissionError` / `OSError` up to 3 times (5–15ms backoff) so concurrent parent
     Hub + `slot_1..slot_8` workers never drop lines or crash.
  3. NEVER raises an uncaught exception from any logging helper (even during interpreter shutdown).
"""

from collections.abc import Callable, Sequence
from datetime import datetime
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import traceback
from typing import Any, Optional

__version__ = "0.25.0"

_MASTER_LOG_LOCK = threading.RLock()
_MAX_EXTRA_CHARS = 2400
_MAX_HTTP_ERROR_CHARS = 1200


def _resolve_daily_logs_root(logs_root: Optional[Path | str] = None) -> Path:
    """
    Resolves `DAILY_LOGS_ROOT` dynamically at call time so `%TEMP%` environment overrides
    and `pytest` `monkeypatch` overrides on `Core.config` always take immediate effect.
    """
    if logs_root is not None and str(logs_root).strip():
        return Path(logs_root)

    env_base = str(os.environ.get("CARDS_BASE_DIR") or "").strip()
    try:
        import Core.config as _cfg

        init_base = getattr(_cfg, "_INITIAL_BASE_DIR", None)
        init_dlr = (Path(init_base) / "Logs") if init_base is not None else None
        cfg_dlr = getattr(_cfg, "DAILY_LOGS_ROOT", None)
        cfg_base = getattr(_cfg, "BASE_DIR", None)

        # 1. Explicit monkeypatch on Core.config.DAILY_LOGS_ROOT
        if cfg_dlr is not None and init_dlr is not None and Path(cfg_dlr) != init_dlr:
            return Path(cfg_dlr)

        # 2. Explicit monkeypatch on Core.config.BASE_DIR
        if cfg_base is not None and init_base is not None and Path(cfg_base) != Path(init_base):
            return Path(cfg_base) / "Logs"

        # 3. Runtime / test override on CARDS_BASE_DIR environment variable
        if env_base:
            return Path(env_base) / "Logs"

        # 4. Configured default DAILY_LOGS_ROOT
        if cfg_dlr is not None:
            return Path(cfg_dlr)
    except Exception:
        if env_base:
            return Path(env_base) / "Logs"

    return Path(tempfile.gettempdir()) / "tabulas_fallback_logs"


def get_daily_master_log_dir(
    now: Optional[datetime] = None,
    logs_root: Optional[Path | str] = None,
) -> Path:
    """Returns `<DAILY_LOGS_ROOT>/<YYYY-MM-DD>` (ISO, v0.29.0-beta.9 C5) and ensures the directory exists."""
    dt = now if isinstance(now, datetime) else datetime.now()
    root = _resolve_daily_logs_root(logs_root=logs_root)
    day_dir = root / dt.strftime("%Y-%m-%d")
    try:
        day_dir.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return day_dir


def get_daily_log_dir(
    dt: Optional[datetime] = None,
    logs_root: Optional[Path | str] = None,
) -> Path:
    """Contract C5 helper: `DAILY_LOGS_ROOT / 'YYYY-MM-DD'` (created on demand, `%TEMP%`-override aware)."""
    return get_daily_master_log_dir(now=dt, logs_root=logs_root)


def get_master_log_path(
    now: Optional[datetime] = None,
    logs_root: Optional[Path | str] = None,
) -> Path:
    """Returns `<DAILY_LOGS_ROOT>/<YYYYMMDD>/<YYYYMMDD>_master.log`."""
    dt = now if isinstance(now, datetime) else datetime.now()
    day_dir = get_daily_master_log_dir(now=dt, logs_root=logs_root)
    return day_dir / f"{dt.strftime('%Y%m%d')}_master.log"


def sanitize_tool_slug(tool_name: str) -> str:
    """Normalizes an arbitrary tool label into a clean filesystem-safe lowercase slug."""
    try:
        raw = str(tool_name or "tool").strip().lower()
        slug = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
        return slug[:64] if slug else "tool"
    except Exception:
        return "tool"


def _dev_file_slug(tool_slug: str) -> str:
    slug = sanitize_tool_slug(tool_slug)
    if slug.startswith("dev_") and len(slug) > 4:
        return slug[4:]
    return slug


def _format_timestamp_ms(dt: Optional[datetime] = None) -> str:
    cur = dt if isinstance(dt, datetime) else datetime.now()
    return f"{cur.strftime('%Y-%m-%d %H:%M:%S')}.{cur.microsecond // 1000:03d}"


def _compact_json(data: Any, max_chars: int = _MAX_EXTRA_CHARS) -> str:
    if data is None:
        return ""
    try:
        if isinstance(data, (bytes, bytearray)):
            txt = data.decode("utf-8", errors="replace")
            raw = json.dumps(txt, ensure_ascii=False)
        elif isinstance(data, str):
            raw = data
        else:
            raw = json.dumps(data, default=str, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        try:
            raw = str(data)
        except Exception:
            return ""
    raw = raw.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")
    if max_chars > 0 and len(raw) > max_chars:
        return raw[: max_chars - 15] + "...[truncated]"
    return raw


def _clean_single_line(text: Any) -> str:
    try:
        s = str(text if text is not None else "")
    except Exception:
        return ""
    return s.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")


def _append_text_with_retry(
    target_path: Path,
    payload: str,
    *,
    fsync_file: bool = False,
) -> bool:
    """
    Thread-safe and multi-process-resilient UTF-8 append helper with brief Windows
    `PermissionError` / `OSError` backoff (up to 3 attempts, 6–15ms).
    """
    if not payload:
        return True
    from Core.config import assert_pytest_prod_write_blocked
    assert_pytest_prod_write_blocked(target_path, operation="master_logger_append")
    try:
        from Core.secret_vault import scrub_secrets_from_text

        payload = scrub_secrets_from_text(payload)
    except Exception:
        pass
    backoffs = (0.006, 0.011, 0.015)
    with _MASTER_LOG_LOCK:
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        for attempt in range(3):
            try:
                with open(target_path, "a", encoding="utf-8", errors="replace") as fh:
                    fh.write(payload)
                    fh.flush()
                    if fsync_file:
                        try:
                            os.fsync(fh.fileno())
                        except OSError:
                            pass
                return True
            except (PermissionError, OSError):
                if attempt < 2:
                    try:
                        time.sleep(backoffs[attempt])
                    except Exception:
                        pass
            except Exception:
                return False
    return False


def log_master_event(
    category: str,
    message: str,
    *,
    level: str = "INFO",
    extra: Optional[dict[str, Any]] = None,
    source: str = "hub",
    logs_root: Optional[Path | str] = None,
) -> Optional[Path]:
    """
    Appends a structured event line to `<DAILY_LOGS_ROOT>/<YYYYMMDD>/<YYYYMMDD>_master.log`:
      `[YYYY-MM-DD HH:MM:SS.mmm] [PID:<pid>:<thread>] [<LEVEL>] [<CATEGORY>] <message>`
    Never raises an uncaught exception.
    """
    try:
        now_dt = datetime.now()
        log_path = get_master_log_path(now=now_dt, logs_root=logs_root)
        ts_s = _format_timestamp_ms(now_dt)
        pid_i = os.getpid()
        thr_name = str(threading.current_thread().name or threading.get_ident())[:28]
        lvl = str(level or "INFO").strip().upper() or "INFO"
        cat = str(category or "GENERAL").strip() or "GENERAL"
        msg_clean = _clean_single_line(message).replace("\n", " \\n ")

        merged_extra: dict[str, Any] = {}
        if isinstance(extra, dict) and extra:
            merged_extra.update(extra)
        src_clean = str(source or "").strip()
        if src_clean and src_clean != "hub" and "source" not in merged_extra:
            merged_extra["source"] = src_clean

        extra_suffix = ""
        if merged_extra:
            compact = _compact_json(merged_extra, max_chars=_MAX_EXTRA_CHARS)
            if compact:
                extra_suffix = f" | {compact}"

        line = f"[{ts_s}] [PID:{pid_i}:{thr_name}] [{lvl}] [{cat}] {msg_clean}{extra_suffix}\n"
        if _append_text_with_retry(log_path, line, fsync_file=False):
            return log_path
        return None
    except Exception as exc:
        if "PYTEST PROD WRITE BLOCKED" in str(exc):
            raise
        return None


def log_http_access(
    method: str,
    path: str,
    status: int,
    duration_ms: float,
    *,
    error_payload: Any = None,
    client_ip: str = "",
    query: str = "",
    logs_root: Optional[Path | str] = None,
) -> Optional[Path]:
    """
    Records an HTTP request/response line in `<YYYYMMDD>_master.log`:
      `[HTTP] GET /api/... -> 200 (1.4ms)`
    When `status >= 400`, logs at `WARN` (4xx) or `ERROR` (5xx) and includes truncated `error_payload`.
    """
    try:
        m_up = str(method or "GET").strip().upper() or "GET"
        p_str = str(path or "/").strip() or "/"
        q_str = str(query or "").strip().lstrip("?")
        if q_str:
            try:
                from Core.secret_vault import redact_query_string

                q_str = redact_query_string(q_str)
            except Exception:
                pass
        full_path = f"{p_str}?{q_str}" if (q_str and "?" not in p_str) else p_str
        st_code = int(status or 0)
        dur_val = float(duration_ms or 0.0)

        if st_code >= 500:
            lvl = "ERROR"
        elif st_code >= 400:
            lvl = "WARN"
        else:
            lvl = "INFO"

        msg = f"{m_up} {full_path} -> {st_code} ({dur_val:.1f}ms)"
        extra: dict[str, Any] = {}
        if client_ip:
            extra["client_ip"] = str(client_ip)
        if st_code >= 400 and error_payload is not None:
            err_preview = _compact_json(error_payload, max_chars=_MAX_HTTP_ERROR_CHARS)
            if err_preview:
                msg = f"{msg} | error={err_preview}"
                extra["error_payload"] = err_preview

        return log_master_event(
            "HTTP",
            msg,
            level=lvl,
            extra=extra or None,
            source="http",
            logs_root=logs_root,
        )
    except Exception as exc:
        if "PYTEST PROD WRITE BLOCKED" in str(exc):
            raise
        return None


def log_ui_action(
    action: str,
    details: Optional[dict[str, Any]] = None,
    *,
    logs_root: Optional[Path | str] = None,
) -> Optional[Path]:
    """Records a user/UI action event in `<YYYYMMDD>_master.log`."""
    try:
        act = str(action or "ui_action").strip() or "ui_action"
        return log_master_event(
            "UI",
            act,
            level="INFO",
            extra=details if isinstance(details, dict) else None,
            source="ui",
            logs_root=logs_root,
        )
    except Exception as exc:
        if "PYTEST PROD WRITE BLOCKED" in str(exc):
            raise
        return None


def log_worker_event(
    event: str,
    *,
    lane: str = "",
    job_type: str = "",
    pid: Optional[int] = None,
    details: Optional[dict[str, Any]] = None,
    logs_root: Optional[Path | str] = None,
) -> Optional[Path]:
    """Records worker pool lifecycle transitions (queue/dispatch/start/pause/resume/stop/complete/fail)."""
    try:
        ev_up = str(event or "EVENT").strip().upper() or "EVENT"
        if ev_up in ("FAILED", "ERROR", "EXCEPTION"):
            lvl = "ERROR"
        elif ev_up in ("STOPPED", "STOP_REQUESTED", "INTERRUPTED", "CLOUDFLARE_PAUSED"):
            lvl = "WARN"
        else:
            lvl = "INFO"

        parts = [ev_up]
        if lane:
            parts.append(f"lane={lane}")
        if job_type:
            parts.append(f"job={job_type}")
        if pid is not None and int(pid or 0) > 0:
            parts.append(f"worker_pid={int(pid)}")

        extra_dict: dict[str, Any] = {}
        if lane:
            extra_dict["lane"] = str(lane)
        if job_type:
            extra_dict["job_type"] = str(job_type)
        if pid is not None and int(pid or 0) > 0:
            extra_dict["worker_pid"] = int(pid)
        if isinstance(details, dict) and details:
            extra_dict.update(details)

        return log_master_event(
            "WORKER",
            " ".join(parts),
            level=lvl,
            extra=extra_dict or None,
            source="worker",
            logs_root=logs_root,
        )
    except Exception as exc:
        if "PYTEST PROD WRITE BLOCKED" in str(exc):
            raise
        return None


def log_worker_line(
    lane: str,
    job_type: str,
    line: str,
    *,
    pid: Optional[int] = None,
    logs_root: Optional[Path | str] = None,
) -> Optional[Path]:
    """Mirrors a child worker log/stdout/stderr output line into `<YYYYMMDD>_master.log`."""
    try:
        clean = _clean_single_line(line).strip()
        if not clean:
            return None
        low = clean.lower()
        if "error [exception]" in low or "traceback (most recent call last)" in low or clean.startswith("ERROR"):
            lvl = "ERROR"
        elif "⚠️" in clean or "[!]" in clean or "warning" in low:
            lvl = "WARN"
        else:
            lvl = "INFO"

        lane_s = str(lane or "worker").strip() or "worker"
        jt_s = str(job_type or "").strip()
        prefix = f"[{jt_s}] " if jt_s else ""
        extra = {"worker_pid": int(pid)} if (pid is not None and int(pid or 0) > 0) else None
        return log_master_event(
            f"WORKER:{lane_s}",
            f"{prefix}{clean}",
            level=lvl,
            extra=extra,
            source="worker",
            logs_root=logs_root,
        )
    except Exception as exc:
        if "PYTEST PROD WRITE BLOCKED" in str(exc):
            raise
        return None


def log_client_error(
    payload: dict[str, Any],
    *,
    client_ip: str = "",
    logs_root: Optional[Path | str] = None,
) -> Optional[Path]:
    """Records a frontend JS/React `window.onerror` or `unhandledrejection` report into `<YYYYMMDD>_master.log`."""
    try:
        body = payload if isinstance(payload, dict) else {"raw": str(payload)}
        kind = str(body.get("kind") or body.get("type") or "client_error").strip()
        msg = str(
            body.get("message")
            or body.get("error")
            or body.get("reason")
            or "Unhandled frontend error"
        ).strip()
        src = str(body.get("source") or body.get("filename") or body.get("url") or "").strip()
        line_no = body.get("lineno") or body.get("line")
        col_no = body.get("colno") or body.get("column")
        loc = ""
        if src:
            loc = f" @ {src}"
            if line_no is not None:
                loc += f":{line_no}"
                if col_no is not None:
                    loc += f":{col_no}"

        extra: dict[str, Any] = {"kind": kind}
        if client_ip:
            extra["client_ip"] = str(client_ip)
        for k in ("url", "page", "activePage", "userAgent", "componentStack"):
            if body.get(k):
                extra[k] = str(body.get(k))[:400]
        if body.get("stack"):
            extra["stack"] = str(body.get("stack"))[:1400]
        elif body:
            extra["payload"] = _compact_json(body, max_chars=1200)

        return log_master_event(
            "CLIENT_ERROR",
            f"[{kind}] {msg}{loc}",
            level="ERROR",
            extra=extra,
            source="frontend",
            logs_root=logs_root,
        )
    except Exception as exc:
        if "PYTEST PROD WRITE BLOCKED" in str(exc):
            raise
        return None


def log_backend_exception(
    context: str,
    exc: Optional[BaseException] = None,
    *,
    tb_str: Optional[str] = None,
    logs_root: Optional[Path | str] = None,
) -> Optional[Path]:
    """Records an unhandled or caught backend exception + traceback to `<YYYYMMDD>_master.log`."""
    try:
        ctx_s = str(context or "backend").strip() or "backend"
        if exc is not None:
            head = f"{ctx_s}: {type(exc).__name__}: {exc}"
        else:
            head = ctx_s
        tb_val = tb_str
        if tb_val is None:
            try:
                fmt = traceback.format_exc()
                if fmt and fmt.strip() != "NoneType: None":
                    tb_val = fmt
            except Exception:
                tb_val = None
        extra = {"traceback": str(tb_val)[:2000]} if tb_val else None
        return log_master_event(
            "EXCEPTION",
            head,
            level="ERROR",
            extra=extra,
            source="backend",
            logs_root=logs_root,
        )
    except Exception as exc:
        if "PYTEST PROD WRITE BLOCKED" in str(exc):
            raise
        return None


def write_dev_tool_log(
    tool_slug: str,
    lines: Sequence[str],
    *,
    summary: Optional[dict[str, Any]] = None,
    logs_root: Optional[Path | str] = None,
) -> Path:
    """
    Writes `<DAILY_LOGS_ROOT>/<YYYYMMDD>/<YYYYMMDD>_<HHMMSS>_dev_<slug>.log` (flushed with `os.fsync`),
    mirrors lines & summary to `<YYYYMMDD>_master.log`, and returns the saved `.log` `Path`.
    """
    now_dt = datetime.now()
    clean_slug = _dev_file_slug(tool_slug)
    day_dir = get_daily_master_log_dir(now=now_dt, logs_root=logs_root)
    ymd = now_dt.strftime("%Y%m%d")
    hms = now_dt.strftime("%H%M%S")
    dev_log_path = day_dir / f"{ymd}_{hms}_dev_{clean_slug}.log"

    try:
        ts_hdr = _format_timestamp_ms(now_dt)
        buf: list[str] = [
            "========================================================================\n",
            f"=== DEV TOOL RUN: {clean_slug} | Started: {ts_hdr} | PID: {os.getpid()} ===\n",
            "========================================================================\n",
        ]
        for raw_ln in lines or ():
            clean_ln = _clean_single_line(raw_ln)
            if not clean_ln:
                continue
            if re.match(r"^\[\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}", clean_ln):
                buf.append(clean_ln + "\n")
            else:
                buf.append(f"[{_format_timestamp_ms()}] {clean_ln}\n")
            log_master_event(
                f"DEV:{clean_slug}",
                clean_ln,
                level="INFO",
                source="dev_tool",
                logs_root=logs_root,
            )

        if summary is not None:
            try:
                pretty_sum = json.dumps(summary, indent=2, default=str, ensure_ascii=False)
            except Exception:
                pretty_sum = str(summary)
            buf.append("------------------------------------------------------------------------\n")
            buf.append(f"SUMMARY:\n{pretty_sum}\n")
            log_master_event(
                f"DEV:{clean_slug}",
                f"Completed dev tool '{clean_slug}' -> {dev_log_path.name}",
                level="INFO",
                extra={"dev_log_path": str(dev_log_path), "summary": summary},
                source="dev_tool",
                logs_root=logs_root,
            )
        else:
            log_master_event(
                f"DEV:{clean_slug}",
                f"Saved dev tool log -> {dev_log_path.name}",
                level="INFO",
                extra={"dev_log_path": str(dev_log_path)},
                source="dev_tool",
                logs_root=logs_root,
            )

        buf.append("========================================================================\n")
        _append_text_with_retry(dev_log_path, "".join(buf), fsync_file=True)
    except Exception:
        pass
    return dev_log_path


class DevToolRunLogger:
    """
    Structured per-invocation Dev Tool logger that:
      - Streams live timestamped lines to `monitor_sink` (e.g. Task Monitor feed) if provided.
      - Mirrors `[DEV:<slug>] <line>` to `<YYYYMMDD>_master.log`.
      - Writes & `os.fsync`s `<YYYYMMDD>_<HHMMSS>_dev_<slug>.log` on `.finish()` or context-manager exit.
    """

    def __init__(
        self,
        tool_slug: str,
        title: str = "",
        monitor_sink: Optional[Callable[[str], None]] = None,
        logs_root: Optional[Path | str] = None,
    ) -> None:
        self.started_at = datetime.now()
        self._t0_mono = time.monotonic()
        self.tool_slug = sanitize_tool_slug(tool_slug)
        self._file_slug = _dev_file_slug(tool_slug)
        self.title = str(title or self._file_slug).strip() or self._file_slug
        self.monitor_sink = monitor_sink
        self.logs_root = logs_root
        self.lines: list[str] = []
        self._lock = threading.RLock()
        self._finished = False

        day_dir = get_daily_master_log_dir(now=self.started_at, logs_root=self.logs_root)
        ymd = self.started_at.strftime("%Y%m%d")
        hms = self.started_at.strftime("%H%M%S")
        self.log_path: Path = day_dir / f"{ymd}_{hms}_dev_{self._file_slug}.log"

        log_master_event(
            f"DEV:{self._file_slug}",
            f"Started '{self.title}'",
            level="INFO",
            extra={"dev_log_path": str(self.log_path)},
            source="dev_tool",
            logs_root=self.logs_root,
        )

    def __enter__(self) -> DevToolRunLogger:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, _exc_tb: Any) -> bool:
        if not self._finished:
            if exc_val is not None:
                self.finish(ok=False, error=f"{getattr(exc_type, '__name__', 'Error')}: {exc_val}")
            else:
                self.finish(ok=True)
        return False

    def emit(self, line: str, *, level: str = "INFO") -> None:
        """Records a timestamped line, invokes `monitor_sink(line)` safely, and mirrors to `<YYYYMMDD>_master.log`."""
        try:
            clean = _clean_single_line(line)
            if not clean:
                return
            lvl = str(level or "INFO").strip().upper() or "INFO"
            ts_line = f"[{_format_timestamp_ms()}] [{lvl}] {clean}"
            with self._lock:
                self.lines.append(ts_line)

            if callable(self.monitor_sink):
                try:
                    self.monitor_sink(clean)
                except Exception:
                    pass

            log_master_event(
                f"DEV:{self._file_slug}",
                clean,
                level=lvl,
                source="dev_tool",
                logs_root=self.logs_root,
            )
        except Exception:
            pass

    def finish(
        self,
        *,
        ok: bool = True,
        summary: Optional[dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> Path:
        """
        Writes & `os.fsync`s `<YYYYMMDD>_<HHMMSS>_dev_<slug>.log`, mirrors completion to
        `<YYYYMMDD>_master.log`, and returns `self.log_path` (`Path`).
        """
        try:
            with self._lock:
                if self._finished:
                    return self.log_path
                self._finished = True
                elapsed_ms = round((time.monotonic() - self._t0_mono) * 1000.0, 2)
                status_str = "OK" if ok and not error else "ERROR"
                if error:
                    err_clean = _clean_single_line(error)
                    err_entry = f"[{_format_timestamp_ms()}] [ERROR] {err_clean}"
                    self.lines.append(err_entry)
                    if callable(self.monitor_sink):
                        try:
                            self.monitor_sink(f"❌ [{self.title}] {err_clean}")
                        except Exception:
                            pass

                buf: list[str] = [
                    "========================================================================\n",
                    f"=== DEV TOOL: {self.title} ({self._file_slug}) ===\n",
                    f"=== Started : {_format_timestamp_ms(self.started_at)} | PID: {os.getpid()} ===\n",
                    f"=== Status  : {status_str} | Elapsed: {elapsed_ms}ms ===\n",
                    "========================================================================\n",
                ]
                for ln in self.lines:
                    buf.append(ln + "\n")

                if summary is not None:
                    try:
                        sum_txt = json.dumps(summary, indent=2, default=str, ensure_ascii=False)
                    except Exception:
                        sum_txt = str(summary)
                    buf.append("------------------------------------------------------------------------\n")
                    buf.append(f"SUMMARY:\n{sum_txt}\n")

                buf.append(
                    f"=== FINISHED status={status_str} elapsed_ms={elapsed_ms} log={self.log_path.name} ===\n"
                )
                _append_text_with_retry(self.log_path, "".join(buf), fsync_file=True)

            lvl_done = "INFO" if (ok and not error) else "ERROR"
            done_extra: dict[str, Any] = {
                "ok": bool(ok and not error),
                "elapsed_ms": elapsed_ms,
                "dev_log_path": str(self.log_path),
            }
            if error:
                done_extra["error"] = str(error)[:800]
            if isinstance(summary, dict) and summary:
                done_extra["summary"] = summary

            log_master_event(
                f"DEV:{self._file_slug}",
                f"Finished '{self.title}' status={status_str} ({elapsed_ms}ms) -> {self.log_path.name}",
                level=lvl_done,
                extra=done_extra,
                source="dev_tool",
                logs_root=self.logs_root,
            )
        except Exception:
            pass
        return self.log_path


import queue as _queue

_ASYNC_LOG_QUEUE: "_queue.Queue[tuple[Any, tuple[Any, ...], dict[str, Any]] | None]" = _queue.Queue()
_ASYNC_LOG_WORKER_GUARD = threading.Lock()
_ASYNC_LOG_WORKER_THREAD: Optional[threading.Thread] = None


def _ensure_async_log_worker() -> None:
    global _ASYNC_LOG_WORKER_THREAD
    if _ASYNC_LOG_WORKER_THREAD is not None and _ASYNC_LOG_WORKER_THREAD.is_alive():
        return
    with _ASYNC_LOG_WORKER_GUARD:
        if _ASYNC_LOG_WORKER_THREAD is not None and _ASYNC_LOG_WORKER_THREAD.is_alive():
            return

        def _drain_loop() -> None:
            while True:
                item = _ASYNC_LOG_QUEUE.get()
                try:
                    if item is None:
                        continue
                    fn, args, kwargs = item
                    fn(*args, **kwargs)
                except Exception:
                    pass
                finally:
                    _ASYNC_LOG_QUEUE.task_done()

        t = threading.Thread(target=_drain_loop, name="tabulas-async-master-log", daemon=True)
        t.start()
        _ASYNC_LOG_WORKER_THREAD = t


def enqueue_async_log_call(fn: Any, *args: Any, **kwargs: Any) -> None:
    """Queues a non-blocking log write off the HTTP hot path while avoiding persistent open handles."""
    try:
        _ensure_async_log_worker()
        _ASYNC_LOG_QUEUE.put_nowait((fn, args, kwargs))
    except Exception:
        try:
            fn(*args, **kwargs)
        except Exception:
            pass


def flush_async_logs(timeout: float = 2.0) -> bool:
    """Blocks up to `timeout` seconds until all queued async log entries are written to disk."""
    deadline = time.monotonic() + max(0.05, float(timeout))
    while getattr(_ASYNC_LOG_QUEUE, "unfinished_tasks", 0) > 0:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.005)
    return True


__all__ = [
    "DevToolRunLogger",
    "enqueue_async_log_call",
    "flush_async_logs",
    "get_daily_master_log_dir",
    "get_daily_log_dir",
    "get_master_log_path",
    "log_backend_exception",
    "log_client_error",
    "log_http_access",
    "log_master_event",
    "log_ui_action",
    "log_worker_event",
    "log_worker_line",
    "sanitize_tool_slug",
    "write_dev_tool_log",
]
