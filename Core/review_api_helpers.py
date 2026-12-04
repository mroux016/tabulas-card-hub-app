from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote as _url_quote

from Core.config import (
    atomic_write_bytes,
    build_card_image_filenames,
    canonical_subset_key,
    format_print_run,
    interprocess_file_lock,
    norm,
)
from Core.database import (
    assign_missing_skus,
    normalize_set_name,
    resolve_manual_override_subset,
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
}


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
        normalized_u: dict[str, Any] = {}
        for k, v in u_raw.items():
            if k in META_ONLY_UPDATE_KEYS:
                continue
            canon_k = _MANIFEST_COLUMN_ALIASES.get(k)
            if canon_k and k not in fieldnames:
                # Explicit canonical key wins if both canonical & alias were sent
                if canon_k in u_raw and str(u_raw.get(canon_k) or "").strip():
                    continue
                normalized_u[canon_k] = v
            else:
                normalized_u[k] = v

        # Apply incoming non-meta column values
        has_identity_update = False
        explicit_pr_in_payload = ("Print_Run" in normalized_u) or ("Print Run" in normalized_u)
        for k, v in normalized_u.items():
            if k not in fieldnames:
                fieldnames.append(k)
            val_s = "" if v is None else str(v)
            if k in _IDENTITY_FIELDS and val_s != str(row.get(k) or ""):
                has_identity_update = True
            row[k] = val_s

        # Determine manual override text if any
        manual_val = ""
        for oc in override_cols:
            ov = str(row.get(oc) or "").strip()
            if ov:
                manual_val = ov
                has_identity_update = True
                break

        set_name = normalize_set_name(row.get("Set", ""))
        row["Set"] = set_name
        cnum_raw = str(row.get("Card_Number", row.get("Card Number", "")) or "").strip().lstrip("#")
        player_name = str(row.get("Player") or "").strip()
        current_sub = str(row.get("Subset_Parallel", row.get("Subset", "Base")) or "Base").strip() or "Base"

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

            cnum_final = final_details["card_number"] or cnum_raw
            if final_details["player"] and final_details["player"] != "Unknown Player":
                player_final = final_details["player"]
            else:
                player_final = player_name or "Unknown Player"

            team_final = final_details["team"] or str(row.get("Team") or "").strip()
            if canonical_subset_key(final_sub, set_name) == "BASE":
                pr_final = ""
            elif final_details["print_run"]:
                pr_final = final_details["print_run"]
            elif explicit_pr_in_payload:
                pr_final = format_print_run(row.get("Print_Run") or row.get("Print Run") or "")
            elif any(vs.lower() == final_sub.lower() for vs in valid_subsets):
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

    if is_deferred:
        target_prev = img_p if is_preview_file else preview_p
        if target_prev is None or not target_prev.is_file():
            if img_p is None or not img_p.is_file():
                return 404, {"success": False, "error": f"Image or preview not found: {file_name or sku}"}
            target_prev = img_p

        rot_res = rotate_fn(target_prev, degrees)
        norm_deg = int(rot_res.get("rotatedDegrees", 0)) % 360

        if sku and side in ("F", "B"):
            m_e = items_meta.setdefault(sku, {"sku": sku, "batch_name": b_name})
            rot_key = "back_rotation_cw" if side == "B" else "front_rotation_cw"
            m_e[rot_key] = (int(m_e.get(rot_key) or 0) + norm_deg) % 360
            m_e["pending_rename"] = True
            save_batch_items_metadata(b_dir, items_meta)
            rot_res["front_rotation_cw"] = int(m_e.get("front_rotation_cw") or 0)
            rot_res["back_rotation_cw"] = int(m_e.get("back_rotation_cw") or 0)

        rot_res["ok"] = True
        rot_res["deferred"] = True
        rot_res["sku"] = sku
        rot_res["side"] = side
        if has_snap:
            rot_res["has_session_snapshot"] = True
        return 200, rot_res

    # Physical batch file exists on disk (non-deferred)
    if img_p is None or not img_p.is_file():
        return 404, {"success": False, "error": f"Image not found: {file_name}"}

    rot_res = rotate_fn(img_p, degrees)
    if preview_p is not None and preview_p.is_file() and preview_p.resolve() != img_p.resolve():
        try:
            rotate_fn(preview_p, degrees)
        except Exception:
            pass
    rot_res["ok"] = True
    rot_res["deferred"] = False
    rot_res["sku"] = sku
    rot_res["side"] = side
    if has_snap:
        rot_res["has_session_snapshot"] = True
    return 200, rot_res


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
