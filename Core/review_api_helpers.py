from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from urllib.parse import quote as _url_quote

from Core.config import (
    REFERENCE_TEMPLATES_DIR,
    atomic_write_bytes,
    build_card_image_filenames,
    canonical_set_key,
    canonical_subset_key,
    format_print_run,
    interprocess_file_lock,
    norm,
    normalize_numeric_tcdb_cid,
    parse_unified_card_filename,
    sanitize_filename_part,
)
from Core.database import (
    _is_card_image_file,
    assign_missing_skus,
    lookup_card_details,
    normalize_set_name,
    resolve_manual_override_subset,
    resolve_template_reference_paths,
)
from Core.scope_filters import decompose_checklist_subset_and_parallel

HYDRATE_META_KEYS: tuple[str, ...] = (
    "is_fb_swapped",
    "preview_f_path",
    "preview_b_path",
    "id_vis_sim",
    "parallel_conf",
    "created_at",
    "queue_order",
    "pending_rename",
    "front_rotation_cw",
    "back_rotation_cw",
    "fast_id_only",
    "deferred_front_file",
    "deferred_back_file",
    "manual_override",
    "explicit_print_run_cleared",
    "stack_id",
    "stack_role",
    "stack_seq",
    "stack_count",
    "excluded_identities",
    "unknown_card",
    "priority_lane",
)

META_ONLY_UPDATE_KEYS: frozenset[str] = frozenset({
    "swapFb", "swap_fb", "isFbSwapped", "is_fb_swapped",
    "preview_f_path", "preview_b_path", "id_vis_sim", "parallel_conf",
    "created_at", "queue_order", "pending_rename", "fast_id_only",
    "front_rotation_cw", "back_rotation_cw", "frontRotationCw", "backRotationCw",
    "deferred_front_file", "deferred_back_file", "raw_front_path", "raw_back_path",
    "_BatchName",
})

PRICE_OR_GRADE_FIELDS: frozenset[str] = frozenset({
    "Raw_Price", "Min_Sale_Price", "Rec_Sale_Price",
    "PSA_9_Price", "BGS_9_5_Price", "PSA_10_Price",
    "Est_Grade", "Est_PSA", "Est_BGS",
    "Est_Graded_PSA", "Est_Graded_BGS",
    "Centering_LR", "Centering_TB",
    "Sub_Centering", "Sub_Corners", "Sub_Edges", "Sub_Surface",
    "Is_Graded", "Graded_Company", "Graded_Grade",
    "Pricing_Source", "Valuation_Source",
})

_IDENTITY_FIELDS: frozenset[str] = frozenset({
    "Set", "Card_Number", "Card Number", "Player", "Subset_Parallel", "Subset", "Parallel",
    "Manual_Override", "Team", "Print_Run", "Print Run", "Attributes",
})

_MANIFEST_COLUMN_ALIASES: dict[str, str] = {
    "Subset": "Subset_Parallel",
    "Parallel": "Subset_Parallel",
    "Card Number": "Card_Number",
    "Print Run": "Print_Run",
    "print_run": "Print_Run",
    "printRun": "Print_Run",
}


def _is_explicit_print_run_clear(raw_val: Any) -> bool:
    """Returns True when the user explicitly cleared `Print_Run` (`""`, `"# /"`, `"/"`, `None`, etc.)."""
    if raw_val is None:
        return True
    s = str(raw_val).strip()
    if not s:
        return True
    if re.match(r"^[#\s/\\\-]+$", s) or s.lower() in ("none", "null", "n/a", "unnumbered"):
        return True
    return format_print_run(s) == ""


def _is_boolean_override_flag(raw_val: Any) -> bool:
    if isinstance(raw_val, bool):
        return True
    s = str(raw_val or "").strip().lower()
    return s in ("true", "false", "1", "0", "yes", "no", "on", "off")


_MANIFEST_MEM_CACHE_LOCK = threading.Lock()
_MANIFEST_MEM_CACHE: dict[str, tuple[int, int, list[str], list[dict[str, str]]]] = {}
_ITEMS_META_MEM_CACHE: dict[str, tuple[int, int, dict[str, dict]]] = {}


def load_batch_items_metadata(b_dir: Path) -> dict[str, dict]:
    """Load `batch_items_metadata.json` as a normalized `{sku: dict}` mapping with mtime+size RAM cache."""
    meta_path = b_dir / "batch_items_metadata.json"
    try:
        st = meta_path.stat()
    except OSError:
        return {}
    key = str(meta_path)
    with _MANIFEST_MEM_CACHE_LOCK:
        cached = _ITEMS_META_MEM_CACHE.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return {k: dict(v) for k, v in cached[2].items()}
    try:
        raw_meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
        if isinstance(raw_meta, dict):
            parsed = {str(k).strip(): dict(v) for k, v in raw_meta.items() if isinstance(v, dict)}
            with _MANIFEST_MEM_CACHE_LOCK:
                if len(_ITEMS_META_MEM_CACHE) > 64:
                    _ITEMS_META_MEM_CACHE.clear()
                _ITEMS_META_MEM_CACHE[key] = (st.st_mtime_ns, st.st_size, {k: dict(v) for k, v in parsed.items()})
            return parsed
    except Exception:
        pass
    return {}


def _fast_locked_write_bytes(target: Path, data: bytes) -> None:
    """
    Fastest locked file writer on Windows NTFS (<0.5ms): writes in-place under `_get_batch_lock`
    when `target` already exists (avoiding Windows Defender `MoveFileExW` / `.tmp` scan latency),
    falling back to atomic temp-file + `os.replace` when creating or on lock contention.
    """
    with _get_batch_lock(target.parent):
        if target.exists():
            try:
                with open(target, "r+b") as fh:
                    fh.seek(0)
                    fh.write(data)
                    fh.truncate()
                return
            except (PermissionError, OSError):
                pass
        _fast_atomic_write_bytes(target, data)


def _fast_atomic_write_bytes(target: Path, data: bytes) -> None:
    """Fast single-write + `os.replace` atomic writer for already-existing batch directories."""
    tmp_p = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    replaced = False
    try:
        with open(tmp_p, "wb") as fh:
            fh.write(data)
        os.replace(tmp_p, target)
        replaced = True
    except (PermissionError, OSError):
        atomic_write_bytes(target, lambda p: p.write_bytes(data))
    finally:
        if not replaced:
            try:
                tmp_p.unlink()
            except OSError:
                pass


def save_batch_items_metadata(b_dir: Path, items_meta: dict[str, dict]) -> None:
    """Write `batch_items_metadata.json` under per-batch lock and refresh RAM cache."""
    meta_path = b_dir / "batch_items_metadata.json"
    payload_bytes = json.dumps(items_meta, separators=(",", ":"), default=str).encode("utf-8")
    _fast_locked_write_bytes(meta_path, payload_bytes)
    try:
        st = meta_path.stat()
        with _MANIFEST_MEM_CACHE_LOCK:
            _ITEMS_META_MEM_CACHE[str(meta_path)] = (
                st.st_mtime_ns,
                st.st_size,
                {str(k): dict(v) for k, v in items_meta.items() if isinstance(v, dict)},
            )
    except OSError:
        pass


def read_manifest_csv_rows(man_p: Path) -> tuple[list[str], list[dict[str, str]]]:
    """Fast stdlib CSV reader for `Batch_Inventory_Manifest.csv` with mtime+size RAM cache."""
    key = str(man_p)
    try:
        st = man_p.stat()
    except OSError:
        st = None
    if st is not None:
        with _MANIFEST_MEM_CACHE_LOCK:
            cached = _MANIFEST_MEM_CACHE.get(key)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                return list(cached[2]), [dict(r) for r in cached[3]]
    with open(man_p, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        fieldnames = list(reader.fieldnames or [])
        rows = [{k: ("" if v is None else str(v)) for k, v in r.items() if k is not None} for r in reader]
    if st is not None:
        with _MANIFEST_MEM_CACHE_LOCK:
            if len(_MANIFEST_MEM_CACHE) > 64:
                _MANIFEST_MEM_CACHE.clear()
            _MANIFEST_MEM_CACHE[key] = (st.st_mtime_ns, st.st_size, list(fieldnames), [dict(r) for r in rows])
    return fieldnames, rows


_BATCH_WRITE_LOCKS_GUARD = threading.Lock()
_BATCH_WRITE_LOCKS: dict[str, threading.RLock] = {}
_CHK_FAST_INDEX_LOCK = threading.Lock()
_CHK_FAST_INDEX_CACHE: dict[tuple[str, int, int], dict[str, list[dict[str, str]]]] = {}


def _fast_lookup_card_details(
    set_chk_df: Any,
    set_name: str,
    card_number: str,
    subset_name: Optional[str] = None,
    player_hint: Optional[str] = None,
) -> dict[str, Any]:
    """O(1) cached dictionary lookup equivalent to `Core.database.lookup_card_details` for <10ms saves."""
    clean_cnum = str(card_number or "").strip().lstrip("#")
    default_out = {
        "card_number": clean_cnum,
        "player": player_hint.strip() if player_hint and player_hint.strip() else "Unknown Player",
        "team": "",
        "print_run": "",
        "attributes": "",
        "available_subsets": ["Base"],
    }
    clean_set = normalize_set_name(set_name)
    if set_chk_df is None or getattr(set_chk_df, "empty", True) or not clean_set or not clean_cnum:
        return default_out

    first_sig = ""
    try:
        r0 = set_chk_df.iloc[0]
        first_sig = f"{r0.get('Card Number','')}|{r0.get('Player','')}|{r0.get('Subset','')}"
    except Exception:
        first_sig = ""
    cache_key = (clean_set, int(len(set_chk_df)), first_sig)
    with _CHK_FAST_INDEX_LOCK:
        idx_map = _CHK_FAST_INDEX_CACHE.get(cache_key)
    if idx_map is None:
        built: dict[str, list[dict[str, str]]] = {}
        has_par_col = "Parallel" in set_chk_df.columns
        known_roots = _collect_known_insert_roots(set_chk_df) if has_par_col else set()
        sets_c = set_chk_df["Set"].tolist() if "Set" in set_chk_df.columns else []
        cns_c = set_chk_df["Card Number"].tolist() if "Card Number" in set_chk_df.columns else []
        subs_c = set_chk_df["Subset"].tolist() if "Subset" in set_chk_df.columns else []
        pars_c = set_chk_df["Parallel"].tolist() if has_par_col else [""] * len(sets_c)
        plrs_c = set_chk_df["Player"].tolist() if "Player" in set_chk_df.columns else []
        tms_c = set_chk_df["Team"].tolist() if "Team" in set_chk_df.columns else []
        prs_c = set_chk_df["Print Run"].tolist() if "Print Run" in set_chk_df.columns else []
        attrs_c = set_chk_df["Attributes"].tolist() if "Attributes" in set_chk_df.columns else []
        for s_v, cn_v, sub_v, par_v, p_v, t_v, pr_v, a_v in zip(
            sets_c, cns_c, subs_c, pars_c, plrs_c, tms_c, prs_c, attrs_c
        ):
            if str(s_v or "").strip() != clean_set and normalize_set_name(s_v) != clean_set:
                continue
            cn_s = str(cn_v or "").strip().lstrip("#")
            sub_s = str(sub_v or "Base").strip() or "Base"
            par_s = str(par_v or "").strip() if has_par_col else ""
            if par_s:
                r_sub, _, is_b = decompose_checklist_subset_and_parallel(sub_s, par_s, known_insert_roots=known_roots)
                eff_sub = _effective_subset_name(sub_s, par_s, r_sub, is_b)
            else:
                eff_sub = sub_s
            row_d = {
                "card_number": cn_s,
                "subset": eff_sub,
                "raw_subset": sub_s,
                "player": str(p_v or "").strip(),
                "team": str(t_v or "").strip(),
                "print_run": format_print_run(pr_v or ""),
                "attributes": str(a_v or "").strip(),
            }
            built.setdefault(cn_s.lower(), []).append(row_d)
            nk = norm(cn_s)
            if nk and nk != cn_s.lower():
                built.setdefault(nk, []).append(row_d)
        with _CHK_FAST_INDEX_LOCK:
            if len(_CHK_FAST_INDEX_CACHE) > 32:
                _CHK_FAST_INDEX_CACHE.clear()
            _CHK_FAST_INDEX_CACHE[cache_key] = built
        idx_map = built

    hits = idx_map.get(clean_cnum.lower()) or idx_map.get(norm(clean_cnum)) or []
    if not hits:
        return default_out

    if player_hint and player_hint.strip() and player_hint.strip() != "Unknown Player":
        ph_norm = norm(player_hint)
        p_hits = [h for h in hits if norm(h["player"]) == ph_norm]
        if p_hits:
            hits = p_hits

    avail_subs: list[str] = []
    seen_subs: set[str] = set()
    for h in hits:
        sub_s = h["subset"]
        if sub_s not in seen_subs:
            seen_subs.add(sub_s)
            avail_subs.append(sub_s)
    if not avail_subs:
        avail_subs = ["Base"]

    chosen = hits[0]
    if subset_name:
        sub_low = str(subset_name).strip().lower()
        sub_match = next((h for h in hits if h["subset"].lower() == sub_low), None)
        if sub_match is None:
            target_canon = canonical_subset_key(subset_name, clean_set)
            sub_match = next(
                (h for h in hits if canonical_subset_key(h["subset"], clean_set) == target_canon),
                None,
            )
        if sub_match is not None:
            chosen = sub_match

    return {
        "card_number": chosen["card_number"] or clean_cnum,
        "player": chosen["player"] or (player_hint.strip() if player_hint else "Unknown Player"),
        "team": chosen["team"],
        "print_run": chosen["print_run"],
        "attributes": chosen["attributes"],
        "available_subsets": avail_subs,
    }


def _get_batch_lock(b_dir: Path) -> threading.RLock:
    key = str(b_dir.resolve())
    with _BATCH_WRITE_LOCKS_GUARD:
        lk = _BATCH_WRITE_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _BATCH_WRITE_LOCKS[key] = lk
        return lk


def write_manifest_csv_rows(man_p: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    """Fast locked CSV writer for `Batch_Inventory_Manifest.csv` with RAM cache refresh."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    data = buf.getvalue().encode("utf-8-sig")
    _fast_locked_write_bytes(man_p, data)
    try:
        st = man_p.stat()
        with _MANIFEST_MEM_CACHE_LOCK:
            _MANIFEST_MEM_CACHE[str(man_p)] = (
                st.st_mtime_ns,
                st.st_size,
                list(fieldnames),
                [{k: ("" if v is None else str(v)) for k, v in r.items() if k in fieldnames} for r in rows],
            )
    except OSError:
        pass


def hydrate_card_dict(row: dict[str, Any], b_name: str, m_entry: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Attach `_BatchName` and hydrated `batch_items_metadata.json` keys onto a manifest card dict."""
    out = {**row, "_BatchName": b_name}
    if isinstance(m_entry, dict):
        for hk in HYDRATE_META_KEYS:
            if hk in m_entry and m_entry[hk] is not None:
                out[hk] = m_entry[hk]
    return out


def _extract_img_ext(filename_or_path: str, default: str = ".jpg") -> str:
    suf = Path(str(filename_or_path or "").strip()).suffix.lower()
    return suf if suf in (".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp") else default


def _parse_bool_flag(val: Any) -> bool:
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes", "on")
    return bool(val)


def _apply_swap_and_rot_to_meta(
    m_entry: dict[str, Any],
    u_raw: dict[str, Any],
    b_dir: Path,
    prev_f_fn: str,
    prev_b_fn: str,
) -> bool:
    """Apply F/B swap and rotation flags in `u_raw` onto `m_entry`. Returns True if swapped."""
    prev_swapped = bool(m_entry.get("is_fb_swapped", False))
    req_swap_toggle = bool(u_raw.get("swapFb") or u_raw.get("swap_fb"))
    has_explicit_swap_bool = ("is_fb_swapped" in u_raw) or ("isFbSwapped" in u_raw)
    if req_swap_toggle:
        new_swapped = not prev_swapped
    elif has_explicit_swap_bool:
        raw_sw = u_raw.get("is_fb_swapped") if "is_fb_swapped" in u_raw else u_raw.get("isFbSwapped")
        new_swapped = _parse_bool_flag(raw_sw)
    else:
        new_swapped = prev_swapped

    did_swap = (new_swapped != prev_swapped) or req_swap_toggle
    if did_swap:
        if not m_entry.get("raw_front_path") and prev_f_fn and (b_dir / prev_f_fn).is_file():
            m_entry["raw_front_path"] = str(b_dir / prev_f_fn)
        if not m_entry.get("raw_back_path") and prev_b_fn and (b_dir / prev_b_fn).is_file():
            m_entry["raw_back_path"] = str(b_dir / prev_b_fn)
        m_entry["raw_front_path"], m_entry["raw_back_path"] = (
            str(m_entry.get("raw_back_path") or ""),
            str(m_entry.get("raw_front_path") or ""),
        )
        m_entry["preview_f_path"], m_entry["preview_b_path"] = (
            str(m_entry.get("preview_b_path") or ""),
            str(m_entry.get("preview_f_path") or ""),
        )
        m_entry["deferred_front_file"], m_entry["deferred_back_file"] = (
            str(m_entry.get("deferred_back_file") or prev_b_fn or ""),
            str(m_entry.get("deferred_front_file") or prev_f_fn or ""),
        )
        m_entry["front_rotation_cw"], m_entry["back_rotation_cw"] = (
            int(m_entry.get("back_rotation_cw") or 0) % 360,
            int(m_entry.get("front_rotation_cw") or 0) % 360,
        )
        m_entry["is_fb_swapped"] = bool(new_swapped)
        m_entry["fb_swap_reason"] = str(m_entry.get("fb_swap_reason") or "guided_review_swap")

    if "front_rotation_cw" in u_raw or "frontRotationCw" in u_raw:
        r_f = u_raw.get("front_rotation_cw") if "front_rotation_cw" in u_raw else u_raw.get("frontRotationCw")
        m_entry["front_rotation_cw"] = int(r_f or 0) % 360
    if "back_rotation_cw" in u_raw or "backRotationCw" in u_raw:
        r_b = u_raw.get("back_rotation_cw") if "back_rotation_cw" in u_raw else u_raw.get("backRotationCw")
        m_entry["back_rotation_cw"] = int(r_b or 0) % 360
    return did_swap


def fast_confirm_batch_cards(
    b_dir: Path,
    b_name: str,
    updates_list: list[dict[str, Any]],
) -> dict[str, Any]:
    """
    Fast (<10ms) metadata-only Confirm Correct path:
    marks `Needs_Review = False`, appends `+UserConfirmed` to `OCR_Signals`,
    updates `batch_items_metadata.json` (`pending_rename=True`, deferred filenames),
    and skips physical renames & ROI recomputation.
    """
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    fieldnames, rows = read_manifest_csv_rows(man_p)
    items_meta = load_batch_items_metadata(b_dir)

    target_skus_set = {str(u.get("SKU") or "").strip() for u in updates_list if isinstance(u, dict) and str(u.get("SKU") or "").strip()}
    for col_req in ("Needs_Review", "OCR_Signals"):
        if col_req not in fieldnames:
            fieldnames.append(col_req)

    confirmed_count = 0
    for row in rows:
        r_sku = str(row.get("SKU") or "").strip()
        if r_sku not in target_skus_set:
            continue
        confirmed_count += 1
        row["Needs_Review"] = "False"
        sig_now = str(row.get("OCR_Signals") or "").strip()
        if "UserConfirmed" not in sig_now:
            row["OCR_Signals"] = f"{sig_now}+UserConfirmed".strip("+")

        m_e = items_meta.setdefault(r_sku, {"sku": r_sku, "batch_name": b_name})
        m_e["sku"] = r_sku
        m_e["batch_name"] = b_name
        if not m_e.get("deferred_front_file"):
            m_e["deferred_front_file"] = str(row.get("Front_File") or "").strip()
        if not m_e.get("deferred_back_file"):
            m_e["deferred_back_file"] = str(row.get("Back_File") or "").strip()
        m_e["pending_rename"] = True

    write_manifest_csv_rows(man_p, fieldnames, rows)
    try:
        save_batch_items_metadata(b_dir, items_meta)
    except Exception:
        pass

    out_cards = [hydrate_card_dict(r, b_name, items_meta.get(str(r.get("SKU") or "").strip())) for r in rows]
    return {
        "success": True,
        "ok": True,
        "confirmedOnly": True,
        "deferred": True,
        "confirmedCount": confirmed_count or len(target_skus_set),
        "overridesApplied": 0,
        "renamedCount": 0,
        "cards": out_cards,
    }


def fast_deferred_batch_update(
    b_dir: Path,
    b_name: str,
    updates_list: list[dict[str, Any]],
    get_checklist_df_fn: Callable[[str], Any],
    recalc_roi_fn: Optional[Callable[[Any], Any]] = None,
) -> dict[str, Any]:
    """
    Fast (<10ms) metadata-only Guided Review update when `defer_renames=True`.
    Updates manifest metadata (`Set`, `Subset_Parallel`, `Card_Number`, `Player`, `Team`,
    `Print_Run`, `Attributes`, `Front_File`, `Back_File`, `Corners_File`, `Needs_Review`,
    `OCR_Signals`) and `batch_items_metadata.json` (`pending_rename=True`,
    `deferred_front_file`, `deferred_back_file`, swap/rotation flags) without touching
    physical disk files or running heavy multi-grader ROI unless price/grade changed.
    """
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    fieldnames, rows = read_manifest_csv_rows(man_p)
    items_meta = load_batch_items_metadata(b_dir)

    if rows and any(not str(r.get("SKU") or "").strip() for r in rows):
        import pandas as pd

        tmp_df = assign_missing_skus(pd.DataFrame(rows, dtype=str))
        rows = tmp_df.fillna("").to_dict(orient="records")
        for col in tmp_df.columns:
            if col not in fieldnames:
                fieldnames.append(col)

    row_by_sku: dict[str, dict[str, str]] = {}
    for r in rows:
        s_k = str(r.get("SKU") or "").strip()
        if s_k:
            row_by_sku[s_k] = r

    target_skus_set: set[str] = set()
    swapped_skus: set[str] = set()
    price_or_grade_changed = False
    override_applied_count = 0
    renamed_count = 0

    override_cols = [c for c in fieldnames if "override" in c.lower()]
    if "Manual_Override" not in fieldnames:
        fieldnames.append("Manual_Override")
        override_cols.append("Manual_Override")

    set_chk_cache: dict[str, Any] = {}

    for u_raw in updates_list:
        if not isinstance(u_raw, dict):
            continue
        u_sku = str(u_raw.get("SKU") or "").strip()
        if not u_sku:
            continue
        row = row_by_sku.get(u_sku)
        if row is None:
            continue
        target_skus_set.add(u_sku)

        old_f = str(row.get("Front_File") or "").strip()
        old_b = str(row.get("Back_File") or "").strip()
        old_c = str(row.get("Corners_File") or "").strip()

        m_entry = items_meta.setdefault(u_sku, {"sku": u_sku, "batch_name": b_name})
        m_entry["sku"] = u_sku
        m_entry["batch_name"] = b_name
        if _apply_swap_and_rot_to_meta(m_entry, u_raw, b_dir, old_f, old_b):
            swapped_skus.add(u_sku)

        # Detect whether any price/grade field actually changed
        for pg_k in PRICE_OR_GRADE_FIELDS:
            if pg_k in u_raw:
                new_val = "" if u_raw[pg_k] is None else str(u_raw[pg_k]).strip()
                old_val = str(row.get(pg_k) or "").strip()
                if new_val != old_val:
                    price_or_grade_changed = True
                    break

        # Normalize incoming alias column keys (`Subset`/`Parallel` -> `Subset_Parallel`, etc.)
        explicit_pr_in_payload = any(
            pk in u_raw for pk in ("Print_Run", "Print Run", "print_run", "printRun")
        )
        raw_pr_payload: Any = None
        if explicit_pr_in_payload:
            for pk in ("Print_Run", "Print Run", "print_run", "printRun"):
                if pk in u_raw:
                    raw_pr_payload = u_raw[pk]
                    break
        explicit_pr_cleared = explicit_pr_in_payload and _is_explicit_print_run_clear(raw_pr_payload)

        prev_sub_before = str(row.get("Subset_Parallel", row.get("Subset", "Base")) or "Base").strip() or "Base"
        prev_manual_bool = _parse_bool_flag(row.get("Manual_Override")) or bool(m_entry.get("manual_override"))
        explicit_manual_in_payload = "Manual_Override" in u_raw
        explicit_manual_bool = _parse_bool_flag(u_raw.get("Manual_Override")) if explicit_manual_in_payload else False

        normalized_u: dict[str, Any] = {}
        for k, v in u_raw.items():
            if k in META_ONLY_UPDATE_KEYS:
                continue
            canon_k = _MANIFEST_COLUMN_ALIASES.get(k)
            if canon_k and k not in fieldnames:
                # Explicit canonical key wins if both canonical & alias were sent (unless canonical was blank while alias was not, except explicit PR clear!)
                if canon_k == "Print_Run" and explicit_pr_in_payload:
                    normalized_u["Print_Run"] = "" if explicit_pr_cleared else format_print_run(raw_pr_payload)
                    continue
                if canon_k in u_raw and str(u_raw.get(canon_k) or "").strip():
                    continue
                normalized_u[canon_k] = v
            else:
                normalized_u[k] = v

        if explicit_pr_in_payload:
            normalized_u["Print_Run"] = "" if explicit_pr_cleared else format_print_run(raw_pr_payload)

        # Apply incoming non-meta column values
        has_identity_update = bool(explicit_pr_in_payload)
        user_edited_card = bool(explicit_pr_in_payload or explicit_manual_bool)
        for k, v in normalized_u.items():
            if k not in fieldnames:
                fieldnames.append(k)
            val_s = "" if v is None else str(v)
            if k == "Print_Run" and explicit_pr_cleared:
                val_s = ""
            if k in _IDENTITY_FIELDS and k != "Manual_Override":
                user_edited_card = True
                if val_s != str(row.get(k) or ""):
                    has_identity_update = True
            row[k] = val_s

        # Determine legacy text manual override (ignoring boolean True/False flags!)
        manual_val = ""
        for oc in override_cols:
            ov = str(row.get(oc) or "").strip()
            if ov and not _is_boolean_override_flag(ov):
                manual_val = ov
                has_identity_update = True
                user_edited_card = True
                break

        set_name = normalize_set_name(row.get("Set", ""))
        row["Set"] = set_name
        cnum_raw = str(row.get("Card_Number", row.get("Card Number", "")) or "").strip().lstrip("#")
        player_name = str(row.get("Player") or "").strip()
        current_sub = str(row.get("Subset_Parallel", row.get("Subset", "Base")) or "Base").strip() or "Base"
        subset_changed_in_save = canonical_subset_key(current_sub, set_name) != canonical_subset_key(prev_sub_before, set_name)

        if has_identity_update or manual_val:
            if set_name not in set_chk_cache:
                set_chk_cache[set_name] = get_checklist_df_fn(set_name) if set_name else get_checklist_df_fn("")
            set_chk_slice = set_chk_cache[set_name]
            details = _fast_lookup_card_details(set_chk_slice, set_name, cnum_raw, current_sub, player_hint=player_name)
            valid_subsets = details["available_subsets"]

            if manual_val:
                final_sub, _ = resolve_manual_override_subset(manual_val, valid_subsets, set_name)
                override_applied_count += 1
            else:
                final_sub, _ = resolve_manual_override_subset(current_sub, valid_subsets, set_name)

            if final_sub == current_sub:
                final_details = details
            else:
                final_details = _fast_lookup_card_details(set_chk_slice, set_name, cnum_raw, final_sub, player_hint=player_name)
                subset_changed_in_save = True

            cnum_final = final_details["card_number"] or cnum_raw
            if final_details["player"] and final_details["player"] != "Unknown Player":
                player_final = final_details["player"]
            else:
                player_final = player_name or "Unknown Player"

            team_final = final_details["team"] or str(row.get("Team") or "").strip()

            # Explicit `Print_Run` clear (`""` or `"# /"`) ALWAYS wins — NEVER re-hydrate from Master_Checklist.csv!
            if explicit_pr_cleared:
                pr_final = ""
                m_entry["explicit_print_run_cleared"] = True
            elif explicit_pr_in_payload:
                pr_final = "" if canonical_subset_key(final_sub, set_name) == "BASE" else format_print_run(raw_pr_payload)
                m_entry["explicit_print_run_cleared"] = (pr_final == "")
            elif canonical_subset_key(final_sub, set_name) == "BASE":
                pr_final = ""
                m_entry["explicit_print_run_cleared"] = False
            elif bool(m_entry.get("explicit_print_run_cleared")) and not subset_changed_in_save:
                pr_final = ""
            elif final_details["print_run"]:
                pr_final = format_print_run(final_details["print_run"])
                m_entry["explicit_print_run_cleared"] = False
            elif subset_changed_in_save or any(vs.lower() == final_sub.lower() for vs in valid_subsets):
                pr_final = ""
            else:
                pr_final = format_print_run(row.get("Print_Run") or "")

            attr_final = final_details.get("attributes") or str(row.get("Attributes") or "").strip()

            row["Subset_Parallel"] = final_sub
            if "Subset" in fieldnames:
                row["Subset"] = final_sub
            if "Parallel" in fieldnames:
                row["Parallel"] = final_sub
            row["Card_Number"] = f"#{cnum_final}" if cnum_final else ""
            row["Player"] = player_final
            row["Team"] = team_final
            row["Print_Run"] = pr_final
            if "Print Run" in fieldnames:
                row["Print Run"] = pr_final
            row["Attributes"] = attr_final

            for oc in override_cols:
                if oc != "Manual_Override":
                    row[oc] = ""

            f_ext = _extract_img_ext(old_f or str(m_entry.get("raw_front_path") or ""), ".jpg")
            b_ext = _extract_img_ext(old_b or str(m_entry.get("raw_back_path") or "") or old_f, f_ext)
            new_f, new_b, new_c = build_card_image_filenames(
                set_name, final_sub, cnum_final, player_final, u_sku, ext=f_ext
            )
            if b_ext != f_ext:
                _, new_b, _ = build_card_image_filenames(
                    set_name, final_sub, cnum_final, player_final, u_sku, ext=b_ext
                )

            row["Front_File"] = new_f
            row["Back_File"] = new_b
            row["Corners_File"] = new_c
            if (old_f, old_b, old_c) != (new_f, new_b, new_c):
                renamed_count += 1

        if user_edited_card or prev_manual_bool:
            if explicit_manual_in_payload and _is_boolean_override_flag(u_raw.get("Manual_Override")) and not explicit_manual_bool and not has_identity_update:
                row["Manual_Override"] = ""
                m_entry["manual_override"] = False
            else:
                row["Manual_Override"] = "True"
                m_entry["manual_override"] = True

        if str(row.get("Needs_Review") or "").strip().lower() == "false":
            sig_now = str(row.get("OCR_Signals") or "").strip()
            if "UserConfirmed" not in sig_now:
                row["OCR_Signals"] = f"{sig_now}+UserConfirmed".strip("+")

        m_entry["deferred_front_file"] = str(row.get("Front_File") or "").strip()
        m_entry["deferred_back_file"] = str(row.get("Back_File") or "").strip()
        m_entry["pending_rename"] = True

    if price_or_grade_changed and target_skus_set and recalc_roi_fn is not None:
        import pandas as pd

        full_df = pd.DataFrame(rows, dtype=str)
        mod_mask = full_df["SKU"].astype(str).isin(target_skus_set)
        if mod_mask.any():
            sub_roi = recalc_roi_fn(full_df.loc[mod_mask].copy())
            for col_r in sub_roi.columns:
                if col_r not in full_df.columns:
                    full_df[col_r] = ""
                    fieldnames.append(col_r)
                full_df.loc[mod_mask, col_r] = sub_roi[col_r]
            rows = full_df.fillna("").to_dict(orient="records")

    write_manifest_csv_rows(man_p, fieldnames, rows)
    try:
        save_batch_items_metadata(b_dir, items_meta)
    except Exception:
        pass

    if target_skus_set:
        try:
            from Core.global_scan_queue import sync_user_card_edits_to_queue

            updated_map = {str(r.get("SKU") or "").strip(): r for r in rows if str(r.get("SKU") or "").strip() in target_skus_set}
            meta_map = {sku_k: items_meta.get(sku_k, {}) for sku_k in target_skus_set}
            sync_user_card_edits_to_queue(b_name, updated_map, meta_map)
        except Exception:
            pass

    out_cards = [hydrate_card_dict(r, b_name, items_meta.get(str(r.get("SKU") or "").strip())) for r in rows]
    return {
        "success": True,
        "ok": True,
        "deferred": True,
        "roiRecalculated": bool(price_or_grade_changed),
        "overridesApplied": override_applied_count,
        "renamedCount": renamed_count,
        "cards": out_cards,
    }


def update_batch_card(
    b_dir: Path,
    b_name: str,
    card_or_updates: dict[str, Any] | list[dict[str, Any]],
    get_checklist_df_fn: Optional[Callable[[str], Any]] = None,
    recalc_roi_fn: Optional[Callable[[Any], Any]] = None,
) -> dict[str, Any]:
    """
    Canonical helper for updating one or more cards in `Batch_Inventory_Manifest.csv`,
    honoring explicit `Print_Run == ""` / `"# /"` clears and persisting `Manual_Override = True`.
    """
    updates_list = [card_or_updates] if isinstance(card_or_updates, dict) else list(card_or_updates or [])
    if get_checklist_df_fn is None:
        import Core.config as _cfg_upd
        import pandas as pd

        def _default_get_chk(s_nm: str) -> Any:
            chk_p = Path(_cfg_upd.get_live_base_dir()) / "Data" / "Master_Checklist.csv"
            if not chk_p.is_file() and getattr(_cfg_upd, "CHECKLIST_PATH", None):
                chk_p = Path(_cfg_upd.CHECKLIST_PATH)
            if not chk_p.is_file():
                return pd.DataFrame()
            df_c = pd.read_csv(chk_p, dtype=str, keep_default_na=False)
            if s_nm and "Set" in df_c.columns:
                return df_c[df_c["Set"].map(normalize_set_name) == normalize_set_name(s_nm)]
            return df_c

        get_checklist_df_fn = _default_get_chk
    return fast_deferred_batch_update(
        Path(b_dir),
        str(b_name),
        updates_list,
        get_checklist_df_fn=get_checklist_df_fn,
        recalc_roi_fn=recalc_roi_fn,
    )


def extract_sku_and_side_from_filename(filename: str) -> tuple[str, str]:
    """Extract `(sku, side)` from canonical `_[SKU]_F.jpg` or legacy `SKU_F.jpg` filenames."""
    fname = Path(str(filename or "")).name
    m_uni = re.search(r"_\[(\d+)\]_([FB])\.[a-z0-9]+$", fname, re.IGNORECASE)
    if m_uni:
        return m_uni.group(1), m_uni.group(2).upper()
    m_leg = re.search(r"(?:^|_)(\d{5,9})_([FB])\.[a-z0-9]+$", fname, re.IGNORECASE)
    if m_leg:
        return m_leg.group(1), m_leg.group(2).upper()
    return "", ""


def _resolve_sku_and_side_in_batch(
    b_dir: Path,
    file_name: str,
    sku_hint: str = "",
    side_hint: str = "",
    items_meta: Optional[dict[str, dict]] = None,
) -> tuple[str, str]:
    sku = str(sku_hint or "").strip()
    side = str(side_hint or "").strip().upper()
    if side not in ("F", "B"):
        side = ""

    if not sku or not side:
        ex_sku, ex_side = extract_sku_and_side_from_filename(file_name)
        if not sku and ex_sku:
            sku = ex_sku
        if not side and ex_side:
            side = ex_side

    fname = Path(str(file_name or "")).name
    clean_rel = str(file_name or "").replace("\\", "/").lstrip("/")

    if (not sku or not side) and items_meta:
        for m_k, m_v in items_meta.items():
            if not isinstance(m_v, dict):
                continue
            cand_sku = str(m_v.get("sku") or m_k).strip()
            if sku and cand_sku != sku:
                continue
            p_f = str(m_v.get("preview_f_path") or "").replace("\\", "/").lstrip("/")
            p_b = str(m_v.get("preview_b_path") or "").replace("\\", "/").lstrip("/")
            if p_f and (clean_rel == p_f or fname == Path(p_f).name):
                return cand_sku, "F"
            if p_b and (clean_rel == p_b or fname == Path(p_b).name):
                return cand_sku, "B"

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if (not sku or not side) and man_p.is_file():
        try:
            _, rows = read_manifest_csv_rows(man_p)
            for r in rows:
                r_sku = str(r.get("SKU") or "").strip()
                if sku and r_sku != sku:
                    continue
                if fname and Path(str(r.get("Front_File") or "")).name == fname:
                    return r_sku, "F"
                if fname and Path(str(r.get("Back_File") or "")).name == fname:
                    return r_sku, "B"
        except Exception:
            pass

    if (not sku or not side) and items_meta:
        for m_k, m_v in items_meta.items():
            if not isinstance(m_v, dict):
                continue
            cand_sku = str(m_v.get("sku") or m_k).strip()
            if sku and cand_sku != sku:
                continue
            d_f = Path(str(m_v.get("deferred_front_file") or "")).name
            d_b = Path(str(m_v.get("deferred_back_file") or "")).name
            if d_f and fname == d_f:
                return cand_sku, "F"
            if d_b and fname == d_b:
                return cand_sku, "B"

    return sku, side


def _find_preview_file(b_dir: Path, sku: str, side: str, m_entry: Optional[dict[str, Any]]) -> Optional[Path]:
    """Resolve the cached ~800px WebP/image preview inside `b_dir` for `(sku, side)`."""
    if isinstance(m_entry, dict):
        key = "preview_b_path" if side == "B" else "preview_f_path"
        prev_rel = str(m_entry.get(key) or "").strip().replace("\\", "/").lstrip("/")
        if prev_rel:
            cand = (b_dir / prev_rel).resolve()
            if cand.is_relative_to(b_dir.resolve()) and cand.is_file():
                return cand

    is_swapped = bool((m_entry or {}).get("is_fb_swapped", False))
    eff_side = ("B" if side == "F" else "F") if is_swapped else side
    if sku and eff_side in ("F", "B"):
        for ext_c in (".webp", ".jpg", ".jpeg", ".png"):
            cand = b_dir / "_previews" / f"{sku}_{eff_side}{ext_c}"
            if cand.is_file():
                return cand
    return None


def _is_under_any_root(path_obj: Path, allowed_roots: list[Path]) -> bool:
    try:
        resolved = path_obj.resolve()
    except (OSError, ValueError):
        return False
    for root in allowed_roots:
        if root is None:
            continue
        try:
            if resolved.is_relative_to(root.resolve()):
                return True
        except (OSError, ValueError):
            continue
    return False


def rasterize_pdf_page_bytes(pdf_path: Path, page_index: int = 0, dpi: int = 200) -> tuple[bytes, str]:
    """Rasterize a single page of a PDF scan to JPEG bytes on demand using PyMuPDF."""
    try:
        import pymupdf as fitz
    except ImportError:
        import fitz  # type: ignore

    doc = fitz.open(str(pdf_path))
    try:
        if doc.page_count <= 0:
            raise ValueError(f"PDF has no pages: {pdf_path.name}")
        idx = max(0, min(doc.page_count - 1, int(page_index or 0)))
        page = doc.load_page(idx)
        zoom = float(dpi) / 72.0
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        return pix.tobytes("jpeg"), "image/jpeg"
    finally:
        doc.close()


def resolve_batch_card_image(
    batches_dir: Path,
    allowed_raw_roots: list[Path],
    batch_name: str,
    *,
    sku: str = "",
    side: str = "",
    rel_file: str = "",
    full: bool = False,
) -> dict[str, Any]:
    """
    Unified image resolver for both `GET /static/batches/<batch>/<file>` and
    `GET /api/batches/card-image?batch=...&sku=...&side=F|B&full=0|1`.
    Returns `{ status, path?, root_dir?, is_pdf?, pdf_page?, error? }`.
    """
    b_name = str(batch_name or "").strip()
    if not b_name:
        return {"status": 400, "error": "Missing batch name."}
    try:
        b_dir = (batches_dir / b_name).resolve()
        if not b_dir.is_relative_to(batches_dir.resolve()) or not b_dir.is_dir():
            return {"status": 404, "error": f"Batch not found: {b_name}"}
    except (OSError, ValueError):
        return {"status": 400, "error": "Invalid batch path."}

    items_meta = load_batch_items_metadata(b_dir)
    clean_rel = str(rel_file or "").replace("\\", "/").lstrip("/")

    # Explicit `_previews/...` static path
    if clean_rel.startswith("_previews/") and not full:
        cand = (b_dir / clean_rel).resolve()
        if not cand.is_relative_to(b_dir):
            return {"status": 403, "error": "Forbidden path."}
        if cand.is_file():
            return {"status": 200, "path": cand, "root_dir": b_dir}

    eff_sku, eff_side = _resolve_sku_and_side_in_batch(
        b_dir, clean_rel, sku_hint=sku, side_hint=side, items_meta=items_meta
    )
    m_entry = items_meta.get(eff_sku) if eff_sku else None
    is_swapped = bool((m_entry or {}).get("is_fb_swapped", False))

    # Lookup manifest row filenames if needed
    man_front, man_back = "", ""
    if eff_sku:
        man_p = b_dir / "Batch_Inventory_Manifest.csv"
        if man_p.is_file():
            try:
                _, rows = read_manifest_csv_rows(man_p)
                for r in rows:
                    if str(r.get("SKU") or "").strip() == eff_sku:
                        man_front = str(r.get("Front_File") or "").strip()
                        man_back = str(r.get("Back_File") or "").strip()
                        break
            except Exception:
                pass

    # Candidate disk file inside b_dir
    disk_file: Optional[Path] = None
    if clean_rel:
        cand_rel = (b_dir / clean_rel).resolve()
        if not cand_rel.is_relative_to(b_dir):
            return {"status": 403, "error": "Forbidden path."}
        if cand_rel.is_file():
            disk_file = cand_rel
    elif eff_side in ("F", "B"):
        fn_pick = (man_back if is_swapped else man_front) if eff_side == "F" else (man_front if is_swapped else man_back)
        if fn_pick:
            cand_fn = (b_dir / fn_pick).resolve()
            if cand_fn.is_relative_to(b_dir) and cand_fn.is_file():
                disk_file = cand_fn

    raw_key = "raw_back_path" if eff_side == "B" else "raw_front_path"
    raw_str = str((m_entry or {}).get(raw_key) or "").strip()
    raw_path: Optional[Path] = Path(raw_str) if raw_str else None
    raw_valid = raw_path is not None and _is_under_any_root(raw_path, allowed_raw_roots) and raw_path.is_file()

    if raw_path is not None and not _is_under_any_root(raw_path, allowed_raw_roots) and full:
        return {"status": 403, "error": "Raw scan path outside allowed directories."}

    pdf_page_key = "back_pdf_page" if eff_side == "B" else "front_pdf_page"
    pdf_page = int((m_entry or {}).get(pdf_page_key) or (m_entry or {}).get("pdf_page") or 0)

    if not full:
        # Preview-first path (for F/B sides)
        if eff_side in ("F", "B"):
            prev_p = _find_preview_file(b_dir, eff_sku, eff_side, m_entry)
            if prev_p is not None:
                return {"status": 200, "path": prev_p, "root_dir": b_dir}
        if disk_file is not None and not is_swapped:
            return {"status": 200, "path": disk_file, "root_dir": b_dir}
        if raw_valid and raw_path is not None:
            if raw_path.suffix.lower() == ".pdf":
                return {"status": 200, "path": raw_path, "is_pdf": True, "pdf_page": pdf_page}
            return {"status": 200, "path": raw_path, "root_dir": None}
        if disk_file is not None:
            return {"status": 200, "path": disk_file, "root_dir": b_dir}
        return {"status": 404, "error": "Card preview or image not found."}

    # full=True: full-resolution scan path
    if is_swapped and raw_valid and raw_path is not None:
        if raw_path.suffix.lower() == ".pdf":
            return {"status": 200, "path": raw_path, "is_pdf": True, "pdf_page": pdf_page}
        return {"status": 200, "path": raw_path, "root_dir": None}

    if disk_file is not None:
        if disk_file.suffix.lower() == ".pdf":
            return {"status": 200, "path": disk_file, "is_pdf": True, "pdf_page": pdf_page}
        return {"status": 200, "path": disk_file, "root_dir": b_dir}

    if raw_valid and raw_path is not None:
        if raw_path.suffix.lower() == ".pdf":
            return {"status": 200, "path": raw_path, "is_pdf": True, "pdf_page": pdf_page}
        return {"status": 200, "path": raw_path, "root_dir": None}

    # Final fallback to preview if full-res raw is missing
    if eff_side in ("F", "B"):
        prev_p = _find_preview_file(b_dir, eff_sku, eff_side, m_entry)
        if prev_p is not None:
            return {"status": 200, "path": prev_p, "root_dir": b_dir}

    return {"status": 404, "error": "Full-resolution image not found."}


def rotate_batch_card_or_preview(
    batches_dir: Path,
    b_name: str,
    file_name: str,
    degrees: Any,
    *,
    sku_hint: str = "",
    side_hint: str = "",
    rotate_fn: Callable[[Path, Any], dict],
    snapshot_cb: Optional[Callable[[str], bool]] = None,
) -> tuple[int, dict[str, Any]]:
    """
    Rotates a batch card image. For Stage-1 deferred cards (`fast_id_only` or raw outside
    `b_dir` or preview-only), updates `front_rotation_cw`/`back_rotation_cw` in
    `batch_items_metadata.json` and rotates `_previews/<sku>_F.webp` / `_B.webp`.
    Falls back cleanly to rotating the physical batch file on disk when present.
    """
    b_dir = (batches_dir / b_name).resolve()
    if not b_name or not b_dir.is_relative_to(batches_dir.resolve()) or not b_dir.is_dir():
        return 404, {"success": False, "error": f"Batch not found: {b_name}"}

    items_meta = load_batch_items_metadata(b_dir)
    sku, side = _resolve_sku_and_side_in_batch(
        b_dir, file_name, sku_hint=sku_hint, side_hint=side_hint, items_meta=items_meta
    )
    m_entry = items_meta.get(sku) if sku else None

    img_p: Optional[Path] = None
    if file_name:
        cand_p = (b_dir / file_name).resolve()
        if not cand_p.is_relative_to(b_dir):
            return 403, {"success": False, "error": "Invalid file path."}
        if cand_p.is_file():
            img_p = cand_p

    preview_p = _find_preview_file(b_dir, sku, side, m_entry) if (sku and side in ("F", "B")) else None

    # Determine whether the raw source is deferred (Stage-1 / missing batch disk file / preview-only)
    raw_key = "raw_back_path" if side == "B" else "raw_front_path"
    raw_str = str((m_entry or {}).get(raw_key) or "").strip()
    raw_outside_batch = bool(raw_str) and not _is_under_any_root(Path(raw_str), [b_dir])
    is_preview_file = img_p is not None and "_previews" in img_p.parts
    is_deferred = bool((m_entry or {}).get("fast_id_only", False)) or raw_outside_batch or (img_p is None) or is_preview_file

    has_snap = bool(snapshot_cb(sku)) if (snapshot_cb is not None and sku) else False

    def _post_rotate_learn_and_sync_corners(rot_deg: int, total_cw: Optional[int] = None) -> dict[str, Any]:
        info: dict[str, Any] = {"learned_orientation": False, "requeued_stage2": False}
        if not sku or rot_deg == 0:
            return info
        man_p = b_dir / "Batch_Inventory_Manifest.csv"
        card_row: Optional[dict[str, str]] = None
        if man_p.is_file():
            try:
                _, m_rows = read_manifest_csv_rows(man_p)
                for r in m_rows:
                    if str(r.get("SKU") or "").strip().upper() == sku.upper():
                        card_row = r
                        break
            except Exception:
                card_row = None
        if card_row is not None:
            try:
                from Core.vision_grader import learn_orientation_from_manual_rotate

                learn_orientation_from_manual_rotate(
                    str(card_row.get("Set") or ""),
                    str(card_row.get("Subset_Parallel") or card_row.get("Subset") or "Base"),
                    str(card_row.get("Card_Number") or ""),
                    batch_dir=b_dir,
                    side=side or "F",
                    degrees=rot_deg,
                    total_cw=total_cw,
                )
                info["learned_orientation"] = True
            except Exception:
                pass
            s2_stat = str(card_row.get("Stage2_Status") or "").strip().lower()
            c_file = str(card_row.get("Corners_File") or "").strip()
            has_c_file = bool(c_file) and (b_dir / c_file).is_file()
            if s2_stat == "done" or has_c_file:
                try:
                    from Core.global_scan_queue import enqueue_stage2_polish

                    enqueue_stage2_polish(
                        b_name,
                        [sku],
                        source="manual_rotate",
                        out_dir=b_dir,
                        force_requeue=True,
                    )
                    info["requeued_stage2"] = True
                except Exception:
                    pass
        return info

    if is_deferred:
        target_prev = img_p if is_preview_file else preview_p
        if target_prev is None or not target_prev.is_file():
            if img_p is None or not img_p.is_file():
                return 404, {"success": False, "error": f"Image or preview not found: {file_name or sku}"}
            target_prev = img_p

        rot_res = rotate_fn(target_prev, degrees)
        norm_deg = int(rot_res.get("rotatedDegrees", 0)) % 360

        total_cw_val = None
        if sku and side in ("F", "B"):
            m_e = items_meta.setdefault(sku, {"sku": sku, "batch_name": b_name})
            rot_key = "back_rotation_cw" if side == "B" else "front_rotation_cw"
            m_e[rot_key] = (int(m_e.get(rot_key) or 0) + norm_deg) % 360
            total_cw_val = int(m_e[rot_key])
            m_e["pending_rename"] = True
            save_batch_items_metadata(b_dir, items_meta)
            rot_res["front_rotation_cw"] = int(m_e.get("front_rotation_cw") or 0)
            rot_res["back_rotation_cw"] = int(m_e.get("back_rotation_cw") or 0)

        sync_info = _post_rotate_learn_and_sync_corners(norm_deg, total_cw=total_cw_val)
        rot_res.update(sync_info)
        rot_res["ok"] = True
        rot_res["deferred"] = True
        rot_res["sku"] = sku
        rot_res["side"] = side
        rot_res["cacheBust"] = int(time.time() * 1000)
        if has_snap:
            rot_res["has_session_snapshot"] = True
        return 200, rot_res

    # Physical batch file exists on disk (non-deferred)
    if img_p is None or not img_p.is_file():
        return 404, {"success": False, "error": f"Image not found: {file_name}"}

    rot_res = rotate_fn(img_p, degrees)
    norm_deg = int(rot_res.get("rotatedDegrees", 0)) % 360
    if preview_p is not None and preview_p.is_file() and preview_p.resolve() != img_p.resolve():
        try:
            rotate_fn(preview_p, degrees)
        except Exception:
            pass
    sync_info = _post_rotate_learn_and_sync_corners(norm_deg)
    rot_res.update(sync_info)
    rot_res["ok"] = True
    rot_res["deferred"] = False
    rot_res["sku"] = sku
    rot_res["side"] = side
    rot_res["cacheBust"] = int(time.time() * 1000)
    if has_snap:
        rot_res["has_session_snapshot"] = True
    return 200, rot_res


def bulk_rotate_batch_cards(
    batches_dir: Path,
    b_name: str,
    skus: Optional[Sequence[str]] = None,
    *,
    target: str = "both",
    degrees: Any = 180,
    rotate_fn: Optional[Callable[[Path, Any], dict]] = None,
) -> tuple[int, dict[str, Any]]:
    """
    Bulk-rotates Front (`_F`), Back (`_B`), and `.webp` previews for selected or all SKUs
    in an uncommitted batch using a `ThreadPoolExecutor`, updates `batch_items_metadata.json`,
    persists orientation learning, and re-enqueues Stage-2 `_C.jpg` corner rebuilds when needed.
    """
    from concurrent.futures import ThreadPoolExecutor

    b_dir = (batches_dir / b_name).resolve()
    if not b_name or not b_dir.is_relative_to(batches_dir.resolve()) or not b_dir.is_dir():
        return 404, {"ok": False, "success": False, "error": f"Batch not found: {b_name}"}

    tgt = str(target or "both").strip().lower()
    if tgt not in ("both", "front", "back"):
        return 400, {"ok": False, "success": False, "error": f"Invalid target '{target}'; expected both, front, or back."}

    try:
        norm_deg = int(round(float(degrees))) % 360
    except Exception:
        return 400, {"ok": False, "success": False, "error": f"Invalid rotation degrees: {degrees}"}
    if norm_deg not in (90, 180, 270):
        return 400, {"ok": False, "success": False, "error": f"Unsupported rotation angle: {degrees}"}

    if rotate_fn is None:
        from Core.vision_grader import rotate_card_image_file as rotate_fn

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.is_file():
        return 404, {"ok": False, "success": False, "error": f"Batch manifest not found: {b_name}"}

    _, rows = read_manifest_csv_rows(man_p)
    req_skus = [str(s).strip().upper() for s in (skus or []) if str(s or "").strip()]
    req_set = set(req_skus)
    target_rows = [
        r for r in rows
        if str(r.get("SKU") or "").strip() and (not req_set or str(r.get("SKU") or "").strip().upper() in req_set)
    ]
    if not target_rows:
        return 404, {"ok": False, "success": False, "error": "No matching SKUs found in batch."}

    items_meta = load_batch_items_metadata(b_dir)
    sides = ("F", "B") if tgt == "both" else (("F",) if tgt == "front" else ("B",))

    def _rotate_one_sku(row: dict[str, str]) -> dict[str, Any]:
        sku_s = str(row.get("SKU") or "").strip()
        m_entry = items_meta.get(sku_s) if isinstance(items_meta.get(sku_s), dict) else None
        did_any = False
        rot_updates: dict[str, int] = {}

        for side in sides:
            col_name = "Front_File" if side == "F" else "Back_File"
            fname = str(row.get(col_name) or "").strip()
            img_p: Optional[Path] = None
            if fname:
                cand = (b_dir / fname).resolve()
                if cand.is_relative_to(b_dir) and cand.is_file():
                    img_p = cand
            prev_p = _find_preview_file(b_dir, sku_s, side, m_entry)

            rotated_paths: set[Path] = set()
            for p_cand in (img_p, prev_p):
                if p_cand is not None and p_cand.is_file():
                    rp = p_cand.resolve()
                    if rp not in rotated_paths:
                        rotate_fn(p_cand, norm_deg)
                        rotated_paths.add(rp)
                        did_any = True

            if did_any:
                rot_key = "back_rotation_cw" if side == "B" else "front_rotation_cw"
                prev_cw = int((m_entry or {}).get(rot_key) or 0)
                rot_updates[rot_key] = (prev_cw + norm_deg) % 360

        s2_done = str(row.get("Stage2_Status") or "").strip().lower() == "done"
        c_file = str(row.get("Corners_File") or "").strip()
        needs_s2 = did_any and (s2_done or (bool(c_file) and (b_dir / c_file).is_file()))
        return {
            "sku": sku_s,
            "ok": did_any,
            "rot_updates": rot_updates,
            "needs_s2": needs_s2,
            "set": str(row.get("Set") or ""),
            "subset": str(row.get("Subset_Parallel") or row.get("Subset") or "Base"),
            "cnum": str(row.get("Card_Number") or ""),
        }

    results: list[dict[str, Any]] = []
    max_w = min(8, max(1, len(target_rows)))
    with ThreadPoolExecutor(max_workers=max_w) as pool:
        results = list(pool.map(_rotate_one_sku, target_rows))

    rotated_skus: list[str] = []
    requeue_skus: list[str] = []
    meta_dirty = False
    for res_item in results:
        if not res_item["ok"]:
            continue
        sku_s = res_item["sku"]
        rotated_skus.append(sku_s)
        if res_item["needs_s2"]:
            requeue_skus.append(sku_s)
        if res_item["rot_updates"]:
            m_e = items_meta.setdefault(sku_s, {"sku": sku_s, "batch_name": b_name})
            m_e.update(res_item["rot_updates"])
            m_e["pending_rename"] = True
            meta_dirty = True

    if meta_dirty:
        save_batch_items_metadata(b_dir, items_meta)

    if rotated_skus:
        try:
            from Core.vision_grader import learn_orientation_from_manual_rotate

            last_r = next((r for r in results if r["ok"]), None)
            if last_r is not None:
                for side in sides:
                    rot_key = "back_rotation_cw" if side == "B" else "front_rotation_cw"
                    learn_orientation_from_manual_rotate(
                        last_r["set"],
                        last_r["subset"],
                        last_r["cnum"],
                        batch_dir=b_dir,
                        side=side,
                        degrees=norm_deg,
                        total_cw=last_r["rot_updates"].get(rot_key, norm_deg),
                    )
        except Exception:
            pass

    if requeue_skus:
        try:
            from Core.global_scan_queue import enqueue_stage2_polish

            enqueue_stage2_polish(
                b_name,
                requeue_skus,
                source="bulk_rotate",
                out_dir=b_dir,
                force_requeue=True,
            )
        except Exception:
            pass

    return 200, {
        "ok": True,
        "success": True,
        "batch_name": b_name,
        "rotatedCount": len(rotated_skus),
        "skus": rotated_skus,
        "target": tgt,
        "degrees": norm_deg,
        "requeuedStage2Count": len(requeue_skus),
        "cacheBust": int(time.time() * 1000),
    }


def swap_batch_card_front_back(
    batches_dir: Path,
    b_name: str,
    sku: str,
) -> tuple[int, dict[str, Any]]:
    """
    Atomically toggles `is_fb_swapped` in `batch_items_metadata.json`, swapping
    `preview_f_path <-> preview_b_path`, `raw_front_path <-> raw_back_path`,
    `front_rotation_cw <-> back_rotation_cw`, and `deferred_front_file <-> deferred_back_file`,
    populating `raw_*_path` from physical `b_dir` files first if needed.
    """
    b_dir = (batches_dir / b_name).resolve()
    if not b_name or not b_dir.is_relative_to(batches_dir.resolve()) or not b_dir.is_dir():
        return 404, {"ok": False, "success": False, "error": f"Batch not found: {b_name}"}

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.is_file():
        return 404, {"ok": False, "success": False, "error": f"Batch manifest not found: {b_name}"}

    _, rows = read_manifest_csv_rows(man_p)
    target_row = next((r for r in rows if str(r.get("SKU") or "").strip() == sku), None)
    if target_row is None:
        return 404, {"ok": False, "success": False, "error": f"SKU '{sku}' not found in batch '{b_name}'"}

    meta_lock = (b_dir / "batch_items_metadata.json").with_suffix(".json.lock")
    with interprocess_file_lock(meta_lock):
        items_meta = load_batch_items_metadata(b_dir)
        m_e = items_meta.setdefault(sku, {"sku": sku, "batch_name": b_name})
        m_e["sku"] = sku
        m_e["batch_name"] = b_name

        f_fn = str(target_row.get("Front_File") or "").strip()
        b_fn = str(target_row.get("Back_File") or "").strip()

        if not m_e.get("raw_front_path") and f_fn and (b_dir / f_fn).is_file():
            m_e["raw_front_path"] = str(b_dir / f_fn)
        if not m_e.get("raw_back_path") and b_fn and (b_dir / b_fn).is_file():
            m_e["raw_back_path"] = str(b_dir / b_fn)

        if not m_e.get("preview_f_path"):
            pf = _find_preview_file(b_dir, sku, "F", m_e)
            if pf is not None:
                m_e["preview_f_path"] = pf.relative_to(b_dir).as_posix()
            elif f_fn and (b_dir / f_fn).is_file():
                m_e["preview_f_path"] = f_fn
        if not m_e.get("preview_b_path"):
            pb = _find_preview_file(b_dir, sku, "B", m_e)
            if pb is not None:
                m_e["preview_b_path"] = pb.relative_to(b_dir).as_posix()
            elif b_fn and (b_dir / b_fn).is_file():
                m_e["preview_b_path"] = b_fn

        if not m_e.get("deferred_front_file") and f_fn:
            m_e["deferred_front_file"] = f_fn
        if not m_e.get("deferred_back_file") and b_fn:
            m_e["deferred_back_file"] = b_fn

        m_e["is_fb_swapped"] = not bool(m_entry_swapped := bool(m_e.get("is_fb_swapped", False)))
        m_e["fb_swap_reason"] = "guided_review_swap"
        m_e["preview_f_path"], m_e["preview_b_path"] = (
            str(m_e.get("preview_b_path") or ""),
            str(m_e.get("preview_f_path") or ""),
        )
        m_e["raw_front_path"], m_e["raw_back_path"] = (
            str(m_e.get("raw_back_path") or ""),
            str(m_e.get("raw_front_path") or ""),
        )
        m_e["deferred_front_file"], m_e["deferred_back_file"] = (
            str(m_e.get("deferred_back_file") or ""),
            str(m_e.get("deferred_front_file") or ""),
        )
        m_e["front_rotation_cw"], m_e["back_rotation_cw"] = (
            int(m_e.get("back_rotation_cw") or 0) % 360,
            int(m_e.get("front_rotation_cw") or 0) % 360,
        )
        m_e["pending_rename"] = True
        save_batch_items_metadata(b_dir, items_meta)

    del m_entry_swapped
    b_enc = _url_quote(b_name, safe="")
    s_enc = _url_quote(sku, safe="")
    front_url = f"/api/batches/card-image?batch={b_enc}&sku={s_enc}&side=F"
    back_url = f"/api/batches/card-image?batch={b_enc}&sku={s_enc}&side=B"

    return 200, {
        "success": True,
        "ok": True,
        "batchName": b_name,
        "sku": sku,
        "is_fb_swapped": bool(m_e["is_fb_swapped"]),
        "preview_f_path": m_e.get("preview_f_path", ""),
        "preview_b_path": m_e.get("preview_b_path", ""),
        "frontPreviewUrl": front_url,
        "backPreviewUrl": back_url,
        "card": hydrate_card_dict(target_row, b_name, m_e),
    }


def _collect_known_insert_roots(df) -> set[str]:
    cand_roots: set[str] = set()
    if df is None or df.empty or "Subset" not in df.columns:
        return cand_roots
    for sv in df["Subset"].dropna().unique().tolist():
        sv_s = str(sv or "").strip()
        if not sv_s:
            continue
        r_sub, p_qual, is_b = decompose_checklist_subset_and_parallel(sv_s, "")
        if not is_b and not p_qual:
            cand_roots.add(r_sub)
    if len(cand_roots) <= 1:
        return cand_roots
    # Prune variants like "Stars of MLB Chrome" that decompose under a shorter root like "Stars of MLB"
    final_roots: set[str] = set()
    for root_cand in sorted(cand_roots, key=len):
        r_sub, p_qual, is_b = decompose_checklist_subset_and_parallel(
            root_cand, "", known_insert_roots=final_roots
        )
        if not is_b and (not p_qual or r_sub == root_cand):
            final_roots.add(root_cand)
    return final_roots


def _effective_subset_name(sub_raw: str, par_raw: str, root_sub: str, is_base_root: bool) -> str:
    sub_s = str(sub_raw or "Base").strip() or "Base"
    par_s = str(par_raw or "").strip()
    if par_s.lower() in ("none", "nan", "null", "n/a", "base", "base set"):
        par_s = ""
    if par_s:
        return par_s if is_base_root else f"{root_sub} - {par_s}"
    return sub_s


def _sort_parallels_with_root_first(items: list[str], default_sub: str) -> list[str]:
    seen: dict[str, str] = {}
    for x in items:
        xs = str(x or "").strip()
        if xs and xs.lower() not in seen:
            seen[xs.lower()] = xs
    head: list[str] = []
    if default_sub and default_sub.lower() in seen:
        head.append(seen.pop(default_sub.lower()))
    rest = sorted(seen.values(), key=lambda s: s.lower())
    return head + rest


def build_checklist_lookup_matches(view_df, set_df, lim: int = 40) -> list[dict[str, Any]]:
    """
    Groups ALL matching checklist rows (with zero pre-truncation) by `(cardNumber, player, rootKey)`,
    computing canonical `subsetRoot`, `defaultSubset`, `defaultParallel`, `isInsertOnly`,
    un-truncated `subsets`, and `printRuns`.
    """
    if view_df is None or view_df.empty:
        return []

    known_roots = _collect_known_insert_roots(set_df if set_df is not None else view_df)
    has_par_col = "Parallel" in view_df.columns

    cns = view_df["Card Number"].tolist() if "Card Number" in view_df.columns else [""] * len(view_df)
    plrs = view_df["Player"].tolist() if "Player" in view_df.columns else [""] * len(view_df)
    subs = view_df["Subset"].tolist() if "Subset" in view_df.columns else ["Base"] * len(view_df)
    pars = view_df["Parallel"].tolist() if has_par_col else [""] * len(view_df)
    prs = view_df["Print Run"].tolist() if "Print Run" in view_df.columns else [""] * len(view_df)
    teams = view_df["Team"].tolist() if "Team" in view_df.columns else [""] * len(view_df)
    attrs = view_df["Attributes"].tolist() if "Attributes" in view_df.columns else [""] * len(view_df)

    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    decomp_cache: dict[tuple[str, str], tuple[str, str, bool, str]] = {}

    for cn_v, plr_v, sub_v, par_v, pr_v, tm_v, attr_v in zip(cns, plrs, subs, pars, prs, teams, attrs):
        cn = str(cn_v or "").strip().lstrip("#")
        plr = str(plr_v or "").strip()
        sub_s = str(sub_v or "Base").strip() or "Base"
        par_s = str(par_v or "").strip()

        dk = (sub_s, par_s)
        cached_d = decomp_cache.get(dk)
        if cached_d is None:
            r_sub, _p_qual, is_base = decompose_checklist_subset_and_parallel(
                sub_s, par_s, known_insert_roots=known_roots
            )
            eff_sub = _effective_subset_name(sub_s, par_s, r_sub, is_base)
            root_key = "Base" if is_base else r_sub
            cached_d = (r_sub, eff_sub, is_base, root_key)
            decomp_cache[dk] = cached_d
        r_sub, eff_sub, is_base, root_key = cached_d

        k = (cn, plr, root_key)
        entry = grouped.get(k)
        if entry is None:
            if len(grouped) >= lim:
                continue
            is_insert_only = not is_base
            default_sub = "Base" if is_base else r_sub
            default_par = "Base" if is_base else ""
            entry = {
                "cardNumber": cn,
                "player": plr,
                "team": str(tm_v or "").strip(),
                "attributes": str(attr_v or "").strip(),
                "subsetRoot": root_key,
                "defaultSubset": default_sub,
                "defaultParallel": default_par,
                "isInsertOnly": is_insert_only,
                "subsets": [],
                "_seen_subs": set(),
                "printRuns": {},
            }
            grouped[k] = entry

        if eff_sub.lower() not in entry["_seen_subs"]:
            entry["_seen_subs"].add(eff_sub.lower())
            entry["subsets"].append(eff_sub)
        pr = format_print_run(pr_v or "")
        if pr:
            entry["printRuns"][eff_sub] = pr

    out: list[dict[str, Any]] = []
    for entry in grouped.values():
        entry.pop("_seen_subs", None)
        entry["subsets"] = _sort_parallels_with_root_first(entry["subsets"], entry["defaultSubset"])
        out.append(entry)
    return out


def build_parallel_options_payload(
    set_df,
    set_name: str,
    card_number: str = "",
    subset_hint: str = "",
    player_hint: str = "",
) -> dict[str, Any]:
    """
    Returns ALL un-truncated parallels for `(Set, Card_Number / Subset_Root)` sorted with the
    canonical Base or Insert root first.
    """
    cn_clean = str(card_number or "").strip().lstrip("#")
    sub_clean = str(subset_hint or "").strip()
    plr_clean = str(player_hint or "").strip()

    if set_df is None or set_df.empty:
        fb_sub = sub_clean or "Base"
        fb_is_insert = bool(sub_clean and sub_clean.lower() != "base")
        fb_def_par = "Base" if not fb_is_insert else ""
        return {
            "ok": True,
            "success": True,
            "set": set_name,
            "cardNumber": cn_clean,
            "subsetRoot": fb_sub,
            "defaultSubset": fb_sub,
            "defaultParallel": fb_def_par,
            "isInsertOnly": fb_is_insert,
            "parallels": [fb_sub],
            "options": [
                {
                    "name": fb_sub,
                    "subset": fb_sub,
                    "parallel": fb_def_par or fb_sub,
                    "subsetRoot": fb_sub,
                    "isInsertOnly": fb_is_insert,
                    "printRun": "",
                }
            ],
            "printRuns": {},
            "totalCount": 1,
        }

    known_roots = _collect_known_insert_roots(set_df)
    req_root, _, req_is_base = (
        decompose_checklist_subset_and_parallel(sub_clean, "", known_insert_roots=known_roots)
        if sub_clean
        else ("", "", True)
    )

    work = set_df
    if cn_clean and "Card Number" in work.columns:
        cn_low = cn_clean.lower()
        cn_series = work["Card Number"].astype(str).str.strip().str.lstrip("#").str.lower()
        cn_slice = work[cn_series == cn_low]
        if not cn_slice.empty:
            work = cn_slice
            if plr_clean and "Player" in work.columns:
                plr_slice = work[work["Player"].astype(str).str.strip().str.lower() == plr_clean.lower()]
                if not plr_slice.empty:
                    work = plr_slice

    has_par_col = "Parallel" in work.columns
    subs_col = work["Subset"].tolist() if "Subset" in work.columns else ["Base"] * len(work)
    pars_col = work["Parallel"].tolist() if has_par_col else [""] * len(work)
    prs_col = work["Print Run"].tolist() if "Print Run" in work.columns else [""] * len(work)

    rows_by_root: dict[str, tuple[bool, list[tuple[str, str]]]] = {}
    for sub_v, par_v, pr_v in zip(subs_col, pars_col, prs_col):
        sub_s = str(sub_v or "Base").strip() or "Base"
        par_s = str(par_v or "").strip()
        r_sub, _, is_b = decompose_checklist_subset_and_parallel(sub_s, par_s, known_insert_roots=known_roots)
        eff_sub = _effective_subset_name(sub_s, par_s, r_sub, is_b)
        root_key = "Base" if is_b else r_sub
        pr_str = format_print_run(pr_v or "")
        if root_key not in rows_by_root:
            rows_by_root[root_key] = (is_b, [])
        rows_by_root[root_key][1].append((eff_sub, pr_str))

    chosen_root = ""
    if sub_clean:
        target_rk = "Base" if req_is_base else req_root
        for rk in rows_by_root:
            if rk.lower() == target_rk.lower():
                chosen_root = rk
                break
    if not chosen_root:
        if "Base" in rows_by_root:
            chosen_root = "Base"
        elif rows_by_root:
            chosen_root = next(iter(rows_by_root))

    if chosen_root and chosen_root in rows_by_root:
        eff_is_base, pairs = rows_by_root[chosen_root]
        parallels_raw = [p[0] for p in pairs]
        print_runs = {p[0]: p[1] for p in pairs if p[1]}
    else:
        eff_is_base = req_is_base if sub_clean else True
        chosen_root = "Base" if eff_is_base else req_root
        parallels_raw = [chosen_root]
        print_runs = {}

    default_sub = "Base" if eff_is_base else chosen_root
    default_par = "Base" if eff_is_base else ""
    parallels_sorted = _sort_parallels_with_root_first(parallels_raw, default_sub)
    options_list = [
        {
            "name": p_name,
            "subset": p_name,
            "parallel": default_par if p_name.lower() == default_sub.lower() else p_name,
            "subsetRoot": chosen_root,
            "isInsertOnly": not eff_is_base,
            "printRun": print_runs.get(p_name, ""),
        }
        for p_name in parallels_sorted
    ]

    return {
        "ok": True,
        "success": True,
        "set": set_name,
        "cardNumber": cn_clean,
        "subsetRoot": chosen_root,
        "defaultSubset": default_sub,
        "defaultParallel": default_par,
        "isInsertOnly": not eff_is_base,
        "parallels": parallels_sorted,
        "options": options_list,
        "printRuns": print_runs,
        "totalCount": len(parallels_sorted),
    }


def extract_batch_sort_metadata(
    b_dir: Path,
    ingest_report: Optional[dict[str, Any]] = None,
    items_meta: Optional[dict[str, dict]] = None,
) -> tuple[Optional[int], str, float]:
    """
    Extracts immutable `(queue_order, created_at, folder_ctime)` for deterministic batch tab ordering.
    Never reads `st_mtime`.
    """
    try:
        folder_ctime = float(b_dir.stat().st_ctime)
    except OSError:
        folder_ctime = 0.0

    q_order: Optional[int] = None
    created_at = ""

    if isinstance(ingest_report, dict):
        if ingest_report.get("queue_order") is not None:
            try:
                q_order = int(ingest_report["queue_order"])
            except Exception:
                pass
        if ingest_report.get("created_at"):
            created_at = str(ingest_report["created_at"]).strip()

    if isinstance(items_meta, dict) and (q_order is None or not created_at):
        q_vals: list[int] = []
        c_vals: list[str] = []
        if "_batch_meta" in items_meta and isinstance(items_meta["_batch_meta"], dict):
            bm = items_meta["_batch_meta"]
            if q_order is None and bm.get("queue_order") is not None:
                try:
                    q_order = int(bm["queue_order"])
                except Exception:
                    pass
            if not created_at and bm.get("created_at"):
                created_at = str(bm["created_at"]).strip()
        for v in items_meta.values():
            if not isinstance(v, dict):
                continue
            if q_order is None and v.get("queue_order") is not None:
                try:
                    q_vals.append(int(v["queue_order"]))
                except Exception:
                    pass
            if not created_at and v.get("created_at"):
                c_s = str(v["created_at"]).strip()
                if c_s:
                    c_vals.append(c_s)
        if q_order is None and q_vals:
            q_order = min(q_vals)
        if not created_at and c_vals:
            created_at = min(c_vals)

    if not created_at and folder_ctime > 0:
        created_at = datetime.fromtimestamp(folder_ctime).isoformat(timespec="seconds")

    return q_order, created_at, folder_ctime


def scan_commit_phase2_jobs(cache_system_dir: Path, limit: int = 20) -> list[dict[str, Any]]:
    """Scan `CACHE_SYSTEM_DIR / commit_phase2_*.json` and return recent/active Phase 2 job summaries."""
    if not cache_system_dir.exists() or not cache_system_dir.is_dir():
        return []
    files = sorted(
        cache_system_dir.glob("commit_phase2_*.json"),
        key=lambda p: p.name,
        reverse=True,
    )[: max(1, int(limit))]
    jobs: list[dict[str, Any]] = []
    for fp in files:
        try:
            raw = json.loads(fp.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        batches = [
            str(b.get("batch_name") or "").strip()
            for b in (raw.get("batches") or [])
            if isinstance(b, dict) and str(b.get("batch_name") or "").strip()
        ]
        jobs.append({
            "manifest": fp.name,
            "manifestPath": str(fp),
            "status": str(raw.get("status") or "pending").strip().lower(),
            "created_at": str(raw.get("created_at") or ""),
            "completed_at": str(raw.get("completed_at") or ""),
            "archived": bool(raw.get("archived", False)),
            "prototypes_recorded": int(raw.get("prototypes_recorded", 0) or 0),
            "batches": batches,
            "committed_sets": list(raw.get("committed_sets") or []),
        })
    return jobs


def _is_path_within_roots(candidate: Path, roots: list[Path]) -> bool:
    try:
        cand_res = candidate.resolve()
    except OSError:
        return False
    for r in roots:
        try:
            if cand_res.is_relative_to(r.resolve()):
                return True
        except OSError:
            continue
    return False


def _fallback_quarantine_or_delete_files(
    raw_paths: list[Path],
    batch_name: str,
    *,
    permanent_delete: bool = False,
    quarantine_root: Path,
) -> dict[str, Any]:
    quarantined: list[str] = []
    deleted: list[str] = []
    dest_dir = quarantine_root / batch_name
    if not permanent_delete:
        dest_dir.mkdir(parents=True, exist_ok=True)
    for src in raw_paths:
        if not src.exists() or not src.is_file():
            continue
        if permanent_delete:
            try:
                src.unlink(missing_ok=True)
                deleted.append(str(src))
            except OSError:
                pass
        else:
            target = dest_dir / src.name
            if target.exists():
                stem, suf = src.stem, src.suffix
                idx = 1
                while target.exists():
                    target = dest_dir / f"{stem}__{idx}{suf}"
                    idx += 1
            try:
                shutil.move(str(src), str(target))
                quarantined.append(str(target))
            except OSError:
                pass
    return {
        "quarantined_files": quarantined,
        "deleted_files": deleted,
    }


def delete_multifeed_from_batch(
    batches_dir: Path,
    batch_name: str,
    sku: str,
    *,
    permanent_delete: bool = False,
    allowed_raw_roots: Optional[list[Path]] = None,
) -> tuple[int, dict[str, Any]]:
    """
    Removes a multifeed-flagged `sku` from `<batches_dir>/<batch_name>/Batch_Inventory_Manifest.csv`
    and `batch_items_metadata.json`, quarantining (into `<batches_dir>/_Quarantine_Multifeeds/<batch_name>/`)
    or deleting (when `permanent_delete=True`) associated batch/preview/raw image files.
    """
    b_name = str(batch_name or "").strip()
    sku_s = str(sku or "").strip()
    if not b_name or not sku_s:
        return 400, {
            "ok": False,
            "success": False,
            "error": "Both 'batch_name' and 'sku' are required.",
        }

    batches_root = Path(batches_dir)
    b_dir = batches_root / b_name
    try:
        if not b_dir.resolve().is_relative_to(batches_root.resolve()):
            return 403, {"ok": False, "success": False, "error": "Invalid batch path."}
    except OSError:
        return 400, {"ok": False, "success": False, "error": "Invalid batch path."}

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if not b_dir.is_dir() or not man_p.is_file():
        return 404, {
            "ok": False,
            "success": False,
            "error": f"Batch manifest not found for '{b_name}'.",
        }

    raw_roots = [b_dir]
    for r in allowed_raw_roots or []:
        if r is not None:
            raw_roots.append(Path(r))

    meta_lock = (b_dir / "batch_items_metadata.json").with_suffix(".json.lock")
    with _get_batch_lock(b_dir), interprocess_file_lock(meta_lock):
        fieldnames, rows = read_manifest_csv_rows(man_p)
        sku_up = sku_s.upper()
        matched_rows = [r for r in rows if str(r.get("SKU") or "").strip().upper() == sku_up]
        if not matched_rows:
            return 404, {
                "ok": False,
                "success": False,
                "error": f"SKU '{sku_s}' not found in batch '{b_name}'.",
            }
        kept_rows = [r for r in rows if str(r.get("SKU") or "").strip().upper() != sku_up]

        items_meta = load_batch_items_metadata(b_dir)
        m_entry = None
        for k_m in list(items_meta.keys()):
            if str(k_m).strip().upper() == sku_up:
                m_entry = items_meta.pop(k_m)
                break

        # Collect paths still referenced by remaining items so shared raw files aren't removed
        remaining_raw_refs: set[Path] = set()
        for rem_val in items_meta.values():
            if not isinstance(rem_val, dict):
                continue
            for rk in ("raw_front_path", "raw_back_path"):
                rv = str(rem_val.get(rk) or "").strip()
                if rv:
                    try:
                        remaining_raw_refs.add(Path(rv).resolve())
                    except OSError:
                        pass

        candidate_paths: list[Path] = []
        seen_resolved: set[Path] = set()

        def _add_candidate(cand: Optional[Path], *, check_raw_ref: bool = False) -> None:
            if cand is None:
                return
            try:
                res_p = cand.resolve()
            except OSError:
                return
            if not cand.is_file():
                return
            if not _is_path_within_roots(cand, raw_roots):
                return
            if check_raw_ref and res_p in remaining_raw_refs:
                return
            if res_p not in seen_resolved:
                seen_resolved.add(res_p)
                candidate_paths.append(cand)

        for trow in matched_rows:
            for col_f in ("Front_File", "Back_File", "Corners_File"):
                fn = str(trow.get(col_f) or "").strip()
                if fn:
                    _add_candidate(b_dir / fn)

        sku_file_re = re.compile(
            rf"(?:_\[{re.escape(sku_up)}\]_|(?:^|_){re.escape(sku_up)}_)(?:F|B|C)\.[A-Za-z0-9]+$",
            re.IGNORECASE,
        )
        for scan_dir in (b_dir, b_dir / "_previews"):
            if not scan_dir.is_dir():
                continue
            for fp in scan_dir.iterdir():
                if fp.is_file() and sku_file_re.search(fp.name):
                    _add_candidate(fp)

        if isinstance(m_entry, dict):
            for pk in ("preview_f_path", "preview_b_path", "deferred_front_file", "deferred_back_file"):
                pv = str(m_entry.get(pk) or "").strip()
                if pv:
                    p_cand = Path(pv) if Path(pv).is_absolute() else (b_dir / pv.lstrip("/\\"))
                    _add_candidate(p_cand)
            for rk in ("raw_front_path", "raw_back_path"):
                rv = str(m_entry.get(rk) or "").strip()
                if rv:
                    p_cand = Path(rv) if Path(rv).is_absolute() else (b_dir / rv.lstrip("/\\"))
                    _add_candidate(p_cand, check_raw_ref=True)

        quarantine_root = batches_root / "_Quarantine_Multifeeds"
        q_res: dict[str, Any] = {}
        try:
            from Core.multifeed_detector import quarantine_or_delete_multifeed_files

            q_res = quarantine_or_delete_multifeed_files(
                candidate_paths,
                b_name,
                permanent_delete=bool(permanent_delete),
                quarantine_root=quarantine_root,
            ) or {}
        except ImportError:
            q_res = _fallback_quarantine_or_delete_files(
                candidate_paths,
                b_name,
                permanent_delete=bool(permanent_delete),
                quarantine_root=quarantine_root,
            )

        quarantined_files = list(
            q_res.get("quarantined_files")
            or q_res.get("moved")
            or q_res.get("files")
            or []
        )
        deleted_files = list(
            q_res.get("deleted_files")
            or q_res.get("deleted")
            or ([] if not permanent_delete else [])
        )

        # Update manifest and metadata atomically
        if not fieldnames:
            fieldnames = list(matched_rows[0].keys())
        write_manifest_csv_rows(man_p, fieldnames, kept_rows)
        save_batch_items_metadata(b_dir, items_meta)

        # Mark .processed_pdfs.json so batch resume won't re-ingest deleted multifeed scans
        cp_file = b_dir / ".processed_pdfs.json"
        if cp_file.is_file():
            try:
                cp_data = json.loads(cp_file.read_text(encoding="utf-8-sig"))
                if isinstance(cp_data, dict):
                    changed_cp = False
                    for k_pdf, v_sku in list(cp_data.items()):
                        if str(v_sku).strip().upper() == sku_up:
                            cp_data[k_pdf] = f"DELETED_MULTIFEED_{sku_s}"
                            changed_cp = True
                    if changed_cp:
                        _fast_atomic_write_bytes(
                            cp_file,
                            json.dumps(cp_data, indent=2).encode("utf-8"),
                        )
            except Exception:
                pass

    try:
        from Core.global_scan_queue import tombstone_deleted_skus

        tombstone_deleted_skus(b_name, [sku_s], out_dir=b_dir)
    except Exception:
        pass

    remaining_cards = [
        hydrate_card_dict(r, b_name, items_meta.get(str(r.get("SKU") or "").strip()))
        for r in kept_rows
    ]
    return 200, {
        "ok": True,
        "success": True,
        "sku": sku_s,
        "batch_name": b_name,
        "permanent_delete": bool(permanent_delete),
        "quarantined_files": quarantined_files,
        "deleted_files": deleted_files,
        "remaining_count": len(kept_rows),
        "cards": remaining_cards,
    }


# ==============================================================================
# SUB-3ms RAM CHECKLIST INDEX & PREFIX-TOLERANT REFERENCE IMAGE RESOLVER
# ==============================================================================

_CHECKLIST_RAM_INDEX_LOCK = threading.RLock()
_CHECKLIST_RAM_INDEX_CACHE: dict[str, tuple[Any, dict[str, Any]]] = {}

_SET_LIB_DIR_CACHE_LOCK = threading.RLock()
_SET_LIB_DIR_CACHE: dict[str, tuple[int, list[tuple[Path, dict[str, Any]]]]] = {}


def _build_set_checklist_ram_index(set_df, set_name: str = "") -> dict[str, Any]:
    """Builds an O(1)-lookup RAM index for a single set (or bounded checklist slice)."""
    if set_df is None or set_df.empty:
        return {
            "empty": True,
            "subsets_sorted": ["Base"],
            "known_roots": set(),
            "entries": [],
            "by_cn_exact": {},
            "by_cn_prefix": {},
            "by_player_token": {},
            "exact_rows_by_cn": {},
            "all_roots_options": {},
            "cid_by_key": {},
        }

    known_roots = _collect_known_insert_roots(set_df)
    raw_subs = [
        str(s).strip()
        for s in (set_df["Subset"].dropna().unique().tolist() if "Subset" in set_df.columns else [])
        if str(s or "").strip()
    ]
    subsets_sorted = list(dict.fromkeys((["Base"] if "Base" in raw_subs else []) + sorted(raw_subs))) or ["Base"]

    n_rows = len(set_df)
    sets_col = set_df["Set"].tolist() if "Set" in set_df.columns else [set_name] * n_rows
    cns_col = set_df["Card Number"].tolist() if "Card Number" in set_df.columns else [""] * n_rows
    plrs_col = set_df["Player"].tolist() if "Player" in set_df.columns else [""] * n_rows
    subs_col = set_df["Subset"].tolist() if "Subset" in set_df.columns else ["Base"] * n_rows
    pars_col = set_df["Parallel"].tolist() if "Parallel" in set_df.columns else [""] * n_rows
    prs_col = set_df["Print Run"].tolist() if "Print Run" in set_df.columns else [""] * n_rows
    teams_col = set_df["Team"].tolist() if "Team" in set_df.columns else [""] * n_rows
    attrs_col = set_df["Attributes"].tolist() if "Attributes" in set_df.columns else [""] * n_rows
    cids_col = set_df["TCDB_CID"].tolist() if "TCDB_CID" in set_df.columns else [""] * n_rows

    grouped: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    decomp_cache: dict[tuple[str, str], tuple[str, str, bool, str]] = {}
    exact_rows_by_cn: dict[str, list[dict[str, str]]] = {}
    all_roots_options: dict[str, tuple[bool, list[tuple[str, str]]]] = {}
    cid_by_key: dict[tuple[str, str], str] = {}

    for row_set_v, cn_v, plr_v, sub_v, par_v, pr_v, tm_v, attr_v, cid_v in zip(
        sets_col, cns_col, plrs_col, subs_col, pars_col, prs_col, teams_col, attrs_col, cids_col
    ):
        row_set_s = normalize_set_name(str(row_set_v or set_name or ""))
        cn = str(cn_v or "").strip().lstrip("#")
        plr = str(plr_v or "").strip()
        sub_s = str(sub_v or "Base").strip() or "Base"
        par_s = str(par_v or "").strip()
        tm_s = str(tm_v or "").strip()
        attr_s = str(attr_v or "").strip()
        pr_str = format_print_run(pr_v or "")
        cid_norm = normalize_numeric_tcdb_cid(str(cid_v or "").strip())

        dk = (sub_s, par_s)
        cached_d = decomp_cache.get(dk)
        if cached_d is None:
            r_sub, _p_qual, is_base = decompose_checklist_subset_and_parallel(
                sub_s, par_s, known_insert_roots=known_roots
            )
            eff_sub = _effective_subset_name(sub_s, par_s, r_sub, is_base)
            root_key = "Base" if is_base else r_sub
            cached_d = (r_sub, eff_sub, is_base, root_key)
            decomp_cache[dk] = cached_d
        r_sub, eff_sub, is_base, root_key = cached_d

        cn_norm = norm(cn)
        if cn_norm:
            exact_rows_by_cn.setdefault(cn_norm, []).append({
                "set": row_set_s,
                "card_number": cn,
                "player": plr,
                "team": tm_s,
                "subset": sub_s,
                "parallel": par_s,
                "eff_sub": eff_sub,
                "root_key": root_key,
                "is_base": is_base,
                "print_run": pr_str,
                "attributes": attr_s,
                "tcdb_cid": cid_norm,
            })
            if cid_norm:
                sub_ck = canonical_subset_key(eff_sub, row_set_s or set_name)
                cid_by_key.setdefault((cn_norm, sub_ck), cid_norm)
                raw_sub_ck = canonical_subset_key(sub_s, row_set_s or set_name)
                cid_by_key.setdefault((cn_norm, raw_sub_ck), cid_norm)

        if root_key not in all_roots_options:
            all_roots_options[root_key] = (is_base, [])
        all_roots_options[root_key][1].append((eff_sub, pr_str))

        gk = (row_set_s, cn, plr, root_key)
        entry = grouped.get(gk)
        if entry is None:
            is_insert_only = not is_base
            default_sub = "Base" if is_base else r_sub
            default_par = "Base" if is_base else ""
            entry = {
                "set": row_set_s,
                "cardNumber": cn,
                "player": plr,
                "team": tm_s,
                "attributes": attr_s,
                "subsetRoot": root_key,
                "defaultSubset": default_sub,
                "defaultParallel": default_par,
                "isInsertOnly": is_insert_only,
                "subsets": [],
                "_seen_subs": set(),
                "printRuns": {},
                "tcdbCid": cid_norm,
            }
            grouped[gk] = entry
        elif cid_norm and not entry.get("tcdbCid"):
            entry["tcdbCid"] = cid_norm

        if eff_sub.lower() not in entry["_seen_subs"]:
            entry["_seen_subs"].add(eff_sub.lower())
            entry["subsets"].append(eff_sub)
        if pr_str:
            entry["printRuns"][eff_sub] = pr_str

    entries: list[dict[str, Any]] = []
    by_cn_exact: dict[str, list[int]] = {}
    by_cn_prefix: dict[str, list[int]] = {}
    by_player_token: dict[str, list[int]] = {}
    search_blobs: list[tuple[str, str, str]] = []

    for idx, entry in enumerate(grouped.values()):
        entry.pop("_seen_subs", None)
        entry["subsets"] = _sort_parallels_with_root_first(entry["subsets"], entry["defaultSubset"])
        entries.append(entry)

        cn_low = entry["cardNumber"].lower()
        cn_n = norm(entry["cardNumber"])
        plr_low = entry["player"].lower()
        tm_low = entry["team"].lower()
        search_blobs.append((cn_low, plr_low, tm_low))

        if cn_n:
            by_cn_exact.setdefault(cn_n, []).append(idx)
        seen_cn_p: set[str] = set()
        for base_cn in (cn_low, cn_n):
            if not base_cn:
                continue
            for k in range(1, min(len(base_cn), 8) + 1):
                pref = base_cn[:k]
                if pref not in seen_cn_p:
                    seen_cn_p.add(pref)
                    by_cn_prefix.setdefault(pref, []).append(idx)

        seen_tok_p: set[str] = set()
        for tok in re.findall(r"[a-z0-9]+", f"{plr_low} {tm_low}"):
            for k in range(1, min(len(tok), 6) + 1):
                pref = tok[:k]
                if pref not in seen_tok_p:
                    seen_tok_p.add(pref)
                    by_player_token.setdefault(pref, []).append(idx)

    return {
        "empty": False,
        "subsets_sorted": subsets_sorted,
        "known_roots": known_roots,
        "entries": entries,
        "search_blobs": search_blobs,
        "by_cn_exact": by_cn_exact,
        "by_cn_prefix": by_cn_prefix,
        "by_player_token": by_player_token,
        "exact_rows_by_cn": exact_rows_by_cn,
        "all_roots_options": all_roots_options,
        "cid_by_key": cid_by_key,
    }


def get_or_build_checklist_ram_index(
    set_df,
    set_name: str = "",
    mtime_ns: Optional[int] = None,
) -> dict[str, Any]:
    """Returns an mtime_ns-cached RAM checklist index for sub-3ms lookups."""
    norm_s = normalize_set_name(set_name) if set_name else ""
    cache_key = f"set::{norm_s.lower()}" if norm_s else "__master__"
    version_tok: Any = (
        int(mtime_ns)
        if mtime_ns is not None
        else (id(set_df), len(set_df) if set_df is not None else 0)
    )
    with _CHECKLIST_RAM_INDEX_LOCK:
        cached = _CHECKLIST_RAM_INDEX_CACHE.get(cache_key)
        if cached is not None and cached[0] == version_tok:
            return cached[1]

    built = _build_set_checklist_ram_index(set_df, set_name=norm_s)
    with _CHECKLIST_RAM_INDEX_LOCK:
        _CHECKLIST_RAM_INDEX_CACHE[cache_key] = (version_tok, built)
    return built


def _resolve_exact_card_from_ram_index(
    idx: dict[str, Any],
    set_name: str,
    card_num: str,
    sub_hint: str = "",
) -> dict[str, Any]:
    clean_cnum = str(card_num or "").strip().lstrip("#")
    default_out = {
        "card_number": clean_cnum,
        "player": "Unknown Player",
        "team": "",
        "print_run": "",
        "attributes": "",
        "available_subsets": ["Base"],
    }
    if not clean_cnum or idx.get("empty"):
        return default_out

    cn_n = norm(clean_cnum)
    rows = idx["exact_rows_by_cn"].get(cn_n, [])
    if not rows:
        return default_out

    avail_subsets = list(dict.fromkeys(r["subset"] for r in rows if r.get("subset"))) or ["Base"]
    chosen = rows[0]
    if sub_hint:
        sub_low = sub_hint.strip().lower()
        exact_sub = next((r for r in rows if r["subset"].lower() == sub_low or r["eff_sub"].lower() == sub_low), None)
        if exact_sub is None:
            target_canon = canonical_subset_key(sub_hint, set_name)
            exact_sub = next(
                (r for r in rows if canonical_subset_key(r["subset"], set_name) == target_canon),
                None,
            )
        if exact_sub is not None:
            chosen = exact_sub

    raw_plr = chosen.get("player") or "Unknown Player"
    raw_tm = chosen.get("team") or ""
    if (
        raw_plr.upper() in ("CHECKLIST", "CHECKLIST TEAM CARD", "TEAM CHECKLIST", "TEAM CARD")
        or raw_plr.upper().startswith("CHECKLIST TEAM CARD")
    ) and raw_tm and raw_tm.upper() not in ("NO TEAM", "UNKNOWN"):
        raw_plr = raw_tm.split("/")[0].strip()

    out = {
        "card_number": chosen.get("card_number") or clean_cnum,
        "player": raw_plr,
        "team": raw_tm,
        "print_run": chosen.get("print_run") or "",
        "attributes": chosen.get("attributes") or "",
        "available_subsets": avail_subsets,
    }
    if chosen.get("tcdb_cid"):
        out["tcdb_cid"] = chosen["tcdb_cid"]
    return out


def fast_checklist_lookup(
    set_df,
    set_name: str = "",
    q_txt: str = "",
    card_num: str = "",
    sub_hint: str = "",
    lim: int = 40,
    mtime_ns: Optional[int] = None,
) -> dict[str, Any]:
    """Sub-3ms checklist lookup using the mtime_ns-cached RAM index."""
    if set_df is None or set_df.empty:
        return {"subsets": ["Base"], "matches": [], "exact": None}

    norm_s = normalize_set_name(set_name) if set_name else ""
    # For global Master_Checklist (>50k rows) without a set filter, keep bounded pandas path
    if not norm_s and len(set_df) > 50000:
        raw_subs = [s for s in set_df["Subset"].dropna().unique().tolist() if str(s).strip()]
        subsets_sorted = list(dict.fromkeys((["Base"] if "Base" in raw_subs else []) + sorted(raw_subs)))
        view = set_df
        if q_txt:
            q_low = q_txt.strip().lower()
            q_no_hash = q_low.lstrip("#")
            mask = (
                view["Card Number"].astype(str).str.lower().str.contains(q_no_hash, regex=False, na=False)
                | view["Player"].astype(str).str.lower().str.contains(q_low, regex=False, na=False)
                | view["Team"].astype(str).str.lower().str.contains(q_low, regex=False, na=False)
            )
            view = view[mask]
        return {
            "subsets": subsets_sorted or ["Base"],
            "matches": build_checklist_lookup_matches(view, set_df, lim=lim),
            "exact": lookup_card_details(set_df, norm_s, card_num, sub_hint or None) if (norm_s and card_num) else None,
        }

    idx = get_or_build_checklist_ram_index(set_df, set_name=norm_s, mtime_ns=mtime_ns)
    exact_info = (
        _resolve_exact_card_from_ram_index(idx, norm_s, card_num, sub_hint)
        if (norm_s and card_num)
        else None
    )

    entries = idx["entries"]
    q_clean = str(q_txt or "").strip().lower()
    if not q_clean:
        return {
            "subsets": idx["subsets_sorted"],
            "matches": entries[:lim],
            "exact": exact_info,
        }

    q_no_hash = q_clean.lstrip("#")
    q_norm = norm(q_no_hash)
    cand_set: list[int] = []
    seen_idx: set[int] = set()

    for pref in (q_no_hash[:8], q_norm[:8]):
        if pref:
            for ei in idx["by_cn_prefix"].get(pref, ()):
                if ei not in seen_idx:
                    seen_idx.add(ei)
                    cand_set.append(ei)

    tokens = re.findall(r"[a-z0-9]+", q_clean)
    if tokens:
        tok_lists = [idx["by_player_token"].get(t[:6], ()) for t in tokens if t]
        if tok_lists and tok_lists[0]:
            if len(tok_lists) == 1:
                tok_cands = tok_lists[0]
            else:
                other_sets = [set(tl) for tl in tok_lists[1:]]
                tok_cands = [ei for ei in tok_lists[0] if all(ei in os_set for os_set in other_sets)]
            for ei in tok_cands:
                if ei not in seen_idx:
                    seen_idx.add(ei)
                    cand_set.append(ei)

    search_blobs = idx["search_blobs"]
    matches: list[dict[str, Any]] = []
    for ei in cand_set:
        cn_low, plr_low, tm_low = search_blobs[ei]
        if (q_no_hash and q_no_hash in cn_low) or (q_clean in plr_low) or (q_clean in tm_low):
            matches.append(entries[ei])
            if len(matches) >= lim:
                break

    if not matches and not cand_set and len(entries) <= 5000:
        for ei, (cn_low, plr_low, tm_low) in enumerate(search_blobs):
            if (q_no_hash and q_no_hash in cn_low) or (q_clean in plr_low) or (q_clean in tm_low):
                matches.append(entries[ei])
                if len(matches) >= lim:
                    break

    return {
        "subsets": idx["subsets_sorted"],
        "matches": matches,
        "exact": exact_info,
    }


def fast_parallel_options(
    set_df,
    set_name: str,
    card_number: str = "",
    subset_hint: str = "",
    player_hint: str = "",
    mtime_ns: Optional[int] = None,
) -> dict[str, Any]:
    """Sub-3ms parallel-options resolver backed by the RAM checklist index."""
    cn_clean = str(card_number or "").strip().lstrip("#")
    sub_clean = str(subset_hint or "").strip()
    plr_clean = str(player_hint or "").strip()

    if set_df is None or set_df.empty:
        return build_parallel_options_payload(
            set_df,
            set_name,
            card_number=cn_clean,
            subset_hint=sub_clean,
            player_hint=plr_clean,
        )

    idx = get_or_build_checklist_ram_index(set_df, set_name=set_name, mtime_ns=mtime_ns)
    known_roots = idx["known_roots"]
    req_root, _, req_is_base = (
        decompose_checklist_subset_and_parallel(sub_clean, "", known_insert_roots=known_roots)
        if sub_clean
        else ("", "", True)
    )

    cn_norm = norm(cn_clean)
    matched_rows = idx["exact_rows_by_cn"].get(cn_norm, []) if cn_norm else []
    if matched_rows:
        if plr_clean:
            plr_low = plr_clean.lower()
            plr_rows = [r for r in matched_rows if r["player"].lower() == plr_low]
            if plr_rows:
                matched_rows = plr_rows
        rows_by_root: dict[str, tuple[bool, list[tuple[str, str]]]] = {}
        for r in matched_rows:
            rk = r["root_key"]
            if rk not in rows_by_root:
                rows_by_root[rk] = (r["is_base"], [])
            rows_by_root[rk][1].append((r["eff_sub"], r["print_run"]))
    else:
        rows_by_root = idx["all_roots_options"]

    chosen_root = ""
    if sub_clean:
        target_rk = "Base" if req_is_base else req_root
        for rk in rows_by_root:
            if rk.lower() == target_rk.lower():
                chosen_root = rk
                break
    if not chosen_root:
        if "Base" in rows_by_root:
            chosen_root = "Base"
        elif rows_by_root:
            chosen_root = next(iter(rows_by_root))

    if chosen_root and chosen_root in rows_by_root:
        eff_is_base, pairs = rows_by_root[chosen_root]
        parallels_raw = [p[0] for p in pairs]
        print_runs = {p[0]: p[1] for p in pairs if p[1]}
    else:
        eff_is_base = req_is_base if sub_clean else True
        chosen_root = "Base" if eff_is_base else req_root
        parallels_raw = [chosen_root]
        print_runs = {}

    default_sub = "Base" if eff_is_base else chosen_root
    default_par = "Base" if eff_is_base else ""
    parallels_sorted = _sort_parallels_with_root_first(parallels_raw, default_sub)
    options_list = [
        {
            "name": p_name,
            "subset": p_name,
            "parallel": default_par if p_name.lower() == default_sub.lower() else p_name,
            "subsetRoot": chosen_root,
            "isInsertOnly": not eff_is_base,
            "printRun": print_runs.get(p_name, ""),
        }
        for p_name in parallels_sorted
    ]

    return {
        "ok": True,
        "success": True,
        "set": set_name,
        "cardNumber": cn_clean,
        "subsetRoot": chosen_root,
        "defaultSubset": default_sub,
        "defaultParallel": default_par,
        "isInsertOnly": not eff_is_base,
        "parallels": parallels_sorted,
        "options": options_list,
        "printRuns": print_runs,
        "totalCount": len(parallels_sorted),
    }


def _scan_set_library_dir_cached(s_dir: Path) -> list[tuple[Path, dict[str, Any]]]:
    try:
        mt_ns = int(s_dir.stat().st_mtime_ns)
    except OSError:
        return []
    key = str(s_dir)
    with _SET_LIB_DIR_CACHE_LOCK:
        cached = _SET_LIB_DIR_CACHE.get(key)
        if cached is not None and cached[0] == mt_ns:
            return cached[1]

    items: list[tuple[Path, dict[str, Any]]] = []
    try:
        for img_p in sorted(p for p in s_dir.iterdir() if _is_card_image_file(p, skip_corner_sheets=True)):
            parsed = parse_unified_card_filename(img_p.name)
            if parsed:
                items.append((img_p, parsed))
    except OSError:
        return []

    with _SET_LIB_DIR_CACHE_LOCK:
        _SET_LIB_DIR_CACHE[key] = (mt_ns, items)
    return items


def _is_prefix_tolerant_subset_match(disk_subset: str, target_subset: str, set_name: str) -> bool:
    if canonical_subset_key(disk_subset, set_name) == canonical_subset_key(target_subset, set_name):
        return True
    d_norm = norm(disk_subset or "")
    t_norm = norm(target_subset or "")
    if len(d_norm) >= 8 and len(t_norm) >= 8:
        if t_norm.startswith(d_norm) or d_norm.startswith(t_norm):
            return True
    return False


def resolve_template_reference_paths_tolerant(
    set_name: str,
    subset_name: str,
    card_number: str,
    *,
    tcdb_cid: str = "",
    reference_templates_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Resolves Front (`_F`) and Back (`_B`) Set Library reference images with:
      1. Exact `Core.database.resolve_template_reference_paths()` fast-path when both sides resolve.
      2. `TCDB<cid>` exact match (e.g. `[TCDB33550909]`) regardless of truncated `[Subset]` on disk.
      3. `(card_number + prefix-tolerant [Subset])` match so truncated disk names like
         `[1991_Topps_Baseball_35th_Anniversary_(Seri]` resolve cleanly.
    """
    empty_res: dict[str, Any] = {
        "front_rel": "",
        "back_rel": "",
        "front_abs": "",
        "back_abs": "",
        "match_kind": "none",
        "cid_tag": "",
    }
    set_clean = normalize_set_name(set_name)
    base_dir = reference_templates_dir or REFERENCE_TEMPLATES_DIR
    if not set_clean or not base_dir.exists():
        return empty_res

    base_res = empty_res
    if reference_templates_dir is None:
        base_res = dict(resolve_template_reference_paths(set_clean, subset_name, card_number) or empty_res)
        if base_res.get("match_kind") == "exact_card" and base_res.get("front_abs") and base_res.get("back_abs"):
            return base_res

    s_dir = base_dir / sanitize_filename_part(set_clean)
    if not s_dir.exists() or not s_dir.is_dir():
        target_s_key = canonical_set_key(set_clean)
        s_dir = next(
            (
                d for d in base_dir.iterdir()
                if d.is_dir()
                and d.name.lower() not in ("logs", "reports", ".verified_backups")
                and canonical_set_key(d.name.replace("_", " ")) == target_s_key
            ),
            None,
        )
    if s_dir is None or not s_dir.exists():
        return base_res

    target_cid = normalize_numeric_tcdb_cid(tcdb_cid)
    target_cnum_norm = norm(str(card_number or "").lstrip("#"))
    target_sub = str(subset_name or "Base").strip() or "Base"

    cid_f: Optional[Path] = None
    cid_b: Optional[Path] = None
    cid_tag_found = ""

    pref_f: Optional[Path] = None
    pref_b: Optional[Path] = None
    pref_cid = ""

    for img_p, parsed in _scan_set_library_dir_cached(s_dir):
        side_c = parsed["side"]
        id_tag = parsed["id_tag"]
        p_cid = parsed.get("cid") or ""

        if target_cid and p_cid == target_cid:
            if side_c == "F" and cid_f is None:
                cid_f = img_p
                cid_tag_found = id_tag
            elif side_c == "B" and cid_b is None:
                cid_b = img_p
                if not cid_tag_found:
                    cid_tag_found = id_tag
            if cid_f is not None and cid_b is not None:
                break
            continue

        if target_cnum_norm and norm(parsed["card_number"]) == target_cnum_norm:
            if _is_prefix_tolerant_subset_match(parsed["subset"], target_sub, set_clean):
                if side_c == "F" and pref_f is None:
                    pref_f = img_p
                    pref_cid = id_tag
                elif side_c == "B" and pref_b is None:
                    pref_b = img_p
                    if not pref_cid:
                        pref_cid = id_tag

    chosen_f = cid_f or pref_f
    chosen_b = cid_b or pref_b
    chosen_cid = cid_tag_found or pref_cid

    if chosen_f is not None or chosen_b is not None:
        return {
            "front_rel": chosen_f.relative_to(base_dir).as_posix() if chosen_f else base_res.get("front_rel", ""),
            "back_rel": chosen_b.relative_to(base_dir).as_posix() if chosen_b else base_res.get("back_rel", ""),
            "front_abs": str(chosen_f) if chosen_f else base_res.get("front_abs", ""),
            "back_abs": str(chosen_b) if chosen_b else base_res.get("back_abs", ""),
            "match_kind": "exact_card",
            "cid_tag": chosen_cid or base_res.get("cid_tag", ""),
        }

    return base_res


def _load_existing_batch_side_pil(
    b_dir: Path,
    row: dict[str, Any],
    m_entry: Optional[dict[str, Any]],
    side: str,
) -> Optional[Any]:
    """Loads an already-oriented Front (`F`) or Back (`B`) PIL RGB image for fast parallel re-detection."""
    from PIL import Image

    sku_s = str(row.get("SKU") or "").strip()
    col_name = "Front_File" if side == "F" else "Back_File"
    fname = str(row.get(col_name) or "").strip()

    # 1. Working `_F`/`_B` file inside batch dir if present
    if fname:
        cand_w = (b_dir / fname).resolve()
        if cand_w.is_relative_to(b_dir) and cand_w.is_file():
            try:
                with Image.open(cand_w) as im:
                    return im.convert("RGB")
            except Exception:
                pass

    # 2. Fast Stage-1 upright `.webp` preview (`_previews/<sku>_F.webp`)
    prev_p = _find_preview_file(b_dir, sku_s, side, m_entry)
    if prev_p is not None and prev_p.is_file():
        try:
            with Image.open(prev_p) as im:
                return im.convert("RGB")
        except Exception:
            pass

    # 3. Raw source file (`raw_front_path` / `raw_back_path`) rotated by recorded CW angle
    raw_key = "raw_front_path" if side == "F" else "raw_back_path"
    rot_key = "front_rotation_cw" if side == "F" else "back_rotation_cw"
    raw_s = str((m_entry or {}).get(raw_key) or "").strip()
    if raw_s:
        raw_p = Path(raw_s)
        if raw_p.is_file():
            try:
                with Image.open(raw_p) as im:
                    rgb = im.convert("RGB")
                rot_cw = int((m_entry or {}).get(rot_key) or 0) % 360
                if rot_cw == 90:
                    rgb = rgb.transpose(Image.Transpose.ROTATE_270)
                elif rot_cw == 180:
                    rgb = rgb.transpose(Image.Transpose.ROTATE_180)
                elif rot_cw == 270:
                    rgb = rgb.transpose(Image.Transpose.ROTATE_90)
                return rgb
            except Exception:
                pass
    return None


def redetect_batch_parallels(
    batches_dir: Path,
    b_name: str,
    skus: Optional[Sequence[str]] = None,
    *,
    force: bool = False,
    checklist_path: Optional[Path] = None,
    templates_dir: Optional[Path] = None,
    reviewed_dir: Optional[Path] = None,
    enqueue_stage2: bool = True,
    progress_callback: Optional[Callable[[int, int, dict[str, Any]], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> tuple[int, dict[str, Any]]:
    """
    Fast 1-click parallel re-detector for already-scanned uncommitted batches:
      - Whole-batch mode (`skus` omitted/empty): strictly skips `Manual_Override == True` AND
        rows where `Needs_Review == False` and `Subset_Parallel != 'Base'`.
      - Explicit SKU mode (`skus` provided): runs on selected SKUs while still skipping
        `Manual_Override == True` unless `force=True`.
      - Runs inner-card holder-margin stripping + Set Library parallel ref comparison + serial
        print-run narrowing on existing `_F`/`_B` scans without slow full OCR from scratch.
      - Patches `Subset_Parallel`, `Print_Run`, `Template_Similarity` / `Visual_Confidence`, and
        `Needs_Review` atomically under `<b_dir>/.manifest_flush.lock`, enqueues newly confirmed
        cards to `stage2_polish_queue`, and logs every upgraded parallel.
    """
    from Core.config import (
        CHECKLIST_PATH,
        REFERENCE_TEMPLATES_DIR,
        REVIEWED_CARDS_DIR,
        build_card_image_filenames,
        canonical_set_key,
        canonical_subset_key,
        format_print_run,
        interprocess_file_lock,
        norm,
    )
    from Core.database import load_master_checklist, normalize_set_name
    import Core.vision_grader as vg

    t0 = time.perf_counter()
    batches_root = Path(batches_dir).resolve()
    b_dir = (batches_root / str(b_name or "").strip()).resolve()
    if not b_name or not b_dir.is_relative_to(batches_root) or not b_dir.is_dir():
        return 404, {"ok": False, "success": False, "error": f"Batch not found: {b_name}"}

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.is_file():
        return 404, {"ok": False, "success": False, "error": f"Batch manifest not found: {b_name}"}

    fieldnames, rows = read_manifest_csv_rows(man_p)
    if not rows:
        return 200, {
            "ok": True,
            "success": True,
            "batch_name": b_name,
            "checked": 0,
            "upgraded": 0,
            "skipped_manual": 0,
            "skipped_confirmed_parallel": 0,
            "enqueued_stage2": 0,
            "upgrades": [],
        }

    items_meta = load_batch_items_metadata(b_dir)
    geom_map: dict[str, Any] = {}
    gm_p = b_dir / "batch_geometry_manifest.json"
    if gm_p.is_file():
        try:
            raw_gm = json.loads(gm_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw_gm, dict):
                geom_map = raw_gm
        except Exception:
            geom_map = {}

    req_skus = [str(s).strip().upper() for s in (skus or []) if str(s or "").strip()]
    req_set = set(req_skus)
    explicit_mode = bool(req_set)

    target_rows: list[dict[str, str]] = []
    skipped_manual = 0
    skipped_confirmed_parallel = 0

    for r in rows:
        sku_s = str(r.get("SKU") or "").strip()
        if not sku_s:
            continue
        if explicit_mode and sku_s.upper() not in req_set:
            continue

        is_manual = _parse_bool_flag(r.get("Manual_Override"))
        if is_manual and not (explicit_mode and force):
            skipped_manual += 1
            continue

        s_raw = normalize_set_name(str(r.get("Set") or "").strip())
        cn_raw = str(r.get("Card_Number") or "").strip().lstrip("#")
        plr_raw = str(r.get("Player") or "").strip()
        if not s_raw or not cn_raw or cn_raw == "0" or not plr_raw or plr_raw == "Unknown Player":
            continue

        cur_sub = str(r.get("Subset_Parallel") or r.get("Subset") or "Base").strip() or "Base"
        needs_rev_cur = _parse_bool_flag(r.get("Needs_Review"))
        if not explicit_mode:
            # Whole-batch guard: never overwrite user-confirmed non-Base cards!
            if not needs_rev_cur and canonical_subset_key(cur_sub, s_raw) != "BASE":
                skipped_confirmed_parallel += 1
                continue

        target_rows.append(r)

    if not target_rows:
        msg_none = (
            f"🎨 Re-Detect Parallels ({b_name}): 0 eligible cards "
            f"(skipped {skipped_manual} Manual_Override, {skipped_confirmed_parallel} confirmed non-Base)."
        )
        if log_cb:
            log_cb(msg_none)
        return 200, {
            "ok": True,
            "success": True,
            "batch_name": b_name,
            "checked": 0,
            "upgraded": 0,
            "skipped_manual": skipped_manual,
            "skipped_confirmed_parallel": skipped_confirmed_parallel,
            "enqueued_stage2": 0,
            "upgrades": [],
        }

    if log_cb:
        log_cb(
            f"[0/{len(target_rows)}] Initializing Re-Detect Parallels for '{b_name}' "
            f"({len(target_rows):,} eligible, skipped {skipped_manual} Manual_Override, "
            f"{skipped_confirmed_parallel} confirmed non-Base)..."
        )

    eff_chk_p = Path(checklist_path) if checklist_path is not None else Path(CHECKLIST_PATH)
    eff_tmpl_d = Path(templates_dir) if templates_dir is not None else Path(REFERENCE_TEMPLATES_DIR)
    eff_rev_d = Path(reviewed_dir) if reviewed_dir is not None else Path(REVIEWED_CARDS_DIR)

    target_sets = sorted({
        normalize_set_name(str(r.get("Set") or "").strip())
        for r in target_rows
        if str(r.get("Set") or "").strip()
    })
    target_set_keys = {canonical_set_key(s) for s in target_sets if canonical_set_key(s)}

    root_df, parallels_map, ordinary_roots, print_run_map = load_master_checklist(eff_chk_p, force_reload=False)
    by_set_and_card_num: dict[tuple[str, str], list[dict[str, str]]] = {}
    if root_df is not None and not root_df.empty and target_set_keys:
        if "Set" in root_df.columns:
            set_series = root_df["Set"].astype(str).map(lambda s: canonical_set_key(normalize_set_name(s)))
            scoped_df = root_df[set_series.isin(target_set_keys)]
        else:
            scoped_df = root_df.iloc[0:0]
        for _, chk_r in scoped_df.iterrows():
            sk_c = canonical_set_key(normalize_set_name(str(chk_r.get("Set") or "")))
            cn_c = norm(str(chk_r.get("Card Number") or "").strip().lstrip("#"))
            if sk_c and cn_c:
                by_set_and_card_num.setdefault((sk_c, cn_c), []).append({
                    "Subset": str(chk_r.get("Subset") or "").strip(),
                    "Print Run": str(chk_r.get("Print Run") or "").strip(),
                })

    scope_rules = [{"set": s, "mode": "all"} for s in target_sets] if target_sets else None
    template_catalog, reviewed_by_card, reviewed_parallels = vg.index_set_templates_and_reviewed_cards(
        eff_tmpl_d,
        eff_rev_d,
        lazy_vectors=True,
        scope_filters=scope_rules,
    )
    for ts in target_sets:
        for sd in vg._iter_reference_set_dirs(ts, eff_tmpl_d):
            vg._scan_reference_dir_into_tolerant_index(sd)

    if log_cb:
        log_cb(
            f"🎨 Re-Detecting Parallels on {len(target_rows):,} card(s) in '{b_name}' "
            f"across {len(target_sets)} set(s) (CPU + border LAB/histogram + cached refs)..."
        )

    batch_is_tl = "toploader" in b_name.lower() or b_name.upper().startswith("TL")
    computed_patches: dict[str, dict[str, Any]] = {}
    upgrades_list: list[dict[str, Any]] = []
    total_t = len(target_rows)

    for idx_i, r in enumerate(target_rows, 1):
        sku_s = str(r.get("SKU") or "").strip()
        m_e = items_meta.get(sku_s) if isinstance(items_meta.get(sku_s), dict) else {}
        g_e = geom_map.get(sku_s) if isinstance(geom_map.get(sku_s), dict) else {}

        f_im = _load_existing_batch_side_pil(b_dir, r, m_e, "F")
        if f_im is None:
            if progress_callback:
                progress_callback(idx_i, total_t, dict(r))
            continue
        b_im = _load_existing_batch_side_pil(b_dir, r, m_e, "B")

        s_name = normalize_set_name(str(r.get("Set") or "").strip())
        cnum_s = str(r.get("Card_Number") or "").strip().lstrip("#")
        plr_s = str(r.get("Player") or "").strip()
        old_sub = str(r.get("Subset_Parallel") or r.get("Subset") or "Base").strip() or "Base"
        old_pr = format_print_run(str(r.get("Print_Run") or ""))
        old_needs_rev = _parse_bool_flag(r.get("Needs_Review"))
        old_rev_rsn = str(r.get("Review_Reason") or "")
        try:
            old_sim = float(r.get("Visual_Confidence") or r.get("Template_Similarity") or m_e.get("id_vis_sim") or 0.0)
        except Exception:
            old_sim = 0.0

        # Gather valid subsets from checklist + row + disk Set Library parallel refs
        s_key = canonical_set_key(s_name)
        n_cn = norm(cnum_s)
        n_plr = norm(plr_s)
        v_subs = list(
            parallels_map.get((s_name, n_cn, n_plr))
            or parallels_map.get((s_name, cnum_s, plr_s))
            or []
        )
        for sib_r in by_set_and_card_num.get((s_key, n_cn), ()):
            sb_s = str(sib_r.get("Subset") or "").strip()
            if sb_s and sb_s not in v_subs:
                v_subs.append(sb_s)
        for row_vs in str(r.get("Valid_Checklist_Subsets") or "").split("|"):
            rv_s = row_vs.strip()
            if rv_s and rv_s not in v_subs:
                v_subs.append(rv_s)
        if old_sub not in v_subs:
            v_subs.insert(0, old_sub)

        disk_refs = vg.collect_reference_variants_for_card(
            s_name,
            cnum_s,
            template_catalog=template_catalog,
            reviewed_by_card=reviewed_by_card,
            templates_dir=eff_tmpl_d,
            allow_disk_scan=False,
        )
        for d_rf in disk_refs:
            d_sub = str(d_rf.get("subset") or "").strip()
            if d_sub and not any(vg._subset_tolerant_eq(d_sub, vs_x, s_name) for vs_x in v_subs):
                v_subs.append(d_sub)

        holder_hint = str(
            g_e.get("holder_type")
            or m_e.get("holder_type")
            or ("toploader" if (batch_is_tl or str(r.get("Source_PDF") or "").upper().startswith("TL_")) else "auto")
        )
        ocr_sig_str = str(r.get("OCR_Signals") or "")
        known_sn = old_pr or (vg._parse_serial_denominator_from_lines([ocr_sig_str]) or "")
        has_num_subs = any(
            bool(
                vg._extract_subset_print_run_denom(
                    s_c,
                    print_run_map.get((s_name, s_c, n_cn))
                    or print_run_map.get((s_name, s_c, cnum_s))
                    or "",
                )
            )
            or s_c.strip().upper() == "GOLD"
            for s_c in v_subs
        )
        scan_stamp_band = bool(not known_sn and has_num_subs)
        back_stamp_lines: list[str] = [ocr_sig_str] if ocr_sig_str else []
        if scan_stamp_band and b_im is not None:
            try:
                bw, bh = b_im.size
                b_np = np.array(b_im.resize((max(80, min(900, bw)), max(80, min(900, bh)))))
                b_sh = b_np.shape[0]
                for b_band in (b_np[: int(b_sh * 0.25), :], b_np[int(b_sh * 0.72) :, :]):
                    if b_band.size > 0:
                        back_stamp_lines.extend(vg._run_rapidocr_lines(b_band))
            except Exception:
                pass

        par_res = vg.detect_parallel_variant(
            front_img=f_im,
            back_img=b_im,
            set_name=s_name,
            card_number=cnum_s,
            current_subset=old_sub,
            valid_subsets=v_subs,
            ordinary_roots=ordinary_roots,
            template_catalog=template_catalog,
            reviewed_by_card=reviewed_by_card,
            reviewed_parallels=reviewed_parallels,
            back_ocr_blob=norm(ocr_sig_str),
            back_ocr_lines=back_stamp_lines,
            print_run_map=print_run_map,
            detected_serial_denom=known_sn or None,
            card_attributes=str(r.get("Attributes") or ""),
            holder_type=holder_hint,
            card_size_override=str(r.get("Card_Size") or "auto"),
            base_vis_sim=old_sim,
            vis_confirm_thresh=0.75,
            templates_dir=eff_tmpl_d,
            disk_parallel_refs=disk_refs,
            scan_front_for_stamp=scan_stamp_band,
            allow_neural=False,
        )

        new_sub = str(par_res.get("subset") or old_sub).strip() or old_sub
        det_sn = format_print_run(str(par_res.get("detected_serial_denom") or known_sn or ""))
        chk_pr = (
            print_run_map.get((s_name, new_sub, n_cn))
            or print_run_map.get((s_name, new_sub, cnum_s))
            or det_sn
            or ""
        )
        if not chk_pr and canonical_subset_key(new_sub, s_name) != "BASE":
            for sib_r in by_set_and_card_num.get((s_key, n_cn), ()):
                if canonical_subset_key(sib_r.get("Subset") or "Base", s_name) == canonical_subset_key(new_sub, s_name):
                    if sib_r.get("Print Run"):
                        chk_pr = str(sib_r["Print Run"])
                        break
        new_pr = "" if canonical_subset_key(new_sub, s_name) == "BASE" else format_print_run(chk_pr)

        par_score = float(par_res.get("score") or 0.0)
        lifted_vis = float(par_res.get("lifted_vis_sim") or 0.0)
        new_vis_sim = round(max(old_sim, lifted_vis, par_score if par_res.get("clear_low_vis_sim") else 0.0), 4)

        rev_tokens = [t.strip() for t in old_rev_rsn.split(",") if t.strip()]
        if par_res.get("clear_low_vis_sim") or new_vis_sim >= 0.75:
            rev_tokens = [t for t in rev_tokens if t not in ("low_vis_sim", "parallel_ambiguous", "tier3_reread", "needs_verification")]
        if par_res.get("is_ambiguous") and canonical_subset_key(new_sub, s_name) != "BASE":
            if "parallel_ambiguous" not in rev_tokens:
                rev_tokens.append("parallel_ambiguous")

        is_non_root_new = (
            canonical_subset_key(new_sub, s_name) != "BASE"
            and new_sub not in (ordinary_roots or set())
        )
        verified_par_lock = bool(par_res.get("verified_parallel_lock"))
        if is_non_root_new and not verified_par_lock:
            if "parallel_verify_required" not in rev_tokens:
                rev_tokens.append("parallel_verify_required")

        if is_non_root_new and not verified_par_lock:
            new_needs_rev = True
        elif par_res.get("clear_low_vis_sim") and not rev_tokens and not par_res.get("is_ambiguous"):
            new_needs_rev = False
        elif par_res.get("is_ambiguous") and canonical_subset_key(new_sub, s_name) != "BASE":
            new_needs_rev = True
        else:
            new_needs_rev = bool(rev_tokens) if old_needs_rev else False

        sub_changed = canonical_subset_key(new_sub, s_name) != canonical_subset_key(old_sub, s_name)
        pr_changed = new_pr != old_pr
        vis_changed = abs(new_vis_sim - old_sim) >= 0.005
        rev_changed = new_needs_rev != old_needs_rev

        if sub_changed or pr_changed or vis_changed or rev_changed:
            computed_patches[sku_s] = {
                "old_sub": old_sub,
                "new_sub": new_sub,
                "old_pr": old_pr,
                "new_pr": new_pr,
                "new_vis_sim": new_vis_sim,
                "par_score": round(par_score, 4) if par_score > 0 else None,
                "new_needs_rev": new_needs_rev,
                "new_rev_reason": ",".join(dict.fromkeys(rev_tokens)) if new_needs_rev else "",
                "top3_str": str(par_res.get("top3_str") or ""),
                "front_rel": str(par_res.get("front_rel") or ""),
                "back_rel": str(par_res.get("back_rel") or ""),
                "sub_changed": sub_changed,
                "cnum": cnum_s,
                "player": plr_s,
                "set_name": s_name,
            }

        if progress_callback:
            preview_row = dict(r)
            if sku_s in computed_patches:
                preview_row["Subset_Parallel"] = new_sub
                preview_row["Print_Run"] = new_pr
                preview_row["Template_Similarity"] = f"{new_vis_sim:.3f}"
                preview_row["Needs_Review"] = "True" if new_needs_rev else "False"
            progress_callback(idx_i, total_t, preview_row)

    newly_confirmed_skus: list[str] = []
    if computed_patches:
        with _get_batch_lock(b_dir), interprocess_file_lock(b_dir / ".manifest_flush.lock", timeout=30.0):
            lat_fields, lat_rows = read_manifest_csv_rows(man_p)
            lat_meta = load_batch_items_metadata(b_dir)
            meta_dirty = False

            for r_lat in lat_rows:
                sk_l = str(r_lat.get("SKU") or "").strip()
                patch = computed_patches.get(sk_l)
                if patch is None:
                    continue
                if _parse_bool_flag(r_lat.get("Manual_Override")) and not (explicit_mode and force):
                    skipped_manual += 1
                    continue

                was_rev = _parse_bool_flag(r_lat.get("Needs_Review"))
                r_lat["Subset_Parallel"] = patch["new_sub"]
                if "Subset" in lat_fields:
                    r_lat["Subset"] = patch["new_sub"]
                r_lat["Print_Run"] = patch["new_pr"]
                r_lat["Template_Similarity"] = f"{patch['new_vis_sim']:.3f}"
                if "Visual_Confidence" in lat_fields:
                    r_lat["Visual_Confidence"] = f"{patch['new_vis_sim']:.3f}"
                if patch["top3_str"] and "Top_3_Template_Candidates" in lat_fields:
                    r_lat["Top_3_Template_Candidates"] = patch["top3_str"]
                if patch["front_rel"] and "Matched_Template_Front" in lat_fields:
                    r_lat["Matched_Template_Front"] = patch["front_rel"]
                if patch["back_rel"] and "Matched_Template_Back" in lat_fields:
                    r_lat["Matched_Template_Back"] = patch["back_rel"]
                r_lat["Needs_Review"] = "True" if patch["new_needs_rev"] else "False"
                if "Review_Reason" in lat_fields:
                    r_lat["Review_Reason"] = patch["new_rev_reason"]

                m_lat = lat_meta.setdefault(sk_l, {"sku": sk_l, "batch_name": b_name})
                m_lat["id_vis_sim"] = patch["new_vis_sim"]
                if patch["par_score"] is not None:
                    m_lat["parallel_conf"] = patch["par_score"]
                if patch["sub_changed"]:
                    f_ext = _extract_img_ext(
                        str(r_lat.get("Front_File") or m_lat.get("raw_front_path") or ""), ".jpg"
                    )
                    new_ff, new_bf, _ = build_card_image_filenames(
                        patch["set_name"], patch["new_sub"], patch["cnum"], patch["player"], sk_l, ext=f_ext
                    )
                    if m_lat.get("fast_id_only") or m_lat.get("pending_rename"):
                        r_lat["Front_File"] = new_ff
                        r_lat["Back_File"] = new_bf
                        m_lat["deferred_front_file"] = new_ff
                        m_lat["deferred_back_file"] = new_bf
                        m_lat["pending_rename"] = True
                meta_dirty = True

                if patch["sub_changed"] or patch["old_pr"] != patch["new_pr"]:
                    pr_sfx = f" (/{patch['new_pr']})" if patch["new_pr"] else ""
                    log_line = (
                        f"  🎨 #{patch['cnum']} {patch['player']}: "
                        f"[{patch['old_sub']}] -> [{patch['new_sub']}]{pr_sfx} | Vis {patch['new_vis_sim']:.3f}"
                    )
                    upgrades_list.append({
                        "sku": sk_l,
                        "card_number": f"#{patch['cnum']}",
                        "player": patch["player"],
                        "old_subset": patch["old_sub"],
                        "new_subset": patch["new_sub"],
                        "print_run": patch["new_pr"],
                        "visual_confidence": patch["new_vis_sim"],
                        "needs_review": patch["new_needs_rev"],
                    })
                    if log_cb:
                        log_cb(log_line)

                if (was_rev or not str(r_lat.get("Est_PSA") or "").strip()) and not patch["new_needs_rev"]:
                    if str(r_lat.get("Is_Graded") or "False").strip().lower() != "true":
                        newly_confirmed_skus.append(sk_l)

            write_manifest_csv_rows(man_p, lat_fields, lat_rows)
            if meta_dirty:
                save_batch_items_metadata(b_dir, lat_meta)

    enqueued_s2 = 0
    if enqueue_stage2 and newly_confirmed_skus:
        try:
            from Core.global_scan_queue import enqueue_stage2_polish

            s2_res = enqueue_stage2_polish(
                b_name,
                newly_confirmed_skus,
                source="redetect_parallels",
                out_dir=b_dir,
                start_workers=False,
            )
            enqueued_s2 = int(s2_res.get("enqueued", 0) or 0)
        except Exception:
            enqueued_s2 = 0

    elapsed_s = round(time.perf_counter() - t0, 3)
    if log_cb:
        log_cb(
            f"✅ Re-Detect Parallels finished on '{b_name}' in {elapsed_s:.2f}s: "
            f"{len(upgrades_list)} parallel(s) upgraded across {len(target_rows)} checked card(s) "
            f"({enqueued_s2} enqueued to Stage-2 grading)."
        )

    return 200, {
        "ok": True,
        "success": True,
        "batch_name": b_name,
        "checked": len(target_rows),
        "upgraded": len(upgrades_list),
        "patched": len(computed_patches),
        "skipped_manual": skipped_manual,
        "skipped_confirmed_parallel": skipped_confirmed_parallel,
        "enqueued_stage2": enqueued_s2,
        "elapsed_s": elapsed_s,
        "upgrades": upgrades_list,
    }


# ==============================================================================
# v0.28 COPY-STACK KICK-OUT, MERGE & ON-DEMAND CARDSIGHTAI HELPERS
# ==============================================================================
def _ensure_stack_columns_in_fieldnames(fieldnames: list[str]) -> list[str]:
    from Core.copy_stacker import STACK_MANIFEST_COLUMNS

    out = list(fieldnames)
    for col in STACK_MANIFEST_COLUMNS:
        if col not in out:
            out.append(col)
    return out


def _row_scan_order_tuple(row: dict[str, Any], fallback_idx: int = 0) -> tuple[int, str]:
    try:
        so = int(str(row.get("Scan_Order") or "").strip())
    except Exception:
        so = fallback_idx + 1
    return (so, str(row.get("SKU") or "").strip())


def _sync_member_filenames_preserving_own_assets(
    b_dir: Path,
    row: dict[str, str],
    m_entry: dict[str, Any],
    *,
    set_name: str,
    subset_name: str,
    card_number: str,
    player_name: str,
) -> None:
    """
    Updates `Front_File` / `Back_File` / `Corners_File` (and renames existing materialized
    working files inside `b_dir` if present) using `row['SKU']` so every stack member retains
    its own unique SKU and its own `_F`/`_B`/`_C` files.
    """
    sku_s = str(row.get("SKU") or "").strip()
    if not sku_s:
        return
    clean_cnum = str(card_number or "").strip().lstrip("#") or "0"
    clean_sub = str(subset_name or "Base").strip() or "Base"
    clean_plr = str(player_name or "Unknown Player").strip() or "Unknown Player"
    old_f = str(row.get("Front_File") or "").strip()
    old_b = str(row.get("Back_File") or "").strip()
    old_c = str(row.get("Corners_File") or "").strip()

    f_ext = _extract_img_ext(old_f or str(m_entry.get("raw_front_path") or ""), ".jpg")
    new_ff, new_bf, new_cf = build_card_image_filenames(
        set_name or "Unknown Set",
        clean_sub,
        clean_cnum,
        clean_plr,
        sku_s,
        ext=f_ext,
    )

    # Rename materialized working files in b_dir if they exist on disk
    for old_fn, new_fn in ((old_f, new_ff), (old_b, new_bf)):
        if old_fn and new_fn and old_fn != new_fn:
            src_p = b_dir / old_fn
            dst_p = b_dir / new_fn
            if src_p.is_file() and not dst_p.exists():
                try:
                    os.replace(str(src_p), str(dst_p))
                except OSError:
                    pass
    if old_c and new_cf and old_c != new_cf:
        src_c = b_dir / old_c
        dst_c = b_dir / new_cf
        if src_c.is_file() and not dst_c.exists():
            try:
                os.replace(str(src_c), str(dst_c))
                row["Corners_File"] = new_cf
            except OSError:
                pass
        elif old_c and not (b_dir / old_c).is_file():
            # Keep empty if ungraded
            if not str(row.get("Est_PSA") or "").strip():
                row["Corners_File"] = ""

    row["Front_File"] = new_ff
    row["Back_File"] = new_bf
    m_entry["deferred_front_file"] = new_ff
    m_entry["deferred_back_file"] = new_bf
    if m_entry.get("fast_id_only") or not (b_dir / new_ff).is_file():
        m_entry["pending_rename"] = True


def _sync_sqlite_stack_rows(
    batch_name: str,
    rows_by_sku: dict[str, dict[str, str]],
    items_meta: dict[str, dict[str, Any]],
    touched_skus: Sequence[str],
    *,
    db_path: Optional[Path] = None,
) -> None:
    """Keeps `scan_card_items` stack & manifest JSON columns in sync with disk manifest updates."""
    if not touched_skus:
        return
    try:
        from Core.global_scan_queue import _open_queue_db, resolve_queue_db_path

        eff_db = resolve_queue_db_path(db_path)
        if not eff_db.is_file():
            return
        conn = _open_queue_db(eff_db, ensure_schema=True)
        try:
            with conn:
                for sk in touched_skus:
                    r = rows_by_sku.get(sk)
                    if r is None:
                        continue
                    im = items_meta.get(sk) or {}
                    st_id = str(r.get("Stack_ID") or im.get("stack_id") or "")
                    st_role = str(r.get("Stack_Role") or im.get("stack_role") or "leader")
                    try:
                        st_seq = int(r.get("Stack_Seq") or im.get("stack_seq") or 1)
                    except Exception:
                        st_seq = 1
                    try:
                        st_cnt = int(r.get("Stack_Count") or im.get("stack_count") or 1)
                    except Exception:
                        st_cnt = 1
                    excl_json = str(r.get("Excluded_Identities") or "[]") or "[]"
                    unk_int = 1 if _parse_bool_flag(r.get("Unknown_Card")) else 0
                    conn.execute(
                        """
                        UPDATE scan_card_items
                        SET stack_id = ?,
                            stack_role = ?,
                            stack_seq = ?,
                            stack_count = ?,
                            excluded_identities_json = ?,
                            unknown_card = ?,
                            manifest_row_json = ?,
                            item_metadata_json = ?
                        WHERE batch_name = ? AND UPPER(TRIM(preassigned_sku)) = ?
                        """,
                        (
                            st_id,
                            st_role,
                            st_seq,
                            st_cnt,
                            excl_json,
                            unk_int,
                            json.dumps(r, ensure_ascii=False),
                            json.dumps(im, ensure_ascii=False, default=str),
                            batch_name,
                            sk.strip().upper(),
                        ),
                    )
        finally:
            conn.close()
    except Exception:
        pass


def _reidentify_single_batch_card_with_exclusions(
    b_dir: Path,
    b_name: str,
    row: dict[str, str],
    m_entry: dict[str, Any],
    excluded_identities: list[dict[str, str]],
    *,
    checklist_path: Optional[Path] = None,
    templates_dir: Optional[Path] = None,
    reviewed_dir: Optional[Path] = None,
    reidentify_fn: Optional[Callable[..., dict[str, Any]]] = None,
) -> dict[str, Any]:
    """
    Runs immediate re-identification on a single SKU with `excluded_identities` masked out
    of ALL candidate pools (`root_df`, `parallels_map`, `catalog_mmap`, and `vision_grader`).
    """
    from Core.config import CHECKLIST_PATH, REFERENCE_TEMPLATES_DIR, REVIEWED_CARDS_DIR
    from Core.copy_stacker import (
        filter_candidates_by_excluded_identities,
        identity_matches_exclusion,
    )
    from Core.database import load_master_checklist
    import Core.vision_grader as vg

    sku_s = str(row.get("SKU") or "").strip()
    front_pil = _load_existing_batch_side_pil(b_dir, row, m_entry, "F")
    back_pil = _load_existing_batch_side_pil(b_dir, row, m_entry, "B") or front_pil

    if callable(reidentify_fn):
        custom_res = reidentify_fn(
            sku=sku_s,
            batch_name=b_name,
            front_img=front_pil,
            back_img=back_pil,
            row=dict(row),
            excluded_identities=list(excluded_identities),
        )
        if isinstance(custom_res, dict):
            return custom_res

    eff_chk_p = Path(checklist_path) if checklist_path is not None else Path(CHECKLIST_PATH)
    eff_tmpl_d = Path(templates_dir) if templates_dir is not None else Path(REFERENCE_TEMPLATES_DIR)
    eff_rev_d = Path(reviewed_dir) if reviewed_dir is not None else Path(REVIEWED_CARDS_DIR)

    root_df, parallels_map, ordinary_roots, print_run_map = load_master_checklist(eff_chk_p, force_reload=False)
    masked_root_df, masked_pmap = filter_candidates_by_excluded_identities(
        root_df,
        parallels_map,
        excluded_identities,
    )

    if front_pil is None:
        # Fallback checklist resolution if image is absent in a pure metadata test
        if masked_root_df is not None and not masked_root_df.empty:
            cur_cnum = str(row.get("Card_Number") or "").strip().lstrip("#")
            c_col = "Card Number" if "Card Number" in masked_root_df.columns else "Card_Number"
            cand_df = masked_root_df
            if cur_cnum and c_col in masked_root_df.columns:
                sub_m = masked_root_df[
                    masked_root_df[c_col].astype(str).str.strip().str.lstrip("#").str.upper() == cur_cnum.upper()
                ]
                if not sub_m.empty:
                    cand_df = sub_m
            r0 = cand_df.iloc[0]
            return {
                "Set": normalize_set_name(str(r0.get("Set") or "")),
                "Subset": str(r0.get("Subset") or "Base"),
                "Card_Number": str(r0.get(c_col) or "0").strip().lstrip("#"),
                "Player": str(r0.get("Player") or "Unknown Player"),
                "Team": str(r0.get("Team") or ""),
                "Print_Run": str(r0.get("Print Run") or ""),
                "Needs_Review": True,
                "Review_Reason": "kick_out_reidentified",
                "Unknown_Card": False,
            }
        return {
            "Set": "Unknown Set",
            "Subset": "Unknown",
            "Card_Number": "0",
            "Player": "Unknown Card",
            "Team": "",
            "Print_Run": "",
            "Needs_Review": True,
            "Review_Reason": "unknown_after_kick_out",
            "Unknown_Card": True,
        }

    template_catalog, reviewed_by_card, reviewed_parallels = vg.index_set_templates_and_reviewed_cards(
        eff_tmpl_d,
        eff_rev_d,
        lazy_vectors=True,
    )
    # Also mask excluded identities from template_catalog and reviewed_by_card
    if isinstance(template_catalog, dict) and excluded_identities:
        template_catalog = {
            k: v
            for k, v in template_catalog.items()
            if not (
                isinstance(k, tuple)
                and len(k) >= 3
                and identity_matches_exclusion(
                    {"Set": k[0], "Subset_Parallel": k[1], "Card_Number": k[2], "Player": ""},
                    excluded_identities,
                )
            )
        }
    if isinstance(reviewed_by_card, dict) and excluded_identities:
        reviewed_by_card = {
            k: v
            for k, v in reviewed_by_card.items()
            if not (
                isinstance(k, tuple)
                and len(k) >= 3
                and identity_matches_exclusion(
                    {"Set": k[0], "Subset_Parallel": k[1], "Card_Number": k[2], "Player": ""},
                    excluded_identities,
                )
            )
        }

    _, ocr_bundle = vg.extract_back_ocr_and_orient(back_pil, preferred_angle=0)
    f_box = vg.detect_physical_card_box(front_pil)
    b_box = vg.detect_physical_card_box(back_pil)

    from Core.batch_processor import _call_with_supported_kwargs

    id_res = _call_with_supported_kwargs(
        vg.identify_and_verify_card_pipeline,
        front_img=front_pil,
        back_oriented=back_pil,
        front_box=f_box,
        back_box=b_box,
        ocr_bundle=ocr_bundle,
        active_root_df=masked_root_df,
        full_root_df=masked_root_df,
        parallels_map=masked_pmap or {},
        ordinary_roots=ordinary_roots,
        template_catalog=template_catalog,
        reviewed_by_card=reviewed_by_card,
        reviewed_parallels=reviewed_parallels,
        clean_locked_set="",
        clean_locked_subset="",
        scope_filters=None,
        parallel_heavy_mode=False,
        stamped_pr=None,
        batch_visual_memory={},
        print_run_map=print_run_map,
        excluded_identities=excluded_identities,
        allow_cardsight=False,
        source_hint=f"{b_name}/{sku_s}",
    )

    # Final safety guard: never allow an excluded identity to survive re-identification
    cand_check = {
        "Set": id_res.get("Set", ""),
        "Subset_Parallel": id_res.get("Subset") or id_res.get("Subset_Parallel") or "Base",
        "Card_Number": id_res.get("Card_Number", ""),
        "Player": id_res.get("Player", ""),
    }
    if identity_matches_exclusion(cand_check, excluded_identities):
        if masked_root_df is not None and not masked_root_df.empty:
            c_col = "Card Number" if "Card Number" in masked_root_df.columns else "Card_Number"
            cur_cn = str(cand_check["Card_Number"] or "").strip().lstrip("#")
            alt_df = masked_root_df[
                masked_root_df[c_col].astype(str).str.strip().str.lstrip("#").str.upper() == cur_cn.upper()
            ]
            if not alt_df.empty:
                r0 = alt_df.iloc[0]
                return {
                    "Set": normalize_set_name(str(r0.get("Set") or "")),
                    "Subset": str(r0.get("Subset") or "Base"),
                    "Card_Number": str(r0.get(c_col) or cur_cn).strip().lstrip("#"),
                    "Player": str(r0.get("Player") or "Unknown Player"),
                    "Team": str(r0.get("Team") or ""),
                    "Print_Run": str(r0.get("Print Run") or ""),
                    "Needs_Review": True,
                    "Review_Reason": "kick_out_masked_fallback",
                    "Unknown_Card": False,
                }
        return {
            "Set": "Unknown Set",
            "Subset": "Unknown",
            "Card_Number": "0",
            "Player": "Unknown Card",
            "Team": "",
            "Print_Run": "",
            "Needs_Review": True,
            "Review_Reason": "excluded_all_candidates",
            "Unknown_Card": True,
        }
    return id_res


def _apply_reidentified_result_to_row(
    b_dir: Path,
    row: dict[str, str],
    m_entry: dict[str, Any],
    id_res: dict[str, Any],
) -> None:
    unk_flag = bool(id_res.get("Unknown_Card")) or (
        str(id_res.get("Set") or "").strip() == "Unknown Set"
        and str(id_res.get("Player") or "").strip() in ("Unknown Card", "Unknown Player", "")
    )
    if unk_flag:
        set_nm = "Unknown Set"
        sub_nm = "Unknown"
        cnum_clean = str(id_res.get("Card_Number") or "0").strip().lstrip("#") or "0"
        plr_nm = "Unknown Card"
        team_nm = ""
        pr_nm = ""
        needs_rev = True
        rev_rsn = str(id_res.get("Review_Reason") or "unknown_card_abstinence")
    else:
        set_nm = normalize_set_name(str(id_res.get("Set") or row.get("Set") or ""))
        sub_nm = str(id_res.get("Subset_Parallel") or id_res.get("Subset") or "Base").strip() or "Base"
        cnum_clean = str(id_res.get("Card_Number") or row.get("Card_Number") or "0").strip().lstrip("#") or "0"
        plr_nm = str(id_res.get("Player") or "Unknown Player").strip() or "Unknown Player"
        team_nm = str(id_res.get("Team") or "").strip()
        pr_nm = format_print_run(id_res.get("Print_Run") or id_res.get("print_run") or "")
        needs_rev = bool(id_res.get("Needs_Review", False))
        rev_rsn = str(id_res.get("Review_Reason") or "") if needs_rev else ""

    row["Set"] = set_nm
    row["Subset_Parallel"] = sub_nm
    row["Card_Number"] = f"#{cnum_clean}"
    row["Player"] = plr_nm
    row["Team"] = team_nm
    row["Print_Run"] = pr_nm
    row["Unknown_Card"] = "True" if unk_flag else "False"
    row["Needs_Review"] = "True" if needs_rev else "False"
    row["Review_Reason"] = rev_rsn
    if id_res.get("OCR_Signals"):
        row["OCR_Signals"] = str(id_res["OCR_Signals"])
    if id_res.get("OCR_Confidence") is not None:
        row["OCR_Confidence"] = str(id_res["OCR_Confidence"])
    if id_res.get("Template_Similarity") is not None:
        try:
            sim_f = float(id_res["Template_Similarity"])
            row["Template_Similarity"] = f"{sim_f:.3f}"
            m_entry["id_vis_sim"] = round(sim_f, 4)
        except Exception:
            pass
    m_entry["unknown_card"] = unk_flag

    _sync_member_filenames_preserving_own_assets(
        b_dir,
        row,
        m_entry,
        set_name=set_nm,
        subset_name=sub_nm,
        card_number=cnum_clean,
        player_name=plr_nm,
    )


def kick_out_batch_stack_sku(
    batches_dir: Path,
    b_name: str,
    sku: str,
    *,
    reidentify: bool = True,
    db_path: Optional[Path] = None,
    checklist_path: Optional[Path] = None,
    templates_dir: Optional[Path] = None,
    reviewed_dir: Optional[Path] = None,
    reidentify_fn: Optional[Callable[..., dict[str, Any]]] = None,
) -> tuple[int, dict[str, Any]]:
    """
    `POST /api/batches/stacks/kick-out`:
      - Detaches `sku` into its own standalone stack (`Stack_Role="leader"`, `Stack_Count=1`, `Stack_Seq=1`, fresh `Stack_ID`).
      - Updates the remaining former stack's `Stack_Count` & `Stack_Seq` (promoting the next member to `"leader"`
        if the former leader was kicked out).
      - Appends the former stack's `{"Set", "Subset_Parallel", "Card_Number", "Player"}` to `sku`'s `Excluded_Identities`.
      - When `reidentify=True`, immediately re-identifies `sku` with `Excluded_Identities` masked out of ALL candidate pools.
    """
    from Core.copy_stacker import (
        append_excluded_identity,
        make_stack_id,
        serialize_excluded_identities,
    )

    batches_root = Path(batches_dir).resolve()
    b_dir = (batches_root / str(b_name or "").strip()).resolve()
    target_sku = str(sku or "").strip()
    if not b_name or not target_sku or not b_dir.is_relative_to(batches_root) or not b_dir.is_dir():
        return 404, {"ok": False, "success": False, "error": f"Batch not found: {b_name}"}

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.is_file():
        return 404, {"ok": False, "success": False, "error": f"Manifest not found for batch: {b_name}"}

    flush_lock = b_dir / ".manifest_flush.lock"
    touched_skus: list[str] = []
    promoted_leader_sku = ""

    with interprocess_file_lock(flush_lock, timeout=30.0):
        fieldnames, rows = read_manifest_csv_rows(man_p)
        fieldnames = _ensure_stack_columns_in_fieldnames(fieldnames)
        items_meta = load_batch_items_metadata(b_dir)

        rows_by_sku = {str(r.get("SKU") or "").strip(): r for r in rows if str(r.get("SKU") or "").strip()}
        target_row = rows_by_sku.get(target_sku)
        if target_row is None:
            return 404, {"ok": False, "success": False, "error": f"SKU '{target_sku}' not found in '{b_name}'"}

        m_target = items_meta.setdefault(target_sku, {"sku": target_sku, "batch_name": b_name})
        old_stack_id = str(target_row.get("Stack_ID") or m_target.get("stack_id") or "").strip()

        # Find former stack leader/row identity to exclude
        former_stack_rows = [
            (idx_r, r)
            for idx_r, r in enumerate(rows)
            if old_stack_id
            and str(r.get("Stack_ID") or (items_meta.get(str(r.get("SKU") or "").strip()) or {}).get("stack_id") or "").strip()
            == old_stack_id
            and str(r.get("SKU") or "").strip() != target_sku
        ]
        ref_row_for_exclusion = target_row
        for _, fs_r in former_stack_rows:
            if str(fs_r.get("Stack_Role") or "").strip() == "leader":
                ref_row_for_exclusion = fs_r
                break

        former_identity = {
            "Set": str(ref_row_for_exclusion.get("Set") or target_row.get("Set") or ""),
            "Subset_Parallel": str(
                ref_row_for_exclusion.get("Subset_Parallel")
                or target_row.get("Subset_Parallel")
                or "Base"
            ),
            "Card_Number": str(ref_row_for_exclusion.get("Card_Number") or target_row.get("Card_Number") or ""),
            "Player": str(ref_row_for_exclusion.get("Player") or target_row.get("Player") or ""),
        }
        updated_excl = append_excluded_identity(
            target_row.get("Excluded_Identities") or m_target.get("excluded_identities"),
            former_identity,
        )

        fresh_stack_id = make_stack_id(b_name, target_sku, suffix=f"ko{int(time.time() * 1000) % 100000}")
        target_row["Stack_ID"] = fresh_stack_id
        target_row["Stack_Role"] = "leader"
        target_row["Stack_Count"] = "1"
        target_row["Stack_Seq"] = "1"
        target_row["Excluded_Identities"] = serialize_excluded_identities(updated_excl)

        m_target["stack_id"] = fresh_stack_id
        m_target["stack_role"] = "leader"
        m_target["stack_count"] = 1
        m_target["stack_seq"] = 1
        m_target["excluded_identities"] = updated_excl
        touched_skus.append(target_sku)

        # Update remaining members of the former stack in exact physical Scan_Order
        if former_stack_rows:
            former_stack_rows.sort(key=lambda pair: _row_scan_order_tuple(pair[1], pair[0]))
            rem_cnt = len(former_stack_rows)
            for seq_i, (_, rem_r) in enumerate(former_stack_rows, start=1):
                rem_sku = str(rem_r.get("SKU") or "").strip()
                new_role = "leader" if seq_i == 1 else "member"
                if seq_i == 1 and str(rem_r.get("Stack_Role") or "") != "leader":
                    promoted_leader_sku = rem_sku
                rem_r["Stack_ID"] = old_stack_id
                rem_r["Stack_Role"] = new_role
                rem_r["Stack_Count"] = str(rem_cnt)
                rem_r["Stack_Seq"] = str(seq_i)
                m_rem = items_meta.setdefault(rem_sku, {"sku": rem_sku, "batch_name": b_name})
                m_rem["stack_id"] = old_stack_id
                m_rem["stack_role"] = new_role
                m_rem["stack_count"] = rem_cnt
                m_rem["stack_seq"] = seq_i
                touched_skus.append(rem_sku)

        write_manifest_csv_rows(man_p, fieldnames, rows)
        save_batch_items_metadata(b_dir, items_meta)

    reid_res: Optional[dict[str, Any]] = None
    if reidentify:
        reid_res = _reidentify_single_batch_card_with_exclusions(
            b_dir,
            b_name,
            dict(target_row),
            dict(m_target),
            updated_excl,
            checklist_path=checklist_path,
            templates_dir=templates_dir,
            reviewed_dir=reviewed_dir,
            reidentify_fn=reidentify_fn,
        )
        with interprocess_file_lock(flush_lock, timeout=30.0):
            fieldnames, rows = read_manifest_csv_rows(man_p)
            fieldnames = _ensure_stack_columns_in_fieldnames(fieldnames)
            items_meta = load_batch_items_metadata(b_dir)
            rows_by_sku = {str(r.get("SKU") or "").strip(): r for r in rows if str(r.get("SKU") or "").strip()}
            if target_sku in rows_by_sku:
                m_t2 = items_meta.setdefault(target_sku, {"sku": target_sku, "batch_name": b_name})
                _apply_reidentified_result_to_row(b_dir, rows_by_sku[target_sku], m_t2, reid_res)
                write_manifest_csv_rows(man_p, fieldnames, rows)
                save_batch_items_metadata(b_dir, items_meta)

    with interprocess_file_lock(flush_lock, timeout=30.0):
        _, final_rows = read_manifest_csv_rows(man_p)
        final_meta = load_batch_items_metadata(b_dir)
        final_by_sku = {str(r.get("SKU") or "").strip(): r for r in final_rows if str(r.get("SKU") or "").strip()}
        _sync_sqlite_stack_rows(b_name, final_by_sku, final_meta, touched_skus, db_path=db_path)

    kicked_card = hydrate_card_dict(final_by_sku[target_sku], b_name, final_meta.get(target_sku))
    return 200, {
        "ok": True,
        "success": True,
        "batch_name": b_name,
        "sku": target_sku,
        "new_stack_id": fresh_stack_id,
        "old_stack_id": old_stack_id,
        "promoted_leader_sku": promoted_leader_sku,
        "excluded_identities": updated_excl,
        "reidentified": bool(reidentify),
        "card": kicked_card,
    }


def merge_batch_stack_skus(
    batches_dir: Path,
    b_name: str,
    target_leader_sku: str,
    member_skus: Sequence[str],
    *,
    db_path: Optional[Path] = None,
) -> tuple[int, dict[str, Any]]:
    """
    `POST /api/batches/stacks/merge`:
      - Merges `member_skus` into `target_leader_sku`'s Copy Stack (`Stack_ID`, `Stack_Role="member"`,
        updated `Stack_Count` & `Stack_Seq`).
      - Syncs confirmed identity metadata from `target_leader_sku` onto merged members while preserving
        each member's unique SKU, `Scan_Order`, `_F`/`_B`/`_C` files, and individual grade/centering.
    """
    from Core.copy_stacker import STACK_PROPAGATED_IDENTITY_FIELDS, make_stack_id

    batches_root = Path(batches_dir).resolve()
    b_dir = (batches_root / str(b_name or "").strip()).resolve()
    leader_sku = str(target_leader_sku or "").strip()
    clean_members = [
        str(s).strip()
        for s in (member_skus or [])
        if str(s or "").strip() and str(s).strip() != leader_sku
    ]
    if not b_name or not leader_sku or not clean_members or not b_dir.is_relative_to(batches_root) or not b_dir.is_dir():
        return 400, {"ok": False, "success": False, "error": "Valid batch_name, target_leader_sku, and member_skus required."}

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.is_file():
        return 404, {"ok": False, "success": False, "error": f"Manifest not found for batch: {b_name}"}

    flush_lock = b_dir / ".manifest_flush.lock"
    touched_skus: set[str] = set()

    with interprocess_file_lock(flush_lock, timeout=30.0):
        fieldnames, rows = read_manifest_csv_rows(man_p)
        fieldnames = _ensure_stack_columns_in_fieldnames(fieldnames)
        items_meta = load_batch_items_metadata(b_dir)

        rows_by_sku = {str(r.get("SKU") or "").strip(): r for r in rows if str(r.get("SKU") or "").strip()}
        if leader_sku not in rows_by_sku:
            return 404, {"ok": False, "success": False, "error": f"Leader SKU '{leader_sku}' not found in '{b_name}'"}
        missing_m = [s for s in clean_members if s not in rows_by_sku]
        if missing_m:
            return 404, {"ok": False, "success": False, "error": f"Member SKU(s) not found: {', '.join(missing_m)}"}

        leader_row = rows_by_sku[leader_sku]
        m_leader = items_meta.setdefault(leader_sku, {"sku": leader_sku, "batch_name": b_name})
        target_stack_id = str(leader_row.get("Stack_ID") or m_leader.get("stack_id") or "").strip()
        if not target_stack_id:
            target_stack_id = make_stack_id(b_name, leader_sku)
        leader_row["Stack_ID"] = target_stack_id
        leader_row["Stack_Role"] = "leader"
        m_leader["stack_id"] = target_stack_id
        m_leader["stack_role"] = "leader"

        vacated_stack_ids: set[str] = set()
        for ms in clean_members:
            mr = rows_by_sku[ms]
            mm = items_meta.setdefault(ms, {"sku": ms, "batch_name": b_name})
            prev_sid = str(mr.get("Stack_ID") or mm.get("stack_id") or "").strip()
            if prev_sid and prev_sid != target_stack_id:
                vacated_stack_ids.add(prev_sid)

            mr["Stack_ID"] = target_stack_id
            mr["Stack_Role"] = "member"
            mm["stack_id"] = target_stack_id
            mm["stack_role"] = "member"

            # Sync identity metadata ONLY (preserving SKU, Scan_Order, _F/_B/_C, and Est_PSA/Centering!)
            for id_col in STACK_PROPAGATED_IDENTITY_FIELDS:
                if id_col in leader_row or id_col in fieldnames:
                    mr[id_col] = str(leader_row.get(id_col, "") or "")
            mm["unknown_card"] = _parse_bool_flag(leader_row.get("Unknown_Card"))
            _sync_member_filenames_preserving_own_assets(
                b_dir,
                mr,
                mm,
                set_name=str(leader_row.get("Set") or ""),
                subset_name=str(leader_row.get("Subset_Parallel") or "Base"),
                card_number=str(leader_row.get("Card_Number") or "0"),
                player_name=str(leader_row.get("Player") or "Unknown Player"),
            )
            touched_skus.add(ms)

        # Rebalance target stack (`target_leader_sku` stays `Stack_Seq=1`, `Stack_Role="leader"`, members `2..N` in Scan_Order)
        target_members_sorted = sorted(
            [
                (idx_r, r)
                for idx_r, r in enumerate(rows)
                if str(r.get("Stack_ID") or "").strip() == target_stack_id
                and str(r.get("SKU") or "").strip() != leader_sku
            ],
            key=lambda pair: _row_scan_order_tuple(pair[1], pair[0]),
        )
        new_stack_cnt = 1 + len(target_members_sorted)
        leader_row["Stack_Count"] = str(new_stack_cnt)
        leader_row["Stack_Seq"] = "1"
        m_leader["stack_count"] = new_stack_cnt
        m_leader["stack_seq"] = 1
        touched_skus.add(leader_sku)

        for seq_idx, (_, tmr) in enumerate(target_members_sorted, start=2):
            tms = str(tmr.get("SKU") or "").strip()
            tmr["Stack_Role"] = "member"
            tmr["Stack_Count"] = str(new_stack_cnt)
            tmr["Stack_Seq"] = str(seq_idx)
            tmm = items_meta.setdefault(tms, {"sku": tms, "batch_name": b_name})
            tmm["stack_id"] = target_stack_id
            tmm["stack_role"] = "member"
            tmm["stack_count"] = new_stack_cnt
            tmm["stack_seq"] = seq_idx
            touched_skus.add(tms)

        # Rebalance any vacated former stacks
        for old_sid in vacated_stack_ids:
            rem_old = sorted(
                [
                    (idx_r, r)
                    for idx_r, r in enumerate(rows)
                    if str(r.get("Stack_ID") or "").strip() == old_sid
                ],
                key=lambda pair: _row_scan_order_tuple(pair[1], pair[0]),
            )
            for seq_o, (_, orow) in enumerate(rem_old, start=1):
                osku = str(orow.get("SKU") or "").strip()
                orole = "leader" if seq_o == 1 else "member"
                orow["Stack_Role"] = orole
                orow["Stack_Count"] = str(len(rem_old))
                orow["Stack_Seq"] = str(seq_o)
                om = items_meta.setdefault(osku, {"sku": osku, "batch_name": b_name})
                om["stack_role"] = orole
                om["stack_count"] = len(rem_old)
                om["stack_seq"] = seq_o
                touched_skus.add(osku)

        write_manifest_csv_rows(man_p, fieldnames, rows)
        save_batch_items_metadata(b_dir, items_meta)
        _sync_sqlite_stack_rows(b_name, rows_by_sku, items_meta, sorted(touched_skus), db_path=db_path)

    return 200, {
        "ok": True,
        "success": True,
        "batch_name": b_name,
        "stack_id": target_stack_id,
        "leader_sku": leader_sku,
        "stack_count": new_stack_cnt,
        "merged_member_skus": clean_members,
    }


def cardsight_identify_batch_skus(
    batches_dir: Path,
    b_name: str,
    skus: Optional[Sequence[str]] = None,
    *,
    db_path: Optional[Path] = None,
    checklist_path: Optional[Path] = None,
    cardsight_fn: Optional[Callable[..., dict[str, Any]]] = None,
) -> tuple[int, dict[str, Any]]:
    """
    `POST /api/batches/cardsight-identify`:
      - Triggers CardSightAI on demand for Unknown cards (`Unknown_Card == True` / `Set == 'Unknown Set'`)
        or explicitly selected `skus` (deduplicated to max 1 call per Copy Stack).
      - Masks `Excluded_Identities` and propagates identified metadata across the entire Copy Stack
        whenever a target `sku` is a Stack Leader (or belongs to a multi-card stack)!
    """
    from Core.config import CHECKLIST_PATH
    from Core.copy_stacker import (
        STACK_PROPAGATED_IDENTITY_FIELDS,
        filter_candidates_by_excluded_identities,
        identity_matches_exclusion,
        parse_excluded_identities,
    )
    from Core.database import load_master_checklist
    import Core.vision_grader as vg

    batches_root = Path(batches_dir).resolve()
    b_dir = (batches_root / str(b_name or "").strip()).resolve()
    if not b_name or not b_dir.is_relative_to(batches_root) or not b_dir.is_dir():
        return 404, {"ok": False, "success": False, "error": f"Batch not found: {b_name}"}

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.is_file():
        return 404, {"ok": False, "success": False, "error": f"Manifest not found for batch: {b_name}"}

    fieldnames, rows = read_manifest_csv_rows(man_p)
    items_meta = load_batch_items_metadata(b_dir)
    rows_by_sku = {str(r.get("SKU") or "").strip(): r for r in rows if str(r.get("SKU") or "").strip()}

    req_skus = [str(s).strip() for s in (skus or []) if str(s or "").strip()]
    if req_skus:
        candidate_skus = [s for s in req_skus if s in rows_by_sku]
    else:
        candidate_skus = [
            str(r.get("SKU") or "").strip()
            for r in rows
            if str(r.get("SKU") or "").strip()
            and (
                _parse_bool_flag(r.get("Unknown_Card"))
                or str(r.get("Set") or "").strip() == "Unknown Set"
                or str(r.get("Player") or "").strip() == "Unknown Card"
            )
        ]

    if not candidate_skus:
        return 200, {
            "ok": True,
            "success": True,
            "batch_name": b_name,
            "calls_made": 0,
            "updated_skus": [],
            "propagated_member_skus": [],
        }

    # Deduplicate targets to 1 call per Copy Stack (preferring stack leader if stack has multiple cards)
    targets_to_call: list[str] = []
    seen_stacks: set[str] = set()
    for sk in candidate_skus:
        r = rows_by_sku[sk]
        m = items_meta.get(sk) or {}
        sid = str(r.get("Stack_ID") or m.get("stack_id") or "").strip()
        if sid:
            if sid in seen_stacks:
                continue
            seen_stacks.add(sid)
            # If `sk` is a member and its stack leader exists in `rows_by_sku`, call on leader unless `sk` was explicitly sole target
            if str(r.get("Stack_Role") or m.get("stack_role") or "leader") == "member" and not req_skus:
                leader_in_stack = next(
                    (
                        str(rr.get("SKU") or "").strip()
                        for rr in rows
                        if str(rr.get("Stack_ID") or "").strip() == sid
                        and str(rr.get("Stack_Role") or "").strip() == "leader"
                    ),
                    sk,
                )
                targets_to_call.append(leader_in_stack)
            else:
                targets_to_call.append(sk)
        else:
            targets_to_call.append(sk)

    eff_chk_p = Path(checklist_path) if checklist_path is not None else Path(CHECKLIST_PATH)
    root_df, parallels_map, _, _ = load_master_checklist(eff_chk_p, force_reload=False)

    call_results: dict[str, dict[str, Any]] = {}
    calls_made = 0

    for t_sku in targets_to_call:
        t_row = rows_by_sku[t_sku]
        t_meta = items_meta.get(t_sku) or {}
        excl_list = parse_excluded_identities(
            t_row.get("Excluded_Identities") or t_meta.get("excluded_identities")
        )
        front_pil = _load_existing_batch_side_pil(b_dir, t_row, t_meta, "F")
        back_pil = _load_existing_batch_side_pil(b_dir, t_row, t_meta, "B")
        masked_df, _ = filter_candidates_by_excluded_identities(root_df, parallels_map, excl_list)

        cs_res: Optional[dict[str, Any]] = None
        calls_made += 1
        if callable(cardsight_fn):
            cs_res = cardsight_fn(
                sku=t_sku,
                batch_name=b_name,
                front_img=front_pil,
                back_img=back_pil,
                excluded_identities=excl_list,
                checklist_df=masked_df,
            )
        elif hasattr(vg, "identify_card_with_cardsight_fallback") and callable(vg.identify_card_with_cardsight_fallback):
            from Core.batch_processor import _call_with_supported_kwargs

            cs_res = _call_with_supported_kwargs(
                vg.identify_card_with_cardsight_fallback,
                front_pil,
                back_img=back_pil,
                checklist_df=masked_df,
                active_root_df=masked_df,
                excluded_identities=excl_list,
                allow_cardsight=True,
            )
        elif hasattr(vg, "identify_card_via_cardsight") and callable(vg.identify_card_via_cardsight):
            from Core.batch_processor import _call_with_supported_kwargs

            cs_res = _call_with_supported_kwargs(
                vg.identify_card_via_cardsight,
                front_pil,
                checklist_df=masked_df,
            )

        if isinstance(cs_res, dict) and cs_res:
            cand = {
                "Set": cs_res.get("Set") or cs_res.get("set_name") or "",
                "Subset_Parallel": cs_res.get("Subset_Parallel") or cs_res.get("Subset") or cs_res.get("subset") or "Base",
                "Card_Number": cs_res.get("Card_Number") or cs_res.get("card_number") or "",
                "Player": cs_res.get("Player") or cs_res.get("player") or "",
            }
            if cand["Set"] and not identity_matches_exclusion(cand, excl_list):
                call_results[t_sku] = {
                    "Set": normalize_set_name(str(cand["Set"])),
                    "Subset_Parallel": str(cand["Subset_Parallel"] or "Base"),
                    "Card_Number": str(cand["Card_Number"] or "0").strip().lstrip("#"),
                    "Player": str(cand["Player"] or "Unknown Player"),
                    "Team": str(cs_res.get("Team") or cs_res.get("team") or ""),
                    "Print_Run": format_print_run(cs_res.get("Print_Run") or cs_res.get("print_run") or ""),
                    "Needs_Review": bool(cs_res.get("Needs_Review", False)),
                    "Review_Reason": str(cs_res.get("Review_Reason") or ""),
                    "OCR_Signals": str(cs_res.get("OCR_Signals") or "Tier5_CardSightAI_OnDemand"),
                    "Unknown_Card": False,
                }

    updated_skus: list[str] = []
    propagated_members: list[str] = []
    flush_lock = b_dir / ".manifest_flush.lock"

    if call_results:
        with interprocess_file_lock(flush_lock, timeout=30.0):
            fieldnames, rows = read_manifest_csv_rows(man_p)
            fieldnames = _ensure_stack_columns_in_fieldnames(fieldnames)
            items_meta = load_batch_items_metadata(b_dir)
            rows_by_sku = {str(r.get("SKU") or "").strip(): r for r in rows if str(r.get("SKU") or "").strip()}

            for t_sku, resolved in call_results.items():
                if t_sku not in rows_by_sku:
                    continue
                t_row = rows_by_sku[t_sku]
                t_meta = items_meta.setdefault(t_sku, {"sku": t_sku, "batch_name": b_name})
                _apply_reidentified_result_to_row(b_dir, t_row, t_meta, resolved)
                updated_skus.append(t_sku)

                # Propagate across entire Copy Stack if `t_sku` is a Stack Leader!
                t_role = str(t_row.get("Stack_Role") or t_meta.get("stack_role") or "leader").strip()
                t_sid = str(t_row.get("Stack_ID") or t_meta.get("stack_id") or "").strip()
                if t_role == "leader" and t_sid:
                    for mr in rows:
                        m_sku = str(mr.get("SKU") or "").strip()
                        if not m_sku or m_sku == t_sku:
                            continue
                        m_meta = items_meta.setdefault(m_sku, {"sku": m_sku, "batch_name": b_name})
                        m_sid = str(mr.get("Stack_ID") or m_meta.get("stack_id") or "").strip()
                        if m_sid == t_sid:
                            for id_col in STACK_PROPAGATED_IDENTITY_FIELDS:
                                if id_col in t_row:
                                    mr[id_col] = str(t_row.get(id_col, "") or "")
                            m_meta["unknown_card"] = False
                            _sync_member_filenames_preserving_own_assets(
                                b_dir,
                                mr,
                                m_meta,
                                set_name=str(t_row.get("Set") or ""),
                                subset_name=str(t_row.get("Subset_Parallel") or "Base"),
                                card_number=str(t_row.get("Card_Number") or "0"),
                                player_name=str(t_row.get("Player") or "Unknown Player"),
                            )
                            updated_skus.append(m_sku)
                            propagated_members.append(m_sku)

            write_manifest_csv_rows(man_p, fieldnames, rows)
            save_batch_items_metadata(b_dir, items_meta)
            _sync_sqlite_stack_rows(b_name, rows_by_sku, items_meta, updated_skus, db_path=db_path)

    return 200, {
        "ok": True,
        "success": True,
        "batch_name": b_name,
        "calls_made": calls_made,
        "updated_skus": updated_skus,
        "propagated_member_skus": propagated_members,
    }
