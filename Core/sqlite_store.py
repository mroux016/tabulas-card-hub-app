"""
Core/sqlite_store.py — Tabulas Card Hub v0.31.0-beta.2
Thin compatibility facade over the split WAL-mode relational stores:
  - `Core.inventory_db` (`Data/inventory.sqlite3`) for operational inventory
  - `Core.catalog_db` (`Data/catalog.sqlite3`) for set checklists & assets

When `db_path is None`:
  - inventory helpers delegate to `Data/inventory.sqlite3`
  - catalog helpers delegate to `Data/catalog.sqlite3`
When callers explicitly pass `db_path=...` (legacy v0.31.0-beta.1 tests):
  - `db_path` is passed straight through to the delegated module.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

import pandas as pd

import Core.config as _cfg
from Core.catalog_db import (
    close_catalog_db_conns,
    ensure_catalog_schema,
    get_catalog_db_path,
    query_card_parallels_map_catalog,
    query_checklist_lookup_catalog,
    query_checklist_rows_for_card_catalog,
    query_set_subsets_catalog,
    reset_catalog_db_for_tests,
    sync_set_checklists_to_catalog,
)
from Core.inventory_db import (
    close_inventory_db_conns,
    delete_inventory_skus_in_db,
    drain_pending_card_file_renames,
    enqueue_scoped_card_file_renames,
    ensure_inventory_schema,
    ensure_inventory_synced_from_csv,
    flush_inventory_csv_mirror,
    get_inventory_db_path,
    get_inventory_row_by_sku,
    get_inventory_rows_by_skus,
    is_inventory_db_dirty,
    load_all_inventory_rows_from_db,
    mark_skus_audit_confirmed,
    replace_all_inventory_rows_in_db,
    reset_inventory_db_for_tests,
    schedule_inventory_csv_mirror_flush,
    shutdown_inventory_db,
    upsert_inventory_pricing_rows,
    upsert_inventory_rows,
)


def get_core_sqlite_db_path(db_path: Optional[Path | str] = None) -> Path:
    """Legacy helper returning `db_path` or `Data/tabulas_core.sqlite3`."""
    if db_path is not None:
        return Path(db_path)
    override = getattr(_cfg, "CORE_SQLITE_DB_PATH", None)
    if override is not None and str(override).strip():
        return Path(override)
    data_dir = getattr(_cfg, "DATA_DIR", None)
    if data_dir is not None and str(data_dir).strip():
        return Path(data_dir) / "tabulas_core.sqlite3"
    return Path(_cfg.BASE_DIR) / "Data" / "tabulas_core.sqlite3"


def ensure_schema(db_path: Optional[Path | str] = None) -> Path:
    """
    When `db_path is None`: ensures BOTH `inventory.sqlite3` and `catalog.sqlite3` schemas.
    When `db_path is not None`: ensures BOTH schemas inside that explicit `db_path`.
    """
    if db_path is not None:
        inv_p = ensure_inventory_schema(db_path)
        ensure_catalog_schema(db_path)
        return inv_p
    inv_p = ensure_inventory_schema(None)
    ensure_catalog_schema(None)
    return inv_p


def sync_set_checklists_to_sqlite(
    set_name: Optional[str] = None,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    blocking: bool = True,
) -> dict[str, Any]:
    return sync_set_checklists_to_catalog(
        set_name,
        set_checklists_dir=set_checklists_dir,
        db_path=db_path,
        blocking=blocking,
    )


def query_checklist_rows_for_card_sqlite(
    set_name: str,
    card_number: str = "",
    subset_hint: str = "",
    limit: Optional[int] = None,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    blocking: bool = True,
) -> list[dict[str, Any]]:
    return query_checklist_rows_for_card_catalog(
        set_name,
        card_number=card_number,
        subset_hint=subset_hint,
        limit=limit,
        set_checklists_dir=set_checklists_dir,
        db_path=db_path,
        blocking=blocking,
    )


def query_set_subsets_sqlite(
    set_name: str,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    blocking: bool = True,
) -> list[dict[str, Any]]:
    return query_set_subsets_catalog(
        set_name,
        set_checklists_dir=set_checklists_dir,
        db_path=db_path,
        blocking=blocking,
    )


def query_checklist_lookup_sqlite(
    set_name: str,
    q_txt: str = "",
    card_num: str = "",
    sub_hint: str = "",
    lim: int = 40,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    blocking: bool = True,
) -> Optional[dict[str, Any]]:
    return query_checklist_lookup_catalog(
        set_name,
        q_txt=q_txt,
        card_num=card_num,
        sub_hint=sub_hint,
        lim=lim,
        set_checklists_dir=set_checklists_dir,
        db_path=db_path,
        blocking=blocking,
    )


def query_card_parallels_map_sqlite(
    set_name: str,
    card_number: str,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    blocking: bool = True,
) -> list[dict[str, Any]]:
    return query_card_parallels_map_catalog(
        set_name,
        card_number=card_number,
        set_checklists_dir=set_checklists_dir,
        db_path=db_path,
        blocking=blocking,
    )


def shutdown_sqlite_store(flush_csv: bool = True) -> dict[str, Any]:
    res = shutdown_inventory_db(flush_csv=flush_csv)
    close_catalog_db_conns()
    return res


def reset_sqlite_store_for_tests() -> None:
    reset_inventory_db_for_tests()
    reset_catalog_db_for_tests()


__all__ = [
    "close_catalog_db_conns",
    "close_inventory_db_conns",
    "delete_inventory_skus_in_db",
    "drain_pending_card_file_renames",
    "enqueue_scoped_card_file_renames",
    "ensure_catalog_schema",
    "ensure_inventory_schema",
    "ensure_inventory_synced_from_csv",
    "ensure_schema",
    "flush_inventory_csv_mirror",
    "get_catalog_db_path",
    "get_core_sqlite_db_path",
    "get_inventory_db_path",
    "get_inventory_row_by_sku",
    "get_inventory_rows_by_skus",
    "is_inventory_db_dirty",
    "load_all_inventory_rows_from_db",
    "mark_skus_audit_confirmed",
    "query_card_parallels_map_catalog",
    "query_card_parallels_map_sqlite",
    "query_checklist_lookup_catalog",
    "query_checklist_lookup_sqlite",
    "query_checklist_rows_for_card_catalog",
    "query_checklist_rows_for_card_sqlite",
    "query_set_subsets_catalog",
    "query_set_subsets_sqlite",
    "replace_all_inventory_rows_in_db",
    "reset_catalog_db_for_tests",
    "reset_inventory_db_for_tests",
    "reset_sqlite_store_for_tests",
    "schedule_inventory_csv_mirror_flush",
    "shutdown_inventory_db",
    "shutdown_sqlite_store",
    "sync_set_checklists_to_catalog",
    "sync_set_checklists_to_sqlite",
    "upsert_inventory_pricing_rows",
    "upsert_inventory_rows",
]
