"""
Core/catalog_db.py — Tabulas Card Hub v0.31.0-beta.2
Normalized relational SQLite WAL catalog database (`Data/catalog.sqlite3`):
  - Strictly isolated locks, TLS connections, schema cache, and signature cache
    (zero lock contention with `inventory.sqlite3` or `valuation_cache.sqlite3`)
  - Tables: `sets`, `set_subsets`, `catalog_cards`, `catalog_assets`, `store_meta`
  - Incremental sync from `Set_Checklists/*.csv` skipping unchanged `(csv_path, csv_mtime, csv_size)`
  - Non-blocking read-path support (`blocking=False`) via `?mode=ro` connections
  - NO 5,000-row cap on full-set queries (`limit=None`)
"""
from __future__ import annotations

import csv
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import Core.config as _cfg

_LOGGER = logging.getLogger(__name__)

_CATALOG_WRITE_LOCK = threading.RLock()
_CATALOG_CONN_LOCK = threading.Lock()
_CATALOG_SYNC_META_LOCK = threading.Lock()
_CATALOG_BG_INGEST_LOCK = threading.Lock()
_CATALOG_BG_INGEST_INFLIGHT: set[str] = set()

_CATALOG_ALL_CONNS: list[sqlite3.Connection] = []
_CATALOG_TLS = threading.local()
_CATALOG_SCHEMA_READY: set[str] = set()
_CATALOG_SIG_CACHE: dict[str, tuple[float, int, tuple[tuple[str, int, int], ...]]] = {}

_CATALOG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS store_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sets (
    set_id INTEGER PRIMARY KEY AUTOINCREMENT,
    set_name TEXT UNIQUE NOT NULL,
    set_key TEXT NOT NULL,
    set_slug TEXT NOT NULL,
    sport TEXT,
    year TEXT,
    manufacturer TEXT,
    tcdb_sid TEXT,
    csv_path TEXT,
    csv_mtime INTEGER,
    csv_size INTEGER,
    row_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS set_subsets (
    subset_id INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id INTEGER NOT NULL REFERENCES sets(set_id) ON DELETE CASCADE,
    subset_name TEXT NOT NULL,
    subset_norm TEXT NOT NULL,
    canonical_subset_key TEXT NOT NULL,
    series_stripped_key TEXT NOT NULL,
    is_base INTEGER NOT NULL DEFAULT 0,
    default_print_run TEXT,
    subset_family TEXT,
    subset_tier TEXT,
    is_auto INTEGER NOT NULL DEFAULT 0,
    auto_type TEXT,
    is_relic INTEGER NOT NULL DEFAULT 0,
    relic_type TEXT,
    is_rookie INTEGER NOT NULL DEFAULT 0,
    UNIQUE(set_id, subset_name)
);

CREATE TABLE IF NOT EXISTS catalog_cards (
    card_id INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id INTEGER NOT NULL REFERENCES sets(set_id) ON DELETE CASCADE,
    subset_id INTEGER NOT NULL REFERENCES set_subsets(subset_id) ON DELETE CASCADE,
    tcdb_cid TEXT,
    card_number TEXT NOT NULL,
    card_number_lower TEXT NOT NULL,
    card_number_norm TEXT NOT NULL,
    base_card_number_key TEXT NOT NULL,
    player TEXT,
    player_lower TEXT,
    team TEXT,
    team_lower TEXT,
    print_run TEXT,
    attributes TEXT,
    is_auto INTEGER NOT NULL DEFAULT 0,
    auto_type TEXT,
    is_relic INTEGER NOT NULL DEFAULT 0,
    relic_type TEXT,
    is_rookie INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS catalog_assets (
    card_id INTEGER PRIMARY KEY REFERENCES catalog_cards(card_id) ON DELETE CASCADE,
    front_url TEXT,
    back_url TEXT,
    local_front_path TEXT,
    local_back_path TEXT,
    thumb_front_path TEXT,
    thumb_back_path TEXT,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_sets_key ON sets(set_key);
CREATE INDEX IF NOT EXISTS idx_set_subsets_set_canon ON set_subsets(set_id, canonical_subset_key);
CREATE INDEX IF NOT EXISTS idx_set_subsets_set_stripped ON set_subsets(set_id, series_stripped_key);
CREATE INDEX IF NOT EXISTS idx_catalog_cards_set_cnum_norm ON catalog_cards(set_id, card_number_norm);
CREATE INDEX IF NOT EXISTS idx_catalog_cards_set_base_cnum ON catalog_cards(set_id, base_card_number_key);
CREATE INDEX IF NOT EXISTS idx_catalog_cards_set_subset ON catalog_cards(set_id, subset_id);
CREATE INDEX IF NOT EXISTS idx_catalog_cards_set_player_low ON catalog_cards(set_id, player_lower);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_catalog_db_path(db_path: Optional[Path | str] = None) -> Path:
    """Dynamically resolves `Data/catalog.sqlite3` honoring test monkeypatches."""
    if db_path is not None:
        return Path(db_path)
    override = getattr(_cfg, "CATALOG_SQLITE_DB_PATH", None)
    if override is not None and str(override).strip():
        return Path(override)
    data_dir = getattr(_cfg, "DATA_DIR", None)
    if data_dir is not None and str(data_dir).strip():
        return Path(data_dir) / "catalog.sqlite3"
    return Path(_cfg.BASE_DIR) / "Data" / "catalog.sqlite3"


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
    conns = getattr(_CATALOG_TLS, "conns", None)
    if conns is None:
        conns = {}
        _CATALOG_TLS.conns = conns
    return conns


def _apply_wal_pragmas(conn: sqlite3.Connection, *, readonly: bool = False) -> None:
    if not readonly:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-64000;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")


def _open_write_conn(db_path: Optional[Path | str] = None, *, operation: str = "catalog_write") -> sqlite3.Connection:
    db_p = _assert_write_allowed(get_catalog_db_path(db_path), operation)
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
    with _CATALOG_CONN_LOCK:
        _CATALOG_ALL_CONNS.append(conn)
    return conn


def _open_ro_conn(db_path: Optional[Path | str] = None) -> Optional[sqlite3.Connection]:
    db_p = get_catalog_db_path(db_path)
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
        with _CATALOG_CONN_LOCK:
            _CATALOG_ALL_CONNS.append(conn)
        return conn
    except sqlite3.OperationalError:
        return None


def close_catalog_db_conns() -> None:
    with _CATALOG_CONN_LOCK:
        conns_to_close = list(_CATALOG_ALL_CONNS)
        _CATALOG_ALL_CONNS.clear()
    for c in conns_to_close:
        try:
            c.close()
        except Exception:
            pass
    tls_conns = getattr(_CATALOG_TLS, "conns", None)
    if isinstance(tls_conns, dict):
        tls_conns.clear()
    _CATALOG_SCHEMA_READY.clear()


def reset_catalog_db_for_tests() -> None:
    with _CATALOG_SYNC_META_LOCK:
        _CATALOG_SIG_CACHE.clear()
    close_catalog_db_conns()


def ensure_catalog_schema(db_path: Optional[Path | str] = None) -> Path:
    db_p = _assert_write_allowed(get_catalog_db_path(db_path), "catalog_ensure_schema")
    nk = _norm_key(db_p)
    if nk in _CATALOG_SCHEMA_READY and db_p.is_file():
        return db_p
    with _CATALOG_WRITE_LOCK:
        conn = _open_write_conn(db_p, operation="catalog_ensure_schema")
        conn.executescript(_CATALOG_SCHEMA_SQL)
        _CATALOG_SCHEMA_READY.add(nk)
    return db_p


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO store_meta(key, value, updated_at) VALUES(?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, str(value), _utc_now_iso()),
    )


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


def _extract_year_from_set_name(set_name: str) -> str:
    import re as _re

    m = _re.match(r"^\s*((?:19|20)\d{2}(?:-\d{2,4})?)\b", str(set_name or ""))
    return m.group(1) if m else ""


def _has_indexed_set_ro(db_p: Path, set_key: str) -> bool:
    conn = _open_ro_conn(db_p)
    if conn is None:
        return False
    try:
        row = conn.execute("SELECT row_count FROM sets WHERE set_key = ? LIMIT 1", (set_key,)).fetchone()
        return row is not None and int(row[0] or 0) > 0
    except sqlite3.OperationalError:
        return False


def _ingest_single_checklist_csv(
    csv_p: Path,
    *,
    hint_set_name: str = "",
) -> dict[str, Any]:
    from Core.config import sanitize_filename_part, series_stripped_subset_key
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
    eff_slug = sanitize_filename_part(eff_set)
    eff_year = _extract_year_from_set_name(eff_set)

    all_subs: list[str] = []
    seen_subs: set[str] = set()
    base_cnums: set[str] = set()
    sport_val = ""
    mfg_val = ""
    sid_val = ""

    for r in raw_rows:
        sub_s = str(r.get("Subset") or r.get("Subset_Parallel") or "Base").strip() or "Base"
        if sub_s.lower() not in seen_subs:
            seen_subs.add(sub_s.lower())
            all_subs.append(sub_s)
        cnum_s = str(r.get("Card Number") or r.get("Card_Number") or "").strip().lstrip("#")
        if cnum_s and canonical_subset_key(sub_s, eff_set) == "BASE":
            base_cnums.add(norm(cnum_s))
        if not sport_val:
            sport_val = str(r.get("Sport") or "").strip()
        if not mfg_val:
            mfg_val = str(r.get("Manufacturer") or r.get("Brand") or "").strip()
        if not sid_val:
            sid_val = str(r.get("TCDB_SID") or r.get("SID") or "").strip()

    known_roots = infer_known_insert_roots_from_subsets(
        all_subs, set_name=eff_set, has_base_overlap=bool(base_cnums)
    )

    subset_agg: dict[str, dict[str, Any]] = {}
    card_records: list[dict[str, Any]] = []

    for r in raw_rows:
        r_set = normalize_set_name(r.get("Set") or eff_set) or eff_set
        sub_s = str(r.get("Subset") or r.get("Subset_Parallel") or "Base").strip() or "Base"
        sub_norm = norm(sub_s)
        sub_canon = canonical_subset_key(sub_s, r_set)
        sub_stripped = series_stripped_subset_key(sub_s, r_set)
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
        is_auto = 1 if derived.get("Is_Auto") else 0
        auto_type = str(derived.get("Auto_Type") or "")
        is_relic = 1 if derived.get("Is_Relic") else 0
        relic_type = str(derived.get("Relic_Type") or "")
        is_rookie = 1 if derived.get("Is_Rookie") else 0

        sa = subset_agg.get(sub_s)
        if sa is None:
            tax = classify_subset_taxonomy(
                sub_s,
                set_name=r_set,
                print_run=pr_s,
                card_numbers=[cnum_s] if cnum_s else None,
                base_card_numbers=base_cnums,
                known_insert_roots=known_roots,
            )
            sa = {
                "subset_name": sub_s,
                "subset_norm": sub_norm,
                "canonical_subset_key": sub_canon,
                "series_stripped_key": sub_stripped,
                "is_base": 1 if (sub_canon == "BASE" or sub_s.lower() in ("base", "base set")) else 0,
                "default_print_run": pr_s,
                "subset_family": str(tax.get("subset_family") or ""),
                "subset_tier": str(tax.get("subset_tier") or "0"),
                "is_auto": is_auto,
                "auto_type": auto_type,
                "is_relic": is_relic,
                "relic_type": relic_type,
                "is_rookie": is_rookie,
            }
            subset_agg[sub_s] = sa
        else:
            if pr_s and not sa["default_print_run"]:
                sa["default_print_run"] = pr_s
            if is_auto and not sa["is_auto"]:
                sa["is_auto"] = 1
            if auto_type and not sa["auto_type"]:
                sa["auto_type"] = auto_type
            if is_relic and not sa["is_relic"]:
                sa["is_relic"] = 1
            if relic_type and not sa["relic_type"]:
                sa["relic_type"] = relic_type
            if is_rookie and not sa["is_rookie"]:
                sa["is_rookie"] = 1

        card_records.append({
            "subset_name": sub_s,
            "tcdb_cid": cid_s,
            "card_number": cnum_s,
            "card_number_lower": cnum_low,
            "card_number_norm": cnum_norm,
            "base_card_number_key": cnum_base,
            "player": plr_s,
            "player_lower": plr_s.lower(),
            "team": tm_s,
            "team_lower": tm_s.lower(),
            "print_run": pr_s,
            "attributes": attr_s,
            "is_auto": is_auto,
            "auto_type": auto_type,
            "is_relic": is_relic,
            "relic_type": relic_type,
            "is_rookie": is_rookie,
        })

    return {
        "csv_path": str(csv_p.resolve()),
        "csv_mtime": mtime_ns,
        "csv_size": file_size,
        "set_name": eff_set,
        "set_key": eff_set_key,
        "set_slug": eff_slug,
        "sport": sport_val,
        "year": eff_year,
        "manufacturer": mfg_val,
        "tcdb_sid": sid_val,
        "subsets": list(subset_agg.values()),
        "cards": card_records,
    }


def _persist_ingested_set(conn: sqlite3.Connection, payload: dict[str, Any], now_iso: str) -> None:
    set_name = payload["set_name"]
    existing_set = conn.execute("SELECT set_id FROM sets WHERE set_name = ?", (set_name,)).fetchone()
    if existing_set is None:
        cur = conn.execute(
            "INSERT INTO sets("
            "set_name, set_key, set_slug, sport, year, manufacturer, tcdb_sid, "
            "csv_path, csv_mtime, csv_size, row_count, updated_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                set_name,
                payload["set_key"],
                payload["set_slug"],
                payload["sport"],
                payload["year"],
                payload["manufacturer"],
                payload["tcdb_sid"],
                payload["csv_path"],
                payload["csv_mtime"],
                payload["csv_size"],
                len(payload["cards"]),
                now_iso,
            ),
        )
        set_id = int(cur.lastrowid)
    else:
        set_id = int(existing_set[0])
        conn.execute(
            "UPDATE sets SET set_key=?, set_slug=?, sport=?, year=?, manufacturer=?, tcdb_sid=?, "
            "csv_path=?, csv_mtime=?, csv_size=?, row_count=?, updated_at=? WHERE set_id=?",
            (
                payload["set_key"],
                payload["set_slug"],
                payload["sport"],
                payload["year"],
                payload["manufacturer"],
                payload["tcdb_sid"],
                payload["csv_path"],
                payload["csv_mtime"],
                payload["csv_size"],
                len(payload["cards"]),
                now_iso,
                set_id,
            ),
        )

    # Preserve any existing catalog_assets keyed by (subset_name, card_number_norm, tcdb_cid)
    saved_assets: dict[tuple[str, str, str], tuple[Any, ...]] = {}
    try:
        for ar in conn.execute(
            "SELECT ss.subset_name, cc.card_number_norm, cc.tcdb_cid, "
            "ca.front_url, ca.back_url, ca.local_front_path, ca.local_back_path, "
            "ca.thumb_front_path, ca.thumb_back_path, ca.updated_at "
            "FROM catalog_assets ca "
            "JOIN catalog_cards cc ON cc.card_id = ca.card_id "
            "JOIN set_subsets ss ON ss.subset_id = cc.subset_id "
            "WHERE cc.set_id = ?",
            (set_id,),
        ).fetchall():
            k = (str(ar[0] or ""), str(ar[1] or ""), str(ar[2] or ""))
            saved_assets[k] = (ar[3], ar[4], ar[5], ar[6], ar[7], ar[8], ar[9])
    except sqlite3.OperationalError:
        pass

    conn.execute("DELETE FROM catalog_cards WHERE set_id = ?", (set_id,))
    conn.execute("DELETE FROM set_subsets WHERE set_id = ?", (set_id,))

    subset_rows = [
        (
            set_id,
            s["subset_name"],
            s["subset_norm"],
            s["canonical_subset_key"],
            s["series_stripped_key"],
            s["is_base"],
            s["default_print_run"],
            s["subset_family"],
            s["subset_tier"],
            s["is_auto"],
            s["auto_type"],
            s["is_relic"],
            s["relic_type"],
            s["is_rookie"],
        )
        for s in payload["subsets"]
    ]
    if subset_rows:
        conn.executemany(
            "INSERT INTO set_subsets("
            "set_id, subset_name, subset_norm, canonical_subset_key, series_stripped_key, "
            "is_base, default_print_run, subset_family, subset_tier, "
            "is_auto, auto_type, is_relic, relic_type, is_rookie"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            subset_rows,
        )

    subset_id_by_name = {
        str(r[1]): int(r[0])
        for r in conn.execute("SELECT subset_id, subset_name FROM set_subsets WHERE set_id = ?", (set_id,)).fetchall()
    }

    card_tuples = [
        (
            set_id,
            subset_id_by_name[c["subset_name"]],
            c["tcdb_cid"],
            c["card_number"],
            c["card_number_lower"],
            c["card_number_norm"],
            c["base_card_number_key"],
            c["player"],
            c["player_lower"],
            c["team"],
            c["team_lower"],
            c["print_run"],
            c["attributes"],
            c["is_auto"],
            c["auto_type"],
            c["is_relic"],
            c["relic_type"],
            c["is_rookie"],
        )
        for c in payload["cards"]
        if c["subset_name"] in subset_id_by_name
    ]
    if card_tuples:
        conn.executemany(
            "INSERT INTO catalog_cards("
            "set_id, subset_id, tcdb_cid, card_number, card_number_lower, card_number_norm, "
            "base_card_number_key, player, player_lower, team, team_lower, print_run, attributes, "
            "is_auto, auto_type, is_relic, relic_type, is_rookie"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            card_tuples,
        )

    if saved_assets:
        asset_restores: list[tuple[Any, ...]] = []
        for cr in conn.execute(
            "SELECT cc.card_id, ss.subset_name, cc.card_number_norm, cc.tcdb_cid "
            "FROM catalog_cards cc JOIN set_subsets ss ON ss.subset_id = cc.subset_id "
            "WHERE cc.set_id = ?",
            (set_id,),
        ).fetchall():
            k = (str(cr[1] or ""), str(cr[2] or ""), str(cr[3] or ""))
            prev_a = saved_assets.get(k)
            if prev_a is not None:
                asset_restores.append((int(cr[0]), *prev_a))
        if asset_restores:
            conn.executemany(
                "INSERT INTO catalog_assets("
                "card_id, front_url, back_url, local_front_path, local_back_path, "
                "thumb_front_path, thumb_back_path, updated_at"
                ") VALUES (?,?,?,?,?,?,?,?)",
                asset_restores,
            )


def get_catalog_set_summary_map(db_path: Optional[Path | str] = None) -> dict[str, dict[str, Any]]:
    """
    Fast single-query summary of all indexed sets (`GROUP BY set_id`) returning
    `{set_key: {set_id, set_name, set_key, csv_path, csv_mtime, csv_size, subset_count, card_count, populated_cid_count}}`.
    Read-only (`?mode=ro`); never blocks writers.
    """
    conn = _open_ro_conn(db_path)
    if conn is None:
        return {}
    sql = """
        SELECT
            s.set_id,
            s.set_name,
            s.set_key,
            s.csv_path,
            s.csv_mtime,
            s.csv_size,
            COUNT(DISTINCT cc.subset_id) AS subset_count,
            COUNT(cc.card_id) AS card_count,
            SUM(CASE WHEN cc.tcdb_cid IS NOT NULL AND TRIM(cc.tcdb_cid) != '' AND TRIM(cc.tcdb_cid) != '0' THEN 1 ELSE 0 END) AS populated_cid_count
        FROM sets s
        LEFT JOIN catalog_cards cc ON cc.set_id = s.set_id
        GROUP BY s.set_id
    """
    out: dict[str, dict[str, Any]] = {}
    try:
        for r in conn.execute(sql).fetchall():
            sk = str(r["set_key"] or "").strip()
            entry = {
                "set_id": int(r["set_id"]),
                "set_name": str(r["set_name"] or ""),
                "set_key": sk,
                "csv_path": str(r["csv_path"] or ""),
                "csv_mtime": int(r["csv_mtime"] or -1),
                "csv_size": int(r["csv_size"] or -1),
                "subset_count": int(r["subset_count"] or 0),
                "card_count": int(r["card_count"] or 0),
                "populated_cid_count": int(r["populated_cid_count"] or 0),
            }
            if sk:
                out[sk] = entry
    except Exception:
        return {}
    return out


def _spawn_bg_catalog_ingest(set_name: str, chk_dir: Path, db_p: Path) -> None:
    key = f"{_norm_key(db_p)}|{str(set_name or '*').casefold()}"
    with _CATALOG_BG_INGEST_LOCK:
        if key in _CATALOG_BG_INGEST_INFLIGHT:
            return
        _CATALOG_BG_INGEST_INFLIGHT.add(key)

    def _bg() -> None:
        try:
            sync_set_checklists_to_catalog(
                set_name=set_name or None,
                set_checklists_dir=chk_dir,
                db_path=db_p,
                blocking=True,
            )
        except Exception as exc:
            _LOGGER.warning("Background catalog ingest error for %s: %s", set_name or "*", exc)
        finally:
            with _CATALOG_BG_INGEST_LOCK:
                _CATALOG_BG_INGEST_INFLIGHT.discard(key)

    threading.Thread(target=_bg, name=f"catalog-ingest-{str(set_name or 'all')[:24]}", daemon=True).start()


def sync_set_checklists_to_catalog(
    set_name: Optional[str] = None,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    blocking: bool = True,
) -> dict[str, Any]:
    """
    Incrementally syncs `Set_Checklists/*.csv` (or a single set CSV when `set_name` is given)
    into `Data/catalog.sqlite3`, skipping unchanged `(csv_path, csv_mtime, csv_size)`.

    CSV files are parsed BEFORE acquiring `_CATALOG_WRITE_LOCK` so readers/writers never
    stall on disk CSV parsing. When `blocking=False` (HTTP read paths), returns immediately
    and schedules a deduplicated background ingest daemon thread if a set isn't indexed yet.
    """
    db_p = get_catalog_db_path(db_path)
    chk_dir = _resolve_set_checklists_dir(set_checklists_dir)
    target_files = _iter_matching_checklist_csvs(chk_dir, set_name=set_name)
    cache_key = f"{_norm_key(db_p)}|{_norm_key(chk_dir)}|{str(set_name or '*').casefold()}"

    now_mono = time.monotonic()
    file_sigs: list[tuple[str, int, int]] = []
    for p in target_files:
        try:
            st = p.stat()
            file_sigs.append((str(p.resolve()), int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            continue
    sig_tuple = tuple(file_sigs)

    with _CATALOG_SYNC_META_LOCK:
        hit = _CATALOG_SIG_CACHE.get(cache_key)
        if hit is not None and hit[2] == sig_tuple and (set_name is not None or (now_mono - hit[0]) < 15.0):
            return {"ok": True, "synced_files": 0, "skipped_files": len(file_sigs), "deleted_files": 0, "cached": True}

    if not blocking:
        if db_p.is_file() and set_name:
            from Core.database import canonical_set_key, normalize_set_name

            if _has_indexed_set_ro(db_p, canonical_set_key(normalize_set_name(set_name))):
                return {"ok": True, "synced_files": 0, "skipped_files": len(file_sigs), "deleted_files": 0, "nonblocking_hit": True}
        if target_files:
            _spawn_bg_catalog_ingest(str(set_name or ""), chk_dir, db_p)
        return {"ok": True, "synced_files": 0, "skipped_files": len(file_sigs), "deleted_files": 0, "bg_scheduled": bool(target_files)}

    # Step 1: Compare file mtimes/sizes using a lock-free RO connection
    meta_rows: dict[str, tuple[int, int, int]] = {}
    ro_conn = _open_ro_conn(db_p)
    if ro_conn is not None:
        try:
            meta_rows = {
                os.path.normcase(str(r[0] or "")): (int(r[1] or -1), int(r[2] or -1), int(r[3]))
                for r in ro_conn.execute("SELECT csv_path, csv_mtime, csv_size, set_id FROM sets WHERE csv_path IS NOT NULL").fetchall()
            }
        except Exception:
            meta_rows = {}

    to_ingest: list[Path] = []
    skipped_files = 0
    sig_by_nc = {os.path.normcase(fp): (mt, sz) for fp, mt, sz in file_sigs}
    for p in target_files:
        p_nc = os.path.normcase(str(p.resolve()))
        sig = sig_by_nc.get(p_nc)
        if sig is None:
            continue
        prev = meta_rows.get(p_nc)
        if prev is not None and (prev[0], prev[1]) == sig:
            skipped_files += 1
        else:
            to_ingest.append(p)

    to_delete_ids: list[int] = []
    if set_name is None:
        present_nc = set(sig_by_nc.keys())
        to_delete_ids = [vals[2] for p_nc, vals in meta_rows.items() if p_nc not in present_nc]

    # Step 2: Parse CSV files BEFORE acquiring `_CATALOG_WRITE_LOCK`
    ingested_payloads: list[dict[str, Any]] = []
    if to_ingest:
        for p in to_ingest:
            try:
                ingested_payloads.append(_ingest_single_checklist_csv(p, hint_set_name=str(set_name or "")))
            except Exception as exc:
                _LOGGER.warning("Catalog SQLite ingest skipped %s: %s", p.name, exc)

    synced_files = 0
    deleted_files = 0
    now_iso = _utc_now_iso()

    if ingested_payloads or to_delete_ids or not db_p.is_file():
        with _CATALOG_WRITE_LOCK:
            db_p = ensure_catalog_schema(db_p)
            conn = _open_write_conn(db_p, operation="catalog_sync_checklists")
            if ingested_payloads or to_delete_ids:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for del_id in to_delete_ids:
                        conn.execute("DELETE FROM sets WHERE set_id = ?", (del_id,))
                        deleted_files += 1
                    for pl in ingested_payloads:
                        _persist_ingested_set(conn, pl, now_iso)
                        synced_files += 1
                    _set_meta(conn, "last_sync_at", now_iso)
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise

    with _CATALOG_SYNC_META_LOCK:
        _CATALOG_SIG_CACHE[cache_key] = (now_mono, len(file_sigs), sig_tuple)

    return {
        "ok": True,
        "synced_files": synced_files,
        "skipped_files": skipped_files,
        "deleted_files": deleted_files,
        "total_files": len(file_sigs),
        "db_path": str(db_p),
    }


def _joined_row_to_chk_dict(r: sqlite3.Row) -> dict[str, Any]:
    csv_p = str(r["csv_path"] or "")
    src_file = os.path.basename(csv_p) if csv_p else ""
    return {
        "card_id": int(r["card_id"]),
        "set_id": int(r["set_id"]),
        "subset_id": int(r["subset_id"]),
        "source_file": src_file,
        "Set": r["set_name"],
        "set_name": r["set_name"],
        "set_key": r["set_key"],
        "Subset": r["subset_name"],
        "subset": r["subset_name"],
        "subset_norm": r["subset_norm"],
        "subset_canon": r["canonical_subset_key"],
        "series_stripped_key": r["series_stripped_key"],
        "Card Number": r["card_number"],
        "card_number": r["card_number"],
        "card_number_lower": r["card_number_lower"],
        "card_number_norm": r["card_number_norm"],
        "base_card_number_key": r["base_card_number_key"],
        "Player": r["player"] or "",
        "player": r["player"] or "",
        "Team": r["team"] or "",
        "team": r["team"] or "",
        "Print Run": r["print_run"] or "",
        "print_run": r["print_run"] or "",
        "Attributes": r["attributes"] or "",
        "attributes": r["attributes"] or "",
        "tcdb_cid": r["tcdb_cid"] or "",
        "subset_family": r["subset_family"] or "",
        "subset_tier": r["subset_tier"] or "0",
        "is_auto": bool(r["is_auto"]),
        "Is_Auto": bool(r["is_auto"]),
        "auto_type": r["auto_type"] or "",
        "Auto_Type": r["auto_type"] or "",
        "is_relic": bool(r["is_relic"]),
        "Is_Relic": bool(r["is_relic"]),
        "relic_type": r["relic_type"] or "",
        "Relic_Type": r["relic_type"] or "",
        "is_rookie": bool(r["is_rookie"]),
        "Is_Rookie": bool(r["is_rookie"]),
    }


_JOINED_SELECT_SQL = (
    "SELECT cc.card_id, cc.set_id, cc.subset_id, s.csv_path, s.set_name, s.set_key, "
    "ss.subset_name, ss.subset_norm, ss.canonical_subset_key, ss.series_stripped_key, "
    "ss.subset_family, ss.subset_tier, "
    "cc.card_number, cc.card_number_lower, cc.card_number_norm, cc.base_card_number_key, "
    "cc.player, cc.team, cc.print_run, cc.attributes, cc.tcdb_cid, "
    "cc.is_auto, cc.auto_type, cc.is_relic, cc.relic_type, cc.is_rookie "
    "FROM catalog_cards cc "
    "JOIN sets s ON s.set_id = cc.set_id "
    "JOIN set_subsets ss ON ss.subset_id = cc.subset_id "
)


def query_checklist_rows_for_card_catalog(
    set_name: str,
    card_number: str = "",
    subset_hint: str = "",
    limit: Optional[int] = None,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    blocking: bool = True,
) -> list[dict[str, Any]]:
    """
    Indexed lookup against `catalog.sqlite3`.
    IMPORTANT: NO `LIMIT 5000` cap when `card_number == ""` and `limit is None` — returns ALL rows!
    Subset matching tries exact `canonical_subset_key` first, then falls back to `series_stripped_key`.
    Card number matching tries `card_number_norm` first, then `base_card_number_key`.
    """
    from Core.config import series_stripped_subset_key
    from Core.database import base_card_number_key, canonical_set_key, canonical_subset_key, norm, normalize_set_name

    clean_set = normalize_set_name(set_name)
    if not clean_set:
        return []
    sync_set_checklists_to_catalog(
        clean_set,
        set_checklists_dir=set_checklists_dir,
        db_path=db_path,
        blocking=blocking,
    )
    conn = _open_ro_conn(db_path)
    if conn is None:
        return []

    s_key = canonical_set_key(clean_set)
    cn_clean = str(card_number or "").strip().lstrip("#")
    sub_clean = str(subset_hint or "").strip()
    lim_sql = f" LIMIT {max(1, int(limit))}" if limit is not None else ""

    if cn_clean:
        cn_norm = norm(cn_clean)
        cn_base = base_card_number_key(cn_clean)
        if sub_clean:
            sub_canon = canonical_subset_key(sub_clean, clean_set)
            rows = conn.execute(
                _JOINED_SELECT_SQL
                + "WHERE s.set_key = ? AND (cc.card_number_norm = ? OR cc.base_card_number_key = ?) "
                + "AND ss.canonical_subset_key = ?"
                + lim_sql,
                (s_key, cn_norm, cn_base, sub_canon),
            ).fetchall()
            if rows:
                out = [_joined_row_to_chk_dict(r) for r in rows]
                out.sort(key=lambda d: (0 if d["card_number_norm"] == cn_norm else 1, d["subset"].casefold()))
                return out
            sub_stripped = series_stripped_subset_key(sub_clean, clean_set)
            if sub_stripped and sub_stripped != sub_canon:
                rows = conn.execute(
                    _JOINED_SELECT_SQL
                    + "WHERE s.set_key = ? AND (cc.card_number_norm = ? OR cc.base_card_number_key = ?) "
                    + "AND ss.series_stripped_key = ?"
                    + lim_sql,
                    (s_key, cn_norm, cn_base, sub_stripped),
                ).fetchall()
                if rows:
                    out = [_joined_row_to_chk_dict(r) for r in rows]
                    out.sort(key=lambda d: (0 if d["card_number_norm"] == cn_norm else 1, d["subset"].casefold()))
                    return out

        rows = conn.execute(
            _JOINED_SELECT_SQL
            + "WHERE s.set_key = ? AND (cc.card_number_norm = ? OR cc.base_card_number_key = ?)"
            + lim_sql,
            (s_key, cn_norm, cn_base),
        ).fetchall()
        out = [_joined_row_to_chk_dict(r) for r in rows]
        out.sort(key=lambda d: (0 if d["card_number_norm"] == cn_norm else 1, d["subset"].casefold()))
        return out

    rows = conn.execute(
        _JOINED_SELECT_SQL + "WHERE s.set_key = ? ORDER BY cc.card_id ASC" + lim_sql,
        (s_key,),
    ).fetchall()
    return [_joined_row_to_chk_dict(r) for r in rows]


def query_set_subsets_catalog(
    set_name: str,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    blocking: bool = True,
) -> list[dict[str, Any]]:
    from Core.database import canonical_set_key, normalize_set_name

    clean_set = normalize_set_name(set_name)
    if not clean_set:
        return []
    sync_set_checklists_to_catalog(
        clean_set,
        set_checklists_dir=set_checklists_dir,
        db_path=db_path,
        blocking=blocking,
    )
    conn = _open_ro_conn(db_path)
    if conn is None:
        return []
    s_key = canonical_set_key(clean_set)
    rows = conn.execute(
        "SELECT ss.subset_name, ss.subset_family, ss.subset_tier, "
        "COALESCE(NULLIF(ss.default_print_run, ''), MAX(cc.print_run)) AS print_run, "
        "MAX(cc.attributes) AS attributes, "
        "MAX(CASE WHEN ss.is_auto = 1 OR cc.is_auto = 1 THEN 1 ELSE 0 END) AS is_auto, "
        "COALESCE(NULLIF(ss.auto_type, ''), MAX(cc.auto_type)) AS auto_type, "
        "MAX(CASE WHEN ss.is_relic = 1 OR cc.is_relic = 1 THEN 1 ELSE 0 END) AS is_relic, "
        "COALESCE(NULLIF(ss.relic_type, ''), MAX(cc.relic_type)) AS relic_type, "
        "MAX(CASE WHEN ss.is_rookie = 1 OR cc.is_rookie = 1 THEN 1 ELSE 0 END) AS is_rookie "
        "FROM set_subsets ss "
        "JOIN sets s ON s.set_id = ss.set_id "
        "LEFT JOIN catalog_cards cc ON cc.subset_id = ss.subset_id "
        "WHERE s.set_key = ? "
        "GROUP BY ss.subset_id",
        (s_key,),
    ).fetchall()
    return [
        {
            "subset": r["subset_name"],
            "subset_family": r["subset_family"] or "",
            "subset_tier": r["subset_tier"] or "0",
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


def query_checklist_lookup_catalog(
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
    """Fast indexed lookup against `catalog.sqlite3`. Returns `None` if set is not indexed."""
    from Core.config import series_stripped_subset_key
    from Core.database import base_card_number_key, canonical_set_key, canonical_subset_key, norm, normalize_set_name

    clean_set = normalize_set_name(set_name)
    if not clean_set:
        return None
    sync_set_checklists_to_catalog(
        clean_set,
        set_checklists_dir=set_checklists_dir,
        db_path=db_path,
        blocking=blocking,
    )
    conn = _open_ro_conn(db_path)
    if conn is None:
        return None
    s_key = canonical_set_key(clean_set)
    set_rows = conn.execute("SELECT set_id, row_count FROM sets WHERE set_key = ?", (s_key,)).fetchall()
    if not set_rows or sum(int(r[1] or 0) for r in set_rows) == 0:
        return None

    sub_rows = conn.execute(
        "SELECT DISTINCT ss.subset_name FROM set_subsets ss "
        "JOIN sets s ON s.set_id = ss.set_id "
        "WHERE s.set_key = ? ORDER BY ss.subset_name ASC",
        (s_key,),
    ).fetchall()
    raw_subs = [str(r[0]) for r in sub_rows if str(r[0]).strip()]
    subsets_sorted = list(dict.fromkeys((["Base"] if "Base" in raw_subs else []) + sorted(raw_subs)))

    eff_lim = max(1, min(int(lim or 40), 500))
    q_clean = str(q_txt or "").strip().lower()
    if not q_clean:
        match_rows = conn.execute(
            _JOINED_SELECT_SQL + "WHERE s.set_key = ? ORDER BY cc.card_id ASC LIMIT ?",
            (s_key, eff_lim),
        ).fetchall()
    else:
        q_no_hash = q_clean.lstrip("#")
        q_like = f"%{q_clean}%"
        q_cn_like = f"%{q_no_hash}%"
        q_cn_norm = norm(q_no_hash)
        q_cn_norm_like = f"%{q_cn_norm}%" if q_cn_norm else q_cn_like
        match_rows = conn.execute(
            _JOINED_SELECT_SQL
            + "WHERE s.set_key = ? AND ("
            + "cc.card_number_lower LIKE ? OR cc.card_number_norm LIKE ? OR cc.player_lower LIKE ? OR cc.team_lower LIKE ?"
            + ") ORDER BY CASE WHEN cc.card_number_norm = ? THEN 0 WHEN cc.card_number_lower = ? THEN 1 ELSE 2 END, cc.card_id ASC LIMIT ?",
            (s_key, q_cn_like, q_cn_norm_like, q_like, q_like, q_cn_norm, q_no_hash, eff_lim),
        ).fetchall()

    matches = [
        {
            "card_number": r["card_number"],
            "player": r["player"] or "",
            "team": r["team"] or "",
            "subset": r["subset_name"],
            "print_run": r["print_run"] or "",
            "attributes": r["attributes"] or "",
            "tcdb_cid": r["tcdb_cid"] or "",
            "is_auto": bool(r["is_auto"]),
            "auto_type": r["auto_type"] or "",
            "is_relic": bool(r["is_relic"]),
            "relic_type": r["relic_type"] or "",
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
            _JOINED_SELECT_SQL + "WHERE s.set_key = ? AND (cc.card_number_norm = ? OR cc.base_card_number_key = ?)",
            (s_key, cn_norm, cn_base),
        ).fetchall()
        if cand_rows:
            chosen = None
            sub_clean = str(sub_hint or "").strip()
            if sub_clean:
                sub_low = sub_clean.lower()
                sub_canon = canonical_subset_key(sub_clean, clean_set)
                sub_stripped = series_stripped_subset_key(sub_clean, clean_set)
                for cr in cand_rows:
                    if cr["card_number_norm"] == cn_norm and cr["subset_name"].lower() == sub_low:
                        chosen = cr
                        break
                if chosen is None:
                    for cr in cand_rows:
                        if cr["card_number_norm"] == cn_norm and cr["canonical_subset_key"] == sub_canon:
                            chosen = cr
                            break
                if chosen is None:
                    for cr in cand_rows:
                        if cr["card_number_norm"] == cn_norm and cr["series_stripped_key"] == sub_stripped:
                            chosen = cr
                            break
                if chosen is None:
                    for cr in cand_rows:
                        if cr["canonical_subset_key"] == sub_canon or cr["series_stripped_key"] == sub_stripped:
                            chosen = cr
                            break
            if chosen is None:
                sorted_cands = sorted(
                    cand_rows,
                    key=lambda cr: (
                        0 if cr["card_number_norm"] == cn_norm else 1,
                        0 if cr["subset_name"].lower() in ("base", "base set", "") else 1,
                        0 if not cr["print_run"] else 1,
                        len(cr["subset_name"]),
                    ),
                )
                chosen = sorted_cands[0]
            exact_info = {
                "found": True,
                "set_name": chosen["set_name"],
                "card_number": chosen["card_number"],
                "subset": chosen["subset_name"],
                "player": chosen["player"] or "",
                "team": chosen["team"] or "",
                "print_run": chosen["print_run"] or "",
                "attributes": chosen["attributes"] or "",
                "is_auto": bool(chosen["is_auto"]),
                "auto_type": chosen["auto_type"] or "",
                "is_relic": bool(chosen["is_relic"]),
                "relic_type": chosen["relic_type"] or "",
                "is_rookie": bool(chosen["is_rookie"]),
            }
            if chosen["tcdb_cid"]:
                exact_info["tcdb_cid"] = chosen["tcdb_cid"]

    return {
        "subsets": subsets_sorted or ["Base"],
        "matches": matches,
        "exact": exact_info,
    }


def query_card_parallels_map_catalog(
    set_name: str,
    card_number: str,
    *,
    set_checklists_dir: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    blocking: bool = True,
) -> list[dict[str, Any]]:
    return query_checklist_rows_for_card_catalog(
        set_name,
        card_number=card_number,
        set_checklists_dir=set_checklists_dir,
        db_path=db_path,
        blocking=blocking,
    )
