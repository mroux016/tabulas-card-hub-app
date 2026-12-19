"""
Core/sqlite_store.py — Tabulas Card Hub v0.31.0-beta.1
Embedded SQLite WAL operational store (`Data/tabulas_core.sqlite3`) for:
  - O(1) single-SKU inventory reads & atomic WAL upserts (no synchronous 11k-row CSV rewrites)
  - Coalesced debounced mirroring to `Inventory.csv` (preserving 50% shrink guard & backups)
  - Asynchronous scoped `_Cards` file renames off the HTTP thread
  - Incremental `Set_Checklists/*.csv` indexing with sub-15ms indexed SQLite queries
"""
from __future__ import annotations

import csv
import json
import logging
import os
import queue
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

import pandas as pd

import Core.config as _cfg

_LOGGER = logging.getLogger(__name__)

_WRITE_LOCK = threading.RLock()
_TIMER_LOCK = threading.Lock()
_CONN_LOCK = threading.Lock()
_RENAME_QUEUE_LOCK = threading.Lock()
_SYNC_META_LOCK = threading.Lock()

# Tracked connections so shutdown / reset_sqlite_store_for_tests can close every handle cleanly
_ALL_CONNS: list[sqlite3.Connection] = []
_TLS = threading.local()

_FLUSH_TIMER: Optional[threading.Timer] = None
_FLUSH_TARGET_DB: Optional[Path] = None
_FLUSH_TARGET_INV: Optional[Path] = None

_RENAME_QUEUE: "queue.Queue[Optional[dict[str, Any]]]" = queue.Queue()
_RENAME_WORKER_THREAD: Optional[threading.Thread] = None
_RENAME_WORKER_GEN: int = 0

# Lightweight in-process cache of synced checklist dir mtimes so repeated queries take <1ms
_CHK_DIR_SIG_CACHE: dict[str, tuple[float, int, tuple[tuple[str, int, int], ...]]] = {}
_INV_SYNC_SIG_CACHE: dict[str, tuple[str, int, int]] = {}
_SCHEMA_READY_PATHS: set[str] = set()

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS store_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inventory_skus (
    sku TEXT PRIMARY KEY,
    set_name TEXT,
    subset TEXT,
    card_number TEXT,
    player TEXT,
    team TEXT,
    print_run TEXT,
    attributes TEXT,
    hold_tag TEXT,
    status TEXT,
    needs_revalue TEXT,
    is_auto TEXT,
    auto_type TEXT,
    is_relic TEXT,
    relic_type TEXT,
    is_rookie TEXT,
    row_order INTEGER,
    row_json TEXT NOT NULL,
    updated_at_ns INTEGER
);

CREATE INDEX IF NOT EXISTS idx_inv_set_name ON inventory_skus(set_name);
CREATE INDEX IF NOT EXISTS idx_inv_subset ON inventory_skus(subset);
CREATE INDEX IF NOT EXISTS idx_inv_card_number ON inventory_skus(card_number);
CREATE INDEX IF NOT EXISTS idx_inv_player ON inventory_skus(player);
CREATE INDEX IF NOT EXISTS idx_inv_hold_tag ON inventory_skus(hold_tag);
CREATE INDEX IF NOT EXISTS idx_inv_status ON inventory_skus(status);
CREATE INDEX IF NOT EXISTS idx_inv_needs_revalue ON inventory_skus(needs_revalue);
CREATE INDEX IF NOT EXISTS idx_inv_row_order ON inventory_skus(row_order);

CREATE TABLE IF NOT EXISTS checklist_file_meta (
    filename TEXT PRIMARY KEY,
    set_name TEXT NOT NULL,
    set_key TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL,
    file_size INTEGER NOT NULL,
    row_count INTEGER NOT NULL,
    updated_at_ns INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS checklist_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file TEXT NOT NULL,
    set_name TEXT NOT NULL,
    set_key TEXT NOT NULL,
    subset TEXT NOT NULL,
    subset_norm TEXT NOT NULL,
    subset_canon TEXT NOT NULL,
    card_number TEXT NOT NULL,
    card_number_lower TEXT NOT NULL,
    card_number_norm TEXT NOT NULL,
    base_card_number_key TEXT NOT NULL,
    player TEXT NOT NULL,
    player_lower TEXT NOT NULL,
    team TEXT NOT NULL,
    team_lower TEXT NOT NULL,
    print_run TEXT NOT NULL,
    attributes TEXT NOT NULL,
    tcdb_cid TEXT NOT NULL,
    subset_family TEXT NOT NULL,
    subset_tier TEXT NOT NULL,
    is_auto INTEGER NOT NULL,
    auto_type TEXT NOT NULL,
    is_relic INTEGER NOT NULL,
    relic_type TEXT NOT NULL,
    is_rookie INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chk_set_cnum_norm ON checklist_rows(set_name, card_number_norm);
CREATE INDEX IF NOT EXISTS idx_chk_set_base_cnum ON checklist_rows(set_name, base_card_number_key);
CREATE INDEX IF NOT EXISTS idx_chk_set_subset_norm ON checklist_rows(set_name, subset_norm);
CREATE INDEX IF NOT EXISTS idx_chk_key_cnum_norm ON checklist_rows(set_key, card_number_norm);
CREATE INDEX IF NOT EXISTS idx_chk_key_base_cnum ON checklist_rows(set_key, base_card_number_key);
CREATE INDEX IF NOT EXISTS idx_chk_key_subset_canon ON checklist_rows(set_key, subset_canon);
CREATE INDEX IF NOT EXISTS idx_chk_set_player_low ON checklist_rows(set_name, player_lower);
CREATE INDEX IF NOT EXISTS idx_chk_source_file ON checklist_rows(source_file);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_core_sqlite_db_path(db_path: Optional[Path | str] = None) -> Path:
    """Dynamically resolves `Data/tabulas_core.sqlite3` honoring test monkeypatches."""
    if db_path is not None:
        return Path(db_path)
    override = getattr(_cfg, "CORE_SQLITE_DB_PATH", None)
    if override is not None and str(override).strip():
        return Path(override)
    data_dir = getattr(_cfg, "DATA_DIR", None)
    if data_dir is not None and str(data_dir).strip():
        return Path(data_dir) / "tabulas_core.sqlite3"
    return Path(_cfg.BASE_DIR) / "Data" / "tabulas_core.sqlite3"


def _resolve_inv_csv_path(inv_path: Optional[Path | str] = None) -> Path:
    if inv_path is not None:
        return Path(inv_path)
    from Core.database import get_live_inventory_csv_path

    return Path(get_live_inventory_csv_path())


def _resolve_set_checklists_dir(set_checklists_dir: Optional[Path | str] = None) -> Path:
    if set_checklists_dir is not None:
        return Path(set_checklists_dir)
    chk_dir = getattr(_cfg, "SET_CHECKLISTS_DIR", None)
    if chk_dir is None:
        chk_dir = Path(_cfg.DATA_DIR) / "Checklists_and_Resources" / "Set_Checklists"
    return Path(_cfg.resolve_sandbox_read_path(chk_dir))


def _norm_key(p: Path | str) -> str:
    return os.path.normcase(str(Path(p).resolve()))


def _assert_write_allowed(db_p: Path, operation: str) -> Path:
    checked = _cfg.assert_pytest_prod_write_blocked(db_p, operation=operation)
    checked = _cfg.assert_sandbox_write_allowed(checked)
    return Path(checked)


def _get_tls_conns() -> dict[tuple[str, str], sqlite3.Connection]:
    conns = getattr(_TLS, "conns", None)
    if conns is None:
        conns = {}
        _TLS.conns = conns
    return conns


def _open_write_conn(db_path: Optional[Path | str] = None, *, operation: str = "sqlite_write") -> sqlite3.Connection:
    db_p = _assert_write_allowed(get_core_sqlite_db_path(db_path), operation)
    db_p.parent.mkdir(parents=True, exist_ok=True)
    key = (_norm_key(db_p), "rw")
    conns = _get_tls_conns()
    conn = conns.get(key)
    if conn is not None:
        try:
            # Verify file still exists & connection is open
            conn.execute("SELECT 1")
            if db_p.exists():
                return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            conns.pop(key, None)

    conn = sqlite3.connect(str(db_p), timeout=10.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA cache_size=-64000;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conns[key] = conn
    with _CONN_LOCK:
        _ALL_CONNS.append(conn)
    return conn


def _open_ro_conn(db_path: Optional[Path | str] = None) -> Optional[sqlite3.Connection]:
    db_p = get_core_sqlite_db_path(db_path)
    if not db_p.is_file():
        return None
    key = (_norm_key(db_p), "ro")
    conns = _get_tls_conns()
    conn = conns.get(key)
    if conn is not None:
        try:
            conn.execute("SELECT 1")
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            conns.pop(key, None)

    uri = f"file:{db_p.resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conns[key] = conn
        with _CONN_LOCK:
            _ALL_CONNS.append(conn)
        return conn
    except sqlite3.OperationalError:
        return None


def _close_all_conns() -> None:
    with _CONN_LOCK:
        conns_to_close = list(_ALL_CONNS)
        _ALL_CONNS.clear()
    for c in conns_to_close:
        try:
            c.close()
        except Exception:
            pass
    tls_conns = getattr(_TLS, "conns", None)
    if isinstance(tls_conns, dict):
        tls_conns.clear()
    _SCHEMA_READY_PATHS.clear()


def _get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM store_meta WHERE key = ?", (key,)).fetchone()
    return str(row[0]) if row is not None else default


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO store_meta(key, value, updated_at) VALUES(?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, str(value), _utc_now_iso()),
    )


def ensure_schema(db_path: Optional[Path | str] = None) -> Path:
    db_p = _assert_write_allowed(get_core_sqlite_db_path(db_path), "sqlite_ensure_schema")
    nk = _norm_key(db_p)
    if nk in _SCHEMA_READY_PATHS and db_p.is_file():
        return db_p
    with _WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="sqlite_ensure_schema")
        conn.executescript(_SCHEMA_SQL)
        _SCHEMA_READY_PATHS.add(nk)
    return db_p


def _bool_int(val: Any) -> int:
    s = str(val or "").strip().lower()
    return 1 if s in ("true", "1", "yes", "y", "t") else 0


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and pd.isna(val):
        return ""
    s = str(val)
    if s.strip() in ("nan", "NaN", "<NA>", "None"):
        return ""
    return s


def _row_dict_to_inv_tuple(row_dict: Mapping[str, Any], row_order: int, now_ns: int) -> tuple[Any, ...]:
    sku = _clean_str(row_dict.get("SKU")).strip()
    clean_d = {str(k): _clean_str(v) for k, v in row_dict.items()}
    clean_d["SKU"] = sku
    row_json = json.dumps(clean_d, ensure_ascii=False, separators=(",", ":"))
    return (
        sku,
        clean_d.get("Set", ""),
        clean_d.get("Subset", ""),
        clean_d.get("Card Number", ""),
        clean_d.get("Player", ""),
        clean_d.get("Team", ""),
        clean_d.get("Print Run", ""),
        clean_d.get("Attributes", ""),
        clean_d.get("Hold_Tag", ""),
        clean_d.get("Status", ""),
        clean_d.get("Needs_Revalue", "False"),
        clean_d.get("Is_Auto", "False"),
        clean_d.get("Auto_Type", ""),
        clean_d.get("Is_Relic", "False"),
        clean_d.get("Relic_Type", ""),
        clean_d.get("Is_Rookie", "False"),
        int(row_order),
        row_json,
        int(now_ns),
    )


def ensure_inventory_synced_from_csv(
    inv_path: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    force: bool = False,
) -> dict[str, Any]:
    """
    Hydrates `inventory_skus` from `Inventory.csv` when:
      - `force=True`
      - DB is empty and CSV has rows
      - CSV path changed (e.g. test fixture switch)
      - CSV `(mtime_ns, size)` differs from `store_meta` AND DB is NOT dirty
    """
    db_p = ensure_schema(db_path)
    csv_p = _resolve_inv_csv_path(inv_path)
    csv_key = _norm_key(csv_p)
    db_key = _norm_key(db_p)

    try:
        st = csv_p.stat() if csv_p.is_file() else None
        csv_mtime_ns = int(st.st_mtime_ns) if st is not None else -1
        csv_size = int(st.st_size) if st is not None else 0
    except OSError:
        csv_mtime_ns, csv_size = -1, 0

    if not force:
        with _SYNC_META_LOCK:
            cached_sig = _INV_SYNC_SIG_CACHE.get(db_key)
        if cached_sig == (csv_key, csv_mtime_ns, csv_size):
            return {"ok": True, "synced": False, "reason": "sig_cache_hit", "db_path": str(db_p)}

    with _WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="sqlite_sync_inventory")
        dirty_flag = _get_meta(conn, "inventory_dirty", "0") == "1"
        meta_path = _get_meta(conn, "inventory_csv_path", "")
        meta_mtime = int(_get_meta(conn, "inventory_csv_mtime_ns", "-1") or -1)
        meta_size = int(_get_meta(conn, "inventory_csv_size", "-1") or -1)
        row_cnt = int(conn.execute("SELECT COUNT(*) FROM inventory_skus").fetchone()[0])

        same_csv_path = (meta_path == csv_key) or (not meta_path and row_cnt == 0)
        needs_sync = False
        reason = "up_to_date"
        if force:
            needs_sync = True
            reason = "forced"
        elif not same_csv_path:
            needs_sync = True
            reason = "csv_path_changed"
        elif row_cnt == 0 and csv_size > 0:
            needs_sync = True
            reason = "db_empty"
        elif not dirty_flag and (csv_mtime_ns != meta_mtime or csv_size != meta_size):
            needs_sync = True
            reason = "csv_newer"

        if not needs_sync:
            with _SYNC_META_LOCK:
                _INV_SYNC_SIG_CACHE[db_key] = (csv_key, csv_mtime_ns, csv_size)
            return {"ok": True, "synced": False, "reason": reason, "rows": row_cnt, "db_path": str(db_p)}

        from Core.database import EFFECTIVE_INVENTORY_COLUMNS, load_inventory_df

        # Load CSV cleanly (avoid recursive sqlite hook)
        if csv_p.is_file() and csv_size > 0:
            if _norm_key(csv_p) == _norm_key(_resolve_inv_csv_path(None)):
                df = load_inventory_df(copy_on_write_prod=True)
            else:
                df = pd.read_csv(csv_p, dtype=str, keep_default_na=False).fillna("")
                for col in EFFECTIVE_INVENTORY_COLUMNS:
                    if col not in df.columns:
                        df[col] = ""
        else:
            df = pd.DataFrame(columns=EFFECTIVE_INVENTORY_COLUMNS)

        cols_list = list(df.columns) if not df.empty else list(EFFECTIVE_INVENTORY_COLUMNS)
        now_ns = time.time_ns()
        records = df.to_dict(orient="records") if not df.empty else []
        tuples = []
        seen_skus: set[str] = set()
        for idx, rec in enumerate(records):
            sku = _clean_str(rec.get("SKU")).strip()
            if not sku or sku in seen_skus:
                continue
            seen_skus.add(sku)
            tuples.append(_row_dict_to_inv_tuple(rec, idx, now_ns))

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM inventory_skus")
            if tuples:
                conn.executemany(
                    "INSERT INTO inventory_skus("
                    "sku, set_name, subset, card_number, player, team, print_run, attributes, "
                    "hold_tag, status, needs_revalue, is_auto, auto_type, is_relic, relic_type, "
                    "is_rookie, row_order, row_json, updated_at_ns"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    tuples,
                )
            _set_meta(conn, "inventory_csv_path", csv_key)
            _set_meta(conn, "inventory_csv_mtime_ns", str(csv_mtime_ns))
            _set_meta(conn, "inventory_csv_size", str(csv_size))
            _set_meta(conn, "inventory_columns_json", json.dumps(cols_list, ensure_ascii=False))
            _set_meta(conn, "inventory_dirty", "0")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        with _SYNC_META_LOCK:
            _INV_SYNC_SIG_CACHE[db_key] = (csv_key, csv_mtime_ns, csv_size)
        return {"ok": True, "synced": True, "reason": reason, "rows": len(tuples), "db_path": str(db_p)}


def get_inventory_row_by_sku(
    sku: str,
    *,
    db_path: Optional[Path | str] = None,
    inv_path: Optional[Path | str] = None,
) -> Optional[dict[str, Any]]:
    sku_s = str(sku or "").strip()
    if not sku_s:
        return None
    ensure_inventory_synced_from_csv(inv_path=inv_path, db_path=db_path)
    conn = _open_ro_conn(db_path)
    if conn is None:
        return None
    row = conn.execute("SELECT row_json FROM inventory_skus WHERE sku = ?", (sku_s,)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


def get_inventory_rows_by_skus(
    skus: Sequence[str],
    *,
    db_path: Optional[Path | str] = None,
    inv_path: Optional[Path | str] = None,
) -> dict[str, dict[str, Any]]:
    clean_skus = list(dict.fromkeys(str(s or "").strip() for s in skus if str(s or "").strip()))
    if not clean_skus:
        return {}
    ensure_inventory_synced_from_csv(inv_path=inv_path, db_path=db_path)
    conn = _open_ro_conn(db_path)
    if conn is None:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(clean_skus), 500):
        chunk = clean_skus[i : i + 500]
        placeholders = ",".join("?" for _ in chunk)
        cur = conn.execute(f"SELECT sku, row_json FROM inventory_skus WHERE sku IN ({placeholders})", chunk)
        for r in cur.fetchall():
            try:
                out[str(r[0])] = json.loads(r[1])
            except Exception:
                continue
    return out


def upsert_inventory_rows(
    rows_dicts: Sequence[Mapping[str, Any]],
    *,
    columns: Optional[Sequence[str]] = None,
    db_path: Optional[Path | str] = None,
    mark_dirty: bool = True,
) -> int:
    if not rows_dicts:
        return 0
    db_p = ensure_schema(db_path)
    now_ns = time.time_ns()
    with _WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="sqlite_upsert_inventory_rows")
        existing_cols_raw = _get_meta(conn, "inventory_columns_json", "[]")
        try:
            existing_cols: list[str] = list(json.loads(existing_cols_raw))
        except Exception:
            existing_cols = []
        if columns:
            for c in columns:
                cs = str(c)
                if cs and cs not in existing_cols:
                    existing_cols.append(cs)
        for rd in rows_dicts:
            for k in rd.keys():
                ks = str(k)
                if ks and ks not in existing_cols:
                    existing_cols.append(ks)

        max_ord_row = conn.execute("SELECT COALESCE(MAX(row_order), -1) FROM inventory_skus").fetchone()
        next_ord = int(max_ord_row[0]) + 1 if max_ord_row is not None else 0

        existing_orders: dict[str, int] = {}
        skus_in = [str(rd.get("SKU") or "").strip() for rd in rows_dicts if str(rd.get("SKU") or "").strip()]
        for i in range(0, len(skus_in), 500):
            ch = skus_in[i : i + 500]
            ph = ",".join("?" for _ in ch)
            for r in conn.execute(f"SELECT sku, row_order FROM inventory_skus WHERE sku IN ({ph})", ch).fetchall():
                existing_orders[str(r[0])] = int(r[1]) if r[1] is not None else next_ord

        tuples = []
        for rd in rows_dicts:
            sku = _clean_str(rd.get("SKU")).strip()
            if not sku:
                continue
            r_ord = existing_orders.get(sku)
            if r_ord is None:
                r_ord = next_ord
                next_ord += 1
                existing_orders[sku] = r_ord
            tuples.append(_row_dict_to_inv_tuple(rd, r_ord, now_ns))

        if not tuples:
            return 0

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                "INSERT INTO inventory_skus("
                "sku, set_name, subset, card_number, player, team, print_run, attributes, "
                "hold_tag, status, needs_revalue, is_auto, auto_type, is_relic, relic_type, "
                "is_rookie, row_order, row_json, updated_at_ns"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(sku) DO UPDATE SET "
                "set_name=excluded.set_name, subset=excluded.subset, card_number=excluded.card_number, "
                "player=excluded.player, team=excluded.team, print_run=excluded.print_run, "
                "attributes=excluded.attributes, hold_tag=excluded.hold_tag, status=excluded.status, "
                "needs_revalue=excluded.needs_revalue, is_auto=excluded.is_auto, auto_type=excluded.auto_type, "
                "is_relic=excluded.is_relic, relic_type=excluded.relic_type, is_rookie=excluded.is_rookie, "
                "row_json=excluded.row_json, updated_at_ns=excluded.updated_at_ns",
                tuples,
            )
            _set_meta(conn, "inventory_columns_json", json.dumps(existing_cols, ensure_ascii=False))
            if mark_dirty:
                _set_meta(conn, "inventory_dirty", "1")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return len(tuples)


def delete_inventory_skus_in_db(
    skus: Sequence[str],
    *,
    db_path: Optional[Path | str] = None,
    mark_dirty: bool = True,
) -> int:
    clean_skus = list(dict.fromkeys(str(s or "").strip() for s in skus if str(s or "").strip()))
    if not clean_skus:
        return 0
    db_p = ensure_schema(db_path)
    deleted = 0
    with _WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="sqlite_delete_inventory_skus")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for i in range(0, len(clean_skus), 500):
                ch = clean_skus[i : i + 500]
                ph = ",".join("?" for _ in ch)
                cur = conn.execute(f"DELETE FROM inventory_skus WHERE sku IN ({ph})", ch)
                deleted += int(cur.rowcount or 0)
            if mark_dirty and deleted > 0:
                _set_meta(conn, "inventory_dirty", "1")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return deleted


def load_all_inventory_rows_from_db(
    *,
    db_path: Optional[Path | str] = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    conn = _open_ro_conn(db_path)
    if conn is None:
        return [], []
    cols_raw = _get_meta(conn, "inventory_columns_json", "[]")
    try:
        cols = list(json.loads(cols_raw))
    except Exception:
        cols = []
    rows_out: list[dict[str, Any]] = []
    for r in conn.execute("SELECT row_json FROM inventory_skus ORDER BY row_order ASC, sku ASC").fetchall():
        try:
            rows_out.append(json.loads(r[0]))
        except Exception:
            continue
    return rows_out, cols


def replace_all_inventory_rows_in_db(
    df: pd.DataFrame,
    *,
    csv_path: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
) -> int:
    """Syncs a full DataFrame written by `save_inventory_df` into SQLite cleanly without marking dirty."""
    db_p = ensure_schema(db_path)
    csv_p = _resolve_inv_csv_path(csv_path)
    csv_key = _norm_key(csv_p)
    db_key = _norm_key(db_p)
    try:
        st = csv_p.stat() if csv_p.is_file() else None
        csv_mtime_ns = int(st.st_mtime_ns) if st is not None else -1
        csv_size = int(st.st_size) if st is not None else 0
    except OSError:
        csv_mtime_ns, csv_size = -1, 0

    cols_list = list(df.columns) if df is not None else []
    records = df.to_dict(orient="records") if (df is not None and not df.empty) else []
    now_ns = time.time_ns()
    tuples = []
    seen_skus: set[str] = set()
    for idx, rec in enumerate(records):
        sku = _clean_str(rec.get("SKU")).strip()
        if not sku or sku in seen_skus:
            continue
        seen_skus.add(sku)
        tuples.append(_row_dict_to_inv_tuple(rec, idx, now_ns))

    with _WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="sqlite_replace_inventory")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM inventory_skus")
            if tuples:
                conn.executemany(
                    "INSERT INTO inventory_skus("
                    "sku, set_name, subset, card_number, player, team, print_run, attributes, "
                    "hold_tag, status, needs_revalue, is_auto, auto_type, is_relic, relic_type, "
                    "is_rookie, row_order, row_json, updated_at_ns"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    tuples,
                )
            _set_meta(conn, "inventory_csv_path", csv_key)
            _set_meta(conn, "inventory_csv_mtime_ns", str(csv_mtime_ns))
            _set_meta(conn, "inventory_csv_size", str(csv_size))
            _set_meta(conn, "inventory_columns_json", json.dumps(cols_list, ensure_ascii=False))
            _set_meta(conn, "inventory_dirty", "0")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    with _SYNC_META_LOCK:
        _INV_SYNC_SIG_CACHE[db_key] = (csv_key, csv_mtime_ns, csv_size)
    return len(tuples)


def _timer_flush_callback() -> None:
    with _TIMER_LOCK:
        db_t = _FLUSH_TARGET_DB
        inv_t = _FLUSH_TARGET_INV
    if db_t is None:
        return
    try:
        flush_inventory_csv_mirror(force=False, db_path=db_t, inv_path=inv_t)
    except Exception as exc:
        _LOGGER.warning("Debounced inventory CSV mirror flush failed: %s", exc)


def schedule_inventory_csv_mirror_flush(
    debounce_sec: float = 5.0,
    *,
    db_path: Optional[Path | str] = None,
    inv_path: Optional[Path | str] = None,
) -> None:
    """Coalesces multiple rapid SQLite inventory patches into a single debounced CSV write."""
    global _FLUSH_TIMER, _FLUSH_TARGET_DB, _FLUSH_TARGET_INV
    db_p = get_core_sqlite_db_path(db_path)
    inv_p = _resolve_inv_csv_path(inv_path)
    delay = max(0.05, float(debounce_sec))
    with _TIMER_LOCK:
        if _FLUSH_TIMER is not None:
            try:
                _FLUSH_TIMER.cancel()
            except Exception:
                pass
        _FLUSH_TARGET_DB = db_p
        _FLUSH_TARGET_INV = inv_p
        t = threading.Timer(delay, _timer_flush_callback)
        t.daemon = True
        t.name = "tabulas-sqlite-csv-mirror"
        _FLUSH_TIMER = t
        t.start()


def flush_inventory_csv_mirror(
    force: bool = False,
    *,
    db_path: Optional[Path | str] = None,
    inv_path: Optional[Path | str] = None,
    allow_mass_delete: bool = False,
) -> dict[str, Any]:
    """
    Exports `inventory_skus` (ordered by `row_order`) to `Inventory.csv` via
    `save_inventory_df(..., _skip_sqlite_sync=True)` enforcing the 50% catastrophic shrink
    guard, rolling auto-backup, and Prod-write firewall.
    """
    global _FLUSH_TIMER
    with _TIMER_LOCK:
        if _FLUSH_TIMER is not None:
            try:
                _FLUSH_TIMER.cancel()
            except Exception:
                pass
            _FLUSH_TIMER = None

    db_p = get_core_sqlite_db_path(db_path)
    inv_p = _resolve_inv_csv_path(inv_path)
    if not db_p.is_file():
        return {"ok": True, "flushed": False, "reason": "db_missing", "rows": 0}

    with _WRITE_LOCK:
        conn = _open_ro_conn(db_p)
        if conn is None:
            return {"ok": True, "flushed": False, "reason": "db_unreadable", "rows": 0}
        dirty_flag = _get_meta(conn, "inventory_dirty", "0") == "1"
        if not force and not dirty_flag:
            return {"ok": True, "flushed": False, "reason": "not_dirty", "rows": 0}
        rows_out, cols = load_all_inventory_rows_from_db(db_path=db_p)
        if not rows_out and not force:
            return {"ok": True, "flushed": False, "reason": "empty_db", "rows": 0}
        if not rows_out and force and not allow_mass_delete and inv_p.is_file():
            # Never wipe an existing non-empty CSV from an empty/uninitialized SQLite DB
            try:
                if inv_p.stat().st_size > 0:
                    return {"ok": True, "flushed": False, "reason": "db_empty_skipped", "rows": 0}
            except OSError:
                pass

    from Core.database import EFFECTIVE_INVENTORY_COLUMNS, save_inventory_df

    if cols:
        all_cols = list(dict.fromkeys(list(EFFECTIVE_INVENTORY_COLUMNS) + list(cols)))
    else:
        all_cols = list(EFFECTIVE_INVENTORY_COLUMNS)
    df = pd.DataFrame(rows_out)
    if not df.empty:
        for c in all_cols:
            if c not in df.columns:
                df[c] = ""
        ordered = [c for c in all_cols if c in df.columns] + [c for c in df.columns if c not in all_cols]
        df = df[ordered]
    else:
        df = pd.DataFrame(columns=all_cols)

    save_inventory_df(df, allow_mass_delete=allow_mass_delete, _skip_sqlite_sync=True)

    try:
        st = inv_p.stat() if inv_p.is_file() else None
        csv_mtime_ns = int(st.st_mtime_ns) if st is not None else -1
        csv_size = int(st.st_size) if st is not None else 0
    except OSError:
        csv_mtime_ns, csv_size = -1, 0

    csv_key = _norm_key(inv_p)
    db_key = _norm_key(db_p)
    with _WRITE_LOCK:
        wconn = _open_write_conn(db_p, operation="sqlite_mark_clean")
        wconn.execute("BEGIN IMMEDIATE")
        try:
            _set_meta(wconn, "inventory_csv_path", csv_key)
            _set_meta(wconn, "inventory_csv_mtime_ns", str(csv_mtime_ns))
            _set_meta(wconn, "inventory_csv_size", str(csv_size))
            _set_meta(wconn, "inventory_dirty", "0")
            wconn.execute("COMMIT")
        except Exception:
            wconn.execute("ROLLBACK")
            raise
    with _SYNC_META_LOCK:
        _INV_SYNC_SIG_CACHE[db_key] = (csv_key, csv_mtime_ns, csv_size)

    return {"ok": True, "flushed": True, "rows": len(rows_out), "inv_path": str(inv_p)}


def _rename_worker_loop(my_gen: int) -> None:
    while True:
        with _RENAME_QUEUE_LOCK:
            if my_gen != _RENAME_WORKER_GEN:
                return
        item = _RENAME_QUEUE.get()
        try:
            if item is None:
                return
            specs = item.get("specs") or []
            db_p = item.get("db_path")
            inv_p = item.get("inv_path")
            on_paths_updated = item.get("on_paths_updated")
            if not specs:
                continue
            from Core.database import rename_scoped_inventory_card_files

            _, path_updates = rename_scoped_inventory_card_files(specs)
            if path_updates:
                existing = get_inventory_rows_by_skus(list(path_updates.keys()), db_path=db_p, inv_path=inv_p)
                dirty_rows: list[dict[str, Any]] = []
                for u_sku, u_cols in path_updates.items():
                    row_cur = dict(existing.get(u_sku) or {})
                    if not row_cur:
                        continue
                    changed = False
                    for ck, cv in u_cols.items():
                        new_v = str(cv or "")
                        if str(row_cur.get(ck) or "") != new_v:
                            row_cur[ck] = new_v
                            changed = True
                    if changed:
                        dirty_rows.append(row_cur)
                if dirty_rows:
                    upsert_inventory_rows(dirty_rows, db_path=db_p, mark_dirty=True)
                    if callable(on_paths_updated):
                        try:
                            on_paths_updated(path_updates)
                        except Exception:
                            pass
                    schedule_inventory_csv_mirror_flush(5.0, db_path=db_p, inv_path=inv_p)
        except Exception as exc:
            _LOGGER.warning("Async scoped card file rename worker failed: %s", exc)
        finally:
            _RENAME_QUEUE.task_done()


def enqueue_scoped_card_file_renames(
    rename_specs: Sequence[dict[str, Any]],
    *,
    db_path: Optional[Path | str] = None,
    inv_path: Optional[Path | str] = None,
    on_paths_updated: Optional[Callable[[dict[str, dict[str, str]]], None]] = None,
) -> None:
    """Enqueues physical `_Cards` file renames asynchronously off the HTTP request thread."""
    global _RENAME_WORKER_THREAD
    if not rename_specs:
        return
    with _RENAME_QUEUE_LOCK:
        if _RENAME_WORKER_THREAD is None or not _RENAME_WORKER_THREAD.is_alive():
            my_gen = _RENAME_WORKER_GEN
            t = threading.Thread(
                target=_rename_worker_loop,
                args=(my_gen,),
                daemon=True,
                name="tabulas-sqlite-file-renamer",
            )
            _RENAME_WORKER_THREAD = t
            t.start()
        _RENAME_QUEUE.put({
            "specs": list(rename_specs),
            "db_path": get_core_sqlite_db_path(db_path),
            "inv_path": _resolve_inv_csv_path(inv_path),
            "on_paths_updated": on_paths_updated,
        })


def drain_pending_card_file_renames(timeout_sec: float = 5.0) -> None:
    deadline = time.monotonic() + max(0.1, float(timeout_sec))
    while time.monotonic() < deadline:
        if _RENAME_QUEUE.unfinished_tasks <= 0:
            return
        time.sleep(0.02)


def shutdown_sqlite_store(flush_csv: bool = True) -> dict[str, Any]:
    """Drains pending renames, flushes dirty CSV mirror synchronously, cancels timers, closes handles."""
    global _FLUSH_TIMER, _RENAME_WORKER_THREAD, _RENAME_WORKER_GEN
    with _TIMER_LOCK:
        db_t = _FLUSH_TARGET_DB
        inv_t = _FLUSH_TARGET_INV
        if _FLUSH_TIMER is not None:
            try:
                _FLUSH_TIMER.cancel()
            except Exception:
                pass
            _FLUSH_TIMER = None

    drain_pending_card_file_renames(timeout_sec=5.0)

    with _RENAME_QUEUE_LOCK:
        _RENAME_WORKER_GEN += 1
        worker = _RENAME_WORKER_THREAD
        _RENAME_WORKER_THREAD = None
        if worker is not None and worker.is_alive():
            _RENAME_QUEUE.put(None)
    if worker is not None and worker.is_alive():
        worker.join(timeout=1.5)

    flush_res: dict[str, Any] = {"ok": True, "flushed": False}
    if flush_csv:
        try:
            flush_res = flush_inventory_csv_mirror(force=False, db_path=db_t, inv_path=inv_t)
        except Exception as exc:
            flush_res = {"ok": False, "flushed": False, "error": str(exc)}

    _close_all_conns()
    return flush_res


def reset_sqlite_store_for_tests() -> None:
    """Cancels timers, clears queues/caches, and closes all SQLite handles without touching stale paths."""
    global _FLUSH_TIMER, _FLUSH_TARGET_DB, _FLUSH_TARGET_INV, _RENAME_WORKER_THREAD, _RENAME_WORKER_GEN
    with _TIMER_LOCK:
        if _FLUSH_TIMER is not None:
            try:
                _FLUSH_TIMER.cancel()
            except Exception:
                pass
            _FLUSH_TIMER = None
        _FLUSH_TARGET_DB = None
        _FLUSH_TARGET_INV = None

    with _RENAME_QUEUE_LOCK:
        _RENAME_WORKER_GEN += 1
        while True:
            try:
                _RENAME_QUEUE.get_nowait()
                _RENAME_QUEUE.task_done()
            except queue.Empty:
                break
        _RENAME_WORKER_THREAD = None

    with _SYNC_META_LOCK:
        _CHK_DIR_SIG_CACHE.clear()
        _INV_SYNC_SIG_CACHE.clear()

    _close_all_conns()


# ==============================================================================
# INCREMENTAL SET_CHECKLISTS/*.CSV -> SQLITE WAL INDEX
# ==============================================================================

def _iter_matching_checklist_csvs(
    chk_dir: Path,
    set_name: Optional[str] = None,
) -> list[Path]:
    if not chk_dir.is_dir():
        return []
    all_csvs = sorted(p for p in chk_dir.glob("*.csv") if p.is_file())
    if not set_name:
        return all_csvs
    from Core.config import sanitize_filename_part
    from Core.database import canonical_set_key, normalize_set_name

    clean_set = normalize_set_name(set_name)
    target_key = canonical_set_key(clean_set)
    san_stem = sanitize_filename_part(clean_set).lower()
    exact_hits = [p for p in all_csvs if p.stem.lower() == san_stem]
    if exact_hits:
        return exact_hits
    key_hits = [p for p in all_csvs if canonical_set_key(p.stem.replace("_", " ")) == target_key]
    if key_hits:
        return key_hits
    return []


def _infer_set_name_from_csv_rows(csv_p: Path, rows: list[dict[str, str]], hint_set_name: str = "") -> str:
    from Core.database import normalize_set_name

    if hint_set_name:
        return normalize_set_name(hint_set_name)
    for r in rows:
        sv = str(r.get("Set") or "").strip()
        if sv:
            return normalize_set_name(sv)
    return normalize_set_name(csv_p.stem.replace("_", " "))


def _ingest_single_checklist_csv(
    csv_p: Path,
    *,
    hint_set_name: str = "",
) -> tuple[str, str, int, int, list[tuple[Any, ...]]]:
    from Core.database import (
        base_card_number_key,
        canonical_set_key,
        canonical_subset_key,
        derive_canonical_attributes_from_checklist_row,
        format_print_run,
        norm,
        normalize_set_name,
    )
    from Core.review_api_helpers import classify_subset_taxonomy, infer_known_insert_roots_from_subsets

    st = csv_p.stat()
    mtime_ns = int(st.st_mtime_ns)
    file_size = int(st.st_size)

    raw_rows: list[dict[str, str]] = []
    with open(csv_p, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for rec in reader:
            raw_rows.append({str(k or "").strip(): str(v or "") for k, v in rec.items()})

    eff_set = _infer_set_name_from_csv_rows(csv_p, raw_rows, hint_set_name=hint_set_name)
    eff_set_key = canonical_set_key(eff_set)

    all_subs: list[str] = []
    seen_subs: set[str] = set()
    base_cnums: set[str] = set()
    for r in raw_rows:
        sub_s = str(r.get("Subset") or r.get("Subset_Parallel") or "Base").strip() or "Base"
        if sub_s.lower() not in seen_subs:
            seen_subs.add(sub_s.lower())
            all_subs.append(sub_s)
        cnum_s = str(r.get("Card Number") or r.get("Card_Number") or "").strip().lstrip("#")
        if cnum_s and canonical_subset_key(sub_s, eff_set) == "BASE":
            base_cnums.add(norm(cnum_s))

    known_roots = infer_known_insert_roots_from_subsets(
        all_subs, set_name=eff_set, has_base_overlap=bool(base_cnums)
    )
    tax_cache: dict[str, tuple[str, str]] = {}

    tuples: list[tuple[Any, ...]] = []
    for r in raw_rows:
        r_set = normalize_set_name(r.get("Set") or eff_set) or eff_set
        r_set_key = canonical_set_key(r_set)
        sub_s = str(r.get("Subset") or r.get("Subset_Parallel") or "Base").strip() or "Base"
        sub_norm = norm(sub_s)
        sub_canon = canonical_subset_key(sub_s, r_set)
        cnum_s = str(r.get("Card Number") or r.get("Card_Number") or "").strip().lstrip("#")
        cnum_low = cnum_s.lower()
        cnum_norm = norm(cnum_s)
        cnum_base = base_card_number_key(cnum_s)
        pr_s = format_print_run(r.get("Print Run") or r.get("Print_Run") or "")
        derived = derive_canonical_attributes_from_checklist_row(r, set_name=r_set)
        plr_s = str(derived.get("Player") or r.get("Player") or "").strip()
        tm_s = str(derived.get("Team") or r.get("Team") or "").strip()
        attr_s = str(derived.get("Attributes") or r.get("Attributes") or "").strip()
        cid_s = str(r.get("TCDB_CID") or r.get("CID") or r.get("tcdb_cid") or "").strip()

        t_cached = tax_cache.get(sub_s)
        if t_cached is None:
            tax = classify_subset_taxonomy(
                sub_s,
                set_name=r_set,
                print_run=pr_s,
                card_numbers=[cnum_s] if cnum_s else None,
                base_card_numbers=base_cnums,
                known_insert_roots=known_roots,
            )
            t_cached = (str(tax.get("subset_family") or ""), str(tax.get("subset_tier") or "0"))
            tax_cache[sub_s] = t_cached
        sub_fam, sub_tier = t_cached

        tuples.append((
            csv_p.name,
            r_set,
            r_set_key,
            sub_s,
            sub_norm,
            sub_canon,
            cnum_s,
            cnum_low,
            cnum_norm,
            cnum_base,
            plr_s,
            plr_s.lower(),
            tm_s,
            tm_s.lower(),
            pr_s,
            attr_s,
            cid_s,
            sub_fam,
            sub_tier,
            1 if derived.get("Is_Auto") else 0,
            str(derived.get("Auto_Type") or ""),
            1 if derived.get("Is_Relic") else 0,
            str(derived.get("Relic_Type") or ""),
            1 if derived.get("Is_Rookie") else 0,
        ))

    return eff_set, eff_set_key, mtime_ns, file_size, tuples


def sync_set_checklists_to_sqlite(
    set_name: Optional[str] = None,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Incrementally syncs `Set_Checklists/*.csv` (or a single set's CSV when `set_name` is given)
    into `checklist_rows`, skipping any file whose `(filename, mtime_ns, file_size)` is unchanged.
    """
    db_p = ensure_schema(db_path)
    chk_dir = _resolve_set_checklists_dir(set_checklists_dir)
    target_files = _iter_matching_checklist_csvs(chk_dir, set_name=set_name)
    cache_key = f"{_norm_key(db_p)}|{_norm_key(chk_dir)}|{str(set_name or '*').casefold()}"

    now_mono = time.monotonic()
    file_sigs: list[tuple[str, int, int]] = []
    for p in target_files:
        try:
            st = p.stat()
            file_sigs.append((p.name, int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            continue
    sig_tuple = tuple(file_sigs)

    with _SYNC_META_LOCK:
        hit = _CHK_DIR_SIG_CACHE.get(cache_key)
        if hit is not None and hit[2] == sig_tuple and (set_name is not None or (now_mono - hit[0]) < 15.0):
            return {"ok": True, "synced_files": 0, "skipped_files": len(file_sigs), "deleted_files": 0, "cached": True}

    synced_files = 0
    skipped_files = 0
    deleted_files = 0
    now_ns = time.time_ns()

    with _WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="sqlite_sync_checklists")
        meta_rows = {
            str(r[0]): (int(r[1]), int(r[2]))
            for r in conn.execute("SELECT filename, mtime_ns, file_size FROM checklist_file_meta").fetchall()
        }

        to_ingest: list[Path] = []
        sig_by_name = {fn: (mt, sz) for fn, mt, sz in file_sigs}
        for p in target_files:
            sig = sig_by_name.get(p.name)
            if sig is None:
                continue
            if meta_rows.get(p.name) == sig:
                skipped_files += 1
            else:
                to_ingest.append(p)

        to_delete: list[str] = []
        if set_name is None:
            present_names = set(sig_by_name.keys())
            to_delete = [fn for fn in meta_rows.keys() if fn not in present_names]

        if to_ingest or to_delete:
            ingested_payloads: list[tuple[str, str, str, int, int, list[tuple[Any, ...]]]] = []
            for p in to_ingest:
                try:
                    eff_set, eff_set_key, mt_ns, f_sz, tuples = _ingest_single_checklist_csv(
                        p, hint_set_name=str(set_name or "")
                    )
                    ingested_payloads.append((p.name, eff_set, eff_set_key, mt_ns, f_sz, tuples))
                except Exception as exc:
                    _LOGGER.warning("Checklist SQLite ingest skipped %s: %s", p.name, exc)

            conn.execute("BEGIN IMMEDIATE")
            try:
                for del_fn in to_delete:
                    conn.execute("DELETE FROM checklist_rows WHERE source_file = ?", (del_fn,))
                    conn.execute("DELETE FROM checklist_file_meta WHERE filename = ?", (del_fn,))
                    deleted_files += 1

                for fn, eff_set, eff_set_key, mt_ns, f_sz, tuples in ingested_payloads:
                    conn.execute("DELETE FROM checklist_rows WHERE source_file = ?", (fn,))
                    if tuples:
                        conn.executemany(
                            "INSERT INTO checklist_rows("
                            "source_file, set_name, set_key, subset, subset_norm, subset_canon, "
                            "card_number, card_number_lower, card_number_norm, base_card_number_key, "
                            "player, player_lower, team, team_lower, print_run, attributes, tcdb_cid, "
                            "subset_family, subset_tier, is_auto, auto_type, is_relic, relic_type, is_rookie"
                            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            tuples,
                        )
                    conn.execute(
                        "INSERT INTO checklist_file_meta(filename, set_name, set_key, mtime_ns, file_size, row_count, updated_at_ns) "
                        "VALUES (?,?,?,?,?,?,?) "
                        "ON CONFLICT(filename) DO UPDATE SET set_name=excluded.set_name, set_key=excluded.set_key, "
                        "mtime_ns=excluded.mtime_ns, file_size=excluded.file_size, row_count=excluded.row_count, "
                        "updated_at_ns=excluded.updated_at_ns",
                        (fn, eff_set, eff_set_key, mt_ns, f_sz, len(tuples), now_ns),
                    )
                    synced_files += 1
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    with _SYNC_META_LOCK:
        _CHK_DIR_SIG_CACHE[cache_key] = (now_mono, len(file_sigs), sig_tuple)

    return {
        "ok": True,
        "synced_files": synced_files,
        "skipped_files": skipped_files,
        "deleted_files": deleted_files,
        "total_files": len(file_sigs),
        "db_path": str(db_p),
    }


def _row_to_chk_dict(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "source_file": r["source_file"],
        "Set": r["set_name"],
        "set_name": r["set_name"],
        "set_key": r["set_key"],
        "Subset": r["subset"],
        "subset": r["subset"],
        "subset_norm": r["subset_norm"],
        "subset_canon": r["subset_canon"],
        "Card Number": r["card_number"],
        "card_number": r["card_number"],
        "card_number_lower": r["card_number_lower"],
        "card_number_norm": r["card_number_norm"],
        "base_card_number_key": r["base_card_number_key"],
        "Player": r["player"],
        "player": r["player"],
        "Team": r["team"],
        "team": r["team"],
        "Print Run": r["print_run"],
        "print_run": r["print_run"],
        "Attributes": r["attributes"],
        "attributes": r["attributes"],
        "tcdb_cid": r["tcdb_cid"],
        "subset_family": r["subset_family"],
        "subset_tier": r["subset_tier"],
        "is_auto": bool(r["is_auto"]),
        "Is_Auto": bool(r["is_auto"]),
        "auto_type": r["auto_type"],
        "Auto_Type": r["auto_type"],
        "is_relic": bool(r["is_relic"]),
        "Is_Relic": bool(r["is_relic"]),
        "relic_type": r["relic_type"],
        "Relic_Type": r["relic_type"],
        "is_rookie": bool(r["is_rookie"]),
        "Is_Rookie": bool(r["is_rookie"]),
    }


def query_checklist_rows_for_card_sqlite(
    set_name: str,
    card_number: str = "",
    subset_hint: str = "",
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    from Core.database import base_card_number_key, canonical_set_key, canonical_subset_key, norm, normalize_set_name

    clean_set = normalize_set_name(set_name)
    if not clean_set:
        return []
    sync_set_checklists_to_sqlite(clean_set, set_checklists_dir=set_checklists_dir, db_path=db_path)
    conn = _open_ro_conn(db_path)
    if conn is None:
        return []

    s_key = canonical_set_key(clean_set)
    cn_clean = str(card_number or "").strip().lstrip("#")
    sub_clean = str(subset_hint or "").strip()

    if cn_clean:
        cn_norm = norm(cn_clean)
        cn_base = base_card_number_key(cn_clean)
        if sub_clean:
            sub_canon = canonical_subset_key(sub_clean, clean_set)
            rows = conn.execute(
                "SELECT * FROM checklist_rows "
                "WHERE set_key = ? AND (card_number_norm = ? OR base_card_number_key = ?) AND subset_canon = ?",
                (s_key, cn_norm, cn_base, sub_canon),
            ).fetchall()
            if rows:
                return [_row_to_chk_dict(r) for r in rows]
        rows = conn.execute(
            "SELECT * FROM checklist_rows "
            "WHERE set_key = ? AND (card_number_norm = ? OR base_card_number_key = ?)",
            (s_key, cn_norm, cn_base),
        ).fetchall()
        out = [_row_to_chk_dict(r) for r in rows]
        # Keep exact card_number_norm matches before variation siblings
        out.sort(key=lambda d: (0 if d["card_number_norm"] == cn_norm else 1, d["subset"].casefold()))
        return out

    rows = conn.execute("SELECT * FROM checklist_rows WHERE set_key = ? LIMIT 5000", (s_key,)).fetchall()
    return [_row_to_chk_dict(r) for r in rows]


def query_set_subsets_sqlite(
    set_name: str,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    from Core.database import canonical_set_key, normalize_set_name

    clean_set = normalize_set_name(set_name)
    if not clean_set:
        return []
    sync_set_checklists_to_sqlite(clean_set, set_checklists_dir=set_checklists_dir, db_path=db_path)
    conn = _open_ro_conn(db_path)
    if conn is None:
        return []
    s_key = canonical_set_key(clean_set)
    rows = conn.execute(
        "SELECT subset, subset_family, subset_tier, MAX(print_run) AS print_run, "
        "MAX(attributes) AS attributes, MAX(is_auto) AS is_auto, MAX(auto_type) AS auto_type, "
        "MAX(is_relic) AS is_relic, MAX(relic_type) AS relic_type, MAX(is_rookie) AS is_rookie "
        "FROM checklist_rows WHERE set_key = ? GROUP BY subset",
        (s_key,),
    ).fetchall()
    return [
        {
            "subset": r["subset"],
            "subset_family": r["subset_family"],
            "subset_tier": r["subset_tier"],
            "print_run": r["print_run"] or "",
            "attributes": r["attributes"] or "",
            "is_auto": bool(r["is_auto"]),
            "auto_type": r["auto_type"] or "",
            "is_relic": bool(r["is_relic"]),
            "relic_type": r["relic_type"] or "",
            "is_rookie": bool(r["is_rookie"]),
        }
        for r in rows
    ]


def query_checklist_lookup_sqlite(
    set_name: str,
    q_txt: str = "",
    card_num: str = "",
    sub_hint: str = "",
    lim: int = 40,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
) -> Optional[dict[str, Any]]:
    """
    Fast indexed SQLite checklist lookup (`<15ms`). Returns `None` if no disk checklist
    rows exist for `set_name` so callers can fall back to in-memory DataFrames cleanly.
    """
    from Core.database import base_card_number_key, canonical_set_key, canonical_subset_key, norm, normalize_set_name

    clean_set = normalize_set_name(set_name)
    if not clean_set:
        return None
    sync_set_checklists_to_sqlite(clean_set, set_checklists_dir=set_checklists_dir, db_path=db_path)
    conn = _open_ro_conn(db_path)
    if conn is None:
        return None
    s_key = canonical_set_key(clean_set)
    cnt = int(conn.execute("SELECT COUNT(*) FROM checklist_rows WHERE set_key = ?", (s_key,)).fetchone()[0])
    if cnt == 0:
        return None

    sub_rows = conn.execute(
        "SELECT DISTINCT subset FROM checklist_rows WHERE set_key = ? ORDER BY subset ASC",
        (s_key,),
    ).fetchall()
    raw_subs = [str(r[0]) for r in sub_rows if str(r[0]).strip()]
    subsets_sorted = list(dict.fromkeys((["Base"] if "Base" in raw_subs else []) + sorted(raw_subs)))

    eff_lim = max(1, min(int(lim or 40), 500))
    q_clean = str(q_txt or "").strip().lower()
    if not q_clean:
        match_rows = conn.execute(
            "SELECT * FROM checklist_rows WHERE set_key = ? ORDER BY id ASC LIMIT ?",
            (s_key, eff_lim),
        ).fetchall()
    else:
        q_no_hash = q_clean.lstrip("#")
        q_like = f"%{q_clean}%"
        q_cn_like = f"%{q_no_hash}%"
        q_cn_norm = norm(q_no_hash)
        q_cn_norm_like = f"%{q_cn_norm}%" if q_cn_norm else q_cn_like
        match_rows = conn.execute(
            "SELECT * FROM checklist_rows WHERE set_key = ? AND ("
            "card_number_lower LIKE ? OR card_number_norm LIKE ? OR player_lower LIKE ? OR team_lower LIKE ?"
            ") ORDER BY CASE WHEN card_number_norm = ? THEN 0 WHEN card_number_lower = ? THEN 1 ELSE 2 END, id ASC LIMIT ?",
            (s_key, q_cn_like, q_cn_norm_like, q_like, q_like, q_cn_norm, q_no_hash, eff_lim),
        ).fetchall()

    matches = [
        {
            "card_number": r["card_number"],
            "player": r["player"],
            "team": r["team"],
            "subset": r["subset"],
            "print_run": r["print_run"],
            "attributes": r["attributes"],
            "tcdb_cid": r["tcdb_cid"],
            "is_auto": bool(r["is_auto"]),
            "auto_type": r["auto_type"],
            "is_relic": bool(r["is_relic"]),
            "relic_type": r["relic_type"],
            "is_rookie": bool(r["is_rookie"]),
        }
        for r in match_rows
    ]

    exact_info: Optional[dict[str, Any]] = None
    cn_clean = str(card_num or "").strip().lstrip("#")
    if cn_clean:
        cn_norm = norm(cn_clean)
        cn_base = base_card_number_key(cn_clean)
        cand_rows = conn.execute(
            "SELECT * FROM checklist_rows WHERE set_key = ? AND (card_number_norm = ? OR base_card_number_key = ?)",
            (s_key, cn_norm, cn_base),
        ).fetchall()
        if cand_rows:
            chosen = None
            sub_clean = str(sub_hint or "").strip()
            if sub_clean:
                sub_low = sub_clean.lower()
                sub_canon = canonical_subset_key(sub_clean, clean_set)
                for cr in cand_rows:
                    if cr["card_number_norm"] == cn_norm and cr["subset"].lower() == sub_low:
                        chosen = cr
                        break
                if chosen is None:
                    for cr in cand_rows:
                        if cr["card_number_norm"] == cn_norm and cr["subset_canon"] == sub_canon:
                            chosen = cr
                            break
                if chosen is None:
                    for cr in cand_rows:
                        if cr["subset_canon"] == sub_canon:
                            chosen = cr
                            break
            if chosen is None:
                # Prefer exact card_number + Base / unnumbered
                sorted_cands = sorted(
                    cand_rows,
                    key=lambda cr: (
                        0 if cr["card_number_norm"] == cn_norm else 1,
                        0 if cr["subset"].lower() in ("base", "base set", "") else 1,
                        0 if not cr["print_run"] else 1,
                        len(cr["subset"]),
                    ),
                )
                chosen = sorted_cands[0]
            exact_info = {
                "found": True,
                "set_name": chosen["set_name"],
                "card_number": chosen["card_number"],
                "subset": chosen["subset"],
                "player": chosen["player"],
                "team": chosen["team"],
                "print_run": chosen["print_run"],
                "attributes": chosen["attributes"],
                "is_auto": bool(chosen["is_auto"]),
                "auto_type": chosen["auto_type"],
                "is_relic": bool(chosen["is_relic"]),
                "relic_type": chosen["relic_type"],
                "is_rookie": bool(chosen["is_rookie"]),
            }
            if chosen["tcdb_cid"]:
                exact_info["tcdb_cid"] = chosen["tcdb_cid"]

    return {
        "subsets": subsets_sorted or ["Base"],
        "matches": matches,
        "exact": exact_info,
    }


def query_card_parallels_map_sqlite(
    set_name: str,
    card_number: str,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    """Returns indexed checklist rows (with `tcdb_cid`) for `(set_name, card_number)`."""
    return query_checklist_rows_for_card_sqlite(
        set_name,
        card_number=card_number,
        set_checklists_dir=set_checklists_dir,
        db_path=db_path,
    )
