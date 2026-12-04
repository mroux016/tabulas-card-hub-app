from __future__ import annotations

"""
Core/undo_memory_routes.py — Pure-Python HTTP Route Dispatcher for Undo Commit, Orphan Cleanup,
Dev Tools Memory/VRAM Purge, and Clean System Shutdown.

Delegated directly from `launch_tabulas_hub.py` (`http.server.BaseHTTPRequestHandler`),
following the exact pattern of `Core/scope_filters.py` (`handle_scope_filter_http_request`).
"""

import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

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

_OWNED_ROUTE_PREFIXES = (
    "/api/inventory/committed-batches",
    "/api/inventory/undo-commit",
    "/api/inventory/edit-sku",
    "/api/dev/orphan-collection-images",
    "/api/dev/inventory-audit",
    "/api/dev/memory-stats",
    "/api/dev/purge-memory",
    "/api/system/shutdown",
)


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
    Orphan `_My_Collection`, Dev Memory/Purge, or System Shutdown endpoints, else `None`.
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
            res = preview_undo_commit(source_batch=sb, commit_id=cid, mode=mode)
            return (200 if res.get("success") else 400), res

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
            res = execute_undo_commit(
                source_batch=sb,
                commit_id=cid,
                mode=mode,
                server_context=ctx,
            )
            if res.get("success"):
                return 200, res
            if res.get("locked"):
                return 409, res
            return 400, res

        # 4. GET /api/dev/orphan-collection-images
        if clean_route == "/api/dev/orphan-collection-images" and m_up == "GET":
            return 200, scan_orphan_collection_images()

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
            res = clean_orphan_collection_images(dry_run=dry_run, action=action, paths=paths_list)
            return (200 if res.get("success") else 400), res

        # 6. GET /api/dev/memory-stats
        if clean_route == "/api/dev/memory-stats" and m_up == "GET":
            return 200, get_memory_stats(server_context=ctx)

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
            res = purge_memory(mode=mode, clear_disk_temp=clear_disk, server_context=ctx)
            return 200, res

        # 8. POST /api/system/shutdown
        if clean_route == "/api/system/shutdown" and m_up == "POST":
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

            timer = threading.Timer(
                0.25,
                lambda: shutdown_all_resources(
                    server_context=ctx,
                    reason="api_shutdown",
                    exit_process=True,
                ),
            )
            timer.daemon = True
            timer.start()
            return 200, {
                "ok": True,
                "success": True,
                "shutting_down": True,
                "message": "Shutting down Tabulas Card Hub cleanly...",
            }

        # 9. GET /api/dev/inventory-audit
        if clean_route == "/api/dev/inventory-audit" and m_up == "GET":
            res = run_inventory_audit()
            return (200 if res.get("success") else 400), res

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
            res = repair_inventory_audit(
                action=act_str,
                actions=actions_list,
                dry_run=dry_run,
                skus=skus_list,
                paths=paths_list,
                server_context=ctx,
            )
            if res.get("success"):
                return 200, res
            if res.get("locked"):
                return 409, res
            return 400, res

        # 11. POST (or GET) /api/inventory/edit-sku/preview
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
            res = preview_edit_sku(old_sku=old_sku, new_sku=new_sku, mode=mode)
            status_code = 200 if res.get("success") else int(res.get("status_code") or 400)
            return status_code, res

        # 12. POST /api/inventory/edit-sku
        if clean_route == "/api/inventory/edit-sku" and m_up == "POST":
            old_sku = str(body.get("old_sku") or body.get("oldSku") or "").strip()
            new_sku = str(body.get("new_sku") or body.get("newSku") or "").strip()
            mode = str(body.get("mode") or "reassign").strip().lower() or "reassign"
            allow_swap = _parse_bool(
                body.get("allow_swap") if "allow_swap" in body else body.get("allowSwap"),
                default=False,
            )
            res = execute_edit_sku(
                old_sku=old_sku,
                new_sku=new_sku,
                mode=mode,
                allow_swap=allow_swap,
                server_context=ctx,
            )
            if res.get("success"):
                return 200, res
            if res.get("status_code") == 409 or res.get("collision") or res.get("locked"):
                return 409, res
            return int(res.get("status_code") or 400), res

        return 404, {
            "ok": False,
            "success": False,
            "error": f"Unknown undo/memory route: {m_up} {clean_route}",
        }
    except Exception as exc:
        return 500, {
            "ok": False,
            "success": False,
            "error": str(exc),
        }


__all__ = ["handle_undo_memory_http_request"]
