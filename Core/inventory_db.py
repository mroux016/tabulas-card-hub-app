"""
Core/inventory_db.py — Tabulas Card Hub v0.31.0-beta.2
Normalized relational SQLite WAL operational inventory database (`Data/inventory.sqlite3`):
  - Strictly isolated locks, TLS connections, schema cache, sync cache, debounced CSV mirror
    timer, and async `_Cards` file rename worker (zero lock contention with `catalog.sqlite3`!)
  - Component tables linked by `sku` with `ON DELETE CASCADE`:
      `inventory_cards`, `inventory_grading`, `inventory_files`, `inventory_pricing`, `store_meta`
  - Any unknown/extra CSV column round-trips losslessly through `extra_json`
  - Authoritative runtime store rule: re-hydrates from `Inventory.csv` ONLY when `force=True`,
    DB is empty and CSV is non-empty, CSV path changed, or `inventory_dirty == "0"` AND CSV
    `(mtime_ns, size)` changed externally.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

import pandas as pd

import Core.config as _cfg

_LOGGER = logging.getLogger(__name__)

_INV_WRITE_LOCK = threading.RLock()
_INV_TIMER_LOCK = threading.Lock()
_INV_CONN_LOCK = threading.Lock()
_INV_RENAME_QUEUE_LOCK = threading.Lock()
_INV_SYNC_META_LOCK = threading.Lock()

_INV_ALL_CONNS: list[sqlite3.Connection] = []
_INV_TLS = threading.local()
_INV_SCHEMA_READY: set[str] = set()
_INV_SYNC_SIG_CACHE: dict[str, tuple[str, int, int]] = {}

_INV_FLUSH_TIMER: Optional[threading.Timer] = None
_INV_FLUSH_TARGET_DB: Optional[Path] = None
_INV_FLUSH_TARGET_INV: Optional[Path] = None

_INV_RENAME_QUEUE: "queue.Queue[Optional[dict[str, Any]]]" = queue.Queue()
_INV_RENAME_WORKER_THREAD: Optional[threading.Thread] = None
_INV_RENAME_WORKER_GEN: int = 0

_INV_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS store_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inventory_cards (
    sku TEXT PRIMARY KEY,
    card_id INTEGER,
    set_id INTEGER,
    subset_id INTEGER,
    set_name TEXT,
    subset TEXT,
    card_number TEXT,
    player TEXT,
    team TEXT,
    print_run TEXT,
    attributes TEXT,
    is_auto TEXT,
    auto_type TEXT,
    is_relic TEXT,
    relic_type TEXT,
    is_rookie TEXT,
    copy_number TEXT,
    status TEXT,
    hold_tag TEXT,
    manual_override TEXT,
    manual_attr_override TEXT,
    manual_attr_override_fields TEXT,
    manual_attr_override_note TEXT,
    audit_confirmed_at TEXT,
    needs_review TEXT,
    needs_revalue TEXT,
    needs_revalue_reason TEXT,
    is_rip_card TEXT,
    rip_status TEXT,
    date_added TEXT,
    source_batch TEXT,
    row_order INTEGER,
    extra_json TEXT,
    updated_at TEXT,
    updated_at_ns INTEGER
);

CREATE TABLE IF NOT EXISTS inventory_grading (
    sku TEXT PRIMARY KEY REFERENCES inventory_cards(sku) ON DELETE CASCADE,
    centering_lr TEXT,
    centering_tb TEXT,
    sub_centering TEXT,
    sub_corners TEXT,
    sub_edges TEXT,
    sub_surface TEXT,
    est_grade TEXT,
    est_psa TEXT,
    est_bgs TEXT,
    grading_notes TEXT,
    is_graded TEXT,
    grading_company TEXT,
    graded_grade TEXT,
    cert_number TEXT,
    graded_subgrades TEXT,
    cert_lookup_url TEXT,
    slab_verified TEXT,
    centering_manual_override TEXT
);

CREATE TABLE IF NOT EXISTS inventory_files (
    sku TEXT PRIMARY KEY REFERENCES inventory_cards(sku) ON DELETE CASCADE,
    front_file TEXT,
    back_file TEXT,
    corners_file TEXT,
    matched_template_front TEXT,
    matched_template_back TEXT,
    ocr_confidence TEXT,
    template_similarity TEXT,
    label_printed TEXT,
    print_label TEXT,
    skip_label TEXT
);

CREATE TABLE IF NOT EXISTS inventory_pricing (
    sku TEXT PRIMARY KEY REFERENCES inventory_cards(sku) ON DELETE CASCADE,
    raw_price TEXT,
    valuation_source TEXT,
    min_sale_price TEXT,
    rec_sale_price TEXT,
    market_value TEXT,
    suggested_list_price TEXT,
    psa_9_price TEXT,
    bgs_9_5_price TEXT,
    psa_10_price TEXT,
    est_graded_psa TEXT,
    est_graded_bgs TEXT,
    projected_psa9 TEXT,
    projected_psa10 TEXT,
    ev_psa TEXT,
    ev_bgs TEXT,
    best_grader TEXT,
    max_net_gain TEXT,
    recommended_action TEXT,
    shipping_tier TEXT,
    net_pocket_profit TEXT,
    grading_net_ev TEXT,
    grading_roi_pct TEXT,
    cache_ttl_tier TEXT,
    comp_count TEXT,
    comp_confidence TEXT,
    last_priced_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_inv_cards_set_name ON inventory_cards(set_name);
CREATE INDEX IF NOT EXISTS idx_inv_cards_subset ON inventory_cards(subset);
CREATE INDEX IF NOT EXISTS idx_inv_cards_card_number ON inventory_cards(card_number);
CREATE INDEX IF NOT EXISTS idx_inv_cards_player ON inventory_cards(player);
CREATE INDEX IF NOT EXISTS idx_inv_cards_hold_tag ON inventory_cards(hold_tag);
CREATE INDEX IF NOT EXISTS idx_inv_cards_status ON inventory_cards(status);
CREATE INDEX IF NOT EXISTS idx_inv_cards_needs_revalue ON inventory_cards(needs_revalue);
CREATE INDEX IF NOT EXISTS idx_inv_cards_row_order ON inventory_cards(row_order);
"""

# Canonical mapping: CSV column name -> DB column name
_CARDS_COL_MAP: list[tuple[str, str]] = [
    ("Set", "set_name"),
    ("Subset", "subset"),
    ("Card Number", "card_number"),
    ("Player", "player"),
    ("Team", "team"),
    ("Print Run", "print_run"),
    ("Attributes", "attributes"),
    ("Is_Auto", "is_auto"),
    ("Auto_Type", "auto_type"),
    ("Is_Relic", "is_relic"),
    ("Relic_Type", "relic_type"),
    ("Is_Rookie", "is_rookie"),
    ("Copy_Number", "copy_number"),
    ("Status", "status"),
    ("Hold_Tag", "hold_tag"),
    ("Manual_Override", "manual_override"),
    ("Manual_Attr_Override", "manual_attr_override"),
    ("Manual_Attr_Override_Fields", "manual_attr_override_fields"),
    ("Manual_Attr_Override_Note", "manual_attr_override_note"),
    ("Audit_Confirmed_At", "audit_confirmed_at"),
    ("Needs_Review", "needs_review"),
    ("Needs_Revalue", "needs_revalue"),
    ("Needs_Revalue_Reason", "needs_revalue_reason"),
    ("Is_Rip_Card", "is_rip_card"),
    ("Rip_Status", "rip_status"),
    ("Date_Added", "date_added"),
    ("Source_Batch", "source_batch"),
]

_GRADING_COL_MAP: list[tuple[str, str]] = [
    ("Centering_LR", "centering_lr"),
    ("Centering_TB", "centering_tb"),
    ("Sub_Centering", "sub_centering"),
    ("Sub_Corners", "sub_corners"),
    ("Sub_Edges", "sub_edges"),
    ("Sub_Surface", "sub_surface"),
    ("Est_Grade", "est_grade"),
    ("Est_PSA", "est_psa"),
    ("Est_BGS", "est_bgs"),
    ("Grading_Notes", "grading_notes"),
    ("Is_Graded", "is_graded"),
    ("Grading_Company", "grading_company"),
    ("Graded_Grade", "graded_grade"),
    ("Cert_Number", "cert_number"),
    ("Graded_Subgrades", "graded_subgrades"),
    ("Cert_Lookup_URL", "cert_lookup_url"),
    ("Slab_Verified", "slab_verified"),
    ("Centering_Manual_Override", "centering_manual_override"),
]

_FILES_COL_MAP: list[tuple[str, str]] = [
    ("Front_File", "front_file"),
    ("Back_File", "back_file"),
    ("Corners_File", "corners_file"),
    ("Matched_Template_Front", "matched_template_front"),
    ("Matched_Template_Back", "matched_template_back"),
    ("OCR_Confidence", "ocr_confidence"),
    ("Template_Similarity", "template_similarity"),
    ("Label_Printed", "label_printed"),
    ("Print Label", "print_label"),
    ("Skip_Label", "skip_label"),
]

_PRICING_COL_MAP: list[tuple[str, str]] = [
    ("Raw_Price", "raw_price"),
    ("Valuation_Source", "valuation_source"),
    ("Min_Sale_Price", "min_sale_price"),
    ("Rec_Sale_Price", "rec_sale_price"),
    ("Market_Value", "market_value"),
    ("Suggested_List_Price", "suggested_list_price"),
    ("PSA_9_Price", "psa_9_price"),
    ("BGS_9_5_Price", "bgs_9_5_price"),
    ("PSA_10_Price", "psa_10_price"),
    ("Est_Graded_PSA", "est_graded_psa"),
    ("Est_Graded_BGS", "est_graded_bgs"),
    ("Projected_PSA9", "projected_psa9"),
    ("Projected_PSA10", "projected_psa10"),
    ("EV_PSA", "ev_psa"),
    ("EV_BGS", "ev_bgs"),
    ("Best_Grader", "best_grader"),
    ("Max_Net_Gain", "max_net_gain"),
    ("Recommended_Action", "recommended_action"),
    ("Shipping_Tier", "shipping_tier"),
    ("Net_Pocket_Profit", "net_pocket_profit"),
    ("Grading_Net_EV", "grading_net_ev"),
    ("Grading_ROI_Pct", "grading_roi_pct"),
    ("Cache_TTL_Tier", "cache_ttl_tier"),
    ("Comp_Count", "comp_count"),
    ("Comp_Confidence", "comp_confidence"),
    ("Last_Priced_At", "last_priced_at"),
]

_PRICING_KEY_TO_DB: dict[str, str] = {csv_k: db_k for csv_k, db_k in _PRICING_COL_MAP}
_PRICING_DB_COLS: tuple[str, ...] = tuple(db_k for _, db_k in _PRICING_COL_MAP)

_KNOWN_CSV_KEYS: frozenset[str] = frozenset(
    ["SKU", "_updated_at"]
    + [k for k, _ in _CARDS_COL_MAP]
    + [k for k, _ in _GRADING_COL_MAP]
    + [k for k, _ in _FILES_COL_MAP]
    + [k for k, _ in _PRICING_COL_MAP]
)

_JOINED_INV_SELECT = (
    "SELECT "
    "c.sku, c.card_id, c.set_id, c.subset_id, c.set_name, c.subset, c.card_number, "
    "c.player, c.team, c.print_run, c.attributes, c.is_auto, c.auto_type, c.is_relic, "
    "c.relic_type, c.is_rookie, c.copy_number, c.status, c.hold_tag, c.manual_override, "
    "c.manual_attr_override, c.manual_attr_override_fields, c.manual_attr_override_note, "
    "c.audit_confirmed_at, c.needs_review, c.needs_revalue, c.needs_revalue_reason, "
    "c.is_rip_card, c.rip_status, c.date_added, c.source_batch, c.row_order, "
    "c.extra_json, c.updated_at, c.updated_at_ns, "
    "g.centering_lr, g.centering_tb, g.sub_centering, g.sub_corners, g.sub_edges, "
    "g.sub_surface, g.est_grade, g.est_psa, g.est_bgs, g.grading_notes, g.is_graded, "
    "g.grading_company, g.graded_grade, g.cert_number, g.graded_subgrades, "
    "g.cert_lookup_url, g.slab_verified, g.centering_manual_override, "
    "f.front_file, f.back_file, f.corners_file, f.matched_template_front, "
    "f.matched_template_back, f.ocr_confidence, f.template_similarity, "
    "f.label_printed, f.print_label, f.skip_label, "
    "p.raw_price, p.valuation_source, p.min_sale_price, p.rec_sale_price, p.market_value, "
    "p.suggested_list_price, p.psa_9_price, p.bgs_9_5_price, p.psa_10_price, "
    "p.est_graded_psa, p.est_graded_bgs, p.projected_psa9, p.projected_psa10, "
    "p.ev_psa, p.ev_bgs, p.best_grader, p.max_net_gain, p.recommended_action, "
    "p.shipping_tier, p.net_pocket_profit, p.grading_net_ev, p.grading_roi_pct, "
    "p.cache_ttl_tier, p.comp_count, p.comp_confidence, p.last_priced_at "
    "FROM inventory_cards c "
    "LEFT JOIN inventory_grading g ON g.sku = c.sku "
    "LEFT JOIN inventory_files f ON f.sku = c.sku "
    "LEFT JOIN inventory_pricing p ON p.sku = c.sku "
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_inventory_db_path(db_path: Optional[Path | str] = None) -> Path:
    """Dynamically resolves `Data/inventory.sqlite3` honoring test monkeypatches."""
    if db_path is not None:
        return Path(db_path)
    override = getattr(_cfg, "INVENTORY_SQLITE_DB_PATH", None)
    if override is not None and str(override).strip():
        return Path(override)
    data_dir = getattr(_cfg, "DATA_DIR", None)
    if data_dir is not None and str(data_dir).strip():
        return Path(data_dir) / "inventory.sqlite3"
    return Path(_cfg.BASE_DIR) / "Data" / "inventory.sqlite3"


def _resolve_inv_csv_path(inv_path: Optional[Path | str] = None) -> Path:
    if inv_path is not None:
        return Path(inv_path)
    from Core.database import get_live_inventory_csv_path

    return Path(get_live_inventory_csv_path())


def _norm_key(p: Path | str) -> str:
    return os.path.normcase(str(Path(p).resolve()))


def _assert_write_allowed(db_p: Path, operation: str) -> Path:
    checked = _cfg.assert_pytest_prod_write_blocked(db_p, operation=operation)
    checked = _cfg.assert_sandbox_write_allowed(checked)
    return Path(checked)


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and pd.isna(val):
        return ""
    s = str(val)
    if s.strip() in ("nan", "NaN", "<NA>", "None"):
        return ""
    return s


def _get_tls_conns() -> dict[tuple[str, str], sqlite3.Connection]:
    conns = getattr(_INV_TLS, "conns", None)
    if conns is None:
        conns = {}
        _INV_TLS.conns = conns
    return conns


def _apply_wal_pragmas(conn: sqlite3.Connection, *, readonly: bool = False) -> None:
    if not readonly:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-64000;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")


def _open_write_conn(db_path: Optional[Path | str] = None, *, operation: str = "inventory_write") -> sqlite3.Connection:
    db_p = _assert_write_allowed(get_inventory_db_path(db_path), operation)
    db_p.parent.mkdir(parents=True, exist_ok=True)
    key = (_norm_key(db_p), "rw")
    conns = _get_tls_conns()
    conn = conns.get(key)
    if conn is not None:
        try:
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
    _apply_wal_pragmas(conn, readonly=False)
    conns[key] = conn
    with _INV_CONN_LOCK:
        _INV_ALL_CONNS.append(conn)
    return conn


def _open_ro_conn(db_path: Optional[Path | str] = None) -> Optional[sqlite3.Connection]:
    db_p = get_inventory_db_path(db_path)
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
        _apply_wal_pragmas(conn, readonly=True)
        conns[key] = conn
        with _INV_CONN_LOCK:
            _INV_ALL_CONNS.append(conn)
        return conn
    except sqlite3.OperationalError:
        return None


def close_inventory_db_conns() -> None:
    with _INV_CONN_LOCK:
        conns_to_close = list(_INV_ALL_CONNS)
        _INV_ALL_CONNS.clear()
    for c in conns_to_close:
        try:
            c.close()
        except Exception:
            pass
    tls_conns = getattr(_INV_TLS, "conns", None)
    if isinstance(tls_conns, dict):
        tls_conns.clear()
    _INV_SCHEMA_READY.clear()


def _get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM store_meta WHERE key = ?", (key,)).fetchone()
    return str(row[0]) if row is not None else default


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO store_meta(key, value, updated_at) VALUES(?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, str(value), _utc_now_iso()),
    )


def ensure_inventory_schema(db_path: Optional[Path | str] = None) -> Path:
    db_p = _assert_write_allowed(get_inventory_db_path(db_path), "inventory_ensure_schema")
    nk = _norm_key(db_p)
    if nk in _INV_SCHEMA_READY and db_p.is_file():
        return db_p
    with _INV_WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="inventory_ensure_schema")
        conn.executescript(_INV_SCHEMA_SQL)
        _INV_SCHEMA_READY.add(nk)
    return db_p


def is_inventory_db_dirty(db_path: Optional[Path | str] = None) -> bool:
    conn = _open_ro_conn(db_path)
    if conn is None:
        return False
    try:
        return _get_meta(conn, "inventory_dirty", "0") == "1"
    except sqlite3.OperationalError:
        return False


def _decompose_row(
    row_dict: Mapping[str, Any],
    row_order: int,
    now_iso: str,
    now_ns: int,
) -> tuple[tuple[Any, ...], tuple[Any, ...], tuple[Any, ...], tuple[Any, ...]]:
    sku = _clean_str(row_dict.get("SKU")).strip()
    clean_d: dict[str, str] = {}
    extra_d: dict[str, str] = {}
    for k, v in row_dict.items():
        ks = str(k)
        if ks == "_updated_at":
            continue
        vs = _clean_str(v)
        clean_d[ks] = vs
        if ks not in _KNOWN_CSV_KEYS:
            extra_d[ks] = vs

    eff_updated_at = _clean_str(row_dict.get("_updated_at") or row_dict.get("updated_at") or "").strip() or now_iso
    extra_json = json.dumps(extra_d, ensure_ascii=False, separators=(",", ":")) if extra_d else "{}"

    card_id_raw = row_dict.get("card_id")
    set_id_raw = row_dict.get("set_id")
    subset_id_raw = row_dict.get("subset_id")
    card_id_v = int(card_id_raw) if str(card_id_raw or "").strip().isdigit() else None
    set_id_v = int(set_id_raw) if str(set_id_raw or "").strip().isdigit() else None
    subset_id_v = int(subset_id_raw) if str(subset_id_raw or "").strip().isdigit() else None

    cards_tuple = (
        sku,
        card_id_v,
        set_id_v,
        subset_id_v,
        *(clean_d.get(csv_k, "") for csv_k, _ in _CARDS_COL_MAP),
        int(row_order),
        extra_json,
        eff_updated_at,
        int(now_ns),
    )
    grading_tuple = (sku, *(clean_d.get(csv_k, "") for csv_k, _ in _GRADING_COL_MAP))
    files_tuple = (sku, *(clean_d.get(csv_k, "") for csv_k, _ in _FILES_COL_MAP))
    pricing_tuple = (sku, *(clean_d.get(csv_k, "") for csv_k, _ in _PRICING_COL_MAP))
    return cards_tuple, grading_tuple, files_tuple, pricing_tuple


def _joined_row_to_dict(r: sqlite3.Row) -> dict[str, Any]:
    out: dict[str, Any] = {"SKU": str(r["sku"] or "")}
    for csv_k, db_k in _CARDS_COL_MAP:
        out[csv_k] = "" if r[db_k] is None else str(r[db_k])
    for csv_k, db_k in _GRADING_COL_MAP:
        out[csv_k] = "" if r[db_k] is None else str(r[db_k])
    for csv_k, db_k in _FILES_COL_MAP:
        out[csv_k] = "" if r[db_k] is None else str(r[db_k])
    for csv_k, db_k in _PRICING_COL_MAP:
        out[csv_k] = "" if r[db_k] is None else str(r[db_k])
    extra_raw = r["extra_json"]
    if extra_raw and extra_raw != "{}":
        try:
            extra_d = json.loads(extra_raw)
            if isinstance(extra_d, dict):
                for ek, ev in extra_d.items():
                    out[str(ek)] = "" if ev is None else str(ev)
        except Exception:
            pass
    if r["updated_at"]:
        out["_updated_at"] = str(r["updated_at"])
    return out


_CARDS_COLS_SQL = (
    "sku, card_id, set_id, subset_id, "
    + ", ".join(db_k for _, db_k in _CARDS_COL_MAP)
    + ", row_order, extra_json, updated_at, updated_at_ns"
)
_CARDS_PH = ",".join("?" for _ in range(4 + len(_CARDS_COL_MAP) + 4))
_CARDS_UPSERT_SQL = (
    f"INSERT INTO inventory_cards({_CARDS_COLS_SQL}) VALUES ({_CARDS_PH}) "
    "ON CONFLICT(sku) DO UPDATE SET "
    "card_id=excluded.card_id, set_id=excluded.set_id, subset_id=excluded.subset_id, "
    + ", ".join(f"{db_k}=excluded.{db_k}" for _, db_k in _CARDS_COL_MAP)
    + ", extra_json=excluded.extra_json, updated_at=excluded.updated_at, updated_at_ns=excluded.updated_at_ns"
)

_GRADING_COLS_SQL = "sku, " + ", ".join(db_k for _, db_k in _GRADING_COL_MAP)
_GRADING_PH = ",".join("?" for _ in range(1 + len(_GRADING_COL_MAP)))
_GRADING_UPSERT_SQL = (
    f"INSERT INTO inventory_grading({_GRADING_COLS_SQL}) VALUES ({_GRADING_PH}) "
    "ON CONFLICT(sku) DO UPDATE SET "
    + ", ".join(f"{db_k}=excluded.{db_k}" for _, db_k in _GRADING_COL_MAP)
)

_FILES_COLS_SQL = "sku, " + ", ".join(db_k for _, db_k in _FILES_COL_MAP)
_FILES_PH = ",".join("?" for _ in range(1 + len(_FILES_COL_MAP)))
_FILES_UPSERT_SQL = (
    f"INSERT INTO inventory_files({_FILES_COLS_SQL}) VALUES ({_FILES_PH}) "
    "ON CONFLICT(sku) DO UPDATE SET "
    + ", ".join(f"{db_k}=excluded.{db_k}" for _, db_k in _FILES_COL_MAP)
)

_PRICING_COLS_SQL = "sku, " + ", ".join(db_k for _, db_k in _PRICING_COL_MAP)
_PRICING_PH = ",".join("?" for _ in range(1 + len(_PRICING_COL_MAP)))
_PRICING_UPSERT_SQL = (
    f"INSERT INTO inventory_pricing({_PRICING_COLS_SQL}) VALUES ({_PRICING_PH}) "
    "ON CONFLICT(sku) DO UPDATE SET "
    + ", ".join(f"{db_k}=excluded.{db_k}" for _, db_k in _PRICING_COL_MAP)
)


def _bulk_upsert_tuples(
    conn: sqlite3.Connection,
    cards_t: list[tuple[Any, ...]],
    grading_t: list[tuple[Any, ...]],
    files_t: list[tuple[Any, ...]],
    pricing_t: list[tuple[Any, ...]],
) -> None:
    if cards_t:
        conn.executemany(_CARDS_UPSERT_SQL, cards_t)
        conn.executemany(_GRADING_UPSERT_SQL, grading_t)
        conn.executemany(_FILES_UPSERT_SQL, files_t)
        conn.executemany(_PRICING_UPSERT_SQL, pricing_t)


def ensure_inventory_synced_from_csv(
    inv_path: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    force: bool = False,
) -> dict[str, Any]:
    """
    Hydrates `inventory.sqlite3` from `Inventory.csv` ONLY when:
      - `force=True`
      - DB is empty and CSV has rows
      - CSV path changed (e.g. test fixture switch)
      - CSV `(mtime_ns, size)` differs from `store_meta` AND `inventory_dirty == "0"`
    """
    db_p = ensure_inventory_schema(db_path)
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
        with _INV_SYNC_META_LOCK:
            cached_sig = _INV_SYNC_SIG_CACHE.get(db_key)
        if cached_sig == (csv_key, csv_mtime_ns, csv_size):
            return {"ok": True, "synced": False, "reason": "sig_cache_hit", "db_path": str(db_p)}

    with _INV_WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="inventory_sync_from_csv")
        dirty_flag = _get_meta(conn, "inventory_dirty", "0") == "1"
        meta_path = _get_meta(conn, "inventory_csv_path", "")
        meta_mtime = int(_get_meta(conn, "inventory_csv_mtime_ns", "-1") or -1)
        meta_size = int(_get_meta(conn, "inventory_csv_size", "-1") or -1)
        row_cnt = int(conn.execute("SELECT COUNT(*) FROM inventory_cards").fetchone()[0])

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
            with _INV_SYNC_META_LOCK:
                _INV_SYNC_SIG_CACHE[db_key] = (csv_key, csv_mtime_ns, csv_size)
            return {"ok": True, "synced": False, "reason": reason, "rows": row_cnt, "db_path": str(db_p)}

        from Core.database import EFFECTIVE_INVENTORY_COLUMNS, load_inventory_df

        if csv_p.is_file() and csv_size > 0:
            if _norm_key(csv_p) == _norm_key(_resolve_inv_csv_path(None)):
                df = load_inventory_df(copy_on_write_prod=True, use_sqlite=False)
            else:
                df = pd.read_csv(csv_p, dtype=str, keep_default_na=False).fillna("")
                for col in EFFECTIVE_INVENTORY_COLUMNS:
                    if col not in df.columns:
                        df[col] = ""
        else:
            df = pd.DataFrame(columns=EFFECTIVE_INVENTORY_COLUMNS)

        cols_list = [c for c in (list(df.columns) if not df.empty else list(EFFECTIVE_INVENTORY_COLUMNS)) if c != "_updated_at"]
        now_iso = _utc_now_iso()
        now_ns = time.time_ns()
        records = df.to_dict(orient="records") if not df.empty else []

        cards_t: list[tuple[Any, ...]] = []
        grading_t: list[tuple[Any, ...]] = []
        files_t: list[tuple[Any, ...]] = []
        pricing_t: list[tuple[Any, ...]] = []
        seen_skus: set[str] = set()
        for idx, rec in enumerate(records):
            sku = _clean_str(rec.get("SKU")).strip()
            if not sku or sku in seen_skus:
                continue
            seen_skus.add(sku)
            ct, gt, ft, pt = _decompose_row(rec, idx, now_iso, now_ns)
            cards_t.append(ct)
            grading_t.append(gt)
            files_t.append(ft)
            pricing_t.append(pt)

        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM inventory_cards")
            _bulk_upsert_tuples(conn, cards_t, grading_t, files_t, pricing_t)
            _set_meta(conn, "inventory_csv_path", csv_key)
            _set_meta(conn, "inventory_csv_mtime_ns", str(csv_mtime_ns))
            _set_meta(conn, "inventory_csv_size", str(csv_size))
            _set_meta(conn, "inventory_columns_json", json.dumps(cols_list, ensure_ascii=False))
            _set_meta(conn, "inventory_dirty", "0")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        with _INV_SYNC_META_LOCK:
            _INV_SYNC_SIG_CACHE[db_key] = (csv_key, csv_mtime_ns, csv_size)
        return {"ok": True, "synced": True, "reason": reason, "rows": len(cards_t), "db_path": str(db_p)}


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
    row = conn.execute(_JOINED_INV_SELECT + "WHERE c.sku = ?", (sku_s,)).fetchone()
    return _joined_row_to_dict(row) if row is not None else None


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
        ph = ",".join("?" for _ in chunk)
        cur = conn.execute(_JOINED_INV_SELECT + f"WHERE c.sku IN ({ph})", chunk)
        for r in cur.fetchall():
            out[str(r["sku"])] = _joined_row_to_dict(r)
    return out


def load_all_inventory_rows_from_db(
    *,
    db_path: Optional[Path | str] = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    conn = _open_ro_conn(db_path)
    if conn is None:
        return [], []
    cols_raw = _get_meta(conn, "inventory_columns_json", "[]")
    try:
        cols = [c for c in json.loads(cols_raw) if c != "_updated_at"]
    except Exception:
        cols = []
    rows_out = [
        _joined_row_to_dict(r)
        for r in conn.execute(_JOINED_INV_SELECT + "ORDER BY c.row_order ASC, c.sku ASC").fetchall()
    ]
    return rows_out, cols


def query_live_urgent_alert_rows(
    *,
    db_path: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    """
    Fast indexed read joining `inventory_cards`, `inventory_pricing`, and `inventory_grading`
    for all in-stock (non-sold) cards, returning compact dicts for live Home Dashboard alerts.
    """
    conn = _open_ro_conn(db_path)
    if conn is None:
        return []
    sql = """
        SELECT
            c.sku, c.set_name, c.subset, c.card_number, c.player, c.status, c.hold_tag,
            c.needs_revalue, c.needs_revalue_reason, c.extra_json,
            g.is_graded, g.grading_company, g.graded_grade, g.est_grade,
            p.raw_price, p.market_value, p.rec_sale_price, p.recommended_action,
            p.max_net_gain, p.grading_net_ev, p.grading_roi_pct, p.best_grader,
            p.valuation_source, p.last_priced_at
        FROM inventory_cards c
        LEFT JOIN inventory_grading g ON g.sku = c.sku
        LEFT JOIN inventory_pricing p ON p.sku = c.sku
        WHERE LOWER(COALESCE(TRIM(c.status), '')) != 'sold'
        ORDER BY c.row_order ASC, c.sku ASC
    """
    out: list[dict[str, Any]] = []
    for r in conn.execute(sql).fetchall():
        extra: dict[str, Any] = {}
        try:
            ej = r["extra_json"]
            if ej:
                parsed = json.loads(ej)
                if isinstance(parsed, dict):
                    extra = parsed
        except Exception:
            extra = {}
        out.append({
            "SKU": r["sku"] or "",
            "Set": r["set_name"] or "",
            "Subset": r["subset"] or "Base",
            "Card Number": r["card_number"] or "",
            "Player": r["player"] or "",
            "Status": r["status"] or "",
            "Hold_Tag": r["hold_tag"] or "",
            "Needs_Revalue": r["needs_revalue"] or "",
            "Needs_Revalue_Reason": r["needs_revalue_reason"] or "",
            "Is_Graded": r["is_graded"] or "",
            "Grading_Company": r["grading_company"] or "",
            "Graded_Grade": r["graded_grade"] or "",
            "Est_Grade": r["est_grade"] or "",
            "Raw_Price": r["raw_price"] or "",
            "Market_Value": r["market_value"] or "",
            "Rec_Sale_Price": r["rec_sale_price"] or "",
            "Recommended_Action": r["recommended_action"] or "",
            "Max_Net_Gain": r["max_net_gain"] or "",
            "Grading_Net_EV": r["grading_net_ev"] or "",
            "Grading_ROI_Pct": r["grading_roi_pct"] or "",
            "Best_Grader": r["best_grader"] or "",
            "Valuation_Source": r["valuation_source"] or "",
            "Last_Priced_At": r["last_priced_at"] or "",
            "sold_stale_warning": extra.get("sold_stale_warning", ""),
            "Pricing_Anomaly": extra.get("Pricing_Anomaly", ""),
            "Best_Grade_EV": extra.get("Best_Grade_EV", ""),
            "Optimal_Net_Gain": extra.get("Optimal_Net_Gain", ""),
        })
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
    db_p = ensure_inventory_schema(db_path)
    now_iso = _utc_now_iso()
    now_ns = time.time_ns()
    with _INV_WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="inventory_upsert_rows")
        existing_cols_raw = _get_meta(conn, "inventory_columns_json", "[]")
        try:
            existing_cols: list[str] = [str(c) for c in json.loads(existing_cols_raw) if str(c) != "_updated_at"]
        except Exception:
            existing_cols = []
        if columns:
            for c in columns:
                cs = str(c)
                if cs and cs != "_updated_at" and cs not in existing_cols:
                    existing_cols.append(cs)
        for rd in rows_dicts:
            for k in rd.keys():
                ks = str(k)
                if ks and ks != "_updated_at" and ks not in existing_cols:
                    existing_cols.append(ks)

        max_ord_row = conn.execute("SELECT COALESCE(MAX(row_order), -1) FROM inventory_cards").fetchone()
        next_ord = int(max_ord_row[0]) + 1 if max_ord_row is not None else 0

        existing_orders: dict[str, int] = {}
        skus_in = [str(rd.get("SKU") or "").strip() for rd in rows_dicts if str(rd.get("SKU") or "").strip()]
        for i in range(0, len(skus_in), 500):
            ch = skus_in[i : i + 500]
            ph = ",".join("?" for _ in ch)
            for r in conn.execute(f"SELECT sku, row_order FROM inventory_cards WHERE sku IN ({ph})", ch).fetchall():
                existing_orders[str(r[0])] = int(r[1]) if r[1] is not None else next_ord

        cards_t: list[tuple[Any, ...]] = []
        grading_t: list[tuple[Any, ...]] = []
        files_t: list[tuple[Any, ...]] = []
        pricing_t: list[tuple[Any, ...]] = []
        for rd in rows_dicts:
            sku = _clean_str(rd.get("SKU")).strip()
            if not sku:
                continue
            r_ord = existing_orders.get(sku)
            if r_ord is None:
                r_ord = next_ord
                next_ord += 1
                existing_orders[sku] = r_ord
            ct, gt, ft, pt = _decompose_row(rd, r_ord, now_iso, now_ns)
            cards_t.append(ct)
            grading_t.append(gt)
            files_t.append(ft)
            pricing_t.append(pt)

        if not cards_t:
            return 0

        conn.execute("BEGIN IMMEDIATE")
        try:
            _bulk_upsert_tuples(conn, cards_t, grading_t, files_t, pricing_t)
            _set_meta(conn, "inventory_columns_json", json.dumps(existing_cols, ensure_ascii=False))
            if mark_dirty:
                _set_meta(conn, "inventory_dirty", "1")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return len(cards_t)


def upsert_inventory_pricing_rows(
    pricing_by_sku: Mapping[str, Mapping[str, Any]],
    *,
    clear_needs_revalue: bool = True,
    db_path: Optional[Path | str] = None,
    mark_dirty: bool = True,
) -> int:
    """
    Updates ONLY `inventory_pricing` columns (+ `needs_revalue`/`needs_revalue_reason` when
    `clear_needs_revalue=True`) for existing SKUs. NEVER clobbers identity, `print_run`,
    `subset`, `player`, `manual_attr_override*`, or `audit_confirmed_at`!
    """
    if not pricing_by_sku:
        return 0
    db_p = ensure_inventory_schema(db_path)
    now_iso = _utc_now_iso()
    now_ns = time.time_ns()
    updated = 0
    with _INV_WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="inventory_upsert_pricing")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for raw_sku, updates in pricing_by_sku.items():
                sku_s = str(raw_sku or "").strip()
                if not sku_s or not isinstance(updates, Mapping):
                    continue
                exists = conn.execute("SELECT 1 FROM inventory_cards WHERE sku = ?", (sku_s,)).fetchone()
                if exists is None:
                    continue

                p_fields: dict[str, str] = {}
                for uk, uv in updates.items():
                    db_col = _PRICING_KEY_TO_DB.get(str(uk))
                    if db_col is not None:
                        p_fields[db_col] = _clean_str(uv)

                if p_fields:
                    existing_p = conn.execute("SELECT 1 FROM inventory_pricing WHERE sku = ?", (sku_s,)).fetchone()
                    if existing_p is None:
                        cols = ["sku"] + list(p_fields.keys())
                        ph = ",".join("?" for _ in cols)
                        conn.execute(
                            f"INSERT INTO inventory_pricing({', '.join(cols)}) VALUES ({ph})",
                            [sku_s] + list(p_fields.values()),
                        )
                    else:
                        set_sql = ", ".join(f"{col} = ?" for col in p_fields.keys())
                        conn.execute(
                            f"UPDATE inventory_pricing SET {set_sql} WHERE sku = ?",
                            list(p_fields.values()) + [sku_s],
                        )

                if clear_needs_revalue:
                    conn.execute(
                        "UPDATE inventory_cards SET needs_revalue = 'False', needs_revalue_reason = '', "
                        "updated_at = ?, updated_at_ns = ? WHERE sku = ?",
                        (now_iso, now_ns, sku_s),
                    )
                else:
                    conn.execute(
                        "UPDATE inventory_cards SET updated_at = ?, updated_at_ns = ? WHERE sku = ?",
                        (now_iso, now_ns, sku_s),
                    )
                updated += 1

            if mark_dirty and updated > 0:
                _set_meta(conn, "inventory_dirty", "1")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return updated


def mark_skus_audit_confirmed(
    skus: Sequence[str],
    *,
    confirmed_at: Optional[str] = None,
    db_path: Optional[Path | str] = None,
    mark_dirty: bool = True,
) -> tuple[int, str]:
    clean_skus = list(dict.fromkeys(str(s or "").strip() for s in skus if str(s or "").strip()))
    ts_iso = str(confirmed_at or "").strip() or _utc_now_iso()
    if not clean_skus:
        return 0, ts_iso
    db_p = ensure_inventory_schema(db_path)
    now_ns = time.time_ns()
    updated = 0
    with _INV_WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="inventory_mark_audit_confirmed")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for i in range(0, len(clean_skus), 500):
                ch = clean_skus[i : i + 500]
                ph = ",".join("?" for _ in ch)
                cur = conn.execute(
                    f"UPDATE inventory_cards SET audit_confirmed_at = ?, updated_at = ?, updated_at_ns = ? "
                    f"WHERE sku IN ({ph})",
                    [ts_iso, ts_iso, now_ns] + ch,
                )
                updated += int(cur.rowcount or 0)
            if mark_dirty and updated > 0:
                _set_meta(conn, "inventory_dirty", "1")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return updated, ts_iso


def delete_inventory_skus_in_db(
    skus: Sequence[str],
    *,
    db_path: Optional[Path | str] = None,
    mark_dirty: bool = True,
) -> int:
    clean_skus = list(dict.fromkeys(str(s or "").strip() for s in skus if str(s or "").strip()))
    if not clean_skus:
        return 0
    db_p = ensure_inventory_schema(db_path)
    deleted = 0
    with _INV_WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="inventory_delete_skus")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for i in range(0, len(clean_skus), 500):
                ch = clean_skus[i : i + 500]
                ph = ",".join("?" for _ in ch)
                cur = conn.execute(f"DELETE FROM inventory_cards WHERE sku IN ({ph})", ch)
                deleted += int(cur.rowcount or 0)
            if mark_dirty and deleted > 0:
                _set_meta(conn, "inventory_dirty", "1")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return deleted


def replace_all_inventory_rows_in_db(
    df: pd.DataFrame,
    *,
    csv_path: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
) -> int:
    """Syncs a full DataFrame written by `save_inventory_df` into `inventory.sqlite3` cleanly."""
    db_p = ensure_inventory_schema(db_path)
    csv_p = _resolve_inv_csv_path(csv_path)
    csv_key = _norm_key(csv_p)
    db_key = _norm_key(db_p)
    try:
        st = csv_p.stat() if csv_p.is_file() else None
        csv_mtime_ns = int(st.st_mtime_ns) if st is not None else -1
        csv_size = int(st.st_size) if st is not None else 0
    except OSError:
        csv_mtime_ns, csv_size = -1, 0

    cols_list = [str(c) for c in (list(df.columns) if df is not None else []) if str(c) != "_updated_at"]
    records = df.to_dict(orient="records") if (df is not None and not df.empty) else []
    now_iso = _utc_now_iso()
    now_ns = time.time_ns()

    cards_t: list[tuple[Any, ...]] = []
    grading_t: list[tuple[Any, ...]] = []
    files_t: list[tuple[Any, ...]] = []
    pricing_t: list[tuple[Any, ...]] = []
    seen_skus: set[str] = set()
    for idx, rec in enumerate(records):
        sku = _clean_str(rec.get("SKU")).strip()
        if not sku or sku in seen_skus:
            continue
        seen_skus.add(sku)
        ct, gt, ft, pt = _decompose_row(rec, idx, now_iso, now_ns)
        cards_t.append(ct)
        grading_t.append(gt)
        files_t.append(ft)
        pricing_t.append(pt)

    with _INV_WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="inventory_replace_all")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM inventory_cards")
            _bulk_upsert_tuples(conn, cards_t, grading_t, files_t, pricing_t)
            _set_meta(conn, "inventory_csv_path", csv_key)
            _set_meta(conn, "inventory_csv_mtime_ns", str(csv_mtime_ns))
            _set_meta(conn, "inventory_csv_size", str(csv_size))
            _set_meta(conn, "inventory_columns_json", json.dumps(cols_list, ensure_ascii=False))
            _set_meta(conn, "inventory_dirty", "0")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    with _INV_SYNC_META_LOCK:
        _INV_SYNC_SIG_CACHE[db_key] = (csv_key, csv_mtime_ns, csv_size)
    return len(cards_t)


def _timer_flush_callback() -> None:
    with _INV_TIMER_LOCK:
        db_t = _INV_FLUSH_TARGET_DB
        inv_t = _INV_FLUSH_TARGET_INV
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
    global _INV_FLUSH_TIMER, _INV_FLUSH_TARGET_DB, _INV_FLUSH_TARGET_INV
    db_p = get_inventory_db_path(db_path)
    inv_p = _resolve_inv_csv_path(inv_path)
    delay = max(0.05, float(debounce_sec))
    with _INV_TIMER_LOCK:
        if _INV_FLUSH_TIMER is not None:
            try:
                _INV_FLUSH_TIMER.cancel()
            except Exception:
                pass
        _INV_FLUSH_TARGET_DB = db_p
        _INV_FLUSH_TARGET_INV = inv_p
        t = threading.Timer(delay, _timer_flush_callback)
        t.daemon = True
        t.name = "tabulas-inventory-csv-mirror"
        _INV_FLUSH_TIMER = t
        t.start()


def flush_inventory_csv_mirror(
    force: bool = False,
    *,
    db_path: Optional[Path | str] = None,
    inv_path: Optional[Path | str] = None,
    allow_mass_delete: bool = False,
) -> dict[str, Any]:
    """
    Exports `inventory.sqlite3` (ordered by `row_order`) to `Inventory.csv` via
    `save_inventory_df(..., _skip_sqlite_sync=True)` preserving the 50% catastrophic shrink
    guard, rolling auto-backup, and Prod-write firewall.
    """
    global _INV_FLUSH_TIMER
    with _INV_TIMER_LOCK:
        if _INV_FLUSH_TIMER is not None:
            try:
                _INV_FLUSH_TIMER.cancel()
            except Exception:
                pass
            _INV_FLUSH_TIMER = None

    db_p = get_inventory_db_path(db_path)
    inv_p = _resolve_inv_csv_path(inv_path)
    if not db_p.is_file():
        return {"ok": True, "flushed": False, "reason": "db_missing", "rows": 0}

    with _INV_WRITE_LOCK:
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
            try:
                if inv_p.stat().st_size > 0:
                    return {"ok": True, "flushed": False, "reason": "db_empty_skipped", "rows": 0}
            except OSError:
                pass

    from Core.database import EFFECTIVE_INVENTORY_COLUMNS, save_inventory_df

    # Strip internal metadata key before exporting to CSV
    csv_rows: list[dict[str, Any]] = []
    for r in rows_out:
        if "_updated_at" in r:
            rc = dict(r)
            rc.pop("_updated_at", None)
            csv_rows.append(rc)
        else:
            csv_rows.append(r)

    if cols:
        all_cols = list(dict.fromkeys(list(EFFECTIVE_INVENTORY_COLUMNS) + [c for c in cols if c != "_updated_at"]))
    else:
        all_cols = list(EFFECTIVE_INVENTORY_COLUMNS)
    df = pd.DataFrame(csv_rows)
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
    with _INV_WRITE_LOCK:
        wconn = _open_write_conn(db_p, operation="inventory_mark_clean")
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
    with _INV_SYNC_META_LOCK:
        _INV_SYNC_SIG_CACHE[db_key] = (csv_key, csv_mtime_ns, csv_size)

    return {"ok": True, "flushed": True, "rows": len(csv_rows), "inv_path": str(inv_p)}


def _rename_worker_loop(my_gen: int) -> None:
    while True:
        with _INV_RENAME_QUEUE_LOCK:
            if my_gen != _INV_RENAME_WORKER_GEN:
                return
        item = _INV_RENAME_QUEUE.get()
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
            _INV_RENAME_QUEUE.task_done()


def enqueue_scoped_card_file_renames(
    rename_specs: Sequence[dict[str, Any]],
    *,
    db_path: Optional[Path | str] = None,
    inv_path: Optional[Path | str] = None,
    on_paths_updated: Optional[Callable[[dict[str, dict[str, str]]], None]] = None,
) -> None:
    """Enqueues physical `_Cards` file renames asynchronously off the HTTP request thread."""
    global _INV_RENAME_WORKER_THREAD
    if not rename_specs:
        return
    with _INV_RENAME_QUEUE_LOCK:
        if _INV_RENAME_WORKER_THREAD is None or not _INV_RENAME_WORKER_THREAD.is_alive():
            my_gen = _INV_RENAME_WORKER_GEN
            t = threading.Thread(
                target=_rename_worker_loop,
                args=(my_gen,),
                daemon=True,
                name="tabulas-inventory-file-renamer",
            )
            _INV_RENAME_WORKER_THREAD = t
            t.start()
        _INV_RENAME_QUEUE.put({
            "specs": list(rename_specs),
            "db_path": get_inventory_db_path(db_path),
            "inv_path": _resolve_inv_csv_path(inv_path),
            "on_paths_updated": on_paths_updated,
        })


def drain_pending_card_file_renames(timeout_sec: float = 5.0) -> None:
    deadline = time.monotonic() + max(0.1, float(timeout_sec))
    while time.monotonic() < deadline:
        if _INV_RENAME_QUEUE.unfinished_tasks <= 0:
            return
        time.sleep(0.02)


def shutdown_inventory_db(flush_csv: bool = True) -> dict[str, Any]:
    """Drains pending renames, flushes dirty CSV mirror synchronously, cancels timers, closes handles."""
    global _INV_FLUSH_TIMER, _INV_RENAME_WORKER_THREAD, _INV_RENAME_WORKER_GEN
    with _INV_TIMER_LOCK:
        db_t = _INV_FLUSH_TARGET_DB
        inv_t = _INV_FLUSH_TARGET_INV
        if _INV_FLUSH_TIMER is not None:
            try:
                _INV_FLUSH_TIMER.cancel()
            except Exception:
                pass
            _INV_FLUSH_TIMER = None

    drain_pending_card_file_renames(timeout_sec=5.0)

    with _INV_RENAME_QUEUE_LOCK:
        _INV_RENAME_WORKER_GEN += 1
        worker = _INV_RENAME_WORKER_THREAD
        _INV_RENAME_WORKER_THREAD = None
        if worker is not None and worker.is_alive():
            _INV_RENAME_QUEUE.put(None)
    if worker is not None and worker.is_alive():
        worker.join(timeout=1.5)

    flush_res: dict[str, Any] = {"ok": True, "flushed": False}
    if flush_csv:
        try:
            flush_res = flush_inventory_csv_mirror(force=False, db_path=db_t, inv_path=inv_t)
        except Exception as exc:
            flush_res = {"ok": False, "flushed": False, "error": str(exc)}

    close_inventory_db_conns()
    return flush_res


def reset_inventory_db_for_tests() -> None:
    """Cancels timers, clears queues/caches, and closes all SQLite handles without touching stale paths."""
    global _INV_FLUSH_TIMER, _INV_FLUSH_TARGET_DB, _INV_FLUSH_TARGET_INV
    global _INV_RENAME_WORKER_THREAD, _INV_RENAME_WORKER_GEN
    with _INV_TIMER_LOCK:
        if _INV_FLUSH_TIMER is not None:
            try:
                _INV_FLUSH_TIMER.cancel()
            except Exception:
                pass
            _INV_FLUSH_TIMER = None
        _INV_FLUSH_TARGET_DB = None
        _INV_FLUSH_TARGET_INV = None

    with _INV_RENAME_QUEUE_LOCK:
        _INV_RENAME_WORKER_GEN += 1
        while True:
            try:
                _INV_RENAME_QUEUE.get_nowait()
                _INV_RENAME_QUEUE.task_done()
            except queue.Empty:
                break
        _INV_RENAME_WORKER_THREAD = None

    with _INV_SYNC_META_LOCK:
        _INV_SYNC_SIG_CACHE.clear()

    close_inventory_db_conns()
