from __future__ import annotations

"""
Core/undo_memory_routes.py — Pure-Python HTTP Route Dispatcher for Undo Commit, Orphan Cleanup,
Master Checklist Cleanup, Inventory Audit, Safe SKU Edit, Dev Tools Memory/VRAM Purge,
and Clean System Shutdown.

Delegated directly from `launch_tabulas_hub.py` (`http.server.BaseHTTPRequestHandler`),
following the exact pattern of `Core/scope_filters.py` (`handle_scope_filter_http_request`).
"""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import threading
import time
import traceback
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, unquote, urlparse

import Core.config as _cfg
from Core.inventory_auditor import (
    repair_inventory_audit,
    run_inventory_audit,
)
from Core.memory_manager import (
    VALID_PURGE_MODES,
    get_memory_stats,
    purge_memory,
    shutdown_all_resources,
)
from Core.sku_editor import (
    execute_edit_sku,
    preview_edit_sku,
)
from Core.undo_commit import (
    VALID_ORPHAN_ACTIONS,
    VALID_UNDO_MODES,
    clean_orphan_collection_images,
    execute_undo_commit,
    list_committed_batches,
    preview_undo_commit,
    scan_orphan_collection_images,
)

__version__ = "0.25.0"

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
_OWNED_ROUTE_PREFIXES = DEV_AND_UNDO_ROUTE_PREFIXES

GUIDED_REVIEW_ROUTE_PREFIX = "/api/review/guided"

_MEM_STATS_CACHE_LOCK = threading.Lock()
_MEM_STATS_TTL_SECONDS = 2.5
_MEM_STATS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def invalidate_memory_stats_cache() -> None:
    """Clears the 2.5s TTL cache on `GET /api/dev/memory-stats`."""
    with _MEM_STATS_CACHE_LOCK:
        _MEM_STATS_CACHE["ts"] = 0.0
        _MEM_STATS_CACHE["data"] = None


def _resolve_daily_log_dir() -> Path:
    """
    v0.29.0-beta.9 (C5): delegates to `Core.master_logger.get_daily_log_dir()` (flattened
    `BASE_DIR/Logs/YYYY-MM-DD`). Guarded fallback when that helper is unavailable/raises:
    `<CARDS_BASE_DIR or Core.config.BASE_DIR>/Logs/YYYY-MM-DD` (ISO date folder).
    """
    try:
        from Core.master_logger import get_daily_log_dir as _get_daily_log_dir

        day_dir = Path(_get_daily_log_dir())
        day_dir.mkdir(parents=True, exist_ok=True)
        return day_dir
    except Exception:
        pass
    env_base = os.environ.get("CARDS_BASE_DIR", "").strip()
    base_dir = Path(env_base) if env_base else Path(getattr(_cfg, "BASE_DIR", Path.cwd()))
    day_dir = base_dir / "Logs" / datetime.now().strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    return day_dir


def _sanitize_slug(slug: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]+", "_", str(slug or "tool").strip().lower()).strip("_")
    return cleaned or "tool"


def _make_monitor_sink(ctx: dict[str, Any], tool_slug: str, task_id: Optional[str] = None) -> Callable[[str], None]:
    raw_sink = ctx.get("dev_monitor_sink")
    update_inline = ctx.get("update_inline_task")
    tail_buf: list[str] = []

    def _sink(line: str) -> None:
        txt = str(line or "").rstrip("\r\n")
        if not txt:
            return
        if callable(raw_sink):
            try:
                raw_sink(txt, tool_slug=tool_slug)
            except TypeError:
                try:
                    raw_sink(txt)
                except Exception:
                    pass
            except Exception:
                pass
        if task_id and callable(update_inline):
            tail_buf.append(txt)
            if len(tail_buf) > 160:
                del tail_buf[:-160]
            try:
                update_inline(task_id, detail=txt[:180], logs=list(tail_buf))
            except Exception:
                pass

    return _sink


class _FallbackDevToolLogger:
    """Fallback Dev Tool run logger used only if `Core.master_logger` is not yet importable."""

    def __init__(self, tool_slug: str, title: str = "", monitor_sink: Optional[Callable[[str], None]] = None):
        self.tool_slug = _sanitize_slug(tool_slug)
        self.title = str(title or self.tool_slug)
        self.monitor_sink = monitor_sink
        self._lines: list[str] = []
        now = datetime.now()
        self.log_path = _resolve_daily_log_dir() / f"{now.strftime('%Y%m%d_%H%M%S')}_dev_{self.tool_slug}.log"
        self.emit(f"=== {self.title} ({self.tool_slug}) ===")

    def emit(self, line: str, *, level: str = "INFO") -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        msg = str(line or "").rstrip("\r\n")
        formatted = f"[{ts}] [{level}] [{self.tool_slug}] {msg}"
        self._lines.append(formatted)
        if callable(self.monitor_sink):
            try:
                self.monitor_sink(msg)
            except Exception:
                pass

    def finish(
        self,
        *,
        ok: bool = True,
        summary: Optional[dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> Path:
        if error:
            self.emit(f"ERROR: {error}", level="ERROR")
        if isinstance(summary, dict) and summary:
            try:
                self.emit(f"SUMMARY: {json.dumps(summary, default=str)}")
            except Exception:
                pass
        self.emit(f"STATUS: {'OK' if ok else 'FAILED'}")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(self._lines) + "\n")
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        return self.log_path


def _create_dev_tool_logger(tool_slug: str, title: str, ctx: dict[str, Any]):
    begin_fn = ctx.get("begin_inline_task")
    end_fn = ctx.get("end_inline_task")
    task_id = None
    if callable(begin_fn):
        try:
            task_id = begin_fn(f"dev_{_sanitize_slug(tool_slug)}", title, icon="🛠️", detail="Starting...")
        except Exception:
            task_id = None
    sink = _make_monitor_sink(ctx, tool_slug, task_id=task_id)

    try:
        from Core.master_logger import DevToolRunLogger

        dlog = DevToolRunLogger(tool_slug, title=title, monitor_sink=sink)
    except Exception:
        dlog = _FallbackDevToolLogger(tool_slug, title=title, monitor_sink=sink)

    def _cleanup_inline() -> None:
        if task_id and callable(end_fn):
            try:
                end_fn(task_id)
            except Exception:
                pass

    return dlog, _cleanup_inline


def _invalidate_hub_checklist_cache(ctx: dict[str, Any]) -> None:
    inv_fn = ctx.get("invalidate_checklist_cache")
    if callable(inv_fn):
        try:
            inv_fn()
        except Exception:
            pass
    try:
        import sys

        hub_mod = sys.modules.get("launch_tabulas_hub")
        if hub_mod is not None and hasattr(hub_mod, "_invalidate_checklist_ram_cache"):
            hub_mod._invalidate_checklist_ram_cache()
    except Exception:
        pass


def _log_master_safe(category: str, message: str, *, level: str = "INFO", extra: Optional[dict[str, Any]] = None) -> None:
    try:
        from Core.master_logger import log_master_event

        log_master_event(category, message, level=level, extra=extra, source="hub_api")
    except Exception:
        pass


def _first_query_param(query_params: dict | None, *keys: str) -> str:
    if not isinstance(query_params, dict):
        return ""
    for k in keys:
        val = query_params.get(k)
        if isinstance(val, (list, tuple)):
            if val and str(val[0]).strip():
                return str(val[0]).strip()
        elif val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _parse_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    return default


def _parse_int(val: Any, default: int, *, min_val: int = 1, max_val: int = 500) -> int:
    try:
        n = int(val)
    except Exception:
        n = default
    return max(min_val, min(max_val, n))


def _resolve_guided_batches_dir(ctx: dict[str, Any]) -> Path:
    raw = ctx.get("batches_dir") if isinstance(ctx, dict) else None
    if raw:
        return Path(raw)
    return Path(getattr(_cfg, "BATCHES_DIR", Path(_cfg.BASE_DIR) / "Inventory" / "Batches"))


def _bump_batches_revision_safe(ctx: dict[str, Any]) -> None:
    bump_fn = ctx.get("bump_revision") if isinstance(ctx, dict) else None
    if callable(bump_fn):
        try:
            bump_fn("batches")
            return
        except Exception:
            pass
    try:
        import sys

        for mod_name in ("launch_tabulas_hub", "__main__"):
            hub_mod = sys.modules.get(mod_name)
            fn = getattr(hub_mod, "_bump_revision", None) if hub_mod is not None else None
            if callable(fn):
                fn("batches")
                return
    except Exception:
        pass


def _handle_guided_review_route(
    m_up: str,
    clean_route: str,
    query_params: dict | None,
    body: dict,
    ctx: dict[str, Any],
) -> tuple[int, dict]:
    """Dispatches `/api/review/guided/*` (potential-matches, apply-match, split, undo, undo-stack)."""
    from Core.review_api_helpers import (
        guided_apply_match,
        guided_get_potential_matches,
        guided_split_card,
        guided_undo,
        guided_undo_stack_listing,
    )

    sub = clean_route[len(GUIDED_REVIEW_ROUTE_PREFIX):].strip("/")
    batches_dir = _resolve_guided_batches_dir(ctx)
    db_override = Path(ctx["queue_db_path"]) if ctx.get("queue_db_path") else None

    def _batch_arg() -> str:
        return (
            str(body.get("batch") or body.get("batch_name") or body.get("batchName") or "").strip()
            or _first_query_param(query_params, "batch", "batch_name", "batchName")
        )

    def _sku_arg() -> str:
        return str(body.get("sku") or body.get("SKU") or "").strip() or _first_query_param(query_params, "sku", "SKU")

    if sub == "potential-matches" and m_up in ("GET", "POST"):
        b_name, sku = _batch_arg(), _sku_arg()
        if not b_name or not sku:
            return 400, {"ok": False, "error": "missing_params", "message": "batch and sku are required."}
        return guided_get_potential_matches(batches_dir, b_name, sku)

    if sub == "apply-match" and m_up == "POST":
        b_name, sku = _batch_arg(), _sku_arg()
        if not b_name or not sku:
            return 400, {"ok": False, "error": "missing_params", "message": "batch and sku are required."}
        cand = body.get("candidate") if isinstance(body.get("candidate"), dict) else None
        st, res = guided_apply_match(
            batches_dir,
            b_name,
            sku,
            rank=body.get("rank"),
            candidate=cand,
            scope=str(body.get("scope") or "single"),
            db_path=db_override,
        )
        if st == 200:
            _bump_batches_revision_safe(ctx)
            _log_master_safe(
                "GUIDED_REVIEW",
                f"apply-match batch={b_name} sku={sku} scope={res.get('scope')} bumped={len(res.get('bumped') or [])} "
                f"discrepancies={len(res.get('discrepancies') or [])}",
            )
        return st, res

    if sub == "split" and m_up == "POST":
        b_name, sku = _batch_arg(), _sku_arg()
        if not b_name or not sku:
            return 400, {"ok": False, "error": "missing_params", "message": "batch and sku are required."}
        st, res = guided_split_card(batches_dir, b_name, sku, db_path=db_override)
        if st == 200:
            _bump_batches_revision_safe(ctx)
        return st, res

    if sub == "undo" and m_up == "POST":
        st, res = guided_undo(batches_dir, _batch_arg() or None, db_path=db_override)
        if st == 200:
            _bump_batches_revision_safe(ctx)
            _log_master_safe("GUIDED_REVIEW", f"undo {res.get('undone', {}).get('action')} batch={res.get('undone', {}).get('batch')}")
        return st, res

    if sub == "undo-stack" and m_up == "GET":
        return guided_undo_stack_listing(batches_dir, _batch_arg() or None)

    return 404, {"ok": False, "error": "unknown_route", "message": f"Unknown guided review route: {m_up} {clean_route}"}


def handle_undo_memory_http_request(
    method: str,
    route: str,
    query_params: dict | None = None,
    payload: dict | None = None,
    server_context: dict | None = None,
) -> tuple[int, dict] | None:
    """
    Unified HTTP handler delegated from `launch_tabulas_hub.py`.
    Returns `(status_code, response_dict)` when `route` matches one of the Undo Commit,
    Orphan `_My_Collection`, Inventory Audit, Checklist Cleanup, SKU Editor, Dev Memory/Purge,
    or System Shutdown endpoints, else `None`.
    """
    raw_route = str(route or "")
    if "?" in raw_route:
        parsed_u = urlparse(raw_route)
        clean_route = unquote(parsed_u.path).rstrip("/") or "/"
        if not query_params:
            query_params = parse_qs(parsed_u.query)
    else:
        clean_route = unquote(raw_route).rstrip("/") or "/"

    if not any(
        clean_route == pref or clean_route.startswith(pref + "/")
        for pref in _OWNED_ROUTE_PREFIXES
    ):
        return None

    m_up = str(method or "GET").strip().upper()
    body = payload if isinstance(payload, dict) else {}
    ctx = server_context if isinstance(server_context, dict) else {}

    try:
        # 0. v0.29.0-beta.9 Guided Review routes (C6)
        if clean_route == GUIDED_REVIEW_ROUTE_PREFIX or clean_route.startswith(GUIDED_REVIEW_ROUTE_PREFIX + "/"):
            return _handle_guided_review_route(m_up, clean_route, query_params, body, ctx)

        # 1. GET /api/inventory/committed-batches
        if clean_route == "/api/inventory/committed-batches" and m_up == "GET":
            inc_undone = _parse_bool(
                _first_query_param(query_params, "include_undone", "includeUndone")
                or body.get("include_undone"),
                default=False,
            )
            return 200, list_committed_batches(include_undone=inc_undone)

        # 2. POST (or GET) /api/inventory/undo-commit/preview
        if clean_route == "/api/inventory/undo-commit/preview" and m_up in ("POST", "GET"):
            sb = (
                str(
                    body.get("source_batch")
                    or body.get("sourceBatch")
                    or body.get("batch_name")
                    or body.get("batchName")
                    or ""
                ).strip()
                or _first_query_param(query_params, "source_batch", "sourceBatch", "batch_name", "batchName")
            )
            cid = (
                str(body.get("commit_id") or body.get("commitId") or "").strip()
                or _first_query_param(query_params, "commit_id", "commitId")
                or None
            )
            mode = (
                str(body.get("mode") or "").strip()
                or _first_query_param(query_params, "mode")
                or "restore_raw_for_reprocess"
            )
            if mode not in VALID_UNDO_MODES:
                return 400, {
                    "ok": False,
                    "success": False,
                    "error": f"Invalid undo mode '{mode}'. Expected one of {VALID_UNDO_MODES}.",
                }
            dlog, end_inline = _create_dev_tool_logger("undo_commit_preview", f"Undo Commit Preview ({sb or 'batch'})", ctx)
            try:
                dlog.emit(f"Previewing undo-commit source_batch={sb!r} commit_id={cid!r} mode={mode}")
                res = preview_undo_commit(source_batch=sb, commit_id=cid, mode=mode)
                dlog.emit(f"Preview result success={res.get('success')} cards={res.get('card_count', len(res.get('cards') or []))}")
                log_p = dlog.finish(ok=bool(res.get("success")), summary={"source_batch": sb, "mode": mode}, error=res.get("error"))
                if isinstance(res, dict):
                    res["dev_log_path"] = str(log_p)
                return (200 if res.get("success") else 400), res
            finally:
                end_inline()

        # 3. POST /api/inventory/undo-commit
        if clean_route == "/api/inventory/undo-commit" and m_up == "POST":
            sb = str(
                body.get("source_batch")
                or body.get("sourceBatch")
                or body.get("batch_name")
                or body.get("batchName")
                or ""
            ).strip()
            cid = str(body.get("commit_id") or body.get("commitId") or "").strip() or None
            mode = str(body.get("mode") or "restore_raw_for_reprocess").strip() or "restore_raw_for_reprocess"
            if mode not in VALID_UNDO_MODES:
                return 400, {
                    "ok": False,
                    "success": False,
                    "error": f"Invalid undo mode '{mode}'. Expected one of {VALID_UNDO_MODES}.",
                }
            dlog, end_inline = _create_dev_tool_logger("undo_commit", f"Undo Commit ({sb or 'batch'})", ctx)
            try:
                dlog.emit(f"Executing undo-commit source_batch={sb!r} commit_id={cid!r} mode={mode}")
                res = execute_undo_commit(
                    source_batch=sb,
                    commit_id=cid,
                    mode=mode,
                    server_context=ctx,
                )
                dlog.emit(f"Undo commit completed: success={res.get('success')} removed={res.get('removed_rows', 0)}")
                log_p = dlog.finish(ok=bool(res.get("success")), summary={"source_batch": sb, "mode": mode}, error=res.get("error"))
                if isinstance(res, dict):
                    res["dev_log_path"] = str(log_p)
                if res.get("success"):
                    return 200, res
                if res.get("locked"):
                    return 409, res
                return 400, res
            finally:
                end_inline()

        # 4. GET /api/dev/orphan-collection-images
        if clean_route == "/api/dev/orphan-collection-images" and m_up == "GET":
            dlog, end_inline = _create_dev_tool_logger("orphan_scan", "Orphan Collection Images Scan", ctx)
            try:
                dlog.emit("Scanning _My_Collection for orphaned images unreferenced by Inventory.csv...")
                res = scan_orphan_collection_images()
                orphans_cnt = int(res.get("orphan_count") or len(res.get("orphans") or []))
                dlog.emit(f"Orphan scan finished: total_files={res.get('total_files_scanned', '?')} orphans={orphans_cnt}")
                for item in (res.get("orphans") or [])[:25]:
                    dlog.emit(f"  orphan: {item.get('path') or item.get('relative_path') or item}")
                log_p = dlog.finish(ok=True, summary={"orphan_count": orphans_cnt})
                if isinstance(res, dict):
                    res["dev_log_path"] = str(log_p)
                return 200, res
            finally:
                end_inline()

        # 5. POST /api/dev/orphan-collection-images/clean
        if clean_route == "/api/dev/orphan-collection-images/clean" and m_up in ("POST", "DELETE"):
            if "dry_run" in body or "dryRun" in body:
                raw_dry = body.get("dry_run") if "dry_run" in body else body.get("dryRun")
                dry_run = _parse_bool(raw_dry, default=False)
            elif query_params and _first_query_param(query_params, "dry_run", "dryRun"):
                dry_run = _parse_bool(_first_query_param(query_params, "dry_run", "dryRun"), default=False)
            else:
                dry_run = False

            action = (
                str(body.get("action") or "").strip().lower()
                or _first_query_param(query_params, "action").lower()
                or "quarantine"
            )
            if action not in VALID_ORPHAN_ACTIONS:
                return 400, {
                    "ok": False,
                    "success": False,
                    "error": f"Invalid orphan cleanup action '{action}'. Expected one of {VALID_ORPHAN_ACTIONS}.",
                }
            raw_paths = body.get("paths")
            paths_list = [str(p) for p in raw_paths if str(p or "").strip()] if isinstance(raw_paths, list) else None
            dlog, end_inline = _create_dev_tool_logger("orphan_clean", f"Orphan Image Clean ({action})", ctx)
            try:
                dlog.emit(f"Cleaning orphan collection images action={action} dry_run={dry_run} selected={len(paths_list) if paths_list else 'ALL'}")
                res = clean_orphan_collection_images(dry_run=dry_run, action=action, paths=paths_list)
                dlog.emit(
                    f"Orphan clean finished: success={res.get('success')} processed={res.get('processed_count', res.get('cleaned_count', 0))}"
                )
                log_p = dlog.finish(ok=bool(res.get("success")), summary={"action": action, "dry_run": dry_run}, error=res.get("error"))
                if isinstance(res, dict):
                    res["dev_log_path"] = str(log_p)
                return (200 if res.get("success") else 400), res
            finally:
                end_inline()

        # 6. GET /api/dev/memory-stats (2.5s TTL cache, ?force=1 bypasses, ?tracemalloc=start|stop|snapshot)
        if clean_route == "/api/dev/memory-stats" and m_up == "GET":
            import tracemalloc as _tm

            tm_cmd = _first_query_param(query_params, "tracemalloc", "trace").lower()
            if tm_cmd in ("start", "on", "1", "true"):
                if not _tm.is_tracing():
                    _tm.start(10)
                invalidate_memory_stats_cache()
            elif tm_cmd in ("stop", "off", "0", "false"):
                if _tm.is_tracing():
                    _tm.stop()
                invalidate_memory_stats_cache()
            elif tm_cmd == "snapshot":
                invalidate_memory_stats_cache()

            force = _parse_bool(_first_query_param(query_params, "force", "refresh"), default=False) or bool(tm_cmd)
            now_mono = time.monotonic()
            if not force:
                with _MEM_STATS_CACHE_LOCK:
                    cached_data = _MEM_STATS_CACHE.get("data")
                    cached_ts = float(_MEM_STATS_CACHE.get("ts") or 0.0)
                    if isinstance(cached_data, dict) and (now_mono - cached_ts) < _MEM_STATS_TTL_SECONDS:
                        return 200, cached_data
            try:
                stats = get_memory_stats(server_context=ctx, use_ttl_cache=not force)
            except TypeError:
                stats = get_memory_stats(server_context=ctx)
            if isinstance(stats, dict):
                with _MEM_STATS_CACHE_LOCK:
                    _MEM_STATS_CACHE["ts"] = time.monotonic()
                    _MEM_STATS_CACHE["data"] = stats
            return 200, stats

        # 7. POST /api/dev/purge-memory
        if clean_route == "/api/dev/purge-memory" and m_up == "POST":
            mode = str(body.get("mode") or "images_and_gpu").strip().lower() or "images_and_gpu"
            if mode not in VALID_PURGE_MODES:
                return 400, {
                    "ok": False,
                    "success": False,
                    "error": f"Invalid purge mode '{mode}'. Expected one of {VALID_PURGE_MODES}.",
                }
            clear_disk = _parse_bool(
                body.get("clear_disk_temp") if "clear_disk_temp" in body else body.get("clearDiskTemp"),
                default=False,
            )
            tool_slug = "full_cold_reset" if mode == "full_cold" else "purge_images_gpu"
            title = "Full Cold RAM Reset" if mode == "full_cold" else "Dump Images & GPU/VRAM Cache"
            dlog, end_inline = _create_dev_tool_logger(tool_slug, title, ctx)
            try:
                dlog.emit(f"Starting memory purge mode={mode} clear_disk_temp={clear_disk}")
                invalidate_memory_stats_cache()
                res = purge_memory(mode=mode, clear_disk_temp=clear_disk, server_context=ctx)
                invalidate_memory_stats_cache()
                dlog.emit(
                    f"Private RAM before={res.get('before_private_mb', res.get('before_ram_mb'))} MB -> "
                    f"after={res.get('after_private_mb', res.get('after_ram_mb'))} MB "
                    f"(freed_private={res.get('freed_private_mb', res.get('freed_ram_mb'))} MB, "
                    f"freed_rss={res.get('freed_rss_mb', 0.0)} MB)"
                )
                dlog.emit(f"Cleared caches: {', '.join(res.get('cleared_caches') or []) or 'none'}")
                if res.get("recycled_idle_workers"):
                    dlog.emit(f"Recycled idle worker PIDs: {res.get('recycled_idle_workers')}")
                log_p = dlog.finish(
                    ok=bool(res.get("success", True)),
                    summary={
                        "mode": mode,
                        "freed_ram_mb": res.get("freed_ram_mb"),
                        "cleared_caches": res.get("cleared_caches"),
                    },
                )
                if isinstance(res, dict):
                    res["dev_log_path"] = str(log_p)
                return 200, res
            finally:
                end_inline()

        # 8. POST /api/system/shutdown & /api/shutdown alias (HTTP 200 flushed BEFORE 0.15s daemon timer runs shutdown)
        if clean_route in ("/api/system/shutdown", "/api/shutdown") and m_up == "POST":
            is_dry_run = _parse_bool(
                body.get("dry_run") if "dry_run" in body else body.get("dryRun"),
                default=False,
            )
            defer_exit = _parse_bool(
                ctx.get("defer_exit_for_test")
                if "defer_exit_for_test" in ctx
                else body.get("defer_exit_for_test"),
                default=False,
            )
            if is_dry_run:
                return 200, {
                    "ok": True,
                    "success": True,
                    "shutting_down": False,
                    "dry_run": True,
                    "message": "Dry-run clean shutdown check passed.",
                }
            _log_master_safe("SHUTDOWN", "POST /api/system/shutdown requested", extra={"defer_exit": defer_exit})
            sd_ev = ctx.get("shutdown_event") if isinstance(ctx, dict) else None
            if sd_ev is not None and hasattr(sd_ev, "set"):
                try:
                    sd_ev.set()
                except Exception:
                    pass
            if defer_exit:
                sd_res = shutdown_all_resources(
                    server_context=ctx,
                    reason="api_shutdown_test",
                    exit_process=False,
                )
                return 200, {
                    "ok": True,
                    "success": True,
                    "shutting_down": True,
                    "deferred_exit": True,
                    "message": "Shutting down Tabulas Card Hub cleanly (exit deferred for test).",
                    "shutdown_result": sd_res,
                }

            def _watchdog_force_exit() -> None:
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

            watchdog = threading.Timer(2.0, _watchdog_force_exit)
            watchdog.daemon = True
            watchdog.name = "tabulas-shutdown-watchdog"
            watchdog.start()

            timer = threading.Timer(
                0.15,
                lambda: shutdown_all_resources(
                    server_context=ctx,
                    reason="api_shutdown",
                    exit_process=True,
                ),
            )
            timer.daemon = True
            timer.name = "tabulas-shutdown-graceful"
            timer.start()
            return 200, {
                "ok": True,
                "success": True,
                "shutting_down": True,
                "message": "Shutting down Tabulas Card Hub cleanly...",
            }

        # 9. GET /api/dev/inventory-audit
        if clean_route == "/api/dev/inventory-audit" and m_up == "GET":
            dlog, end_inline = _create_dev_tool_logger("inventory_audit", "Inventory Integrity Audit", ctx)
            try:
                dlog.emit("Running read-only Inventory <-> _My_Collection <-> Scanner_Prototypes integrity audit...")
                res = run_inventory_audit()
                summ = res.get("summary") or {}
                dlog.emit(
                    f"Audit complete: rows={summ.get('total_inventory_rows', '?')} "
                    f"mismatched={summ.get('mismatched_filenames_count', 0)} "
                    f"ghost_dups={summ.get('ghost_duplicates_count', 0)} "
                    f"split_dups={summ.get('split_asset_duplicates_count', 0)} "
                    f"orphans={summ.get('orphan_collection_images_count', 0)} "
                    f"orphan_protos={summ.get('orphan_prototypes_count', 0)}"
                )
                log_p = dlog.finish(ok=bool(res.get("success")), summary=summ, error=res.get("error"))
                if isinstance(res, dict):
                    res["dev_log_path"] = str(log_p)
                return (200 if res.get("success") else 400), res
            finally:
                end_inline()

        # 10. POST /api/dev/inventory-audit/repair
        if clean_route == "/api/dev/inventory-audit/repair" and m_up == "POST":
            if "dry_run" in body or "dryRun" in body:
                raw_dry = body.get("dry_run") if "dry_run" in body else body.get("dryRun")
                dry_run = _parse_bool(raw_dry, default=False)
            elif query_params and _first_query_param(query_params, "dry_run", "dryRun"):
                dry_run = _parse_bool(_first_query_param(query_params, "dry_run", "dryRun"), default=False)
            else:
                dry_run = False

            act_str = (
                str(body.get("action") or "").strip()
                or _first_query_param(query_params, "action")
                or None
            )
            raw_actions = body.get("actions")
            actions_list = (
                [str(a).strip() for a in raw_actions if str(a or "").strip()]
                if isinstance(raw_actions, list)
                else None
            )
            raw_skus = body.get("skus")
            skus_list = (
                [str(s).strip() for s in raw_skus if str(s or "").strip()]
                if isinstance(raw_skus, list)
                else None
            )
            raw_paths = body.get("paths")
            paths_list = (
                [str(p).strip() for p in raw_paths if str(p or "").strip()]
                if isinstance(raw_paths, list)
                else None
            )
            is_proto_only = (
                act_str == "purge_orphan_prototypes"
                or (actions_list is not None and actions_list == ["purge_orphan_prototypes"])
            )
            tool_slug = "prototype_purge" if is_proto_only else "audit_repair"
            title = "Orphan Scanner Prototype Purge" if is_proto_only else f"Inventory Audit Repair ({act_str or 'batch'})"
            dlog, end_inline = _create_dev_tool_logger(tool_slug, title, ctx)
            try:
                dlog.emit(f"Executing inventory audit repair action={act_str} actions={actions_list} dry_run={dry_run}")
                res = repair_inventory_audit(
                    action=act_str,
                    actions=actions_list,
                    dry_run=dry_run,
                    skus=skus_list,
                    paths=paths_list,
                    server_context=ctx,
                )
                dlog.emit(
                    f"Repair finished: success={res.get('success')} reunited={res.get('reunited_count', 0)} "
                    f"removed_rows={res.get('removed_rows', 0)} backup={res.get('backup_path', '')}"
                )
                log_p = dlog.finish(
                    ok=bool(res.get("success")),
                    summary={
                        "action": act_str or actions_list,
                        "dry_run": dry_run,
                        "reunited_count": res.get("reunited_count", 0),
                        "removed_rows": res.get("removed_rows", 0),
                    },
                    error=res.get("error"),
                )
                if isinstance(res, dict):
                    res["dev_log_path"] = str(log_p)
                if res.get("success"):
                    return 200, res
                if res.get("locked"):
                    return 409, res
                return 400, res
            finally:
                end_inline()

        # 11. Checklist Cleanup Routes (/api/dev/checklist-cleanup/*)
        if clean_route == "/api/dev/checklist-cleanup/preview" and m_up == "GET":
            try:
                from Core.checklist_cleaner import scan_checklist_issues
            except ImportError as exc:
                return 501, {"ok": False, "success": False, "error": f"checklist_cleaner unavailable: {exc}"}
            sample_limit = _parse_int(_first_query_param(query_params, "sample_limit", "sampleLimit"), 25, min_val=1, max_val=200)
            dlog, end_inline = _create_dev_tool_logger("checklist_preview", "Master Checklist Cleanup Preview", ctx)
            try:
                dlog.emit(f"Scanning Master_Checklist.csv for cleanup categories (sample_limit={sample_limit})...")
                res = scan_checklist_issues(sample_limit=sample_limit)
                cats = res.get("categories") or {}
                for cname, cinfo in cats.items():
                    if isinstance(cinfo, dict):
                        dlog.emit(f"  {cname}: count={cinfo.get('count', 0)} (default_enabled={cinfo.get('default_enabled')})")
                dlog.emit(f"Total rows={res.get('total_rows', 0)}, quarantined={res.get('quarantine_count', 0)}")
                log_p = dlog.finish(
                    ok=bool(res.get("success", True)),
                    summary={"total_rows": res.get("total_rows", 0), "quarantine_count": res.get("quarantine_count", 0)},
                    error=res.get("error"),
                )
                if isinstance(res, dict):
                    res.setdefault("ok", True)
                    res.setdefault("success", True)
                    res["dev_log_path"] = str(log_p)
                return 200, res
            finally:
                end_inline()

        if clean_route == "/api/dev/checklist-cleanup/apply" and m_up == "POST":
            try:
                from Core.checklist_cleaner import clean_checklist_issues
            except ImportError as exc:
                return 501, {"ok": False, "success": False, "error": f"checklist_cleaner unavailable: {exc}"}
            categories = body.get("categories")
            dry_run = _parse_bool(body.get("dry_run") if "dry_run" in body else body.get("dryRun"), default=False)
            dlog, end_inline = _create_dev_tool_logger("checklist_cleanup", "Master Checklist Cleanup Apply", ctx)
            try:
                dlog.emit(f"Running Master Checklist cleanup dry_run={dry_run} categories={categories}")
                res = clean_checklist_issues(
                    categories=categories,
                    dry_run=dry_run,
                    refresh_caches=True,
                    log_fn=dlog.emit,
                )
                if not dry_run and res.get("success", True):
                    _invalidate_hub_checklist_cache(ctx)
                    dlog.emit("Invalidated in-memory Master Checklist & Set Checklist RAM caches.")
                dlog.emit(
                    f"Checklist cleanup complete: before={res.get('before_rows', 0)} -> after={res.get('after_rows', 0)} "
                    f"(removed={res.get('removed_count', 0)}, quarantine_total={res.get('quarantine_total', 0)})"
                )
                log_p = dlog.finish(
                    ok=bool(res.get("success", True)),
                    summary={
                        "dry_run": dry_run,
                        "removed_count": res.get("removed_count", 0),
                        "after_rows": res.get("after_rows", 0),
                    },
                    error=res.get("error"),
                )
                if isinstance(res, dict):
                    res.setdefault("ok", bool(res.get("success", True)))
                    res.setdefault("success", True)
                    res["dev_log_path"] = str(log_p)
                return (200 if res.get("success", True) else 400), res
            finally:
                end_inline()

        if clean_route == "/api/dev/checklist-cleanup/restore" and m_up == "POST":
            try:
                from Core.checklist_cleaner import restore_quarantined_rows
            except ImportError as exc:
                return 501, {"ok": False, "success": False, "error": f"checklist_cleaner unavailable: {exc}"}
            restore_all = _parse_bool(body.get("restore_all") if "restore_all" in body else body.get("restoreAll"), default=False)
            batch_id = str(body.get("batch_id") or body.get("batchId") or "").strip() or None
            cats_in = body.get("categories") if isinstance(body.get("categories"), list) else None
            row_idx_in = body.get("row_indices") if isinstance(body.get("row_indices"), list) else (
                body.get("rowIndices") if isinstance(body.get("rowIndices"), list) else None
            )
            dlog, end_inline = _create_dev_tool_logger("checklist_restore", "Master Checklist Quarantine Restore", ctx)
            try:
                dlog.emit(f"Restoring quarantined checklist rows restore_all={restore_all} batch_id={batch_id} categories={cats_in}")
                res = restore_quarantined_rows(
                    batch_id=batch_id,
                    categories=cats_in,
                    row_indices=row_idx_in,
                    restore_all=restore_all,
                    refresh_caches=True,
                    log_fn=dlog.emit,
                )
                if res.get("success", True):
                    _invalidate_hub_checklist_cache(ctx)
                    dlog.emit("Invalidated in-memory Master Checklist & Set Checklist RAM caches.")
                dlog.emit(
                    f"Restore finished: restored={res.get('restored_count', 0)} "
                    f"after_rows={res.get('after_rows', 0)} remaining_quarantined={res.get('remaining_quarantined', 0)}"
                )
                log_p = dlog.finish(
                    ok=bool(res.get("success", True)),
                    summary={
                        "restored_count": res.get("restored_count", 0),
                        "remaining_quarantined": res.get("remaining_quarantined", 0),
                    },
                    error=res.get("error"),
                )
                if isinstance(res, dict):
                    res.setdefault("ok", bool(res.get("success", True)))
                    res.setdefault("success", True)
                    res["dev_log_path"] = str(log_p)
                return (200 if res.get("success", True) else 400), res
            finally:
                end_inline()

        if clean_route == "/api/dev/checklist-cleanup/rules" and m_up in ("GET", "POST"):
            try:
                from Core.checklist_cleaner import load_checklist_cleanup_rules, save_checklist_cleanup_rules
            except ImportError as exc:
                return 501, {"ok": False, "success": False, "error": f"checklist_cleaner unavailable: {exc}"}
            if m_up == "GET":
                rules = load_checklist_cleanup_rules()
                return 200, {"ok": True, "success": True, "rules": rules}

            current_rules = load_checklist_cleanup_rules()
            merged_rules = dict(current_rules) if isinstance(current_rules, dict) else {}
            if "auto_clean_on_rebuild" in body or "autoCleanOnRebuild" in body:
                raw_ac = body.get("auto_clean_on_rebuild") if "auto_clean_on_rebuild" in body else body.get("autoCleanOnRebuild")
                merged_rules["auto_clean_on_rebuild"] = _parse_bool(raw_ac, default=False)
            if isinstance(body.get("categories"), dict):
                prev_cats = dict(merged_rules.get("categories") or {})
                for k, v in body["categories"].items():
                    prev_cats[str(k)] = _parse_bool(v, default=False)
                merged_rules["categories"] = prev_cats

            dlog, end_inline = _create_dev_tool_logger("checklist_rules", "Save Checklist Cleanup Rules", ctx)
            try:
                dlog.emit(f"Saving checklist_cleanup_rules.json: auto_clean_on_rebuild={merged_rules.get('auto_clean_on_rebuild')}")
                saved_rules = save_checklist_cleanup_rules(merged_rules)
                try:
                    from Core.settings_backup import trigger_auto_snapshot
                    threading.Thread(
                        target=trigger_auto_snapshot,
                        kwargs={"reason": "checklist_cleanup_rules"},
                        name="tabulas-auto-settings-snapshot",
                        daemon=True,
                    ).start()
                except Exception:
                    pass
                dlog.emit(f"Saved rules: {json.dumps(saved_rules, default=str)}")
                log_p = dlog.finish(ok=True, summary=saved_rules)
                return 200, {
                    "ok": True,
                    "success": True,
                    "rules": saved_rules,
                    "dev_log_path": str(log_p),
                }
            finally:
                end_inline()

        # 12. POST (or GET) /api/inventory/edit-sku/preview
        if clean_route == "/api/inventory/edit-sku/preview" and m_up in ("POST", "GET"):
            old_sku = (
                str(body.get("old_sku") or body.get("oldSku") or "").strip()
                or _first_query_param(query_params, "old_sku", "oldSku")
            )
            new_sku = (
                str(body.get("new_sku") or body.get("newSku") or "").strip()
                or _first_query_param(query_params, "new_sku", "newSku")
            )
            mode = (
                str(body.get("mode") or "").strip().lower()
                or _first_query_param(query_params, "mode").lower()
                or "auto"
            )
            dlog, end_inline = _create_dev_tool_logger("sku_edit_preview", f"Safe SKU Edit Preview ({old_sku} -> {new_sku})", ctx)
            try:
                dlog.emit(f"Previewing SKU edit old_sku={old_sku} new_sku={new_sku} mode={mode}")
                res = preview_edit_sku(old_sku=old_sku, new_sku=new_sku, mode=mode)
                dlog.emit(f"Preview result success={res.get('success')} resolved_mode={res.get('mode', mode)} collision={res.get('collision', False)}")
                log_p = dlog.finish(ok=bool(res.get("success")), summary={"old_sku": old_sku, "new_sku": new_sku, "mode": mode}, error=res.get("error"))
                if isinstance(res, dict):
                    res["dev_log_path"] = str(log_p)
                status_code = 200 if res.get("success") else int(res.get("status_code") or 400)
                return status_code, res
            finally:
                end_inline()

        # 13. POST /api/inventory/edit-sku
        if clean_route == "/api/inventory/edit-sku" and m_up == "POST":
            old_sku = str(body.get("old_sku") or body.get("oldSku") or "").strip()
            new_sku = str(body.get("new_sku") or body.get("newSku") or "").strip()
            mode = str(body.get("mode") or "reassign").strip().lower() or "reassign"
            allow_swap = _parse_bool(
                body.get("allow_swap") if "allow_swap" in body else body.get("allowSwap"),
                default=False,
            )
            dlog, end_inline = _create_dev_tool_logger("sku_edit", f"Safe SKU Edit ({old_sku} -> {new_sku})", ctx)
            try:
                dlog.emit(f"Executing SKU edit old_sku={old_sku} new_sku={new_sku} mode={mode} allow_swap={allow_swap}")
                res = execute_edit_sku(
                    old_sku=old_sku,
                    new_sku=new_sku,
                    mode=mode,
                    allow_swap=allow_swap,
                    server_context=ctx,
                )
                dlog.emit(f"SKU edit completed success={res.get('success')} renamed_files={len(res.get('renamed_files') or [])}")
                log_p = dlog.finish(ok=bool(res.get("success")), summary={"old_sku": old_sku, "new_sku": new_sku, "mode": mode}, error=res.get("error"))
                if isinstance(res, dict):
                    res["dev_log_path"] = str(log_p)
                if res.get("success"):
                    return 200, res
                if res.get("status_code") == 409 or res.get("collision") or res.get("locked"):
                    return 409, res
                return int(res.get("status_code") or 400), res
            finally:
                end_inline()

        return 404, {
            "ok": False,
            "success": False,
            "error": f"Unknown undo/memory route: {m_up} {clean_route}",
        }
    except Exception as exc:
        try:
            from Core.master_logger import log_backend_exception

            log_backend_exception(f"handle_undo_memory_http_request {m_up} {clean_route}", exc, tb_str=traceback.format_exc())
        except Exception:
            pass
        return 500, {
            "ok": False,
            "success": False,
            "error": str(exc),
        }


__all__ = [
    "DEV_AND_UNDO_ROUTE_PREFIXES",
    "handle_undo_memory_http_request",
    "invalidate_memory_stats_cache",
]
