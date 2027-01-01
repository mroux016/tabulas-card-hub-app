from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import copy
from collections import OrderedDict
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
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import quote as _url_quote

from Core.config import (
    REFERENCE_TEMPLATES_DIR,
    atomic_write_bytes,
    build_card_image_filenames,
    canonical_set_key,
    canonical_subset_key,
    case_safe_rename_path,
    clean_valid_tcdb_cid,
    extract_checklist_row_cid,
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
    base_card_number_key,
    expand_card_number_variants,
    lookup_card_details,
    normalize_set_name,
    resolve_manual_override_subset,
    resolve_template_reference_paths,
)
from Core.parallel_inference import (
    _extract_print_run_int_from_text,
    classify_subset_size_family,
    classify_subset_taxonomy,
    get_subset_pack_odds_info,
    infer_known_insert_roots_from_subsets,
)
from Core.scope_filters import (
    _AUTO_ATTR_RE,
    _AUTO_SUBSET_RE,
    _RELIC_ATTR_RE,
    _RELIC_SUBSET_RE,
    decompose_checklist_subset_and_parallel,
)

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
    "centering_manual_override",
    "original_batch",
    "parked_at",
    "parked_note",
    # v0.29.0-beta.9 Guided Review (C6)
    "top_matches",
    "pre_cluster_id",
    "stack_discrepancy",
    "stack_discrepancy_score",
    # v0.29.0-beta.11 Taxonomy & Guided Review
    "subset_family",
    "subset_tier",
    "quick_base_target",
    "quick_base_label",
    "detected_attributes",
)

PARKED_UNKNOWNS_BATCH_NAME: str = "_Parked_Unknowns"
PARKED_EXTRA_MANIFEST_COLUMNS: tuple[str, ...] = ("Original_Batch", "Parked_At", "Parked_Note")

META_ONLY_UPDATE_KEYS: frozenset[str] = frozenset({
    "swapFb", "swap_fb", "isFbSwapped", "is_fb_swapped",
    "preview_f_path", "preview_b_path", "id_vis_sim", "parallel_conf",
    "created_at", "queue_order", "pending_rename", "fast_id_only",
    "front_rotation_cw", "back_rotation_cw", "frontRotationCw", "backRotationCw",
    "deferred_front_file", "deferred_back_file", "raw_front_path", "raw_back_path",
    "apply_to_stack", "applyToStack",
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
    Atomic locked file writer on Windows NTFS (<1.5ms): always writes via a PID+thread-qualified
    `.tmp` file + retry-hardened `os.replace` under `_get_batch_lock(target.parent)` so concurrent
    readers and background workers NEVER observe torn/truncated CSV or JSON files.
    """
    with _get_batch_lock(target.parent):
        _fast_atomic_write_bytes(target, data)


def _fast_atomic_write_bytes(target: Path, data: bytes) -> None:
    """Fast single-write + `os.replace` atomic writer with Windows `WinError 5`/`WinError 32` retry fallback."""
    tmp_p = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    replaced = False
    try:
        try:
            with open(tmp_p, "wb") as fh:
                fh.write(data)
        except FileNotFoundError:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_p, "wb") as fh:
                fh.write(data)
        os.replace(tmp_p, target)
        replaced = True
    except (PermissionError, OSError):
        atomic_write_bytes(target, lambda p: p.write_bytes(data))
        replaced = True
    finally:
        if not replaced:
            try:
                tmp_p.unlink()
            except OSError:
                pass


@contextlib.contextmanager
def _batch_manifest_atomic_lock(b_dir: Path, timeout: float = 30.0):
    """
    Serializes all in-process & cross-process read-modify-write mutations on a batch directory's
    `Batch_Inventory_Manifest.csv` and `batch_items_metadata.json` using both `_get_batch_lock(b_dir)`
    and `interprocess_file_lock(b_dir / '.manifest_flush.lock')`.
    """
    with _get_batch_lock(b_dir), interprocess_file_lock(b_dir / ".manifest_flush.lock", timeout=timeout):
        yield


def save_batch_items_metadata(b_dir: Path, items_meta: dict[str, dict]) -> None:
    """Write `batch_items_metadata.json` under per-batch lock and refresh RAM cache."""
    meta_path = b_dir / "batch_items_metadata.json"
    key = str(meta_path)
    with _MANIFEST_MEM_CACHE_LOCK:
        cached = _ITEMS_META_MEM_CACHE.get(key)
        if cached is not None and cached[2] == items_meta and meta_path.is_file():
            return
    payload_bytes = json.dumps(items_meta, separators=(",", ":"), default=str).encode("utf-8")
    _fast_locked_write_bytes(meta_path, payload_bytes)
    try:
        st = meta_path.stat()
        with _MANIFEST_MEM_CACHE_LOCK:
            _ITEMS_META_MEM_CACHE[key] = (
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
        fams_c = set_chk_df["Subset_Family"].tolist() if "Subset_Family" in set_chk_df.columns else [""] * len(sets_c)
        tiers_c = set_chk_df["Subset_Tier"].tolist() if "Subset_Tier" in set_chk_df.columns else [""] * len(sets_c)
        clean_set_cf = clean_set.casefold()
        for s_v, cn_v, sub_v, par_v, p_v, t_v, pr_v, a_v, fam_v, tier_v in zip(
            sets_c, cns_c, subs_c, pars_c, plrs_c, tms_c, prs_c, attrs_c, fams_c, tiers_c
        ):
            if (
                str(s_v or "").strip() != clean_set
                and normalize_set_name(s_v) != clean_set
                and normalize_set_name(s_v).casefold() != clean_set_cf
            ):
                continue
            cn_s = str(cn_v or "").strip().lstrip("#")
            sub_s = str(sub_v or "Base").strip() or "Base"
            par_s = str(par_v or "").strip() if has_par_col else ""
            if par_s:
                r_sub, _, is_b = decompose_checklist_subset_and_parallel(sub_s, par_s, known_insert_roots=known_roots)
                eff_sub = _effective_subset_name(sub_s, par_s, r_sub, is_b)
            else:
                eff_sub = sub_s
            fam_s = str(fam_v or "").strip()
            tier_s = str(tier_v or "").strip()
            row_d = {
                "card_number": cn_s,
                "subset": eff_sub,
                "raw_subset": sub_s,
                "player": str(p_v or "").strip(),
                "team": str(t_v or "").strip(),
                "print_run": format_print_run(pr_v or ""),
                "attributes": str(a_v or "").strip(),
                "subset_family": fam_s,
                "subset_tier": tier_s,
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

    chosen_sub_s = str(chosen.get("subset") or "Base")
    chosen_fam = str(chosen.get("subset_family") or "").strip()
    chosen_tier_s = str(chosen.get("subset_tier") or "").strip()
    if not chosen_fam or chosen_tier_s not in {"0", "1", "2", "3", "4"}:
        tax_c = classify_subset_taxonomy(
            chosen_sub_s,
            set_name=clean_set,
            print_run=chosen.get("print_run", ""),
            card_numbers=[chosen.get("card_number") or clean_cnum],
            known_insert_roots=infer_known_insert_roots_from_subsets(avail_subs, set_name=clean_set) or None,
        )
        chosen_fam = str(tax_c["subset_family"])
        chosen_tier_i = int(tax_c["subset_tier"])
    else:
        chosen_tier_i = int(chosen_tier_s)

    return {
        "card_number": chosen["card_number"] or clean_cnum,
        "player": chosen["player"] or (player_hint.strip() if player_hint else "Unknown Player"),
        "team": chosen["team"],
        "print_run": chosen["print_run"],
        "attributes": chosen["attributes"],
        "available_subsets": avail_subs,
        "subset_family": chosen_fam,
        "subset_tier": chosen_tier_i,
    }


def _get_batch_lock(b_dir: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(b_dir)))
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


def _normalize_card_stack_fields_inplace(card: dict[str, Any], m_entry: Optional[dict[str, Any]] = None) -> None:
    """
    Guarantees consistent authoritative `Stack_ID`, `Stack_Role` (`"leader"` | `"member"`),
    integer `Stack_Count` / `stack_count`, and integer `Stack_Seq` / `stack_seq` across
    `GET /api/batches`, `/api/batches/update`, and Guided Review hydration.
    """
    me = m_entry if isinstance(m_entry, dict) else {}
    raw_sid = str(card.get("Stack_ID") or "").strip() or str(me.get("stack_id") or card.get("stack_id") or "").strip()
    raw_role = str(card.get("Stack_Role") or "").strip().lower() or str(me.get("stack_role") or card.get("stack_role") or "leader").strip().lower()
    if raw_role not in ("leader", "member"):
        raw_role = "leader"

    def _to_pos_int(val: Any, fallback: int = 1) -> int:
        try:
            n = int(float(str(val).strip()))
            return n if n >= 1 else fallback
        except Exception:
            return fallback

    raw_cnt_src = card.get("Stack_Count")
    if raw_cnt_src is None or str(raw_cnt_src).strip() == "":
        raw_cnt_src = me.get("stack_count") if me.get("stack_count") is not None else card.get("stack_count")
    cnt_int = _to_pos_int(raw_cnt_src, 1)

    raw_seq_src = card.get("Stack_Seq")
    if raw_seq_src is None or str(raw_seq_src).strip() == "":
        raw_seq_src = me.get("stack_seq") if me.get("stack_seq") is not None else card.get("stack_seq")
    seq_int = _to_pos_int(raw_seq_src, 1)

    if raw_sid:
        card["Stack_ID"] = raw_sid
        card["stack_id"] = raw_sid
    card["Stack_Role"] = raw_role
    card["stack_role"] = raw_role
    card["Stack_Count"] = str(cnt_int)
    card["stack_count"] = cnt_int
    card["Stack_Seq"] = str(seq_int)
    card["stack_seq"] = seq_int


def is_unknown_or_unmatched_card_row(
    row: dict[str, Any],
    m_entry: Optional[dict[str, Any]] = None,
) -> bool:
    """
    Returns True if a batch manifest row represents an Unknown / unmatched card that MUST NOT
    be committed into Inventory.csv / _My_Collection:
      - `Unknown_Card == True` (in CSV row or `batch_items_metadata.json`), OR
      - `Set` normalizes to `""`, `"Unknown"`, or `"Unknown Set"`, OR
      - `Player` is `""`, `"Unknown"`, `"Unknown Card"`, or `"Unknown Player"`.
    """
    if not isinstance(row, dict):
        return True
    if _parse_bool_flag(row.get("Unknown_Card")):
        return True
    if isinstance(m_entry, dict) and _parse_bool_flag(m_entry.get("unknown_card")):
        return True
    norm_set = str(normalize_set_name(row.get("Set")) or "").strip()
    if not norm_set or norm_set.lower() in ("unknown", "unknown set"):
        return True
    plr_s = str(row.get("Player") or "").strip()
    if not plr_s or plr_s.lower() in ("unknown", "unknown card", "unknown player"):
        return True
    return False


def is_unconfirmed_holdout_card_row(
    row: dict[str, Any],
    m_entry: Optional[dict[str, Any]] = None,
) -> bool:
    """Returns True if a row is either Unknown/unmatched OR flagged `Needs_Review == True`."""
    if is_unknown_or_unmatched_card_row(row, m_entry):
        return True
    return _parse_bool_flag(row.get("Needs_Review"))


def has_valid_card_identity(row: Mapping[str, Any]) -> bool:
    """Returns True when `Set`, `Card_Number`, and `Player` are all valid non-unknown values."""
    if not isinstance(row, Mapping):
        return False
    norm_set = str(normalize_set_name(row.get("Set")) or "").strip()
    if not norm_set or norm_set.lower() in ("unknown", "unknown set"):
        return False
    cnum = str(row.get("Card_Number") or row.get("Card Number") or "").strip().lstrip("#")
    if not cnum or cnum.lower() in ("unknown", "n/a", "none"):
        return False
    plr = str(row.get("Player") or "").strip()
    if not plr or plr.lower() in ("unknown", "unknown card", "unknown player"):
        return False
    return True


def get_card_commit_blockers(
    row: Mapping[str, Any],
    m_entry: Optional[Mapping[str, Any]] = None,
    *,
    require_card_number: bool = False,
) -> list[str]:
    """Returns ordered commit blocker labels for a manifest row (`[]` means Ready to Commit)."""
    blockers: list[str] = []
    if not isinstance(row, Mapping):
        return ["Invalid_Row"]
    if _parse_bool_flag(row.get("Unknown_Card")) or (
        isinstance(m_entry, Mapping) and _parse_bool_flag(m_entry.get("unknown_card"))
    ):
        blockers.append("Unknown_Card")
    norm_set = str(normalize_set_name(row.get("Set")) or "").strip()
    if not norm_set or norm_set.lower() in ("unknown", "unknown set"):
        blockers.append("Missing_Set")
    if require_card_number:
        cnum = str(row.get("Card_Number") or row.get("Card Number") or "").strip().lstrip("#")
        if not cnum or cnum.lower() in ("unknown", "n/a", "none"):
            blockers.append("Missing_Card_Number")
    plr = str(row.get("Player") or "").strip()
    if not plr or plr.lower() in ("unknown", "unknown card", "unknown player"):
        blockers.append("Missing_Player")
    if _parse_bool_flag(row.get("Needs_Review")):
        blockers.append("Needs_Review")
    return blockers


def maybe_autoclear_unknown_and_parked_flags(
    row: dict[str, Any],
    m_entry: Optional[dict[str, Any]] = None,
    fieldnames: Optional[list[str]] = None,
    *,
    explicit_unknown: Optional[bool] = None,
) -> bool:
    """
    Auto-clears `Unknown_Card`, `unknown_card`, `Parked_At`, and `Parked_Note`
    (preserving `Original_Batch`) whenever a card has a valid non-unknown
    `Set + Card_Number + Player` and is confirmed (`Needs_Review == False` or `Manual_Override == True`).
    """
    if explicit_unknown is True or not isinstance(row, dict):
        return False
    if not has_valid_card_identity(row):
        return False
    confirmed_or_manual = (
        not _parse_bool_flag(row.get("Needs_Review"))
        or _parse_bool_flag(row.get("Manual_Override"))
        or (isinstance(m_entry, dict) and bool(m_entry.get("manual_override")))
    )
    if not confirmed_or_manual:
        return False

    if fieldnames is not None and "Unknown_Card" not in fieldnames:
        fieldnames.append("Unknown_Card")
    row["Unknown_Card"] = "False"
    for p_col in ("Parked_At", "Parked_Note"):
        if p_col in row or (fieldnames is not None and p_col in fieldnames):
            row[p_col] = ""
    if isinstance(m_entry, dict):
        m_entry["unknown_card"] = False
        m_entry["parked_at"] = ""
        m_entry["parked_note"] = ""
    return True


def hydrate_card_dict(row: dict[str, Any], b_name: str, m_entry: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Attach `_BatchName` and hydrated `batch_items_metadata.json` keys onto a manifest card dict."""
    out = {**row, "_BatchName": b_name}
    if isinstance(m_entry, dict):
        for hk in HYDRATE_META_KEYS:
            if hk in m_entry and m_entry[hk] is not None:
                out[hk] = m_entry[hk]
        if not str(out.get("Original_Batch") or "").strip() and str(m_entry.get("original_batch") or "").strip():
            out["Original_Batch"] = str(m_entry.get("original_batch") or "").strip()
        if not str(out.get("Parked_At") or "").strip() and str(m_entry.get("parked_at") or "").strip():
            out["Parked_At"] = str(m_entry.get("parked_at") or "").strip()
        if not str(out.get("Parked_Note") or "").strip() and str(m_entry.get("parked_note") or "").strip():
            out["Parked_Note"] = str(m_entry.get("parked_note") or "").strip()
    _normalize_card_stack_fields_inplace(out, m_entry)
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


def _parse_optional_bool_flag(val: Any) -> Optional[bool]:
    if val is None:
        return None
    if isinstance(val, str) and not val.strip():
        return None
    return _parse_bool_flag(val)


def fast_confirm_batch_cards(
    b_dir: Path,
    b_name: str,
    updates_list: list[dict[str, Any]],
    *,
    apply_to_stack: Optional[bool] = None,
) -> dict[str, Any]:
    """
    Fast (<10ms) metadata-only Confirm Correct path:
    marks `Needs_Review = False`, appends `+UserConfirmed` to `OCR_Signals`,
    updates `batch_items_metadata.json` (`pending_rename=True`, deferred filenames),
    and skips physical renames & ROI recomputation.
    Propagates confirmation across `Stack_ID` members when `apply_to_stack=True` (or `None` on leader).
    """
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    with _batch_manifest_atomic_lock(b_dir):
        fieldnames, rows = read_manifest_csv_rows(man_p)
        items_meta = load_batch_items_metadata(b_dir)

        row_by_sku = {str(r.get("SKU") or "").strip(): r for r in rows if str(r.get("SKU") or "").strip()}
        target_skus_set: set[str] = set()
        stack_propagated_skus: list[str] = []

        for u in updates_list:
            if not isinstance(u, dict):
                continue
            u_sku = str(u.get("SKU") or "").strip()
            if not u_sku:
                continue
            target_skus_set.add(u_sku)
            u_apply = _parse_optional_bool_flag(
                u.get("apply_to_stack") if "apply_to_stack" in u else u.get("applyToStack")
            )
            eff_apply = u_apply if u_apply is not None else apply_to_stack
            r_obj = row_by_sku.get(u_sku)
            if r_obj is None:
                continue
            m_obj = items_meta.get(u_sku) or {}
            sid = str(r_obj.get("Stack_ID") or m_obj.get("stack_id") or "").strip()
            srole = str(r_obj.get("Stack_Role") or m_obj.get("stack_role") or "").strip()
            if sid and (eff_apply is True or (eff_apply is None and srole == "leader")):
                for mr in rows:
                    m_sku = str(mr.get("SKU") or "").strip()
                    if not m_sku or m_sku == u_sku:
                        continue
                    mm = items_meta.get(m_sku) or {}
                    m_sid = str(mr.get("Stack_ID") or mm.get("stack_id") or "").strip()
                    if m_sid != sid:
                        continue
                    if eff_apply is not True and (
                        _parse_bool_flag(mr.get("Manual_Override")) or bool(mm.get("manual_override"))
                    ):
                        continue
                    if m_sku not in target_skus_set:
                        target_skus_set.add(m_sku)
                        stack_propagated_skus.append(m_sku)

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
            maybe_autoclear_unknown_and_parked_flags(row, m_e, fieldnames)

        write_manifest_csv_rows(man_p, fieldnames, rows)
        try:
            save_batch_items_metadata(b_dir, items_meta)
        except Exception:
            pass

    if target_skus_set:
        _submit_parallel_memory_recording(b_dir, rows, items_meta, target_skus_set)
        try:
            from Core.global_scan_queue import sync_user_card_edits_to_queue

            updated_map = {str(r.get("SKU") or "").strip(): r for r in rows if str(r.get("SKU") or "").strip() in target_skus_set}
            meta_map = {sku_k: items_meta.get(sku_k, {}) for sku_k in target_skus_set}
            sync_user_card_edits_to_queue(b_name, updated_map, meta_map)
        except Exception:
            pass
        try:
            from Core.copy_stacker import recompute_batch_copy_stacks

            recompute_batch_copy_stacks(b_name, respect_detached=True, batch_dir=b_dir)
            fieldnames, rows = read_manifest_csv_rows(man_p)
            items_meta = load_batch_items_metadata(b_dir)
        except Exception:
            pass

    out_cards = [hydrate_card_dict(r, b_name, items_meta.get(str(r.get("SKU") or "").strip())) for r in rows]
    enrich_batch_cards_for_guided_review(b_dir, b_name, out_cards, items_meta)
    return {
        "success": True,
        "ok": True,
        "confirmedOnly": True,
        "deferred": True,
        "confirmedCount": confirmed_count or len(target_skus_set),
        "confirmedSkus": sorted(target_skus_set),
        "stackPropagatedSkus": stack_propagated_skus,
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
    *,
    apply_to_stack: Optional[bool] = None,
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
    prewarm_chk_cache: dict[str, Any] = {}
    for u_pre in (updates_list or []):
        if not isinstance(u_pre, dict):
            continue
        raw_s_pre = u_pre.get("Set")
        if raw_s_pre:
            s_norm_pre = normalize_set_name(raw_s_pre)
            if s_norm_pre and s_norm_pre not in prewarm_chk_cache:
                try:
                    prewarm_chk_cache[s_norm_pre] = get_checklist_df_fn(s_norm_pre)
                except Exception:
                    pass

    _def_lock_stack = contextlib.ExitStack()
    _def_lock_stack.enter_context(_batch_manifest_atomic_lock(b_dir))
    try:
        return _fast_deferred_batch_update_inner(
            b_dir,
            b_name,
            man_p,
            updates_list,
            get_checklist_df_fn,
            recalc_roi_fn,
            apply_to_stack=apply_to_stack,
            lock_stack=_def_lock_stack,
            prewarm_chk_cache=prewarm_chk_cache,
        )
    finally:
        _def_lock_stack.close()


def _fast_deferred_batch_update_inner(
    b_dir: Path,
    b_name: str,
    man_p: Path,
    updates_list: list[dict[str, Any]],
    get_checklist_df_fn: Callable[[str], Any],
    recalc_roi_fn: Optional[Callable[[Any], Any]] = None,
    *,
    apply_to_stack: Optional[bool] = None,
    lock_stack: contextlib.ExitStack,
    prewarm_chk_cache: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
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
    identity_changed_skus: set[str] = set()
    any_identity_or_confirm_touched = False
    swapped_skus: set[str] = set()
    price_or_grade_changed = False
    override_applied_count = 0
    renamed_count = 0

    override_cols = [
        c for c in fieldnames
        if "override" in c.lower()
        and c.strip().lower() != "centering_manual_override"
        and not c.strip().lower().endswith("_manual_override")
    ]
    if "Manual_Override" not in fieldnames:
        fieldnames.append("Manual_Override")
        override_cols.append("Manual_Override")

    set_chk_cache: dict[str, Any] = dict(prewarm_chk_cache or {})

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
        prev_set_before = normalize_set_name(row.get("Set", ""))
        prev_cnum_before = str(row.get("Card_Number", row.get("Card Number", "")) or "").strip().lstrip("#").upper()
        prev_plr_before = str(row.get("Player") or "").strip().lower()
        prev_pr_before = format_print_run(row.get("Print_Run") or row.get("Print Run") or "")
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
            # Sync Is_Auto, Auto_Type, Is_Relic, Relic_Type, Is_Rookie from Card-Number-First checklist resolver
            try:
                from Core.database import resolve_checklist_attributes

                if set_changed_in_save or subset_changed_in_save or cnum_changed_in_save:
                    chk_attr = resolve_checklist_attributes(set_name, cnum_final, final_sub)
                    if chk_attr.get("found"):
                        for a_col in ("Is_Auto", "Auto_Type", "Is_Relic", "Relic_Type", "Is_Rookie"):
                            if a_col not in fieldnames:
                                fieldnames.append(a_col)
                        row["Is_Auto"] = "True" if chk_attr["Is_Auto"] else "False"
                        row["Auto_Type"] = str(chk_attr.get("Auto_Type") or "")
                        row["Is_Relic"] = "True" if chk_attr["Is_Relic"] else "False"
                        row["Relic_Type"] = str(chk_attr.get("Relic_Type") or "")
                        row["Is_Rookie"] = "True" if chk_attr["Is_Rookie"] else "False"
                        if not explicit_pr_in_payload:
                            row["Print_Run"] = str(chk_attr.get("Print_Run") or "")
                            if "Print Run" in fieldnames:
                                row["Print Run"] = row["Print_Run"]
                        if chk_attr.get("Attributes"):
                            row["Attributes"] = str(chk_attr["Attributes"])
            except Exception:
                pass
            try:
                _upd_tax = classify_subset_taxonomy(
                    final_sub,
                    set_name=set_name,
                    print_run=pr_final,
                    card_numbers=[cnum_final] if cnum_final else None,
                    known_insert_roots=infer_known_insert_roots_from_subsets(valid_subsets, set_name=set_name) or None,
                )
                m_entry["subset_family"] = str(_upd_tax["subset_family"])
                m_entry["subset_tier"] = int(_upd_tax["subset_tier"])
                if "Subset_Family" in fieldnames:
                    row["Subset_Family"] = str(_upd_tax["subset_family"])
                if "Subset_Tier" in fieldnames:
                    row["Subset_Tier"] = str(int(_upd_tax["subset_tier"]))
            except Exception:
                pass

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

            if not m_entry.get("raw_front_path") and old_f and old_f != new_f and (b_dir / old_f).is_file():
                m_entry["raw_front_path"] = str(b_dir / old_f)
            if not m_entry.get("raw_back_path") and old_b and old_b != new_b and (b_dir / old_b).is_file():
                m_entry["raw_back_path"] = str(b_dir / old_b)
            if not m_entry.get("raw_corners_path") and old_c and (b_dir / old_c).is_file():
                m_entry["raw_corners_path"] = str(b_dir / old_c)
            has_existing_corners = bool(
                (old_c and (b_dir / old_c).is_file())
                or (m_entry.get("raw_corners_path") and Path(str(m_entry["raw_corners_path"])).is_file())
            )
            row["Front_File"] = new_f
            row["Back_File"] = new_b
            row["Corners_File"] = new_c if has_existing_corners else ""
            if (old_f, old_b, old_c) != (new_f, new_b, str(row["Corners_File"])):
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
        explicit_unk_val = _parse_optional_bool_flag(u_raw.get("Unknown_Card")) if "Unknown_Card" in normalized_u else None
        maybe_autoclear_unknown_and_parked_flags(row, m_entry, fieldnames, explicit_unknown=explicit_unk_val)

        new_set_after = normalize_set_name(row.get("Set", ""))
        new_sub_after = str(row.get("Subset_Parallel", row.get("Subset", "Base")) or "Base").strip() or "Base"
        new_cnum_after = str(row.get("Card_Number", row.get("Card Number", "")) or "").strip().lstrip("#").upper()
        new_plr_after = str(row.get("Player") or "").strip().lower()
        new_pr_after = format_print_run(row.get("Print_Run") or row.get("Print Run") or "")
        row_identity_changed_now = (
            new_set_after != prev_set_before
            or canonical_subset_key(new_sub_after, new_set_after) != canonical_subset_key(prev_sub_before, prev_set_before)
            or new_cnum_after != prev_cnum_before
            or new_plr_after != prev_plr_before
            or new_pr_after != prev_pr_before
        )
        if row_identity_changed_now:
            identity_changed_skus.add(u_sku)
        if (
            row_identity_changed_now
            or has_identity_update
            or subset_changed_in_save
            or user_edited_card
            or explicit_manual_in_payload
            or "Needs_Review" in normalized_u
        ):
            any_identity_or_confirm_touched = True

        # Stack-aware identity propagation across `Stack_ID` while preserving member SKU, _F/_B/_C, and grades/centering!
        u_apply = _parse_optional_bool_flag(
            u_raw.get("apply_to_stack") if "apply_to_stack" in u_raw else u_raw.get("applyToStack")
        )
        eff_apply = u_apply if u_apply is not None else apply_to_stack
        sid = str(row.get("Stack_ID") or m_entry.get("stack_id") or "").strip()
        srole = str(row.get("Stack_Role") or m_entry.get("stack_role") or "").strip()
        should_propagate_stack = bool(sid) and (
            eff_apply is True
            or (
                eff_apply is None
                and srole == "leader"
                and (has_identity_update or "Needs_Review" in normalized_u or "Unknown_Card" in normalized_u)
            )
        )
        if should_propagate_stack:
            for prop_col in (
                "Set",
                "Subset_Parallel",
                "Card_Number",
                "Player",
                "Team",
                "Print_Run",
                "Attributes",
                "Needs_Review",
                "Unknown_Card",
            ):
                if prop_col in row and prop_col not in fieldnames:
                    fieldnames.append(prop_col)

            for mr in rows:
                m_sku = str(mr.get("SKU") or "").strip()
                if not m_sku or m_sku == u_sku:
                    continue
                mm = items_meta.setdefault(m_sku, {"sku": m_sku, "batch_name": b_name})
                m_sid = str(mr.get("Stack_ID") or mm.get("stack_id") or "").strip()
                if m_sid != sid:
                    continue
                if eff_apply is not True and (
                    _parse_bool_flag(mr.get("Manual_Override")) or bool(mm.get("manual_override"))
                ):
                    continue

                for prop_col in (
                    "Set",
                    "Subset_Parallel",
                    "Subset",
                    "Parallel",
                    "Card_Number",
                    "Card Number",
                    "Player",
                    "Team",
                    "Print_Run",
                    "Print Run",
                    "Attributes",
                    "Needs_Review",
                    "Unknown_Card",
                ):
                    if prop_col in fieldnames and prop_col in row:
                        mr[prop_col] = str(row.get(prop_col, "") or "")

                if eff_apply is True and (user_edited_card or _parse_bool_flag(row.get("Manual_Override"))):
                    mr["Manual_Override"] = str(row.get("Manual_Override") or "True")
                    mm["manual_override"] = bool(m_entry.get("manual_override", True))
                mm["explicit_print_run_cleared"] = bool(m_entry.get("explicit_print_run_cleared", False))
                maybe_autoclear_unknown_and_parked_flags(mr, mm, fieldnames)
                mm["unknown_card"] = _parse_bool_flag(mr.get("Unknown_Card"))

                if str(mr.get("Needs_Review") or "").strip().lower() == "false":
                    m_sig = str(mr.get("OCR_Signals") or "").strip()
                    if "UserConfirmed" not in m_sig:
                        if "OCR_Signals" not in fieldnames:
                            fieldnames.append("OCR_Signals")
                        mr["OCR_Signals"] = f"{m_sig}+UserConfirmed".strip("+")

                if eff_apply is True:
                    _apply_swap_and_rot_to_meta(
                        mm,
                        u_raw,
                        b_dir,
                        str(mr.get("Front_File") or "").strip(),
                        str(mr.get("Back_File") or "").strip(),
                    )

                old_mf = (
                    str(mr.get("Front_File") or ""),
                    str(mr.get("Back_File") or ""),
                    str(mr.get("Corners_File") or ""),
                )
                _sync_member_filenames_preserving_own_assets(
                    b_dir,
                    mr,
                    mm,
                    set_name=str(row.get("Set") or ""),
                    subset_name=str(row.get("Subset_Parallel") or "Base"),
                    card_number=str(row.get("Card_Number") or "0"),
                    player_name=str(row.get("Player") or "Unknown Player"),
                )
                new_mf = (
                    str(mr.get("Front_File") or ""),
                    str(mr.get("Back_File") or ""),
                    str(mr.get("Corners_File") or ""),
                )
                if old_mf != new_mf:
                    renamed_count += 1
                target_skus_set.add(m_sku)
                if row_identity_changed_now:
                    identity_changed_skus.add(m_sku)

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
    lock_stack.close()

    restack_info: Optional[dict[str, Any]] = None
    if target_skus_set:
        _submit_parallel_memory_recording(b_dir, rows, items_meta, target_skus_set)
        try:
            from Core.global_scan_queue import sync_user_card_edits_to_queue

            updated_map = {str(r.get("SKU") or "").strip(): r for r in rows if str(r.get("SKU") or "").strip() in target_skus_set}
            meta_map = {sku_k: items_meta.get(sku_k, {}) for sku_k in target_skus_set}
            sync_user_card_edits_to_queue(b_name, updated_map, meta_map)
            _sync_sqlite_stack_rows(b_name, updated_map, items_meta, sorted(target_skus_set))
        except Exception:
            pass
        if any_identity_or_confirm_touched:
            try:
                from Core.copy_stacker import recompute_batch_copy_stacks

                restack_info = recompute_batch_copy_stacks(
                    b_name,
                    respect_detached=True,
                    batch_dir=b_dir,
                    edited_skus_clear_detach=identity_changed_skus,
                )
                fieldnames, rows = read_manifest_csv_rows(man_p)
                items_meta = load_batch_items_metadata(b_dir)
            except Exception:
                restack_info = None

    out_cards = [hydrate_card_dict(r, b_name, items_meta.get(str(r.get("SKU") or "").strip())) for r in rows]
    enrich_batch_cards_for_guided_review(b_dir, b_name, out_cards, items_meta)
    return {
        "success": True,
        "ok": True,
        "deferred": True,
        "roiRecalculated": bool(price_or_grade_changed),
        "overridesApplied": override_applied_count,
        "renamedCount": renamed_count,
        "updatedSkus": sorted(target_skus_set),
        **({"restack": restack_info} if isinstance(restack_info, dict) else {}),
        "cards": out_cards,
    }


_PARALLEL_MEM_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tabulas-par-mem")


def _submit_parallel_memory_recording(
    b_dir: Path,
    rows: list[dict[str, Any]],
    items_meta: dict[str, dict[str, Any]],
    target_skus_set: set[str],
) -> None:
    """Offloads `_record_confirmed_parallel_memory_for_skus` off the HTTP request thread unless sync mode is forced."""
    if not target_skus_set:
        return
    skus_snap = set(target_skus_set)
    rows_snap = [dict(r) for r in rows if str(r.get("SKU") or "").strip() in skus_snap]
    meta_snap = {sku_k: dict(items_meta[sku_k]) for sku_k in skus_snap if isinstance(items_meta.get(sku_k), dict)}
    if os.environ.get("TABULAS_SYNC_PARALLEL_MEMORY", "").strip() == "1":
        _record_confirmed_parallel_memory_for_skus(b_dir, rows_snap, meta_snap, skus_snap)
        return
    try:
        _PARALLEL_MEM_EXECUTOR.submit(
            _record_confirmed_parallel_memory_for_skus,
            b_dir,
            rows_snap,
            meta_snap,
            skus_snap,
        )
    except Exception:
        pass


def _record_confirmed_parallel_memory_for_skus(
    b_dir: Path,
    rows: list[dict[str, Any]],
    items_meta: dict[str, dict[str, Any]],
    target_skus_set: set[str],
) -> None:
    """
    Best-effort hook into `Core.prototype_composites.record_scanner_parallel_memory`
    whenever a card is manually confirmed (`Needs_Review == False` or `Manual_Override`)
    with a subset/parallel. Never blocks or raises on missing files or imports.
    """
    if not target_skus_set:
        return
    try:
        from Core.prototype_composites import record_scanner_parallel_memory
    except Exception:
        return

    seen_keys: set[tuple[str, str, str]] = set()
    for r in rows:
        sku_s = str(r.get("SKU") or "").strip()
        if not sku_s or sku_s not in target_skus_set:
            continue
        if _parse_bool_flag(r.get("Unknown_Card")):
            continue
        man_val = str(r.get("Manual_Override") or "").strip()
        has_man = _parse_bool_flag(man_val) or (
            bool(man_val) and man_val.lower() not in ("false", "0", "no", "none")
        )
        is_confirmed = (not _parse_bool_flag(r.get("Needs_Review"))) or has_man
        if not is_confirmed:
            continue

        set_nm = normalize_set_name(str(r.get("Set") or "").strip())
        sub_nm = str(r.get("Subset_Parallel") or r.get("Subset") or "").strip()
        cn_nm = str(r.get("Card_Number") or "").strip().lstrip("#")
        if not set_nm or set_nm == "Unknown Set" or not sub_nm:
            continue

        m_e = items_meta.get(sku_s) or {}
        front_p: Optional[Path] = None
        f_fn = str(r.get("Front_File") or "").strip()
        if f_fn:
            cand_f = (b_dir / f_fn).resolve()
            if cand_f.is_relative_to(b_dir.resolve()) and cand_f.is_file() and cand_f.suffix.lower() != ".pdf":
                front_p = cand_f
        if front_p is None:
            raw_f_s = str(m_e.get("raw_front_path") or "").strip()
            if raw_f_s:
                rf_p = Path(raw_f_s)
                if rf_p.is_file() and rf_p.suffix.lower() != ".pdf":
                    front_p = rf_p
        if front_p is None:
            front_p = _find_preview_file(b_dir, sku_s, "F", m_e, filename_hint=f_fn)
        if front_p is None or not front_p.is_file():
            continue

        dedup_k = (set_nm, sub_nm, str(front_p))
        if dedup_k in seen_keys:
            continue
        seen_keys.add(dedup_k)
        try:
            record_scanner_parallel_memory(
                front_p,
                set_name=set_nm,
                subset_parallel=sub_nm,
                card_number=cn_nm,
            )
        except Exception:
            pass


def update_batch_card(
    b_dir: Path,
    b_name: str,
    card_or_updates: dict[str, Any] | list[dict[str, Any]],
    get_checklist_df_fn: Optional[Callable[[str], Any]] = None,
    recalc_roi_fn: Optional[Callable[[Any], Any]] = None,
    *,
    apply_to_stack: Optional[bool] = None,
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
        apply_to_stack=apply_to_stack,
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


def _find_preview_file(
    b_dir: Path,
    sku: str,
    side: str,
    m_entry: Optional[dict[str, Any]],
    filename_hint: str = "",
) -> Optional[Path]:
    """Resolve the cached ~800px WebP/image preview inside `b_dir` for `(sku, side)`."""
    b_res = b_dir.resolve()
    if isinstance(m_entry, dict):
        key = "preview_b_path" if side == "B" else "preview_f_path"
        prev_rel = str(m_entry.get(key) or "").strip().replace("\\", "/").lstrip("/")
        if prev_rel:
            cand = (b_dir / prev_rel).resolve()
            if cand.is_relative_to(b_res) and cand.is_file():
                return cand

    is_swapped = bool((m_entry or {}).get("is_fb_swapped", False))
    eff_side = ("B" if side == "F" else "F") if is_swapped else side
    if sku and eff_side in ("F", "B"):
        for ext_c in (".webp", ".jpg", ".jpeg", ".png"):
            cand = b_dir / "_previews" / f"{sku}_{eff_side}{ext_c}"
            if cand.is_file():
                return cand

    if filename_hint:
        stem = Path(str(filename_hint).replace("\\", "/")).stem
        if stem:
            for cand_st in (
                b_dir / "_previews" / f"{stem}_preview.webp",
                b_dir / "_previews" / f"{stem}.webp",
                b_dir / f"{stem}_preview.webp",
            ):
                try:
                    c_res = cand_st.resolve()
                    if c_res.is_relative_to(b_res) and c_res.is_file():
                        return c_res
                except OSError:
                    pass
    return None


def _is_preview_path_in_batch(b_dir: Path, cand_p: Path) -> bool:
    nm_low = cand_p.name.lower()
    if nm_low.endswith("_preview.webp") or nm_low.endswith(".preview.webp"):
        return True
    try:
        rel_parts = cand_p.resolve().relative_to(b_dir.resolve()).parts
        return "_previews" in rel_parts
    except Exception:
        return "_previews" in cand_p.parts


def _collect_all_preview_files_for_side(
    b_dir: Path,
    sku: str,
    side: str,
    m_entry: Optional[dict[str, Any]],
    *,
    full_p: Optional[Path] = None,
    explicit_cand: Optional[Path] = None,
    filename_hint: str = "",
) -> list[Path]:
    """Collects all existing `.webp` / `_previews` files for `(sku, side)` inside `b_dir`."""
    b_res = b_dir.resolve()
    full_res = full_p.resolve() if (full_p is not None and full_p.exists()) else None
    found: list[Path] = []
    seen: set[Path] = set()

    def _push(p_opt: Optional[Path]) -> None:
        if p_opt is None:
            return
        try:
            rp = p_opt.resolve()
        except OSError:
            return
        if not rp.is_relative_to(b_res) or not rp.is_file():
            return
        if full_res is not None and rp == full_res:
            return
        if rp not in seen:
            seen.add(rp)
            found.append(p_opt)

    if explicit_cand is not None and _is_preview_path_in_batch(b_dir, explicit_cand):
        _push(explicit_cand)

    _push(_find_preview_file(b_dir, sku, side, m_entry, filename_hint=filename_hint))

    is_swapped = bool((m_entry or {}).get("is_fb_swapped", False))
    eff_side = ("B" if side == "F" else "F") if is_swapped else side
    if sku and eff_side in ("F", "B"):
        for ext_c in (".webp", ".jpg", ".jpeg", ".png"):
            _push(b_dir / "_previews" / f"{sku}_{eff_side}{ext_c}")

    stems: list[str] = []
    if full_p is not None:
        stems.append(full_p.stem)
    if filename_hint:
        st = Path(str(filename_hint).replace("\\", "/")).stem
        if st and st not in stems:
            stems.append(st)
    for st in stems:
        _push(b_dir / f"{st}_preview.webp")
        _push(b_dir / "_previews" / f"{st}_preview.webp")
        _push(b_dir / "_previews" / f"{st}.webp")
    return found


def _bump_existing_file_mtime_after(path_obj: Path, floor_ns: int) -> int:
    try:
        cur_ns = int(path_obj.stat().st_mtime_ns)
        if cur_ns <= floor_ns:
            bumped = max(floor_ns + 1_000_000, time.time_ns())
            os.utime(path_obj, ns=(bumped, bumped))
            return bumped
        return cur_ns
    except OSError:
        return max(floor_ns + 1_000_000, time.time_ns())


def _rotate_file_and_bump_mtime(
    target_p: Path,
    degrees: Any,
    rotate_fn: Callable[[Path, Any], dict],
) -> tuple[dict[str, Any], int]:
    """Rotates `target_p` via `rotate_fn` and guarantees a strictly monotonic `st_mtime_ns`."""
    try:
        old_mt = int(target_p.stat().st_mtime_ns)
    except OSError:
        old_mt = 0
    res = rotate_fn(target_p, degrees)
    new_mt = _bump_existing_file_mtime_after(target_p, old_mt)
    return (res if isinstance(res, dict) else {}), new_mt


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
    import pymupdf

    doc = pymupdf.open(str(pdf_path))
    try:
        if doc.page_count <= 0:
            raise ValueError(f"PDF has no pages: {pdf_path.name}")
        idx = max(0, min(doc.page_count - 1, int(page_index or 0)))
        page = doc.load_page(idx)
        zoom = float(dpi) / 72.0
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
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
    apply_to_stack: bool = False,
) -> tuple[int, dict[str, Any]]:
    """
    Atomically rotates BOTH the full-res `_F`/`_B` file on disk inside `b_dir` (whenever a
    batch full-res file or `raw_front_path`/`raw_back_path` under `b_dir` exists) AND all
    matching `.webp` / `_previews` files (`_previews/<sku>_F.webp`, `<stem>_preview.webp`),
    returning updated `mtime_ns` (`cacheBust` / `fullMtimeNs` / `previewMtimeNs`) so zooming
    past `1.35x` NEVER shows an unrotated sideways original.
    """
    b_dir = (batches_dir / b_name).resolve()
    if not b_name or not b_dir.is_relative_to(batches_dir.resolve()) or not b_dir.is_dir():
        return 404, {"success": False, "error": f"Batch not found: {b_name}"}

    items_meta = load_batch_items_metadata(b_dir)
    sku, side = _resolve_sku_and_side_in_batch(
        b_dir, file_name, sku_hint=sku_hint, side_hint=side_hint, items_meta=items_meta
    )
    m_entry = items_meta.get(sku) if sku else None

    explicit_cand: Optional[Path] = None
    if file_name:
        cand_p = (b_dir / file_name).resolve()
        if not cand_p.is_relative_to(b_dir):
            return 403, {"success": False, "error": "Invalid file path."}
        if cand_p.is_file():
            explicit_cand = cand_p

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    card_row: Optional[dict[str, str]] = None
    if sku and man_p.is_file():
        try:
            _, m_rows_all = read_manifest_csv_rows(man_p)
            for r in m_rows_all:
                if str(r.get("SKU") or "").strip().upper() == sku.upper():
                    card_row = r
                    break
        except Exception:
            card_row = None

    is_swapped = bool((m_entry or {}).get("is_fb_swapped", False))
    eff_disk_side = ("B" if side == "F" else "F") if (is_swapped and side in ("F", "B")) else side

    full_p: Optional[Path] = None
    if explicit_cand is not None and not _is_preview_path_in_batch(b_dir, explicit_cand) and explicit_cand.suffix.lower() != ".pdf":
        full_p = explicit_cand

    row_side_fn = ""
    if card_row is not None and side in ("F", "B"):
        col_pick = ("Back_File" if is_swapped else "Front_File") if side == "F" else ("Front_File" if is_swapped else "Back_File")
        row_side_fn = str(card_row.get(col_pick) or "").strip()
        if full_p is None and row_side_fn:
            cand_rf = (b_dir / row_side_fn).resolve()
            if (
                cand_rf.is_relative_to(b_dir)
                and cand_rf.is_file()
                and not _is_preview_path_in_batch(b_dir, cand_rf)
                and cand_rf.suffix.lower() != ".pdf"
            ):
                full_p = cand_rf

    if full_p is None and sku and side in ("F", "B"):
        raw_k_fb = "raw_back_path" if side == "B" else "raw_front_path"
        raw_cand_s = str((m_entry or {}).get(raw_k_fb) or "").strip()
        if raw_cand_s:
            rc_p = Path(raw_cand_s)
            if (
                _is_under_any_root(rc_p, [b_dir])
                and rc_p.is_file()
                and not _is_preview_path_in_batch(b_dir, rc_p)
                and rc_p.suffix.lower() != ".pdf"
            ):
                full_p = rc_p.resolve()
        if full_p is None and eff_disk_side in ("F", "B"):
            sku_tag = f"_[{sku}]_{eff_disk_side}."
            for f_c in b_dir.iterdir():
                if (
                    f_c.is_file()
                    and sku_tag.lower() in f_c.name.lower()
                    and not _is_preview_path_in_batch(b_dir, f_c)
                    and f_c.suffix.lower() != ".pdf"
                ):
                    full_p = f_c.resolve()
                    break

    preview_paths = (
        _collect_all_preview_files_for_side(
            b_dir,
            sku,
            side,
            m_entry,
            full_p=full_p,
            explicit_cand=explicit_cand,
            filename_hint=row_side_fn or file_name,
        )
        if (sku and side in ("F", "B")) or explicit_cand is not None
        else []
    )

    if full_p is None and not preview_paths:
        return 404, {"success": False, "error": f"Image or preview not found: {file_name or sku}"}

    raw_key = "raw_back_path" if side == "B" else "raw_front_path"
    raw_str = str((m_entry or {}).get(raw_key) or "").strip()
    raw_outside_batch = bool(raw_str) and not _is_under_any_root(Path(raw_str), [b_dir])
    needs_deferred_meta_rot = raw_outside_batch or (full_p is None)

    has_snap = bool(snapshot_cb(sku)) if (snapshot_cb is not None and sku) else False

    def _post_rotate_learn_and_sync_corners(rot_deg: int, total_cw: Optional[int] = None) -> dict[str, Any]:
        info: dict[str, Any] = {"learned_orientation": False, "requeued_stage2": False}
        if not sku or rot_deg == 0 or card_row is None:
            return info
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
        # v0.29.0-beta.6: Do NOT auto-enqueue uncommitted batch cards into `stage2_polish_queue`
        # during Guided Review rotations; committed cards will auto-grade post-commit.
        info["requeued_stage2"] = False
        return info

    rot_res: dict[str, Any] = {}
    full_mtime_ns = 0
    preview_mtime_ns = 0
    already_rotated: set[Path] = set()
    pre_mtimes: dict[Path, int] = {}
    for p_pre in ([full_p] if full_p is not None else []) + list(preview_paths):
        if p_pre is not None and p_pre.is_file():
            try:
                pre_mtimes[p_pre.resolve()] = int(p_pre.stat().st_mtime_ns)
            except OSError:
                pass

    def _record_paired_rotations(r_dict: dict[str, Any]) -> None:
        nonlocal full_mtime_ns, preview_mtime_ns
        for fp_s in r_dict.get("rotatedFullPaths") or []:
            fp_p = Path(fp_s)
            if fp_p.is_file():
                rp = fp_p.resolve()
                already_rotated.add(rp)
                full_mtime_ns = max(full_mtime_ns, _bump_existing_file_mtime_after(fp_p, pre_mtimes.get(rp, 0)))
        for pp_s in r_dict.get("rotatedPreviewPaths") or []:
            pp_p = Path(pp_s)
            if pp_p.is_file():
                rp = pp_p.resolve()
                already_rotated.add(rp)
                preview_mtime_ns = max(preview_mtime_ns, _bump_existing_file_mtime_after(pp_p, pre_mtimes.get(rp, 0)))

    if full_p is not None and full_p.is_file():
        rot_res, full_mtime_ns = _rotate_file_and_bump_mtime(full_p, degrees, rotate_fn)
        already_rotated.add(full_p.resolve())
        _record_paired_rotations(rot_res)

    for p_prev in preview_paths:
        if p_prev.is_file():
            rp_prev = p_prev.resolve()
            if rp_prev in already_rotated:
                preview_mtime_ns = max(preview_mtime_ns, _bump_existing_file_mtime_after(p_prev, pre_mtimes.get(rp_prev, 0)))
                continue
            try:
                p_res, p_mt = _rotate_file_and_bump_mtime(p_prev, degrees, rotate_fn)
                already_rotated.add(rp_prev)
                preview_mtime_ns = max(preview_mtime_ns, p_mt)
                _record_paired_rotations(p_res)
                if not rot_res:
                    rot_res = p_res
            except Exception:
                if full_p is None and not rot_res:
                    raise

    norm_deg = int(rot_res.get("rotatedDegrees", degrees if isinstance(degrees, (int, float)) else 0)) % 360
    total_cw_val: Optional[int] = None

    if sku and side in ("F", "B"):
        rot_key = "back_rotation_cw" if side == "B" else "front_rotation_cw"
        if needs_deferred_meta_rot:
            m_e = items_meta.setdefault(sku, {"sku": sku, "batch_name": b_name})
            m_e[rot_key] = (int(m_e.get(rot_key) or 0) + norm_deg) % 360
            total_cw_val = int(m_e[rot_key])
            m_e["pending_rename"] = True
            save_batch_items_metadata(b_dir, items_meta)
            rot_res["front_rotation_cw"] = int(m_e.get("front_rotation_cw") or 0)
            rot_res["back_rotation_cw"] = int(m_e.get("back_rotation_cw") or 0)
        elif isinstance(m_entry, dict) and int(m_entry.get(rot_key) or 0) != 0:
            m_entry[rot_key] = 0
            save_batch_items_metadata(b_dir, items_meta)
            rot_res["front_rotation_cw"] = int(m_entry.get("front_rotation_cw") or 0)
            rot_res["back_rotation_cw"] = int(m_entry.get("back_rotation_cw") or 0)

    fresh_mtime_ns = max(full_mtime_ns, preview_mtime_ns) or int(time.time_ns())
    sync_info = _post_rotate_learn_and_sync_corners(norm_deg, total_cw=total_cw_val)
    rot_res.update(sync_info)
    rot_res["ok"] = True
    rot_res["success"] = True
    rot_res["deferred"] = bool(needs_deferred_meta_rot)
    rot_res["rotatedFullRes"] = bool(full_p is not None and full_mtime_ns > 0)
    rot_res["rotatedPreviewCount"] = int(len(preview_paths))
    rot_res["sku"] = sku
    rot_res["side"] = side
    rot_res["fullMtimeNs"] = int(full_mtime_ns)
    rot_res["previewMtimeNs"] = int(preview_mtime_ns)
    rot_res["mtime_ns"] = int(fresh_mtime_ns)
    rot_res["cacheBust"] = int(fresh_mtime_ns)
    if has_snap:
        rot_res["has_session_snapshot"] = True
    if apply_to_stack and sku and side in ("F", "B") and norm_deg:
        rot_res["stackRotatedSkus"] = _propagate_rotate_across_stack(
            b_dir, b_name, sku, side, norm_deg, rotate_fn
        )
    return 200, rot_res


def _propagate_rotate_across_stack(
    b_dir: Path,
    b_name: str,
    anchor_sku: str,
    side: str,
    norm_deg: int,
    rotate_fn: Callable[[Path, Any], dict],
) -> list[str]:
    """Rotates all other member `_F`/`_B`/`.webp` files sharing `anchor_sku`'s `Stack_ID`."""
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.is_file():
        return []
    _, rows = read_manifest_csv_rows(man_p)
    items_meta = load_batch_items_metadata(b_dir)
    anchor_row = next((r for r in rows if str(r.get("SKU") or "").strip() == anchor_sku), None)
    if anchor_row is None:
        return []
    sid = str(anchor_row.get("Stack_ID") or (items_meta.get(anchor_sku) or {}).get("stack_id") or "").strip()
    if not sid:
        return []

    sib_skus = [
        str(r.get("SKU") or "").strip()
        for r in rows
        if str(r.get("SKU") or "").strip()
        and str(r.get("SKU") or "").strip() != anchor_sku
        and str(r.get("Stack_ID") or (items_meta.get(str(r.get("SKU") or "").strip()) or {}).get("stack_id") or "").strip() == sid
    ]
    if not sib_skus:
        return []

    tgt = "back" if side == "B" else "front"
    _, bulk_res = bulk_rotate_batch_cards(
        b_dir.parent,
        b_name,
        sib_skus,
        target=tgt,
        degrees=norm_deg,
        rotate_fn=rotate_fn,
    )
    return list(bulk_res.get("skus") or [])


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
        is_swapped = bool((m_entry or {}).get("is_fb_swapped", False))
        did_any = False
        rot_updates: dict[str, int] = {}
        side_mtimes: dict[str, int] = {}
        max_mt = 0

        for side in sides:
            col_name = ("Back_File" if is_swapped else "Front_File") if side == "F" else ("Front_File" if is_swapped else "Back_File")
            fname = str(row.get(col_name) or "").strip()
            eff_disk_side = ("B" if side == "F" else "F") if is_swapped else side
            img_p: Optional[Path] = None
            if fname:
                cand = (b_dir / fname).resolve()
                if (
                    cand.is_relative_to(b_dir)
                    and cand.is_file()
                    and not _is_preview_path_in_batch(b_dir, cand)
                    and cand.suffix.lower() != ".pdf"
                ):
                    img_p = cand
            raw_k_b = "raw_back_path" if side == "B" else "raw_front_path"
            raw_s_b = str((m_entry or {}).get(raw_k_b) or "").strip()
            raw_outside = bool(raw_s_b) and not _is_under_any_root(Path(raw_s_b), [b_dir])
            if img_p is None and sku_s:
                if (
                    raw_s_b
                    and _is_under_any_root(Path(raw_s_b), [b_dir])
                    and Path(raw_s_b).is_file()
                    and not _is_preview_path_in_batch(b_dir, Path(raw_s_b))
                    and Path(raw_s_b).suffix.lower() != ".pdf"
                ):
                    img_p = Path(raw_s_b).resolve()
                else:
                    sku_tag_b = f"_[{sku_s}]_{eff_disk_side}."
                    for f_cb in b_dir.iterdir():
                        if (
                            f_cb.is_file()
                            and sku_tag_b.lower() in f_cb.name.lower()
                            and not _is_preview_path_in_batch(b_dir, f_cb)
                            and f_cb.suffix.lower() != ".pdf"
                        ):
                            img_p = f_cb.resolve()
                            break

            prev_list = _collect_all_preview_files_for_side(
                b_dir,
                sku_s,
                side,
                m_entry,
                full_p=img_p,
                filename_hint=fname,
            )

            rotated_paths: set[Path] = set()
            pre_side_mtimes: dict[Path, int] = {}
            for p_init in (img_p, *prev_list):
                if p_init is not None and p_init.is_file():
                    try:
                        pre_side_mtimes[p_init.resolve()] = int(p_init.stat().st_mtime_ns)
                    except OSError:
                        pass
            did_side = False
            side_mt = 0
            for p_cand in (img_p, *prev_list):
                if p_cand is not None and p_cand.is_file():
                    rp = p_cand.resolve()
                    if rp not in rotated_paths:
                        r_info, p_mt = _rotate_file_and_bump_mtime(p_cand, norm_deg, rotate_fn)
                        rotated_paths.add(rp)
                        for extra_s in list(r_info.get("rotatedPreviewPaths") or []) + list(r_info.get("rotatedFullPaths") or []):
                            ex_p = Path(extra_s)
                            if ex_p.is_file():
                                ex_rp = ex_p.resolve()
                                rotated_paths.add(ex_rp)
                                ex_mt = _bump_existing_file_mtime_after(ex_p, pre_side_mtimes.get(ex_rp, 0))
                                side_mt = max(side_mt, ex_mt)
                                max_mt = max(max_mt, ex_mt)
                        did_any = True
                        did_side = True
                        side_mt = max(side_mt, p_mt)
                        max_mt = max(max_mt, p_mt)

            if did_side:
                side_mtimes[side] = side_mt
                rot_key = "back_rotation_cw" if side == "B" else "front_rotation_cw"
                if raw_outside or img_p is None:
                    prev_cw = int((m_entry or {}).get(rot_key) or 0)
                    rot_updates[rot_key] = (prev_cw + norm_deg) % 360
                elif isinstance(m_entry, dict) and int(m_entry.get(rot_key) or 0) != 0:
                    rot_updates[rot_key] = 0

        s2_done = str(row.get("Stage2_Status") or "").strip().lower() == "done"
        c_file = str(row.get("Corners_File") or "").strip()
        needs_s2 = did_any and (s2_done or (bool(c_file) and (b_dir / c_file).is_file()))
        return {
            "sku": sku_s,
            "ok": did_any,
            "rot_updates": rot_updates,
            "side_mtimes": side_mtimes,
            "max_mtime_ns": max_mt,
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

    # v0.29.0-beta.6: Do NOT auto-enqueue uncommitted batch cards into `stage2_polish_queue`
    # during Guided Review bulk rotations; committed cards will auto-grade post-commit.
    requeue_skus = []

    fresh_bulk_mt = max((int(r.get("max_mtime_ns") or 0) for r in results if r["ok"]), default=0) or int(time.time_ns())
    per_sku_mtimes = {r["sku"]: r.get("side_mtimes") or {} for r in results if r["ok"]}
    return 200, {
        "ok": True,
        "success": True,
        "batch_name": b_name,
        "rotatedCount": len(rotated_skus),
        "skus": rotated_skus,
        "target": tgt,
        "degrees": norm_deg,
        "requeuedStage2Count": len(requeue_skus),
        "mtime_ns": int(fresh_bulk_mt),
        "cacheBust": int(fresh_bulk_mt),
        "perSkuMtimes": per_sku_mtimes,
    }


def swap_batch_card_front_back(
    batches_dir: Path,
    b_name: str,
    sku: str,
    *,
    apply_to_stack: bool = False,
) -> tuple[int, dict[str, Any]]:
    """
    Atomically toggles `is_fb_swapped` in `batch_items_metadata.json`, swapping
    `preview_f_path <-> preview_b_path`, `raw_front_path <-> raw_back_path`,
    `front_rotation_cw <-> back_rotation_cw`, and `deferred_front_file <-> deferred_back_file`,
    populating `raw_*_path` from physical `b_dir` files first if needed.
    When `apply_to_stack=True`, toggles F/B across all stack members sharing `Stack_ID`.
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

    stack_swapped_skus: list[str] = []
    meta_lock = (b_dir / "batch_items_metadata.json").with_suffix(".json.lock")
    with interprocess_file_lock(meta_lock):
        items_meta = load_batch_items_metadata(b_dir)

        def _toggle_one_swap(row_item: dict[str, str], sku_item: str) -> dict[str, Any]:
            m_item = items_meta.setdefault(sku_item, {"sku": sku_item, "batch_name": b_name})
            m_item["sku"] = sku_item
            m_item["batch_name"] = b_name

            f_fn_i = str(row_item.get("Front_File") or "").strip()
            b_fn_i = str(row_item.get("Back_File") or "").strip()

            if not m_item.get("raw_front_path") and f_fn_i and (b_dir / f_fn_i).is_file():
                m_item["raw_front_path"] = str(b_dir / f_fn_i)
            if not m_item.get("raw_back_path") and b_fn_i and (b_dir / b_fn_i).is_file():
                m_item["raw_back_path"] = str(b_dir / b_fn_i)

            if not m_item.get("preview_f_path"):
                pf = _find_preview_file(b_dir, sku_item, "F", m_item)
                if pf is not None:
                    m_item["preview_f_path"] = pf.relative_to(b_dir).as_posix()
                elif f_fn_i and (b_dir / f_fn_i).is_file():
                    m_item["preview_f_path"] = f_fn_i
            if not m_item.get("preview_b_path"):
                pb = _find_preview_file(b_dir, sku_item, "B", m_item)
                if pb is not None:
                    m_item["preview_b_path"] = pb.relative_to(b_dir).as_posix()
                elif b_fn_i and (b_dir / b_fn_i).is_file():
                    m_item["preview_b_path"] = b_fn_i

            if not m_item.get("deferred_front_file") and f_fn_i:
                m_item["deferred_front_file"] = f_fn_i
            if not m_item.get("deferred_back_file") and b_fn_i:
                m_item["deferred_back_file"] = b_fn_i

            m_item["is_fb_swapped"] = not bool(m_item.get("is_fb_swapped", False))
            m_item["fb_swap_reason"] = "guided_review_swap"
            m_item["preview_f_path"], m_item["preview_b_path"] = (
                str(m_item.get("preview_b_path") or ""),
                str(m_item.get("preview_f_path") or ""),
            )
            m_item["raw_front_path"], m_item["raw_back_path"] = (
                str(m_item.get("raw_back_path") or ""),
                str(m_item.get("raw_front_path") or ""),
            )
            m_item["deferred_front_file"], m_item["deferred_back_file"] = (
                str(m_item.get("deferred_back_file") or ""),
                str(m_item.get("deferred_front_file") or ""),
            )
            m_item["front_rotation_cw"], m_item["back_rotation_cw"] = (
                int(m_item.get("back_rotation_cw") or 0) % 360,
                int(m_item.get("front_rotation_cw") or 0) % 360,
            )
            m_item["pending_rename"] = True
            return m_item

        m_e = _toggle_one_swap(target_row, sku)
        stack_swapped_skus.append(sku)

        if apply_to_stack:
            sid = str(target_row.get("Stack_ID") or m_e.get("stack_id") or "").strip()
            if sid:
                for mr in rows:
                    m_sku = str(mr.get("SKU") or "").strip()
                    if not m_sku or m_sku == sku:
                        continue
                    m_sid = str(mr.get("Stack_ID") or (items_meta.get(m_sku) or {}).get("stack_id") or "").strip()
                    if m_sid == sid:
                        _toggle_one_swap(mr, m_sku)
                        stack_swapped_skus.append(m_sku)

        save_batch_items_metadata(b_dir, items_meta)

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
        "stackSwappedSkus": stack_swapped_skus,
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

    # Enriched common-to-rare subset_options + Quick Base metadata (bounded per-set LRU cache)
    po_sig: tuple[int, int] = (0, 0)
    try:
        from Core.pack_odds_engine import get_pack_odds_json_path

        po_p = get_pack_odds_json_path()
        if po_p.is_file():
            st_po = po_p.stat()
            po_sig = (int(st_po.st_mtime_ns), int(st_po.st_size))
    except Exception:
        po_sig = (0, 0)

    g_key = (
        normalize_set_name(set_name),
        cn_norm,
        sub_clean or default_sub,
        int(mtime_ns or 0),
        po_sig,
    )
    guided_bundle: Optional[dict[str, Any]] = None
    with _GUIDED_SUBSET_OPTS_LOCK:
        hit_g = _GUIDED_SUBSET_OPTS_CACHE.get(g_key)
        if hit_g is not None:
            _GUIDED_SUBSET_OPTS_CACHE.move_to_end(g_key)
            guided_bundle = hit_g

    if guided_bundle is None:
        cid_idx_g = get_set_checklist_cid_index(set_name) if set_name else _empty_set_checklist_cid_index("")
        if cid_idx_g.get("empty") and matched_rows:
            sub_rows_arg: Optional[list[dict[str, Any]]] = [
                {
                    "subset": r.get("eff_sub") or r.get("raw_subset") or "Base",
                    "card_number": r.get("card_number") or cn_clean,
                    "print_run": r.get("print_run") or "",
                    "attributes": r.get("attributes") or "",
                    "subset_family": r.get("subset_family") or "",
                    "subset_tier": r.get("subset_tier") or "",
                }
                for r in matched_rows
            ]
        else:
            sub_rows_arg = None

        qb_res = resolve_quick_base(
            set_name,
            cn_clean,
            sub_clean or default_sub,
            subset_rows=sub_rows_arg,
            cid_idx=None if sub_rows_arg else cid_idx_g,
        )
        sub_opts_enriched = build_guided_subset_options(
            set_name,
            cn_clean,
            current_subset=sub_clean or default_sub,
            subset_rows=sub_rows_arg,
            cid_idx=None if sub_rows_arg else cid_idx_g,
            extra_subsets=parallels_sorted,
        )
        guided_bundle = {
            "subset_options": sub_opts_enriched,
            "quick_base_target": qb_res["quick_base_target"],
            "quick_base_label": qb_res["quick_base_label"],
        }
        with _GUIDED_SUBSET_OPTS_LOCK:
            _GUIDED_SUBSET_OPTS_CACHE[g_key] = guided_bundle
            _GUIDED_SUBSET_OPTS_CACHE.move_to_end(g_key)
            while len(_GUIDED_SUBSET_OPTS_CACHE) > 64:
                _GUIDED_SUBSET_OPTS_CACHE.popitem(last=False)

    sub_opts_by_low = {
        str(o.get("subset_name") or "").strip().lower(): o
        for o in (guided_bundle.get("subset_options") or [])
    }
    enriched_options_list: list[dict[str, Any]] = []
    for opt in options_list:
        p_nm = str(opt.get("name") or "").strip()
        so = sub_opts_by_low.get(p_nm.lower()) or {}
        pr_fmt = format_print_run(so.get("print_run") or opt.get("printRun") or "")
        enriched_options_list.append({
            **opt,
            "subset_name": p_nm,
            "matches_card_number": bool(so.get("matches_card_number", True)),
            "card_number": str(so.get("card_number") or cn_clean),
            "print_run": pr_fmt,
            "printRun": pr_fmt,
            "attributes": str(so.get("attributes_text") or ""),
            "attribute_flags": dict(so.get("attribute_flags") or {}),
            "is_auto": bool(so.get("is_auto", False)),
            "auto_type": str(so.get("auto_type") or ""),
            "is_relic": bool(so.get("is_relic", False)),
            "relic_type": str(so.get("relic_type") or ""),
            "is_rookie": bool(so.get("is_rookie", False)),
            "subset_family": so.get("subset_family", ""),
            "subset_tier": so.get("subset_tier", 0),
            "rarity_rank": so.get("rarity_rank"),
            "est_print_run": so.get("est_print_run"),
        })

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
        "options": enriched_options_list,
        "printRuns": print_runs,
        "totalCount": len(parallels_sorted),
        "subset_options": guided_bundle["subset_options"],
        "quick_base_target": guided_bundle["quick_base_target"],
        "quick_base_label": guided_bundle["quick_base_label"],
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
_CHECKLIST_RAM_INDEX_CACHE: dict[Any, Any] = {}

_SET_CHECKLIST_CID_LOCK = threading.RLock()
_SET_CHECKLIST_CID_BUILD_LOCK = threading.Lock()
_SET_CHECKLIST_CID_CACHE: OrderedDict[tuple[str, str, int, int], dict[str, Any]] = OrderedDict()
_MASTER_CHECKLIST_CID_FILE_CACHE: OrderedDict[tuple[str, int, int, str], dict[str, Any]] = OrderedDict()

_GUIDED_SUBSET_OPTS_LOCK = threading.Lock()
_GUIDED_SUBSET_OPTS_CACHE: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()

_SET_LIB_DIR_CACHE_LOCK = threading.RLock()
_SET_LIB_DIR_CACHE: dict[str, tuple[int, list[tuple[Path, dict[str, Any]]]]] = {}


_REF_CACHE_GEN_LOCK = threading.Lock()
_LAST_SEEN_REF_GEN_SIG: tuple[str, int, int] = ("", -1, -1)


def get_reference_cache_generation_path() -> Path:
    """Returns the cross-process reference-image cache generation file path."""
    import Core.config as _cfg

    cache_sys = _cfg.resolve_sandbox_write_path(Path(getattr(_cfg, "CACHE_SYSTEM_DIR", Path(_cfg.CACHE_DIR) / "System")))
    return Path(cache_sys) / "reference_cache_generation.json"


def _clear_all_reference_lookup_caches_local() -> None:
    """Clears all in-memory Set Library & Reference Image lookup caches in the current process."""
    with _SET_LIB_ROOT_MAP_LOCK:
        _SET_LIB_ROOT_MAP_CACHE.clear()
    with _SET_LIB_PARALLEL_IDX_LOCK:
        _SET_LIB_PARALLEL_IDX_CACHE.clear()
        _SET_LIB_GROUPED_CARD_CACHE.clear()
    with _IMG_PIXEL_AREA_LOCK:
        _IMG_PIXEL_AREA_CACHE.clear()
    with _SET_LIB_DIR_CACHE_LOCK:
        _SET_LIB_DIR_CACHE.clear()
    try:
        import sys as _sys

        vg = _sys.modules.get("Core.vision_grader")
        if vg is not None and hasattr(vg, "_REF_SET_DIRS_CACHE"):
            vg_lock = getattr(vg, "_REF_SET_DIRS_LOCK", None)
            if vg_lock is not None:
                with vg_lock:
                    vg._REF_SET_DIRS_CACHE.clear()
            else:
                vg._REF_SET_DIRS_CACHE.clear()
    except Exception:
        pass


def read_reference_cache_generation(gen_file: Optional[Path | str] = None) -> dict[str, Any]:
    """Reads the current reference-image cache generation payload."""
    path = Path(gen_file) if gen_file is not None else get_reference_cache_generation_path()
    if not path.is_file():
        return {"generation": 0, "updated_at": "", "reason": "", "changed_sets": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            return {
                "generation": int(raw.get("generation") or 0),
                "updated_at": str(raw.get("updated_at") or ""),
                "reason": str(raw.get("reason") or ""),
                "changed_sets": list(raw.get("changed_sets") or []),
            }
    except Exception:
        pass
    return {"generation": 0, "updated_at": "", "reason": "", "changed_sets": []}


def bump_reference_cache_generation(
    *,
    changed_sets: Optional[Sequence[str]] = None,
    reason: str = "",
    gen_file: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Atomically increments the shared reference-image cache generation file so all
    processes (server + workers) immediately invalidate stale Set Library caches.
    """
    import Core.config as _cfg

    path = Path(gen_file) if gen_file is not None else get_reference_cache_generation_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_p = path.with_suffix(".json.lock")
    with _cfg.interprocess_file_lock(lock_p):
        cur = read_reference_cache_generation(path)
        next_gen = int(cur.get("generation") or 0) + 1
        payload = {
            "generation": next_gen,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "reason": str(reason or "cache_invalidated"),
            "changed_sets": [str(s).strip() for s in (changed_sets or ()) if str(s or "").strip()],
        }
        _cfg.atomic_write_text(path, json.dumps(payload, indent=2), encoding="utf-8")
        try:
            st = path.stat()
            sig = (str(path), int(st.st_mtime_ns), int(next_gen))
        except OSError:
            sig = (str(path), -1, int(next_gen))
        global _LAST_SEEN_REF_GEN_SIG
        with _REF_CACHE_LOCK_SAFE():
            _LAST_SEEN_REF_GEN_SIG = sig
    clear_review_api_caches()
    return payload


def _REF_CACHE_LOCK_SAFE():
    return _REF_CACHE_GEN_LOCK


def _sync_reference_caches_if_generation_bumped(gen_file: Optional[Path | str] = None) -> bool:
    """
    `<0.05ms` stat check: if another process bumped `reference_cache_generation.json`,
    clears in-memory Set Library & checklist CID caches before serving reference lookups.
    """
    global _LAST_SEEN_REF_GEN_SIG
    path = Path(gen_file) if gen_file is not None else get_reference_cache_generation_path()
    if not path.is_file():
        return False
    try:
        mt_ns = int(path.stat().st_mtime_ns)
    except OSError:
        return False
    path_s = str(path)
    with _REF_CACHE_GEN_LOCK:
        if _LAST_SEEN_REF_GEN_SIG[0] == path_s and _LAST_SEEN_REF_GEN_SIG[1] == mt_ns:
            return False
        gen_num = int(read_reference_cache_generation(path).get("generation") or 0)
        if _LAST_SEEN_REF_GEN_SIG[0] == path_s and _LAST_SEEN_REF_GEN_SIG[2] == gen_num:
            _LAST_SEEN_REF_GEN_SIG = (path_s, mt_ns, gen_num)
            return False
        _LAST_SEEN_REF_GEN_SIG = (path_s, mt_ns, gen_num)
    clear_review_api_caches()
    return True


def clear_checklist_ram_index_cache() -> None:
    """Thread-safe invalidation of RAM checklist & per-set CID lookup caches."""
    with _CHECKLIST_RAM_INDEX_LOCK:
        _CHECKLIST_RAM_INDEX_CACHE.clear()
    with _SET_CHECKLIST_CID_LOCK:
        _SET_CHECKLIST_CID_CACHE.clear()
        _MASTER_CHECKLIST_CID_FILE_CACHE.clear()
    with _GUIDED_SUBSET_OPTS_LOCK:
        _GUIDED_SUBSET_OPTS_CACHE.clear()


def clear_review_api_caches() -> None:
    """Clears all in-memory manifest, inventory, checklist, CID, reference image, and guided-options caches."""
    for lock_obj, cache_attrs in (
        (_MANIFEST_MEM_CACHE_LOCK, (_MANIFEST_MEM_CACHE, _ITEMS_META_MEM_CACHE)),
        (_INV_FAST_MEM_LOCK, (_INV_FAST_MEM_CACHE,)),
        (_DIAG_FAST_MEM_LOCK, (_DIAG_FAST_MEM_CACHE,)),
        (_INV_IMG_LOC_LOCK, (_INV_IMG_LOC_CACHE,)),
        (_CHK_FAST_INDEX_LOCK, (_CHK_FAST_INDEX_CACHE,)),
        (_SET_LIB_DIR_CACHE_LOCK, (_SET_LIB_DIR_CACHE,)),
    ):
        with lock_obj:
            for c_dict in cache_attrs:
                c_dict.clear()
    _clear_all_reference_lookup_caches_local()
    clear_checklist_ram_index_cache()


def _extract_ram_index_dict_safe(ram_val: Any) -> Optional[dict[str, Any]]:
    """Unwraps a `_CHECKLIST_RAM_INDEX_CACHE` value whether stored as a `dict` or a tuple containing a `dict`."""
    if isinstance(ram_val, dict):
        return ram_val
    if isinstance(ram_val, tuple):
        for elem in ram_val:
            if isinstance(elem, dict):
                return elem
    return None


def _iter_checklist_ram_index_subsets_for_set(set_clean: str) -> list[str]:
    """
    Thread-safe, tuple-length-agnostic reader of `_CHECKLIST_RAM_INDEX_CACHE`.
    Snapshots `list(_CHECKLIST_RAM_INDEX_CACHE.items())` under `_CHECKLIST_RAM_INDEX_LOCK`
    and handles arbitrary key shapes (string keys like `"set::2026 topps"`, 2-tuples,
    3+-tuples populated by `[PRELOAD]`) without ever unpacking a fixed 2-tuple.
    """
    if not set_clean:
        return []
    target_low = set_clean.strip().lower()
    target_skey = canonical_set_key(set_clean)
    with _CHECKLIST_RAM_INDEX_LOCK:
        items_snap = list(_CHECKLIST_RAM_INDEX_CACHE.items())

    out: list[str] = []
    seen: set[str] = set()
    for ck_key, ram_val in items_snap:
        ck_set_raw = ck_key[0] if (isinstance(ck_key, tuple) and len(ck_key) >= 1) else str(ck_key)
        ck_set_norm = str(ck_set_raw or "").strip().lower()
        if ck_set_norm.startswith("set::"):
            ck_set_norm = ck_set_norm[5:].strip()
        if not ck_set_norm or ck_set_norm == "__master__":
            continue
        if ck_set_norm != target_low and canonical_set_key(ck_set_norm) != target_skey:
            continue
        ram_dict = _extract_ram_index_dict_safe(ram_val)
        if not isinstance(ram_dict, dict):
            continue
        for sub_v in (ram_dict.get("subsets_sorted") or ram_dict.get("subsets") or []):
            s_clean = str(sub_v or "").strip()
            if s_clean and s_clean not in seen:
                seen.add(s_clean)
                out.append(s_clean)
    return out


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
            "rows_by_base_cn": {},
            "all_roots_options": {},
            "cid_by_key": {},
            "has_row_by_key": set(),
            "row_by_cid": {},
            "cids_by_subset": {},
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
    tcdb_ids_col = set_df["TCDB_ID"].tolist() if "TCDB_ID" in set_df.columns else [""] * n_rows
    card_ids_col = set_df["Card_ID"].tolist() if "Card_ID" in set_df.columns else [""] * n_rows
    furls_col = set_df["Front_URL"].tolist() if "Front_URL" in set_df.columns else [""] * n_rows
    burls_col = set_df["Back_URL"].tolist() if "Back_URL" in set_df.columns else [""] * n_rows
    fams_col = set_df["Subset_Family"].tolist() if "Subset_Family" in set_df.columns else [""] * n_rows
    tiers_col = set_df["Subset_Tier"].tolist() if "Subset_Tier" in set_df.columns else [""] * n_rows

    grouped: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    decomp_cache: dict[tuple[str, str], tuple[str, str, bool, str]] = {}
    exact_rows_by_cn: dict[str, list[dict[str, str]]] = {}
    rows_by_base_cn: dict[str, list[dict[str, str]]] = {}
    all_roots_options: dict[str, tuple[bool, list[tuple[str, str]]]] = {}
    cid_by_key: dict[tuple[str, str], str] = {}
    has_row_by_key: set[tuple[str, str]] = set()
    row_by_cid: dict[str, dict[str, str]] = {}
    cids_by_subset: dict[str, list[dict[str, str]]] = {}
    ram_tax_memo: dict[tuple[str, str, str], tuple[str, str]] = {}

    for row_set_v, cn_v, plr_v, sub_v, par_v, pr_v, tm_v, attr_v, cid_v, tid_v, card_id_v, furl_v, burl_v, fam_v, tier_v in zip(
        sets_col, cns_col, plrs_col, subs_col, pars_col, prs_col, teams_col, attrs_col, cids_col,
        tcdb_ids_col, card_ids_col, furls_col, burls_col, fams_col, tiers_col
    ):
        row_set_s = normalize_set_name(str(row_set_v or set_name or ""))
        cn = str(cn_v or "").strip().lstrip("#")
        plr = str(plr_v or "").strip()
        sub_s = str(sub_v or "Base").strip() or "Base"
        par_s = str(par_v or "").strip()
        tm_s = str(tm_v or "").strip()
        attr_s = str(attr_v or "").strip()
        pr_str = format_print_run(pr_v or "")
        cid_norm = extract_checklist_row_cid(
            cid_v, tcdb_id=tid_v, card_id=card_id_v, front_url=furl_v, back_url=burl_v
        )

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
        sub_ck = canonical_subset_key(eff_sub, row_set_s or set_name)
        raw_sub_ck = canonical_subset_key(sub_s, row_set_s or set_name)
        fam_s = str(fam_v or "").strip()
        tier_s = str(tier_v or "").strip()
        if not fam_s or tier_s not in {"0", "1", "2", "3", "4"}:
            tmk = (sub_s, par_s, pr_str)
            cached_t = ram_tax_memo.get(tmk)
            if cached_t is None:
                t_res = classify_subset_taxonomy(
                    sub_s,
                    set_name=row_set_s or set_name,
                    parallel_name=par_s,
                    print_run=pr_str,
                    known_insert_roots=known_roots,
                )
                cached_t = (str(t_res["subset_family"]), str(int(t_res["subset_tier"])))
                ram_tax_memo[tmk] = cached_t
            fam_s, tier_s = cached_t
        if cn_norm:
            row_entry = {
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
                "subset_family": fam_s,
                "subset_tier": tier_s,
            }
            exact_rows_by_cn.setdefault(cn_norm, []).append(row_entry)
            cn_base = base_card_number_key(cn)
            if cn_base:
                rows_by_base_cn.setdefault(cn_base, []).append(row_entry)
            has_row_by_key.add((cn_norm, sub_ck))
            has_row_by_key.add((cn_norm, raw_sub_ck))
            if cid_norm:
                cid_by_key.setdefault((cn_norm, sub_ck), cid_norm)
                cid_by_key.setdefault((cn_norm, raw_sub_ck), cid_norm)
                cid_rec = {
                    "subset": eff_sub,
                    "raw_subset": sub_s,
                    "subset_canon": sub_ck,
                    "raw_subset_canon": raw_sub_ck,
                    "card_number": cn,
                    "cnum_norm": cn_norm,
                    "player": plr,
                    "root_key": root_key,
                    "cid": cid_norm,
                }
                row_by_cid.setdefault(cid_norm, cid_rec)
                cids_by_subset.setdefault(sub_ck, []).append(cid_rec)
                if raw_sub_ck != sub_ck:
                    cids_by_subset.setdefault(raw_sub_ck, []).append(cid_rec)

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
        "rows_by_base_cn": rows_by_base_cn,
        "all_roots_options": all_roots_options,
        "cid_by_key": cid_by_key,
        "has_row_by_key": has_row_by_key,
        "row_by_cid": row_by_cid,
        "cids_by_subset": cids_by_subset,
    }


def _collect_rows_for_card_number(
    idx: dict[str, Any],
    card_num: str,
) -> list[dict[str, Any]]:
    """Returns exact card-number rows first, plus variation-stem siblings (e.g. 90AS-8 <-> 90AS-8a/b)."""
    cn_clean = str(card_num or "").strip().lstrip("#")
    if not cn_clean or not idx or idx.get("empty"):
        return []
    cn_norm = norm(cn_clean)
    exact_rows = list((idx.get("exact_rows_by_cn") or {}).get(cn_norm) or [])
    cn_base = base_card_number_key(cn_clean)
    base_rows = list((idx.get("rows_by_base_cn") or {}).get(cn_base) or []) if cn_base else []
    if not exact_rows:
        return base_rows
    if not base_rows:
        return exact_rows
    out = list(exact_rows)
    seen_ids = {id(r) for r in exact_rows}
    for r in base_rows:
        if id(r) not in seen_ids:
            seen_ids.add(id(r))
            out.append(r)
    return out


_SET_CHECKLIST_INDEX_CACHE = _CHECKLIST_RAM_INDEX_CACHE


def get_or_build_checklist_ram_index(
    set_df,
    set_name: str = "",
    mtime_ns: Optional[int] = None,
) -> dict[str, Any]:
    """Returns an mtime_ns-cached RAM checklist index for sub-3ms lookups (single-flight per cold key)."""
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

    with _get_singleflight_lock("ram_idx", (cache_key, version_tok)):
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

    rows = _collect_rows_for_card_number(idx, clean_cnum)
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
    norm_s = normalize_set_name(set_name) if set_name else ""
    # Try catalog.sqlite3 WAL index first when a set is specified and indexed on disk (non-blocking)
    if norm_s and (set_df is None or set_df.empty):
        try:
            from Core.catalog_db import query_checklist_lookup_catalog

            sq_res = query_checklist_lookup_catalog(norm_s, q_txt=q_txt, card_num=card_num, sub_hint=sub_hint, lim=lim, blocking=False)
            if sq_res is not None:
                return sq_res
        except Exception:
            pass
    if norm_s and set_df is not None and not set_df.empty:
        # Check if disk checklist is already synced in catalog.sqlite3 (sub-5ms non-blocking path)
        try:
            from Core.catalog_db import query_checklist_lookup_catalog

            sq_res = query_checklist_lookup_catalog(norm_s, q_txt=q_txt, card_num=card_num, sub_hint=sub_hint, lim=lim, blocking=False)
            if sq_res is not None:
                return sq_res
        except Exception:
            pass

    if set_df is None or set_df.empty:
        return {"subsets": ["Base"], "matches": [], "exact": None}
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
        # Try SQLite WAL checklist index before falling back to empty payload
        if set_name:
            try:
                from Core.catalog_db import query_checklist_rows_for_card_catalog

                sq_rows_only = query_checklist_rows_for_card_catalog(set_name, card_number=cn_clean, blocking=False)
                if sq_rows_only:
                    sub_opts_sq = build_guided_subset_options(
                        set_name,
                        cn_clean,
                        current_subset=sub_clean or "Base",
                        subset_rows=sq_rows_only,
                    )
                    opts_sq = [
                        {
                            "name": o["subset_name"],
                            "subset_name": o["subset_name"],
                            "subset": o["subset_name"],
                            "parallel": "Base" if o["subset_name"].lower() == "base" else o["subset_name"],
                            "subsetRoot": o.get("subset_family") or "Base",
                            "isInsertOnly": int(o.get("subset_tier") or 0) >= 3,
                            "matches_card_number": bool(o.get("matches_card_number")),
                            "card_number": str(o.get("card_number") or cn_clean),
                            "print_run": str(o.get("print_run") or ""),
                            "printRun": str(o.get("print_run") or ""),
                            "attributes": str(o.get("attributes_text") or ""),
                            "attribute_flags": dict(o.get("attribute_flags") or {}),
                            "is_auto": bool(o.get("is_auto")),
                            "auto_type": str(o.get("auto_type") or ""),
                            "is_relic": bool(o.get("is_relic")),
                            "relic_type": str(o.get("relic_type") or ""),
                            "is_rookie": bool(o.get("is_rookie")),
                            "subset_family": o.get("subset_family"),
                            "subset_tier": o.get("subset_tier"),
                            "rarity_rank": o.get("rarity_rank"),
                            "est_print_run": o.get("est_print_run"),
                        }
                        for o in sub_opts_sq
                    ]
                    parallels_sq = [o["name"] for o in opts_sq]
                    pr_map_sq = {o["name"]: o["print_run"] for o in opts_sq if o["print_run"]}
                    qb_res_sq = resolve_quick_base(set_name, cn_clean, sub_clean or "Base", subset_rows=sq_rows_only)
                    return {
                        "ok": True,
                        "success": True,
                        "set": set_name,
                        "cardNumber": cn_clean,
                        "subsetRoot": "Base",
                        "defaultSubset": "Base",
                        "defaultParallel": "Base",
                        "isInsertOnly": False,
                        "parallels": parallels_sq,
                        "options": opts_sq,
                        "printRuns": pr_map_sq,
                        "totalCount": len(parallels_sq),
                        "subset_options": sub_opts_sq,
                        "quick_base_target": qb_res_sq["quick_base_target"],
                        "quick_base_label": qb_res_sq["quick_base_label"],
                        "source": "sqlite",
                    }
            except Exception:
                pass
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
    matched_rows = _collect_rows_for_card_number(idx, cn_clean) if cn_norm else []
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

    # Enriched common-to-rare subset_options + Quick Base metadata (bounded per-set LRU cache)
    po_sig: tuple[int, int] = (0, 0)
    try:
        from Core.pack_odds_engine import get_pack_odds_json_path

        po_p = get_pack_odds_json_path()
        if po_p.is_file():
            st_po = po_p.stat()
            po_sig = (int(st_po.st_mtime_ns), int(st_po.st_size))
    except Exception:
        po_sig = (0, 0)

    g_key = (
        normalize_set_name(set_name),
        cn_norm,
        sub_clean or default_sub,
        int(mtime_ns or 0),
        po_sig,
    )
    guided_bundle: Optional[dict[str, Any]] = None
    with _GUIDED_SUBSET_OPTS_LOCK:
        hit_g = _GUIDED_SUBSET_OPTS_CACHE.get(g_key)
        if hit_g is not None:
            _GUIDED_SUBSET_OPTS_CACHE.move_to_end(g_key)
            guided_bundle = hit_g

    if guided_bundle is None:
        cid_idx_g = get_set_checklist_cid_index(set_name) if set_name else _empty_set_checklist_cid_index("")
        if cid_idx_g.get("empty") and matched_rows:
            sub_rows_arg: Optional[list[dict[str, Any]]] = [
                {
                    "subset": r.get("eff_sub") or r.get("raw_subset") or "Base",
                    "card_number": r.get("card_number") or cn_clean,
                    "print_run": r.get("print_run") or "",
                    "attributes": r.get("attributes") or "",
                    "subset_family": r.get("subset_family") or "",
                    "subset_tier": r.get("subset_tier") or "",
                }
                for r in matched_rows
            ]
        else:
            sub_rows_arg = None

        qb_res = resolve_quick_base(
            set_name,
            cn_clean,
            sub_clean or default_sub,
            subset_rows=sub_rows_arg,
            cid_idx=None if sub_rows_arg else cid_idx_g,
        )
        sub_opts_enriched = build_guided_subset_options(
            set_name,
            cn_clean,
            current_subset=sub_clean or default_sub,
            subset_rows=sub_rows_arg,
            cid_idx=None if sub_rows_arg else cid_idx_g,
            extra_subsets=parallels_sorted,
        )
        guided_bundle = {
            "subset_options": sub_opts_enriched,
            "quick_base_target": qb_res["quick_base_target"],
            "quick_base_label": qb_res["quick_base_label"],
        }
        with _GUIDED_SUBSET_OPTS_LOCK:
            _GUIDED_SUBSET_OPTS_CACHE[g_key] = guided_bundle
            _GUIDED_SUBSET_OPTS_CACHE.move_to_end(g_key)
            while len(_GUIDED_SUBSET_OPTS_CACHE) > 64:
                _GUIDED_SUBSET_OPTS_CACHE.popitem(last=False)

    sub_opts_by_low = {
        str(o.get("subset_name") or "").strip().lower(): o
        for o in (guided_bundle.get("subset_options") or [])
    }
    enriched_options_list: list[dict[str, Any]] = []
    for opt in options_list:
        p_nm = str(opt.get("name") or "").strip()
        so = sub_opts_by_low.get(p_nm.lower()) or {}
        pr_fmt = format_print_run(so.get("print_run") or opt.get("printRun") or "")
        enriched_options_list.append({
            **opt,
            "subset_name": p_nm,
            "matches_card_number": bool(so.get("matches_card_number", True)),
            "card_number": str(so.get("card_number") or cn_clean),
            "print_run": pr_fmt,
            "printRun": pr_fmt,
            "attributes": str(so.get("attributes_text") or ""),
            "attribute_flags": dict(so.get("attribute_flags") or {}),
            "is_auto": bool(so.get("is_auto", False)),
            "auto_type": str(so.get("auto_type") or ""),
            "is_relic": bool(so.get("is_relic", False)),
            "relic_type": str(so.get("relic_type") or ""),
            "is_rookie": bool(so.get("is_rookie", False)),
            "subset_family": so.get("subset_family", ""),
            "subset_tier": so.get("subset_tier", 0),
            "rarity_rank": so.get("rarity_rank"),
            "est_print_run": so.get("est_print_run"),
        })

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
        "options": enriched_options_list,
        "printRuns": print_runs,
        "totalCount": len(parallels_sorted),
        "subset_options": guided_bundle["subset_options"],
        "quick_base_target": guided_bundle["quick_base_target"],
        "quick_base_label": guided_bundle["quick_base_label"],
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


def _is_prefix_tolerant_subset_match(
    disk_subset: str,
    target_subset: str,
    set_name: str,
    *,
    disk_subset_bracket: str = "",
) -> bool:
    if canonical_subset_key(disk_subset, set_name) == canonical_subset_key(target_subset, set_name):
        return True
    raw_br = str(disk_subset_bracket or disk_subset or "").strip()
    if len(raw_br) < 40:
        return False
    from Core.scope_filters import subset_matches_truncated_prefix

    return subset_matches_truncated_prefix(disk_subset, target_subset, set_name)


def resolve_template_reference_paths_tolerant(
    set_name: str,
    subset_name: str,
    card_number: str,
    *,
    tcdb_cid: str = "",
    reference_templates_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """
    `TCDB<CID>`-First Exact Parallel Image Resolver:
      1. Exact `TCDB<CID>` match (`match_type="exact_cid"`, `match_kind="exact_card"`).
         If checklist row has a `CID` and `[TCDB<CID>]` is NOT on disk -> STOP exact matching
         (never falling through to 42-char `[Subset]` prefix collisions!).
      2. Exact non-truncated filename match (only when checklist row lacks a `CID`), requiring
         100% exact normalized `[Subset]` equality when `len(subset_bracket) < 40`.
      3. Honest sibling parallel sample (`match_type="parallel_sample"`, `match_kind="subset_exemplar"`)
         verified by sibling `CID`, with `base_front_url` / `base_back_url` attached separately.
    """
    empty_res: dict[str, Any] = {
        "front_rel": "",
        "back_rel": "",
        "front_abs": "",
        "back_abs": "",
        "match_kind": "none",
        "match_type": "none",
        "exact_card_match": False,
        "sample_label": "",
        "cid_tag": "",
        "base_front_url": "",
        "base_back_url": "",
    }
    set_clean = normalize_set_name(set_name)
    base_dir = _resolve_live_reference_templates_dir(reference_templates_dir)
    if not set_clean or not base_dir.is_dir():
        return empty_res

    s_dir = _resolve_set_library_subdir_cached(base_dir, set_clean)
    if s_dir is None or not s_dir.is_dir():
        return empty_res

    grouped = _get_grouped_set_library_index_cached(base_dir, s_dir)
    if not grouped.get("entries"):
        return empty_res

    cid_idx = get_set_checklist_cid_index(set_clean)
    resolved = _resolve_card_parallel_strict(
        set_clean,
        subset_name or "Base",
        card_number or "",
        grouped,
        cid_idx,
        explicit_cid=tcdb_cid,
    )

    f_rel = str(resolved.get("front_rel") or "")
    b_rel = str(resolved.get("back_rel") or "")
    f_abs = str((base_dir / f_rel)) if f_rel else ""
    b_abs = str((base_dir / b_rel)) if b_rel else ""
    m_type = str(resolved.get("match_type") or "none")
    if resolved.get("exact_card_match"):
        m_kind = "exact_card"
    elif m_type == "parallel_sample" and (f_rel or b_rel):
        m_kind = "subset_exemplar"
    else:
        m_kind = "none"

    return {
        "front_rel": f_rel,
        "back_rel": b_rel,
        "front_abs": f_abs,
        "back_abs": b_abs,
        "match_kind": m_kind,
        "match_type": m_type,
        "exact_card_match": bool(resolved.get("exact_card_match")),
        "sample_label": str(resolved.get("sample_label") or ""),
        "cid_tag": str(resolved.get("cid_tag") or ""),
        "base_front_url": str(resolved.get("base_front_url") or ""),
        "base_back_url": str(resolved.get("base_back_url") or ""),
    }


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
    enqueue_stage2: bool = False,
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
                force_uncommitted=bool(enqueue_stage2),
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
            is_case_only = old_fn.lower() == new_fn.lower()
            if src_p.is_file() and (is_case_only or not dst_p.exists()):
                try:
                    case_safe_rename_path(src_p, dst_p)
                except OSError:
                    pass
    if old_c and new_cf and old_c != new_cf:
        src_c = b_dir / old_c
        dst_c = b_dir / new_cf
        is_case_only_c = old_c.lower() == new_cf.lower()
        if src_c.is_file() and (is_case_only_c or not dst_c.exists()):
            try:
                case_safe_rename_path(src_c, dst_c)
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
        from Core.global_scan_queue import _begin_immediate_with_retry, _open_queue_db, resolve_queue_db_path

        eff_db = resolve_queue_db_path(db_path)
        if not eff_db.is_file():
            return
        conn = _open_queue_db(eff_db, ensure_schema=False)
        try:
            has_items_tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='scan_card_items'"
            ).fetchone()
            if has_items_tbl is None:
                return
            _begin_immediate_with_retry(conn)
            try:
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
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise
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
        if "Stack_Detached" not in fieldnames:
            fieldnames.append("Stack_Detached")
        target_row["Stack_ID"] = fresh_stack_id
        target_row["Stack_Role"] = "leader"
        target_row["Stack_Count"] = "1"
        target_row["Stack_Seq"] = "1"
        target_row["Stack_Detached"] = "True"
        target_row["Excluded_Identities"] = serialize_excluded_identities(updated_excl)

        m_target["stack_id"] = fresh_stack_id
        m_target["stack_role"] = "leader"
        m_target["stack_count"] = 1
        m_target["stack_seq"] = 1
        m_target["stack_detached"] = True
        m_target["kicked_out_of_stack"] = True
        m_target["detached_from_identity"] = dict(former_identity)
        m_target["stack_updated_at"] = time.time()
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


def stack_selected_batch_cards(
    batches_dir: Path,
    b_name: str,
    skus: Sequence[str],
    *,
    target_leader_sku: str = "",
    expand_selected_stacks: bool = True,
    db_path: Optional[Path] = None,
) -> tuple[int, dict[str, Any]]:
    """
    Atomically stacks selected SKUs / stacks in `<batches_dir>/<b_name>` under `_batch_manifest_atomic_lock`:
      - Combines 2+ existing stacks into 1 (`mode="merge_stacks"`)
      - Creates a new stack from 2+ single cards (`mode="create_stack"`)
      - Adds selected single cards into a selected stack (`mode="add_to_stack"`)
      - Handles mixed selections (`mode="mixed"`)
    Preserves each card's unique `SKU`, `Scan_Order`, `_F`/`_B`/`_C` image assets, and grades/centering.
    """
    from Core.copy_stacker import (
        STACK_PROPAGATED_IDENTITY_FIELDS,
        identity_matches_exclusion,
        make_stack_id,
    )

    batches_root = Path(batches_dir).resolve()
    clean_b = str(b_name or "").strip()
    b_dir = (batches_root / clean_b).resolve()
    req_skus = list(dict.fromkeys(str(s).strip() for s in (skus or []) if str(s or "").strip()))
    explicit_leader = str(target_leader_sku or "").strip()

    if not clean_b or not req_skus or not b_dir.is_relative_to(batches_root) or not b_dir.is_dir():
        return 400, {"ok": False, "success": False, "error": "Valid batch_name and skus list are required."}

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.is_file():
        return 404, {"ok": False, "success": False, "error": f"Manifest not found for batch: {clean_b}"}

    now_iso = datetime.now().isoformat(timespec="seconds")

    with _batch_manifest_atomic_lock(b_dir):
        fieldnames, rows = read_manifest_csv_rows(man_p)
        fieldnames = _ensure_stack_columns_in_fieldnames(fieldnames)
        if "Stack_Detached" not in fieldnames:
            fieldnames.append("Stack_Detached")
        items_meta = load_batch_items_metadata(b_dir)

        row_idx_by_sku: dict[str, int] = {}
        rows_by_sku: dict[str, dict[str, str]] = {}
        for i_r, r in enumerate(rows):
            sk = str(r.get("SKU") or "").strip()
            if sk:
                row_idx_by_sku[sk] = i_r
                rows_by_sku[sk] = r

        missing_skus = [s for s in req_skus if s not in rows_by_sku]
        if missing_skus:
            return 404, {"ok": False, "success": False, "error": f"SKU(s) not found in '{clean_b}': {', '.join(missing_skus)}"}

        if explicit_leader and explicit_leader not in rows_by_sku:
            return 404, {"ok": False, "success": False, "error": f"Target leader SKU '{explicit_leader}' not found in '{clean_b}'"}

        # Map existing Stack_ID -> ordered member SKUs
        stack_members_by_id: dict[str, list[str]] = {}
        sku_stack_id: dict[str, str] = {}
        for i_r, r in enumerate(rows):
            sk = str(r.get("SKU") or "").strip()
            if not sk:
                continue
            sid = _guided_stack_id(r, items_meta.get(sk))
            if sid:
                sku_stack_id[sk] = sid
                stack_members_by_id.setdefault(sid, []).append(sk)

        # Expand selected stack leaders when expand_selected_stacks=True
        combined_skus: list[str] = []
        seen_comb: set[str] = set()
        selected_multi_sids: list[str] = []
        selected_single_skus: list[str] = []
        seen_multi_sid_set: set[str] = set()

        for sk in req_skus:
            sid = sku_stack_id.get(sk, "")
            members = stack_members_by_id.get(sid, []) if sid else []
            role_now = str(rows_by_sku[sk].get("Stack_Role") or (items_meta.get(sk) or {}).get("stack_role") or "leader").strip().lower()
            is_multi_stack = len(members) > 1
            if is_multi_stack and (expand_selected_stacks and role_now == "leader" or set(members).issubset(set(req_skus))):
                if sid not in seen_multi_sid_set:
                    seen_multi_sid_set.add(sid)
                    selected_multi_sids.append(sid)
                for m_sk in members:
                    if m_sk not in seen_comb:
                        seen_comb.add(m_sk)
                        combined_skus.append(m_sk)
            else:
                if is_multi_stack and sid in seen_multi_sid_set:
                    continue
                if sk not in seen_comb:
                    seen_comb.add(sk)
                    combined_skus.append(sk)
                    selected_single_skus.append(sk)

        if len(combined_skus) < 2:
            return 400, {"ok": False, "success": False, "error": "Select at least 2 cards or stacks to stack together."}

        distinct_sids_in_combined = {sku_stack_id.get(sk, "") for sk in combined_skus if sku_stack_id.get(sk, "")}
        if len(distinct_sids_in_combined) == 1:
            only_sid = next(iter(distinct_sids_in_combined))
            if len(stack_members_by_id.get(only_sid, [])) == len(combined_skus) and all(
                sku_stack_id.get(sk) == only_sid for sk in combined_skus
            ):
                return 400, {"ok": False, "success": False, "error": "Selected cards are already in the same stack."}

        # Determine mode
        if len(selected_multi_sids) >= 2 and not selected_single_skus:
            mode = "merge_stacks"
        elif len(selected_multi_sids) == 1 and selected_single_skus:
            mode = "add_to_stack"
        elif not selected_multi_sids:
            mode = "create_stack"
        else:
            mode = "mixed"

        def _is_confirmed_rank(sk: str) -> tuple[int, int, tuple]:
            r_d = rows_by_sku[sk]
            m_d = items_meta.get(sk)
            is_unk = is_unknown_or_unmatched_card_row(r_d, m_d)
            needs_rev = str(r_d.get("Needs_Review") or "").strip().lower() == "true"
            return (
                0 if not is_unk else 1,
                0 if not needs_rev else 1,
                _row_scan_order_tuple(r_d, row_idx_by_sku[sk]),
            )

        # Deterministic leader & target_stack_id
        if explicit_leader and explicit_leader in combined_skus:
            leader_sku = explicit_leader
            ex_sid = sku_stack_id.get(leader_sku, "")
            target_stack_id = ex_sid if (ex_sid and len(stack_members_by_id.get(ex_sid, [])) > 1) else make_stack_id(clean_b, leader_sku)
        elif selected_multi_sids:
            def _stack_rank(sid: str) -> tuple[int, tuple]:
                mems = stack_members_by_id.get(sid, [])
                best_mem = min(mems, key=_is_confirmed_rank)
                return (-len(mems), _is_confirmed_rank(best_mem))

            win_sid = min(selected_multi_sids, key=_stack_rank)
            target_stack_id = win_sid
            win_mems = stack_members_by_id.get(win_sid, [])
            leader_cand = next(
                (m for m in win_mems if str(rows_by_sku[m].get("Stack_Role") or "").strip().lower() == "leader"),
                win_mems[0],
            )
            leader_sku = leader_cand
        else:
            leader_sku = min(combined_skus, key=_is_confirmed_rank)
            ex_sid = sku_stack_id.get(leader_sku, "")
            target_stack_id = ex_sid or make_stack_id(clean_b, leader_sku)

        leader_row = rows_by_sku[leader_sku]
        m_leader = items_meta.setdefault(leader_sku, {"sku": leader_sku, "batch_name": clean_b})
        leader_row["Stack_ID"] = target_stack_id
        leader_row["Stack_Role"] = "leader"
        leader_row["Stack_Detached"] = "False"
        m_leader["stack_id"] = target_stack_id
        m_leader["stack_role"] = "leader"
        m_leader["stack_updated_at"] = now_iso
        m_leader.pop("stack_detached", None)
        m_leader.pop("kicked_out_of_stack", None)
        m_leader.pop("detached_from_identity", None)
        m_leader["stack_discrepancy"] = False
        m_leader.pop("stack_discrepancy_score", None)

        leader_ident = {
            "Set": str(leader_row.get("Set") or ""),
            "Subset_Parallel": str(leader_row.get("Subset_Parallel") or "Base"),
            "Card_Number": str(leader_row.get("Card_Number") or ""),
            "Player": str(leader_row.get("Player") or ""),
        }

        vacated_stack_ids: set[str] = set()
        absorbed_stack_ids: list[str] = []
        touched_skus: set[str] = {leader_sku}

        # Include any pre-existing members of target_stack_id that weren't in combined_skus
        for ex_m in stack_members_by_id.get(target_stack_id, []):
            if ex_m not in seen_comb:
                seen_comb.add(ex_m)
                combined_skus.append(ex_m)

        for ms in combined_skus:
            if ms == leader_sku:
                continue
            mr = rows_by_sku[ms]
            mm = items_meta.setdefault(ms, {"sku": ms, "batch_name": clean_b})
            prev_sid = sku_stack_id.get(ms, "")
            if prev_sid and prev_sid != target_stack_id:
                vacated_stack_ids.add(prev_sid)
                if prev_sid not in absorbed_stack_ids and len(stack_members_by_id.get(prev_sid, [])) > 1:
                    absorbed_stack_ids.append(prev_sid)

            prev_id_sig = (
                str(mr.get("Set") or ""),
                str(mr.get("Subset_Parallel") or "Base"),
                str(mr.get("Card_Number") or ""),
                str(mr.get("Player") or ""),
            )
            mr["Stack_ID"] = target_stack_id
            mr["Stack_Role"] = "member"
            mr["Stack_Detached"] = "False"
            mm["stack_id"] = target_stack_id
            mm["stack_role"] = "member"
            mm["stack_updated_at"] = now_iso
            mm.pop("stack_detached", None)
            mm.pop("kicked_out_of_stack", None)
            mm.pop("detached_from_identity", None)
            mm["stack_discrepancy"] = False
            mm.pop("stack_discrepancy_score", None)

            # Prune leader identity from Excluded_Identities so restack won't split them apart
            raw_excl = str(mr.get("Excluded_Identities") or "").strip()
            if raw_excl:
                try:
                    excl_arr = json.loads(raw_excl)
                    if isinstance(excl_arr, list):
                        kept_excl = [
                            ex for ex in excl_arr
                            if isinstance(ex, dict) and not identity_matches_exclusion(leader_ident, [ex])
                        ]
                        mr["Excluded_Identities"] = json.dumps(kept_excl, ensure_ascii=False) if kept_excl else ""
                        mm["excluded_identities"] = kept_excl
                except Exception:
                    pass

            for id_col in STACK_PROPAGATED_IDENTITY_FIELDS:
                if id_col == "Excluded_Identities":
                    continue
                if id_col in leader_row or id_col in fieldnames:
                    mr[id_col] = str(leader_row.get(id_col, "") or "")

            new_id_sig = (
                str(mr.get("Set") or ""),
                str(mr.get("Subset_Parallel") or "Base"),
                str(mr.get("Card_Number") or ""),
                str(mr.get("Player") or ""),
            )
            if new_id_sig != prev_id_sig:
                _sync_member_filenames_preserving_own_assets(
                    b_dir,
                    mr,
                    mm,
                    set_name=str(leader_row.get("Set") or ""),
                    subset_name=str(leader_row.get("Subset_Parallel") or "Base"),
                    card_number=str(leader_row.get("Card_Number") or "0").lstrip("#"),
                    player_name=str(leader_row.get("Player") or "Unknown Player"),
                )
            touched_skus.add(ms)

        # Sequence target stack deterministically (leader=1, members=2..N by Scan_Order)
        target_members_ordered = sorted(
            [s for s in combined_skus if s != leader_sku],
            key=lambda s: _row_scan_order_tuple(rows_by_sku[s], row_idx_by_sku[s]),
        )
        new_stack_cnt = 1 + len(target_members_ordered)
        leader_row["Stack_Count"] = str(new_stack_cnt)
        leader_row["Stack_Seq"] = "1"
        m_leader["stack_count"] = new_stack_cnt
        m_leader["stack_seq"] = 1

        for seq_idx, tms in enumerate(target_members_ordered, start=2):
            tmr = rows_by_sku[tms]
            tmm = items_meta.setdefault(tms, {"sku": tms, "batch_name": clean_b})
            tmr["Stack_ID"] = target_stack_id
            tmr["Stack_Role"] = "member"
            tmr["Stack_Count"] = str(new_stack_cnt)
            tmr["Stack_Seq"] = str(seq_idx)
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
                om = items_meta.setdefault(osku, {"sku": osku, "batch_name": clean_b})
                om["stack_role"] = orole
                om["stack_count"] = len(rem_old)
                om["stack_seq"] = seq_o
                touched_skus.add(osku)

        write_manifest_csv_rows(man_p, fieldnames, rows)
        save_batch_items_metadata(b_dir, items_meta)
        _sync_sqlite_stack_rows(clean_b, rows_by_sku, items_meta, sorted(touched_skus), db_path=db_path)

    out_cards = [hydrate_card_dict(r, clean_b, items_meta.get(str(r.get("SKU") or "").strip())) for r in rows]
    enrich_batch_cards_for_guided_review(b_dir, clean_b, out_cards, items_meta, include_subset_options=False)
    return 200, {
        "ok": True,
        "success": True,
        "batch_name": clean_b,
        "stack_id": target_stack_id,
        "leader_sku": leader_sku,
        "stack_count": new_stack_cnt,
        "member_skus": [leader_sku] + target_members_ordered,
        "absorbed_stack_ids": absorbed_stack_ids,
        "mode": mode,
        "cards": out_cards,
    }


def restack_batch_skus(
    batches_dir: Path,
    b_name: str,
    *,
    respect_detached: bool = True,
    db_path: Optional[Path] = None,
) -> tuple[int, dict[str, Any]]:
    """
    `POST /api/batches/stacks/restack`:
      Recomputes Copy Stacks across an entire uncommitted batch (or `"__ALL__"` unlocked
      uncommitted batches) in `<150ms` with zero re-OCR, extracting & caching inner-border
      `Finish_Vec` color/luminance guard stats lazily for unconfirmed rows.
    """
    from Core.config import sanitize_filename_part
    from Core.copy_stacker import recompute_batch_copy_stacks

    batches_root = Path(batches_dir).resolve()
    raw_bn = str(b_name or "").strip()
    if not raw_bn or not batches_root.is_dir():
        return 400, {"ok": False, "success": False, "error": "batch_name is required."}

    if raw_bn == "__ALL__":
        total_cards_all = 0
        stack_groups_all = 0
        grouped_dups_all = 0
        processed_batches: list[str] = []
        t0_all = time.perf_counter()
        for sub_d in sorted(batches_root.iterdir()):
            if (
                not sub_d.is_dir()
                or sub_d.name.lower() == "archive"
                or (sub_d.name.startswith("_") and sub_d.name != PARKED_UNKNOWNS_BATCH_NAME)
            ):
                continue
            if (sub_d / "_COMMITTED.lock").exists() or not (sub_d / "Batch_Inventory_Manifest.csv").is_file():
                continue
            if _should_skip_testing_batch_dir(sub_d.name):
                continue
            res_one = recompute_batch_copy_stacks(
                sub_d.name,
                respect_detached=respect_detached,
                batch_dir=sub_d,
                db_path=db_path,
            )
            if res_one.get("ok"):
                processed_batches.append(sub_d.name)
                total_cards_all += int(res_one.get("total_cards") or 0)
                stack_groups_all += int(res_one.get("stack_groups") or 0)
                grouped_dups_all += int(res_one.get("grouped_duplicates") or 0)
        return 200, {
            "ok": True,
            "success": True,
            "batch_name": "__ALL__",
            "batches_processed": processed_batches,
            "total_cards": total_cards_all,
            "stack_groups": stack_groups_all,
            "grouped_duplicates": grouped_dups_all,
            "elapsed_ms": round((time.perf_counter() - t0_all) * 1000.0, 2),
        }

    # Resolve exact or sanitized/space-vs-underscore batch directory safely inside `batches_root`
    b_dir: Optional[Path] = None
    san_bn = sanitize_filename_part(raw_bn)
    for cand in (raw_bn, san_bn, raw_bn.replace(" ", "_"), raw_bn.replace("_", " ")):
        if not cand:
            continue
        cp = (batches_root / cand).resolve()
        if cp.is_relative_to(batches_root) and cp.is_dir():
            b_dir = cp
            break
    if b_dir is None and san_bn:
        for sub_d in batches_root.iterdir():
            if sub_d.is_dir() and sanitize_filename_part(sub_d.name) == san_bn:
                b_dir = sub_d.resolve()
                break

    if b_dir is None or not b_dir.is_relative_to(batches_root) or not b_dir.is_dir():
        return 404, {"ok": False, "success": False, "error": f"Batch not found: {raw_bn}"}
    if not (b_dir / "Batch_Inventory_Manifest.csv").is_file():
        return 404, {"ok": False, "success": False, "error": f"Manifest not found for batch: {raw_bn}"}

    res = recompute_batch_copy_stacks(
        b_dir.name,
        respect_detached=respect_detached,
        batch_dir=b_dir,
        db_path=db_path,
    )
    if not res.get("ok"):
        return 500, {"ok": False, "success": False, "error": str(res.get("reason") or "restack_failed"), **res}

    return 200, {
        "ok": True,
        "success": True,
        "batch_name": b_dir.name,
        "total_cards": int(res.get("total_cards") or 0),
        "stack_groups": int(res.get("stack_groups") or 0),
        "grouped_duplicates": int(res.get("grouped_duplicates") or 0),
        "elapsed_ms": float(res.get("elapsed_ms") or 0.0),
    }


def _build_preview_webp_for_parked_side(src_img_path: Path, dst_preview_path: Path) -> bool:
    """Create a lightweight `.webp` preview inside `_Parked_Unknowns/_previews/` if missing."""
    try:
        if not src_img_path.is_file():
            return False
        from PIL import Image as _PILImage

        dst_preview_path.parent.mkdir(parents=True, exist_ok=True)
        with _PILImage.open(src_img_path) as im:
            im_rgb = im.convert("RGB")
            im_rgb.thumbnail((900, 900))
            atomic_write_bytes(dst_preview_path, lambda tmp_p: im_rgb.save(tmp_p, format="WEBP", quality=82, method=4))
        return True
    except Exception:
        return False


def _remove_parked_skus_from_queue_db(
    batch_name: str,
    moved_skus: list[str],
    remaining_count: int,
    *,
    db_path: Optional[Path] = None,
) -> dict[str, int]:
    """
    Remove parked SKUs from `scan_card_items` and `stage2_polish_queue` for `batch_name`
    (updating or removing `scan_batches` count) using WAL/NORMAL/busy_timeout=5000.
    """
    import sqlite3

    clean_skus = sorted({str(s).strip().upper() for s in (moved_skus or []) if str(s or "").strip()})
    if not batch_name or not clean_skus:
        return {"scan_items_deleted": 0, "stage2_deleted": 0}
    try:
        from Core.global_scan_queue import _build_batch_name_aliases, resolve_queue_db_path

        eff_db = resolve_queue_db_path(db_path)
        aliases = _build_batch_name_aliases(batch_name) or [batch_name]
    except Exception:
        return {"scan_items_deleted": 0, "stage2_deleted": 0}

    if not eff_db or not Path(eff_db).exists():
        return {"scan_items_deleted": 0, "stage2_deleted": 0}

    conn = sqlite3.connect(str(eff_db), timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        sku_ph = ",".join("?" for _ in clean_skus)
        bn_ph = ",".join("?" for _ in aliases)
        s1_del = 0
        s2_del = 0
        with conn:
            has_s1 = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_card_items'"
            ).fetchone()
            if has_s1 is not None:
                cur1 = conn.execute(
                    f"DELETE FROM scan_card_items "
                    f"WHERE batch_name IN ({bn_ph}) AND UPPER(TRIM(preassigned_sku)) IN ({sku_ph})",
                    [*aliases, *clean_skus],
                )
                s1_del = int(cur1.rowcount or 0)
            has_s2 = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stage2_polish_queue'"
            ).fetchone()
            if has_s2 is not None:
                cur2 = conn.execute(
                    f"DELETE FROM stage2_polish_queue "
                    f"WHERE batch_name IN ({bn_ph}) AND UPPER(TRIM(sku)) IN ({sku_ph})",
                    [*aliases, *clean_skus],
                )
                s2_del = int(cur2.rowcount or 0)
            has_sb = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scan_batches'"
            ).fetchone()
            if has_sb is not None:
                if int(remaining_count) <= 0:
                    conn.execute(
                        f"DELETE FROM scan_batches WHERE batch_name IN ({bn_ph})",
                        list(aliases),
                    )
                elif has_s1 is not None:
                    sb_cols = {
                        str(r_ci[1]).strip().lower()
                        for r_ci in conn.execute("PRAGMA table_info(scan_batches)").fetchall()
                    }
                    for al_bn in aliases:
                        cnt_row = conn.execute(
                            "SELECT COUNT(*), SUM(CASE WHEN status IN ('done','completed','stacked_done','stacked_member') THEN 1 ELSE 0 END) "
                            "FROM scan_card_items WHERE batch_name = ? AND status != 'deleted_by_user'",
                            (al_bn,),
                        ).fetchone()
                        if cnt_row is not None and int(cnt_row[0] or 0) > 0:
                            tot_c = int(cnt_row[0] or 0)
                            done_c = int(cnt_row[1] or 0)
                            upd_clauses = ["total_cards = ?"]
                            upd_vals: list[Any] = [tot_c]
                            if "completed_cards" in sb_cols:
                                upd_clauses.append("completed_cards = ?")
                                upd_vals.append(min(done_c, tot_c))
                            if "updated_at" in sb_cols:
                                upd_clauses.append("updated_at = ?")
                                upd_vals.append(time.time())
                            upd_vals.append(al_bn)
                            conn.execute(
                                f"UPDATE scan_batches SET {', '.join(upd_clauses)} WHERE batch_name = ?",
                                tuple(upd_vals),
                            )
        return {"scan_items_deleted": s1_del, "stage2_deleted": s2_del}
    except Exception:
        return {"scan_items_deleted": 0, "stage2_deleted": 0}
    finally:
        conn.close()


def park_batch_cards(
    batches_dir: Path,
    batch_name: str,
    *,
    skus: Optional[list[str]] = None,
    park_all_unknowns: bool = False,
    park_all_unconfirmed: bool = False,
    note: str = "",
    apply_to_stack: Optional[bool] = None,
    db_path: Optional[Path] = None,
) -> tuple[int, dict[str, Any]]:
    """
    Atomically moves selected / Unknown / unconfirmed cards from `Batches/<batch_name>` into
    the persistent `Batches/_Parked_Unknowns` holding batch while preserving each card's exact
    7-digit `SKU`, `Holder_Type`, `Raw_OCR`, `OCR_Signals`, `Identification_Signals`, and
    materializing self-contained `_F`/`_B`/`_C`/`_previews/*.webp` image files so the source
    batch immediately becomes clean and 100% committable.
    """
    import contextlib

    b_name = str(batch_name or "").strip()
    if not b_name:
        return 400, {"ok": False, "success": False, "error": "batch_name is required."}
    if b_name == PARKED_UNKNOWNS_BATCH_NAME:
        return 400, {
            "ok": False,
            "success": False,
            "error": f"Cards in '{PARKED_UNKNOWNS_BATCH_NAME}' are already parked.",
        }

    batches_root = Path(batches_dir).resolve()
    b_dir = (batches_root / b_name).resolve()
    try:
        if not b_dir.is_relative_to(batches_root):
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

    # Block parking while an active Stage-1 scan worker holds this batch
    try:
        from Core.commit_pipeline import check_active_scan_locks

        lock_map = check_active_scan_locks([b_name], batches_dir=batches_root)
        if b_name in lock_map:
            return 409, {
                "ok": False,
                "success": False,
                "error": f"Cannot park cards while Scan/Ingest is active on '{b_name}': {lock_map[b_name]}",
                "locked_batches": [b_name],
            }
    except Exception:
        pass

    parked_dir = (batches_root / PARKED_UNKNOWNS_BATCH_NAME).resolve()
    parked_dir.mkdir(parents=True, exist_ok=True)
    parked_previews = parked_dir / "_previews"
    parked_previews.mkdir(parents=True, exist_ok=True)
    # Ensure no stale _COMMITTED.lock exists on holding batch
    stale_lock_p = parked_dir / "_COMMITTED.lock"
    if stale_lock_p.exists():
        try:
            stale_lock_p.unlink()
        except OSError:
            pass

    # Acquire per-batch locks in deterministic resolved-path order to avoid deadlocks
    lock_dirs = sorted([b_dir, parked_dir], key=lambda p: str(p).lower())
    src_meta_lock = (b_dir / "batch_items_metadata.json").with_suffix(".json.lock")
    dst_meta_lock = (parked_dir / "batch_items_metadata.json").with_suffix(".json.lock")
    file_locks = sorted([src_meta_lock, dst_meta_lock], key=lambda p: str(p).lower())

    clean_note = str(note or "").strip()
    parked_ts = datetime.now().isoformat(timespec="seconds")

    with contextlib.ExitStack() as lock_stack:
        for ld in lock_dirs:
            lock_stack.enter_context(_get_batch_lock(ld))
        for fl in file_locks:
            lock_stack.enter_context(interprocess_file_lock(fl))

        src_fields, src_rows = read_manifest_csv_rows(man_p)
        src_meta = load_batch_items_metadata(b_dir)
        src_geom_p = b_dir / "batch_geometry_manifest.json"
        src_geom: dict[str, Any] = {}
        if src_geom_p.is_file():
            try:
                raw_gm = json.loads(src_geom_p.read_text(encoding="utf-8-sig"))
                if isinstance(raw_gm, dict):
                    src_geom = raw_gm
            except Exception:
                src_geom = {}

        # Index stacks inside source batch for stack expansion/splitting
        rows_by_sku_up: dict[str, dict[str, str]] = {}
        skus_by_stack_id: dict[str, list[str]] = {}
        for r in src_rows:
            sk = str(r.get("SKU") or "").strip()
            if not sk:
                continue
            sk_up = sk.upper()
            rows_by_sku_up[sk_up] = r
            m_ent = src_meta.get(sk) or src_meta.get(sk_up) or {}
            sid = str(r.get("Stack_ID") or m_ent.get("stack_id") or "").strip()
            if sid:
                skus_by_stack_id.setdefault(sid, []).append(sk_up)

        target_skus_up: set[str] = set()
        detached_split_skus: set[str] = set()

        for raw_sk in (skus or []):
            sk_s = str(raw_sk or "").strip()
            if not sk_s:
                continue
            sk_up = sk_s.upper()
            row_hit = rows_by_sku_up.get(sk_up)
            if row_hit is None:
                continue
            m_hit = src_meta.get(row_hit.get("SKU", "")) or src_meta.get(sk_up) or {}
            sid = str(row_hit.get("Stack_ID") or m_hit.get("stack_id") or "").strip()
            srole = str(row_hit.get("Stack_Role") or m_hit.get("stack_role") or "leader").strip().lower()
            members = skus_by_stack_id.get(sid, []) if sid else []
            if len(members) > 1:
                if apply_to_stack is True or (apply_to_stack is None and srole == "leader"):
                    target_skus_up.update(members)
                else:
                    target_skus_up.add(sk_up)
                    detached_split_skus.add(sk_up)
            else:
                target_skus_up.add(sk_up)

        if park_all_unknowns:
            for r in src_rows:
                sk = str(r.get("SKU") or "").strip()
                if sk and is_unknown_or_unmatched_card_row(r, src_meta.get(sk)):
                    target_skus_up.add(sk.upper())

        if park_all_unconfirmed:
            for r in src_rows:
                sk = str(r.get("SKU") or "").strip()
                if sk and is_unconfirmed_holdout_card_row(r, src_meta.get(sk)):
                    target_skus_up.add(sk.upper())

        if not target_skus_up:
            if park_all_unknowns or park_all_unconfirmed:
                return 200, {
                    "ok": True,
                    "success": True,
                    "batch_name": b_name,
                    "parked_batch": PARKED_UNKNOWNS_BATCH_NAME,
                    "parked_count": 0,
                    "parked_skus": [],
                    "remaining_count": len(src_rows),
                    "source_batch_removed": False,
                }
            return 404, {
                "ok": False,
                "success": False,
                "error": f"No matching SKU(s) found in batch '{b_name}'.",
            }

        moved_rows: list[dict[str, str]] = []
        kept_rows: list[dict[str, str]] = []
        for r in src_rows:
            sk_up = str(r.get("SKU") or "").strip().upper()
            if sk_up in target_skus_up:
                moved_rows.append(dict(r))
            else:
                kept_rows.append(r)

        # Load destination `_Parked_Unknowns` manifest, metadata, and geometry
        dst_man_p = parked_dir / "Batch_Inventory_Manifest.csv"
        dst_fields: list[str] = []
        dst_rows: list[dict[str, str]] = []
        if dst_man_p.is_file():
            dst_fields, dst_rows = read_manifest_csv_rows(dst_man_p)
        dst_meta = load_batch_items_metadata(parked_dir)
        dst_geom_p = parked_dir / "batch_geometry_manifest.json"
        dst_geom: dict[str, Any] = {}
        if dst_geom_p.is_file():
            try:
                raw_dgm = json.loads(dst_geom_p.read_text(encoding="utf-8-sig"))
                if isinstance(raw_dgm, dict):
                    dst_geom = raw_dgm
            except Exception:
                dst_geom = {}

        try:
            from Core.commit_pipeline import _materialize_card_image, _resolve_batch_card_sources
            from Core.config import get_live_fallback_scan_path, get_live_input_path

            live_input_p = get_live_input_path()
            live_fallback_p = get_live_fallback_scan_path()
        except Exception:
            _materialize_card_image = None
            _resolve_batch_card_sources = None
            live_input_p = None
            live_fallback_p = None

        moved_skus_ordered: list[str] = []
        moved_files_count = 0

        def _move_or_copy_file(src_f: Path, dst_f: Path, *, move: bool = True) -> bool:
            nonlocal moved_files_count
            try:
                if not src_f.is_file():
                    return False
                if src_f.resolve() == dst_f.resolve():
                    if os.name == "nt" and src_f.name != dst_f.name and src_f.parent.resolve() == dst_f.parent.resolve():
                        if case_safe_rename_path(src_f, dst_f):
                            moved_files_count += 1
                            return True
                    return True
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                if move:
                    shutil.move(str(src_f), str(dst_f))
                else:
                    shutil.copy2(str(src_f), str(dst_f))
                moved_files_count += 1
                return True
            except Exception:
                try:
                    shutil.copy2(str(src_f), str(dst_f))
                    if move:
                        src_f.unlink(missing_ok=True)
                    moved_files_count += 1
                    return True
                except Exception:
                    return False

        # Move / materialize per-SKU images, previews, sidecars, and metadata
        for row in moved_rows:
            sku_s = str(row.get("SKU") or "").strip()
            sku_up = sku_s.upper()
            moved_skus_ordered.append(sku_s)

            # Pop source metadata & geometry entries
            m_entry: dict[str, Any] = {}
            for km in list(src_meta.keys()):
                if str(km).strip().upper() == sku_up:
                    val = src_meta.pop(km)
                    if isinstance(val, dict):
                        m_entry = dict(val)
                    break
            g_entry = None
            for kg in list(src_geom.keys()):
                if str(kg).strip().upper() == sku_up:
                    g_entry = src_geom.pop(kg)
                    break
            if g_entry is not None:
                dst_geom[sku_s] = g_entry

            # 1. Move batch-local Front / Back / Corners files & raw originals
            f_fn = str(row.get("Front_File") or "").strip()
            b_fn = str(row.get("Back_File") or "").strip()
            c_fn = str(row.get("Corners_File") or "").strip()

            moved_side_paths: dict[str, Optional[Path]] = {"F": None, "B": None, "C": None}
            for col_name, side_tag, fn_val in (("Front_File", "F", f_fn), ("Back_File", "B", b_fn), ("Corners_File", "C", c_fn)):
                if fn_val:
                    sp = b_dir / fn_val
                    if sp.is_file():
                        dp = parked_dir / sp.name
                        if _move_or_copy_file(sp, dp, move=True):
                            moved_side_paths[side_tag] = dp
                            row[col_name] = dp.name
                    # Also carry any `.raw_orig.*` backup file sitting beside it
                    raw_orig_dir = b_dir / "_raw_originals"
                    if raw_orig_dir.is_dir():
                        for rop in raw_orig_dir.iterdir():
                            if rop.is_file() and sku_up in rop.name.upper():
                                _move_or_copy_file(rop, parked_dir / "_raw_originals" / rop.name, move=True)

            # Sweep any remaining SKU-named files in b_dir and b_dir/_previews (e.g. `_F.jpg`, `_B.jpg`, `_C.jpg`, `_F.webp`, `_B.webp`, `_diag.json`)
            sku_pat = re.compile(
                rf"(?:_\[{re.escape(sku_up)}\]_|(?:^|_){re.escape(sku_up)}_)",
                re.IGNORECASE,
            )
            for fp in list(b_dir.iterdir()):
                if fp.is_file() and sku_pat.search(fp.name):
                    dp = parked_dir / fp.name
                    if _move_or_copy_file(fp, dp, move=True):
                        low_n = dp.name.lower()
                        if moved_side_paths["F"] is None and re.search(r"_f\.[a-z0-9]+$", low_n):
                            moved_side_paths["F"] = dp
                            if not str(row.get("Front_File") or "").strip():
                                row["Front_File"] = dp.name
                        elif moved_side_paths["B"] is None and re.search(r"_b\.[a-z0-9]+$", low_n):
                            moved_side_paths["B"] = dp
                            if not str(row.get("Back_File") or "").strip():
                                row["Back_File"] = dp.name
                        elif moved_side_paths["C"] is None and re.search(r"_c\.[a-z0-9]+$", low_n):
                            moved_side_paths["C"] = dp
                            if not str(row.get("Corners_File") or "").strip():
                                row["Corners_File"] = dp.name

            src_prev_dir = b_dir / "_previews"
            if src_prev_dir.is_dir():
                for pp in list(src_prev_dir.iterdir()):
                    if pp.is_file() and sku_pat.search(pp.name):
                        _move_or_copy_file(pp, parked_previews / pp.name, move=True)

            # 2. Stage-1 Preview-Only Materialization Fallback: if `_F` or `_B` wasn't inside b_dir,
            #    materialize directly from `raw_front_path`/`raw_back_path` (applying swap/rotation)
            if (moved_side_paths["F"] is None or moved_side_paths["B"] is None) and _resolve_batch_card_sources and _materialize_card_image:
                try:
                    resolved_src = _resolve_batch_card_sources(
                        batch_dir=b_dir,
                        row=row,
                        meta_entry=m_entry,
                        input_path=live_input_p,
                        fallback_scan_path=live_fallback_p,
                    )
                    if moved_side_paths["F"] is None and resolved_src.get("src_f") is not None and resolved_src["src_f"].is_file():
                        f_ext = resolved_src.get("f_ext") or ".jpg"
                        dst_f_name = f"{sku_s}_F{f_ext}"
                        dst_f_p = parked_dir / dst_f_name
                        if _materialize_card_image(
                            resolved_src["src_f"],
                            dst_f_p,
                            rotation_cw=int(resolved_src.get("rot_f") or 0),
                            move_file=False,
                            preserve_source_for_archive=True,
                        ):
                            moved_side_paths["F"] = dst_f_p
                            row["Front_File"] = dst_f_name
                            m_entry["front_rotation_cw"] = 0
                            m_entry["raw_front_path"] = str(dst_f_p)
                            moved_files_count += 1
                    if moved_side_paths["B"] is None and resolved_src.get("src_b") is not None and resolved_src["src_b"].is_file():
                        b_ext = resolved_src.get("b_ext") or ".jpg"
                        dst_b_name = f"{sku_s}_B{b_ext}"
                        dst_b_p = parked_dir / dst_b_name
                        if _materialize_card_image(
                            resolved_src["src_b"],
                            dst_b_p,
                            rotation_cw=int(resolved_src.get("rot_b") or 0),
                            move_file=False,
                            preserve_source_for_archive=True,
                        ):
                            moved_side_paths["B"] = dst_b_p
                            row["Back_File"] = dst_b_name
                            m_entry["back_rotation_cw"] = 0
                            m_entry["raw_back_path"] = str(dst_b_p)
                            moved_files_count += 1
                    if moved_side_paths["F"] is not None and moved_side_paths["B"] is not None and m_entry.get("is_fb_swapped"):
                        m_entry["is_fb_swapped"] = False
                except Exception:
                    pass

            # Update preview paths in metadata & ensure lightweight `.webp` previews exist
            for side_tag, p_key, raw_key in (("F", "preview_f_path", "raw_front_path"), ("B", "preview_b_path", "raw_back_path")):
                dst_prev_p = parked_previews / f"{sku_s}_{side_tag}.webp"
                if not dst_prev_p.is_file() and moved_side_paths[side_tag] is not None:
                    _build_preview_webp_for_parked_side(moved_side_paths[side_tag], dst_prev_p)
                if dst_prev_p.is_file():
                    m_entry[p_key] = f"_previews/{dst_prev_p.name}"
                else:
                    m_entry.pop(p_key, None)
                if moved_side_paths[side_tag] is not None:
                    m_entry[raw_key] = str(moved_side_paths[side_tag])

            # 3. Stamp provenance (`Original_Batch`, `Parked_At`, `Parked_Note`) & exact SKU preservation
            orig_b = str(row.get("Original_Batch") or m_entry.get("original_batch") or "").strip() or b_name
            eff_note = clean_note or str(row.get("Parked_Note") or m_entry.get("parked_note") or "").strip()
            row["SKU"] = sku_s
            row["Original_Batch"] = orig_b
            row["Parked_At"] = parked_ts
            row["Parked_Note"] = eff_note
            m_entry["original_batch"] = orig_b
            m_entry["parked_at"] = parked_ts
            m_entry["parked_note"] = eff_note
            m_entry["pending_rename"] = False
            if sku_up in detached_split_skus:
                m_entry["stack_detached"] = True
                row["Stack_ID"] = ""
                row["Stack_Role"] = "leader"
                row["Stack_Count"] = "1"
                row["Stack_Seq"] = "1"
                m_entry["stack_id"] = ""
                m_entry["stack_role"] = "leader"
                m_entry["stack_count"] = 1
                m_entry["stack_seq"] = 1

            dst_meta[sku_s] = m_entry

        # Merge destination manifest columns & upsert rows by SKU
        merged_dst_fields: list[str] = []
        for col in list(dst_fields) + list(src_fields) + list(PARKED_EXTRA_MANIFEST_COLUMNS):
            if col and col not in merged_dst_fields:
                merged_dst_fields.append(col)

        moved_by_sku_up = {str(r.get("SKU") or "").strip().upper(): r for r in moved_rows}
        updated_dst_rows: list[dict[str, Any]] = []
        seen_dst_up: set[str] = set()
        for dr in dst_rows:
            d_sk_up = str(dr.get("SKU") or "").strip().upper()
            if d_sk_up in moved_by_sku_up:
                updated_dst_rows.append(moved_by_sku_up[d_sk_up])
                seen_dst_up.add(d_sk_up)
            else:
                updated_dst_rows.append(dr)
                if d_sk_up:
                    seen_dst_up.add(d_sk_up)
        for mr in moved_rows:
            m_sk_up = str(mr.get("SKU") or "").strip().upper()
            if m_sk_up not in seen_dst_up:
                updated_dst_rows.append(mr)
                seen_dst_up.add(m_sk_up)

        write_manifest_csv_rows(dst_man_p, merged_dst_fields, updated_dst_rows)
        save_batch_items_metadata(parked_dir, dst_meta)
        if dst_geom:
            try:
                _fast_atomic_write_bytes(dst_geom_p, json.dumps(dst_geom, indent=2).encode("utf-8"))
            except Exception:
                pass

        # Update or clean up source batch
        source_removed = False
        if kept_rows:
            write_manifest_csv_rows(man_p, src_fields, kept_rows)
            save_batch_items_metadata(b_dir, src_meta)
            if src_geom_p.is_file():
                try:
                    _fast_atomic_write_bytes(src_geom_p, json.dumps(src_geom, indent=2).encode("utf-8"))
                except Exception:
                    pass
        else:
            source_removed = True

    # Outside batch locks: clean SQLite queue rows & recompute copy stacks on source + _Parked_Unknowns
    q_cleanup = _remove_parked_skus_from_queue_db(
        b_name,
        moved_skus_ordered,
        remaining_count=len(kept_rows),
        db_path=db_path,
    )
    if source_removed:
        try:
            shutil.rmtree(b_dir, ignore_errors=True)
        except Exception:
            pass
    else:
        try:
            from Core.copy_stacker import recompute_batch_copy_stacks

            recompute_batch_copy_stacks(
                b_name,
                respect_detached=True,
                batch_dir=b_dir,
                db_path=db_path,
            )
        except Exception:
            pass

    try:
        from Core.copy_stacker import recompute_batch_copy_stacks

        recompute_batch_copy_stacks(
            PARKED_UNKNOWNS_BATCH_NAME,
            respect_detached=True,
            batch_dir=parked_dir,
            db_path=db_path,
        )
    except Exception:
        pass

    return 200, {
        "ok": True,
        "success": True,
        "batch_name": b_name,
        "parked_batch": PARKED_UNKNOWNS_BATCH_NAME,
        "parked_count": len(moved_skus_ordered),
        "parked_skus": moved_skus_ordered,
        "moved_files": moved_files_count,
        "remaining_count": len(kept_rows),
        "parked_total_count": len(updated_dst_rows),
        "source_batch_removed": source_removed,
        "queue_cleanup": q_cleanup,
    }


def unpark_batch_cards(
    batches_dir: Path,
    b_name: str = PARKED_UNKNOWNS_BATCH_NAME,
    skus: Optional[Sequence[str]] = None,
) -> tuple[int, dict[str, Any]]:
    """
    Explicitly unparks/marks ready selected SKUs in `_Parked_Unknowns` (or `b_name`):
      - Validates each card has a non-unknown `Set`, `Card_Number`, and `Player`.
      - Clears `Unknown_Card = False`, `Needs_Review = False`, `Parked_At = ""`, `Parked_Note = ""`
        (preserving `Original_Batch`), sets `Manual_Override = True`, and appends `+UserConfirmed`.
      - Skips invalid cards and returns their exact blockers.
    """
    eff_bname = str(b_name or PARKED_UNKNOWNS_BATCH_NAME).strip() or PARKED_UNKNOWNS_BATCH_NAME
    b_dir = Path(batches_dir) / eff_bname
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.is_file():
        return 404, {"ok": False, "success": False, "error": f"Batch manifest not found: {eff_bname}"}

    target_skus = {str(s or "").strip() for s in (skus or ()) if str(s or "").strip()}
    unparked_skus: list[str] = []
    skipped: list[dict[str, Any]] = []

    with _batch_manifest_atomic_lock(b_dir):
        fieldnames, rows = read_manifest_csv_rows(man_p)
        items_meta = load_batch_items_metadata(b_dir)

        for col_req in ("Unknown_Card", "Needs_Review", "Manual_Override", "OCR_Signals"):
            if col_req not in fieldnames:
                fieldnames.append(col_req)

        for row in rows:
            sku = str(row.get("SKU") or "").strip()
            if not sku or (target_skus and sku not in target_skus):
                continue
            m_e = items_meta.setdefault(sku, {"sku": sku, "batch_name": eff_bname})
            if not has_valid_card_identity(row):
                reasons = get_card_commit_blockers(row, m_e, require_card_number=True)
                skipped.append({"sku": sku, "reasons": reasons})
                continue

            row["Unknown_Card"] = "False"
            row["Needs_Review"] = "False"
            row["Manual_Override"] = "True"
            for p_col in ("Parked_At", "Parked_Note"):
                if p_col in row or p_col in fieldnames:
                    row[p_col] = ""
            sig_now = str(row.get("OCR_Signals") or "").strip()
            if "UserConfirmed" not in sig_now:
                row["OCR_Signals"] = f"{sig_now}+UserConfirmed".strip("+")

            m_e["unknown_card"] = False
            m_e["manual_override"] = True
            m_e["parked_at"] = ""
            m_e["parked_note"] = ""
            unparked_skus.append(sku)

        if unparked_skus:
            write_manifest_csv_rows(man_p, fieldnames, rows)
            try:
                save_batch_items_metadata(b_dir, items_meta)
            except Exception:
                pass

        unknown_cnt = 0
        needs_rev_cnt = 0
        holdout_cnt = 0
        blockers_by_sku: dict[str, list[str]] = {}
        req_cnum = (eff_bname == PARKED_UNKNOWNS_BATCH_NAME)
        for r in rows:
            sk_r = str(r.get("SKU") or "").strip()
            m_r = items_meta.get(sk_r)
            if is_unknown_or_unmatched_card_row(r, m_r):
                unknown_cnt += 1
            if _parse_bool_flag(r.get("Needs_Review")):
                needs_rev_cnt += 1
            bl = get_card_commit_blockers(r, m_r, require_card_number=req_cnum)
            if bl:
                holdout_cnt += 1
                if sk_r:
                    blockers_by_sku[sk_r] = bl

        ready_cnt = max(0, len(rows) - holdout_cnt)
        out_cards = [hydrate_card_dict(r, eff_bname, items_meta.get(str(r.get("SKU") or "").strip())) for r in rows]

    return 200, {
        "ok": True,
        "success": True,
        "batch_name": eff_bname,
        "unparked_skus": unparked_skus,
        "unparked_count": len(unparked_skus),
        "skipped": skipped,
        "skipped_count": len(skipped),
        "readyCount": ready_cnt,
        "holdoutCount": holdout_cnt,
        "unknownCount": unknown_cnt,
        "needsReviewCount": needs_rev_cnt,
        "blockers_by_sku": blockers_by_sku,
        "cards": out_cards,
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
            and is_unknown_or_unmatched_card_row(r, items_meta.get(str(r.get("SKU") or "").strip()))
        ]

    def _read_cardsight_quota() -> dict[str, Any]:
        try:
            from Core.valuation_engine import get_quota_status

            q_all = get_quota_status(db_path=db_path)
            if isinstance(q_all, dict) and isinstance(q_all.get("cardsight"), dict):
                return dict(q_all["cardsight"])
        except Exception:
            pass
        return {"provider": "cardsight", "used": 0, "limit": 750, "remaining": 750, "reserve_buffer": 100}

    if not candidate_skus:
        return 200, {
            "ok": True,
            "success": True,
            "batch_name": b_name,
            "calls_made": 0,
            "identified_count": 0,
            "updated_skus": [],
            "propagated_member_skus": [],
            "per_sku_outcomes": {},
            "error_code": "",
            "message": "No Unknown cards found to identify.",
            "quota": _read_cardsight_quota(),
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
            if str(r.get("Stack_Role") or m.get("stack_role") or "leader") == "member" and len(req_skus) != 1:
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
    per_sku_outcomes: dict[str, dict[str, Any]] = {}
    calls_made = 0
    abort_error_code = ""
    abort_message = ""
    first_diag_code = ""
    first_diag_msg = ""

    for t_sku in targets_to_call:
        t_row = rows_by_sku[t_sku]
        t_meta = items_meta.get(t_sku) or {}
        excl_list = parse_excluded_identities(
            t_row.get("Excluded_Identities") or t_meta.get("excluded_identities")
        )
        front_pil = _load_existing_batch_side_pil(b_dir, t_row, t_meta, "F")
        back_pil = _load_existing_batch_side_pil(b_dir, t_row, t_meta, "B")
        masked_df, _ = filter_candidates_by_excluded_identities(root_df, parallels_map, excl_list)

        raw_sport = str(t_row.get("Sport") or t_meta.get("sport_hint") or "").strip()
        raw_set_hint = str(t_row.get("Set") or "").strip()
        sport_hint: Optional[str] = raw_sport or (raw_set_hint if raw_set_hint and raw_set_hint != "Unknown Set" else None)
        ocr_signals_str = str(t_row.get("OCR_Signals") or "").strip()

        cs_res: Optional[dict[str, Any]] = None
        if callable(cardsight_fn):
            cs_res = cardsight_fn(
                sku=t_sku,
                batch_name=b_name,
                front_img=front_pil,
                back_img=back_pil,
                excluded_identities=excl_list,
                checklist_df=masked_df,
                sport_hint=sport_hint,
                ocr_signals=ocr_signals_str,
                allow_back_api_call=False,
                db_path=db_path,
            )
        elif hasattr(vg, "identify_card_with_cardsight_fallback") and callable(vg.identify_card_with_cardsight_fallback):
            cs_res = vg.identify_card_with_cardsight_fallback(
                front_pil,
                checklist_df=masked_df,
                back_img=back_pil,
                sport_hint=sport_hint,
                ocr_signals=ocr_signals_str,
                allow_back_api_call=False,
                allow_cardsight=True,
                excluded_identities=excl_list,
                db_path=db_path,
            )
        elif hasattr(vg, "identify_card_via_cardsight") and callable(vg.identify_card_via_cardsight):
            from Core.batch_processor import _call_with_supported_kwargs

            cs_res = _call_with_supported_kwargs(
                vg.identify_card_via_cardsight,
                front_pil,
                checklist_df=masked_df,
            )

        res_dict = cs_res if isinstance(cs_res, dict) else {}
        reason_code = str(res_dict.get("reason") or res_dict.get("error") or "").strip()
        res_msg = str(res_dict.get("message") or "").strip()

        if reason_code == "cardsight_key_missing":
            sku_calls = 0
        elif "api_calls_made" in res_dict and res_dict.get("api_calls_made") is not None:
            sku_calls = max(0, int(res_dict.get("api_calls_made") or 0))
        elif reason_code in ("quota_exhausted", "missing_image", "front_image_missing"):
            sku_calls = 0
        else:
            sku_calls = 1 if (front_pil is not None or callable(cardsight_fn)) else 0
        calls_made += sku_calls

        cand = {
            "Set": res_dict.get("Set") or res_dict.get("set_name") or "",
            "Subset_Parallel": res_dict.get("Subset_Parallel") or res_dict.get("Subset") or res_dict.get("subset") or "Base",
            "Card_Number": res_dict.get("Card_Number") or res_dict.get("card_number") or "",
            "Player": res_dict.get("Player") or res_dict.get("player") or "",
        }
        is_matched = bool(cand["Set"]) and res_dict.get("matched", True) is not False and res_dict.get("ok", True) is not False
        if is_matched and not identity_matches_exclusion(cand, excl_list):
            resolved_entry = {
                "Set": normalize_set_name(str(cand["Set"])),
                "Subset_Parallel": str(cand["Subset_Parallel"] or "Base"),
                "Card_Number": str(cand["Card_Number"] or "0").strip().lstrip("#"),
                "Player": str(cand["Player"] or "Unknown Player"),
                "Team": str(res_dict.get("Team") or res_dict.get("team") or ""),
                "Print_Run": format_print_run(res_dict.get("Print_Run") or res_dict.get("print_run") or ""),
                "Needs_Review": bool(res_dict.get("Needs_Review", False)),
                "Review_Reason": str(res_dict.get("Review_Reason") or ""),
                "OCR_Signals": str(res_dict.get("OCR_Signals") or "Tier5_CardSightAI_OnDemand"),
                "Unknown_Card": False,
            }
            call_results[t_sku] = resolved_entry
            per_sku_outcomes[t_sku] = {
                "sku": t_sku,
                "ok": True,
                "matched": True,
                "reason": "matched",
                "error_code": "",
                "api_calls_made": sku_calls,
                "message": res_msg or f"Identified {resolved_entry['Set']} #{resolved_entry['Card_Number']} {resolved_entry['Player']}",
                "Set": resolved_entry["Set"],
                "Subset_Parallel": resolved_entry["Subset_Parallel"],
                "Card_Number": resolved_entry["Card_Number"],
                "Player": resolved_entry["Player"],
            }
        else:
            eff_reason = (
                "excluded_identity"
                if (bool(cand["Set"]) and identity_matches_exclusion(cand, excl_list))
                else (reason_code or "no_detections")
            )
            eff_msg = res_msg or (
                "CardSightAI API key is not configured in the Private Key Vault."
                if eff_reason == "cardsight_key_missing"
                else (
                    "CardSightAI monthly quota is exhausted."
                    if eff_reason == "quota_exhausted"
                    else "No matching CardSightAI detection returned."
                )
            )
            per_sku_outcomes[t_sku] = {
                "sku": t_sku,
                "ok": False,
                "matched": False,
                "reason": eff_reason,
                "error_code": eff_reason,
                "api_calls_made": sku_calls,
                "message": eff_msg,
            }
            if not first_diag_code:
                first_diag_code = eff_reason
                first_diag_msg = eff_msg
            if eff_reason in ("cardsight_key_missing", "quota_exhausted", "billing_payment_required", "http_402"):
                abort_error_code = eff_reason
                abort_message = eff_msg
                break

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

        if updated_skus:
            try:
                from Core.copy_stacker import recompute_batch_copy_stacks

                recompute_batch_copy_stacks(
                    b_name,
                    respect_detached=True,
                    batch_dir=b_dir,
                    db_path=db_path,
                    edited_skus_clear_detach=updated_skus,
                )
            except Exception:
                pass

    quota_info = _read_cardsight_quota()
    identified_count = len(call_results)
    is_hard_err = bool(
        identified_count == 0
        and (
            abort_error_code in ("cardsight_key_missing", "quota_exhausted")
            or first_diag_code.startswith("http_")
        )
    )
    eff_err_code = "" if identified_count > 0 else (abort_error_code or first_diag_code or "no_detections")
    if identified_count > 0:
        eff_message = f"Identified {identified_count} card(s) via CardSightAI ({len(updated_skus)} SKU(s) updated)."
    else:
        eff_message = abort_message or first_diag_msg or "No matching CardSightAI detection returned."

    resp_payload: dict[str, Any] = {
        "ok": not is_hard_err,
        "success": not is_hard_err,
        "batch_name": b_name,
        "calls_made": calls_made,
        "identified_count": identified_count,
        "updated_skus": updated_skus,
        "propagated_member_skus": propagated_members,
        "per_sku_outcomes": per_sku_outcomes,
        "error_code": eff_err_code,
        "message": eff_message,
        "quota": quota_info,
    }
    if is_hard_err:
        resp_payload["error"] = eff_message
    return 200, resp_payload


# ==============================================================================
# v0.28.0-beta.2 — <5ms SET LIBRARY PARALLEL PREVIEW & <15ms FAST DEEP-DIVE SAVE
# ==============================================================================
from collections import OrderedDict

_SET_LIB_ROOT_MAP_LOCK = threading.Lock()
_SET_LIB_ROOT_MAP_CACHE: dict[tuple[str, int], dict[str, Path]] = {}

_SET_LIB_PARALLEL_IDX_LOCK = threading.Lock()
_SET_LIB_PARALLEL_IDX_CACHE: dict[tuple[str, int], list[dict[str, Any]]] = {}
_SET_LIB_GROUPED_CARD_CACHE: dict[tuple[str, int], dict[str, Any]] = {}

_IMG_PIXEL_AREA_LOCK = threading.Lock()
_IMG_PIXEL_AREA_CACHE: OrderedDict[tuple[str, int, int], int] = OrderedDict()

_SINGLEFLIGHT_GUARD_LOCK = threading.Lock()
_SINGLEFLIGHT_LOCKS: dict[Any, threading.Lock] = {}

_CARD_PARALLELS_MAP_LOCK = threading.Lock()
_CARD_PARALLELS_MAP_CACHE: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()


def _get_singleflight_lock(namespace: str, key: Any) -> threading.Lock:
    lk_key = (namespace, key)
    with _SINGLEFLIGHT_GUARD_LOCK:
        lk = _SINGLEFLIGHT_LOCKS.get(lk_key)
        if lk is None:
            if len(_SINGLEFLIGHT_LOCKS) > 512:
                # Prune unlocked entries to keep dict bounded
                for k_old in list(_SINGLEFLIGHT_LOCKS.keys())[:256]:
                    if not _SINGLEFLIGHT_LOCKS[k_old].locked():
                        _SINGLEFLIGHT_LOCKS.pop(k_old, None)
            lk = threading.Lock()
            _SINGLEFLIGHT_LOCKS[lk_key] = lk
        return lk

_LEGACY_TEMPLATE_FILENAME_RE = re.compile(
    r"^(.+?)_\[([^\]]+)\]_#?([^_\[\]]+)_(.+?)(?:_\[([^\]]+)\])?_([FBC])\.(?:jpe?g|png|webp)$",
    re.IGNORECASE,
)


def _resolve_live_reference_templates_dir(explicit_dir: Optional[Path | str] = None) -> Path:
    """Dynamically resolves `Reference_Library` respecting `%TEMP%` monkeypatches and env vars."""
    if explicit_dir is not None:
        return Path(explicit_dir)
    import sys as _sys
    import Core.config as _cfg_rt

    init_sl = Path(getattr(_cfg_rt, "_INITIAL_SET_LIBRARY_ROOT", _cfg_rt.SET_LIBRARY_ROOT))
    orig_ref = init_sl / "Reference_Library"

    cfg_ref = Path(getattr(_cfg_rt, "REFERENCE_TEMPLATES_DIR", orig_ref))
    if cfg_ref != orig_ref:
        return cfg_ref

    hub_mod = _sys.modules.get("launch_tabulas_hub")
    if hub_mod is not None:
        for attr_nm in ("REFERENCE_TEMPLATES_DIR", "SET_LIBRARY_DIR"):
            cand = getattr(hub_mod, attr_nm, None)
            if cand is not None and Path(cand) != orig_ref:
                return Path(cand)

    live_sl = _cfg_rt.get_live_set_library_root()
    if live_sl != init_sl:
        return live_sl / "Reference_Library"
    return cfg_ref


def _parse_set_library_filename_any(fname: str) -> Optional[dict[str, Any]]:
    parsed = parse_unified_card_filename(fname)
    if parsed:
        if "subset_bracket" not in parsed:
            m_br = re.search(r"_\[([^\]]+)\]_", fname)
            parsed["subset_bracket"] = m_br.group(1) if m_br else str(parsed.get("subset") or "")
        return parsed
    m = _LEGACY_TEMPLATE_FILENAME_RE.match(fname)
    if not m:
        return None
    s_raw, sub_raw, cn_raw, p_raw, id_raw, side_raw = m.groups()
    id_s = str(id_raw or "")
    is_tmpl = id_s.upper().startswith("TCDB")
    return {
        "set": s_raw.replace("_", " ").strip(),
        "subset": sub_raw.replace("_", " ").strip() or "Base",
        "subset_bracket": sub_raw,
        "card_number": cn_raw.lstrip("#").strip(),
        "player": p_raw.replace("_", " ").strip(),
        "id_tag": id_s,
        "is_template": is_tmpl,
        "cid": clean_valid_tcdb_cid(id_s) if is_tmpl else "",
        "sku": "" if is_tmpl else id_s,
        "side": side_raw.upper(),
    }


def _resolve_live_checklist_sources(
    checklist_path: Optional[Path | str] = None,
    set_checklists_dir: Optional[Path | str] = None,
) -> tuple[Path, Path]:
    """Resolves live `Master_Checklist.csv` and `Set_Checklists/` respecting `%TEMP%` test overrides."""
    import sys as _sys
    import Core.config as _cfg_rt

    init_base = Path(getattr(_cfg_rt, "_INITIAL_BASE_DIR", _cfg_rt.BASE_DIR))
    orig_chk = init_base / "Data" / "Master_Checklist.csv"
    orig_sdir = init_base / "Data" / "Set_Checklists"

    if set_checklists_dir is not None:
        eff_sdir = Path(set_checklists_dir)
    else:
        cfg_sdir = Path(getattr(_cfg_rt, "SET_CHECKLISTS_DIR", orig_sdir))
        if cfg_sdir != orig_sdir:
            eff_sdir = cfg_sdir
        else:
            hub_mod = _sys.modules.get("launch_tabulas_hub")
            hub_sdir = getattr(hub_mod, "SET_CHECKLISTS_DIR", None) if hub_mod is not None else None
            if hub_sdir is not None and Path(hub_sdir) != orig_sdir:
                eff_sdir = Path(hub_sdir)
            else:
                live_b = _cfg_rt.get_live_base_dir()
                eff_sdir = (live_b / "Data" / "Set_Checklists") if live_b != init_base else cfg_sdir

    if checklist_path is not None:
        eff_chk = Path(checklist_path)
    else:
        cfg_chk = Path(getattr(_cfg_rt, "CHECKLIST_PATH", orig_chk))
        if cfg_chk != orig_chk:
            eff_chk = cfg_chk
        else:
            hub_mod = _sys.modules.get("launch_tabulas_hub")
            hub_chk = getattr(hub_mod, "CHECKLIST_PATH", None) if hub_mod is not None else None
            if hub_chk is not None and Path(hub_chk) != orig_chk:
                eff_chk = Path(hub_chk)
            else:
                live_b = _cfg_rt.get_live_base_dir()
                eff_chk = (live_b / "Data" / "Master_Checklist.csv") if live_b != init_base else cfg_chk

    return eff_chk, eff_sdir


def _empty_set_checklist_cid_index(set_clean: str = "") -> dict[str, Any]:
    return {
        "empty": True,
        "set_name": set_clean,
        "subsets": [],
        "subsets_by_cnum": {},
        "cid_by_sub_cnum": {},
        "has_row_sub_cnum": set(),
        "row_by_cid": {},
        "cids_by_subset": {},
        "canon_to_display": {},
        "root_by_sub_cnum": {},
        "subset_taxonomy": {},
        "rows_by_cnum": {},
        "base_cnums": set(),
        "known_insert_roots": set(),
    }


def _build_cid_index_from_raw_rows(
    set_clean: str,
    raw_rows: list[dict[str, str]],
) -> dict[str, Any]:
    if not raw_rows:
        return _empty_set_checklist_cid_index(set_clean)

    # First pass: collect base card numbers and plain non-parallel insert titles as known_roots
    base_cnums: set[str] = set()
    sub_cnums_map: dict[str, set[str]] = {}
    all_eff_subs: list[str] = []
    for r in raw_rows:
        sub_s = str(r.get("subset") or "Base").strip() or "Base"
        par_s = str(r.get("parallel") or "").strip()
        if par_s.lower() in ("none", "nan", "null", "n/a", "base", "base set"):
            par_s = ""
        cn = str(r.get("card_number") or "").strip().lstrip("#")
        cn_norm = norm(cn)
        if par_s:
            r0, _, is_b0 = decompose_checklist_subset_and_parallel(sub_s, par_s)
            eff0 = _effective_subset_name(sub_s, par_s, r0, is_b0)
        else:
            eff0 = sub_s
        all_eff_subs.append(eff0)
        if cn_norm:
            if canonical_subset_key(eff0, set_clean) == "BASE":
                base_cnums.add(cn_norm)
            sub_cnums_map.setdefault(eff0, set()).add(cn_norm)

    known_roots: set[str] = infer_known_insert_roots_from_subsets(
        all_eff_subs,
        set_name=set_clean,
        has_base_overlap=bool(base_cnums),
    )
    for r in raw_rows:
        sub_s = str(r.get("subset") or "Base").strip() or "Base"
        par_s = str(r.get("parallel") or "").strip()
        pr_s = str(r.get("print_run") or "").strip()
        if sub_s.lower() not in ("base", "base set") and not par_s and not pr_s:
            r0, p0, is_b0 = decompose_checklist_subset_and_parallel(sub_s, "")
            if not is_b0 and not p0 and r0:
                if not any(
                    r0.lower().startswith(kr.lower() + " ") or r0.lower().startswith(kr.lower() + "-")
                    for kr in known_roots
                    if kr != r0
                ):
                    known_roots.add(r0)

    subsets_order: list[str] = []
    subsets_seen: set[str] = set()
    subsets_by_cnum: dict[str, list[str]] = {}
    subsets_by_cnum_seen: dict[str, set[str]] = {}
    cid_by_sub_cnum: dict[tuple[str, str], str] = {}
    has_row_sub_cnum: set[tuple[str, str]] = set()
    row_by_cid: dict[str, dict[str, str]] = {}
    cids_by_subset: dict[str, list[dict[str, str]]] = {}
    canon_to_display: dict[str, str] = {}
    root_by_sub_cnum: dict[tuple[str, str], str] = {}
    subset_taxonomy: dict[str, dict[str, Any]] = {}
    rows_by_cnum: dict[str, list[dict[str, Any]]] = {}
    rows_by_base_cnum: dict[str, list[dict[str, Any]]] = {}
    subsets_by_base_cnum: dict[str, list[str]] = {}
    subsets_by_base_cnum_seen: dict[str, set[str]] = {}
    decomp_cache: dict[tuple[str, str], tuple[str, str, bool, str]] = {}
    tax_memo: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}

    for r in raw_rows:
        row_set = normalize_set_name(str(r.get("set") or set_clean)) or set_clean
        cn = str(r.get("card_number") or "").strip().lstrip("#")
        cn_norm = norm(cn)
        sub_s = str(r.get("subset") or "Base").strip() or "Base"
        par_s = str(r.get("parallel") or "").strip()
        pr_s = format_print_run(r.get("print_run") or "")
        attr_s = str(r.get("attributes") or "").strip()
        plr = str(r.get("player") or "").strip()
        cid_norm = clean_valid_tcdb_cid(r.get("cid") or "")
        raw_fam = str(r.get("subset_family") or "").strip()
        raw_tier_s = str(r.get("subset_tier") or "").strip()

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
        _r_sub, eff_sub, _is_base, root_key = cached_d

        if raw_fam and raw_tier_s in {"0", "1", "2", "3", "4"}:
            sub_fam = raw_fam
            sub_tier = int(raw_tier_s)
        else:
            tmk = (sub_s, par_s, pr_s, raw_fam, raw_tier_s)
            t_res = tax_memo.get(tmk)
            if t_res is None:
                t_res = classify_subset_taxonomy(
                    sub_s,
                    set_name=row_set,
                    parallel_name=par_s,
                    print_run=pr_s,
                    card_numbers=sub_cnums_map.get(eff_sub) or ([cn] if cn else None),
                    base_card_numbers=base_cnums,
                    known_insert_roots=known_roots,
                    insert_root_cnums=sub_cnums_map,
                )
                tax_memo[tmk] = t_res
            sub_fam = str(t_res["subset_family"])
            sub_tier = int(t_res["subset_tier"])

        if eff_sub and eff_sub not in subset_taxonomy:
            subset_taxonomy[eff_sub] = {
                "subset_family": sub_fam,
                "subset_tier": sub_tier,
                "print_run": pr_s,
                "attributes": attr_s,
            }
        elif eff_sub in subset_taxonomy:
            if pr_s and not subset_taxonomy[eff_sub].get("print_run"):
                subset_taxonomy[eff_sub]["print_run"] = pr_s
            if attr_s and not subset_taxonomy[eff_sub].get("attributes"):
                subset_taxonomy[eff_sub]["attributes"] = attr_s

        eff_canon = canonical_subset_key(eff_sub, row_set)
        raw_canon = canonical_subset_key(sub_s, row_set)

        if eff_sub and eff_sub not in subsets_seen:
            subsets_seen.add(eff_sub)
            subsets_order.append(eff_sub)
        if eff_canon and eff_canon not in canon_to_display:
            canon_to_display[eff_canon] = eff_sub
        if raw_canon and raw_canon not in canon_to_display:
            canon_to_display[raw_canon] = sub_s

        if cn_norm:
            cn_seen = subsets_by_cnum_seen.setdefault(cn_norm, set())
            if eff_sub not in cn_seen:
                cn_seen.add(eff_sub)
                subsets_by_cnum.setdefault(cn_norm, []).append(eff_sub)
            c_rec_idx = {
                "subset": eff_sub,
                "raw_subset": sub_s,
                "card_number": cn,
                "player": plr,
                "print_run": pr_s,
                "attributes": attr_s,
                "subset_family": sub_fam,
                "subset_tier": sub_tier,
            }
            rows_by_cnum.setdefault(cn_norm, []).append(c_rec_idx)
            cn_base = base_card_number_key(cn)
            if cn_base:
                bn_seen = subsets_by_base_cnum_seen.setdefault(cn_base, set())
                if eff_sub not in bn_seen:
                    bn_seen.add(eff_sub)
                    subsets_by_base_cnum.setdefault(cn_base, []).append(eff_sub)
                rows_by_base_cnum.setdefault(cn_base, []).append(c_rec_idx)
            has_row_sub_cnum.add((eff_canon, cn_norm))
            has_row_sub_cnum.add((raw_canon, cn_norm))
            root_by_sub_cnum.setdefault((eff_canon, cn_norm), sub_fam or root_key)
            root_by_sub_cnum.setdefault((raw_canon, cn_norm), sub_fam or root_key)
            if cid_norm:
                cid_by_sub_cnum.setdefault((eff_canon, cn_norm), cid_norm)
                cid_by_sub_cnum.setdefault((raw_canon, cn_norm), cid_norm)
                rec = {
                    "subset": eff_sub,
                    "raw_subset": sub_s,
                    "subset_canon": eff_canon,
                    "raw_subset_canon": raw_canon,
                    "card_number": cn,
                    "cnum_norm": cn_norm,
                    "player": plr,
                    "root_key": sub_fam or root_key,
                    "subset_family": sub_fam,
                    "subset_tier": str(sub_tier),
                    "cid": cid_norm,
                }
                row_by_cid.setdefault(cid_norm, rec)
                cids_by_subset.setdefault(eff_canon, []).append(rec)
                if raw_canon != eff_canon:
                    cids_by_subset.setdefault(raw_canon, []).append(rec)

    return {
        "empty": False,
        "set_name": set_clean,
        "subsets": subsets_order,
        "subsets_by_cnum": subsets_by_cnum,
        "subsets_by_base_cnum": subsets_by_base_cnum,
        "cid_by_sub_cnum": cid_by_sub_cnum,
        "has_row_sub_cnum": has_row_sub_cnum,
        "row_by_cid": row_by_cid,
        "cids_by_subset": cids_by_subset,
        "canon_to_display": canon_to_display,
        "root_by_sub_cnum": root_by_sub_cnum,
        "subset_taxonomy": subset_taxonomy,
        "rows_by_cnum": rows_by_cnum,
        "rows_by_base_cnum": rows_by_base_cnum,
        "base_cnums": base_cnums,
        "known_insert_roots": known_roots,
    }


def _find_set_checklist_csv(set_checklists_dir: Path, set_clean: str) -> Optional[Path]:
    if not set_checklists_dir.is_dir():
        return None
    direct_san = sanitize_filename_part(set_clean)
    for nm in (f"{direct_san}.csv", f"{set_clean}.csv"):
        if nm and nm != ".csv":
            cand = set_checklists_dir / nm
            if cand.is_file():
                return cand
    target_s_key = canonical_set_key(set_clean)
    try:
        with os.scandir(set_checklists_dir) as it:
            for ent in it:
                if ent.is_file() and ent.name.lower().endswith(".csv"):
                    stem = os.path.splitext(ent.name)[0]
                    if canonical_set_key(stem.replace("_", " ")) == target_s_key:
                        return Path(ent.path)
    except OSError:
        return None
    return None


def get_set_checklist_cid_index(
    set_name: str,
    *,
    checklist_path: Optional[Path | str] = None,
    set_checklists_dir: Optional[Path | str] = None,
    allow_master_csv_scan: bool = True,
) -> dict[str, Any]:
    """
    Fast `<5ms` mtime-cached per-set checklist CID lookup map:
      - `cid_by_sub_cnum`: `(subset_canon, cnum_norm) -> cid`
      - `row_by_cid`: `cid -> {subset, subset_canon, card_number, cnum_norm, player, root_key}`
      - `cids_by_subset`: `subset_canon -> list[sibling rows with CIDs]`
      - `subsets` & `subsets_by_cnum`
    Reads `Set_Checklists/<Set>.csv` first, then `Master_Checklist.csv` / `catalog_mmap`.
    """
    set_clean = normalize_set_name(str(set_name or "").strip())
    if not set_clean or set_clean == "Unknown Set":
        return _empty_set_checklist_cid_index("")
    target_s_key = canonical_set_key(set_clean)

    eff_chk, eff_sdir = _resolve_live_checklist_sources(checklist_path, set_checklists_dir)

    # 1. Per-set CSV under Set_Checklists/ (fastest, <3ms)
    set_csv = _find_set_checklist_csv(eff_sdir, set_clean)
    if set_csv is not None and set_csv.is_file():
        try:
            st = set_csv.stat()
            ck = (target_s_key, os.path.normcase(str(set_csv.resolve())), int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            ck = None
        if ck is not None:
            with _SET_CHECKLIST_CID_LOCK:
                hit = _SET_CHECKLIST_CID_CACHE.get(ck)
                if hit is not None:
                    _SET_CHECKLIST_CID_CACHE.move_to_end(ck)
                    return hit
            with _get_singleflight_lock("cid_csv", ck):
                with _SET_CHECKLIST_CID_LOCK:
                    hit = _SET_CHECKLIST_CID_CACHE.get(ck)
                    if hit is not None:
                        _SET_CHECKLIST_CID_CACHE.move_to_end(ck)
                        return hit
                rows_parsed: list[dict[str, str]] = []
                try:
                    with open(set_csv, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
                        for row in csv.DictReader(f):
                            if not isinstance(row, dict):
                                continue
                            cn_v = str(row.get("Card Number") or row.get("Card_Number") or "").strip().lstrip("#")
                            if not cn_v:
                                continue
                            rows_parsed.append(
                                {
                                    "set": str(row.get("Set") or set_clean),
                                    "subset": str(row.get("Subset") or row.get("Subset_Parallel") or "Base"),
                                    "parallel": str(row.get("Parallel") or ""),
                                    "print_run": str(row.get("Print Run") or row.get("Print_Run") or ""),
                                    "attributes": str(row.get("Attributes") or ""),
                                    "subset_family": str(row.get("Subset_Family") or ""),
                                    "subset_tier": str(row.get("Subset_Tier") or ""),
                                    "card_number": cn_v,
                                    "player": str(row.get("Player") or ""),
                                    "cid": extract_checklist_row_cid(row),
                                }
                            )
                except Exception:
                    rows_parsed = []
                built = _build_cid_index_from_raw_rows(set_clean, rows_parsed)
                with _SET_CHECKLIST_CID_LOCK:
                    stale = [k for k in _SET_CHECKLIST_CID_CACHE if k[0] == target_s_key and k[1] == ck[1] and k != ck]
                    for sk_d in stale:
                        _SET_CHECKLIST_CID_CACHE.pop(sk_d, None)
                    _SET_CHECKLIST_CID_CACHE[ck] = built
                    _SET_CHECKLIST_CID_CACHE.move_to_end(ck)
                    while len(_SET_CHECKLIST_CID_CACHE) > 64:
                        _SET_CHECKLIST_CID_CACHE.popitem(last=False)
                return built

    # 2. Master_Checklist.csv (single-flight per-set LRU cache; never materializes all sets at once)
    if eff_chk.is_file():
        try:
            st_m = eff_chk.stat()
            m_ck = (os.path.normcase(str(eff_chk.resolve())), int(st_m.st_mtime_ns), int(st_m.st_size))
        except OSError:
            m_ck = None
        if m_ck is not None:
            m_set_ck = (m_ck[0], m_ck[1], m_ck[2], target_s_key)
            with _SET_CHECKLIST_CID_LOCK:
                hit_m = _MASTER_CHECKLIST_CID_FILE_CACHE.get(m_set_ck)
                if hit_m is not None:
                    _MASTER_CHECKLIST_CID_FILE_CACHE.move_to_end(m_set_ck)
                    return hit_m

            # Fast path via active CatalogReader if already mounted and matching this checklist file
            rows_from_cat: Optional[list[dict[str, str]]] = None
            try:
                from Core.catalog_mmap import get_active_catalog_reader

                reader = get_active_catalog_reader(auto_build=False)
                if reader is not None:
                    fp_chk = (getattr(reader, "meta", {}) or {}).get("fingerprint", {}).get("checklist", {})
                    if (
                        int(fp_chk.get("mtime_ns") or -1) == m_ck[1]
                        and int(fp_chk.get("size") or -1) == m_ck[2]
                    ):
                        c_rows = reader.get_set_cid_rows(set_clean)
                        rows_from_cat = [
                            {
                                "set": set_clean,
                                "subset": cr["subset"],
                                "parallel": "",
                                "print_run": "",
                                "card_number": cr["card_number"],
                                "player": cr["player"],
                                "cid": cr["tcdb_cid"],
                            }
                            for cr in c_rows
                        ]
            except Exception:
                rows_from_cat = None

            if rows_from_cat is not None:
                built_cat = _build_cid_index_from_raw_rows(set_clean, rows_from_cat)
                with _SET_CHECKLIST_CID_LOCK:
                    stale_m = [k for k in _MASTER_CHECKLIST_CID_FILE_CACHE if k[0] == m_ck[0] and (k[1], k[2]) != (m_ck[1], m_ck[2])]
                    for sm_k in stale_m:
                        _MASTER_CHECKLIST_CID_FILE_CACHE.pop(sm_k, None)
                    _MASTER_CHECKLIST_CID_FILE_CACHE[m_set_ck] = built_cat
                    _MASTER_CHECKLIST_CID_FILE_CACHE.move_to_end(m_set_ck)
                    while len(_MASTER_CHECKLIST_CID_FILE_CACHE) > 32:
                        _MASTER_CHECKLIST_CID_FILE_CACHE.popitem(last=False)
                return built_cat

            if not allow_master_csv_scan:
                return _empty_set_checklist_cid_index(set_clean)

            with _SET_CHECKLIST_CID_BUILD_LOCK:
                with _SET_CHECKLIST_CID_LOCK:
                    hit_m2 = _MASTER_CHECKLIST_CID_FILE_CACHE.get(m_set_ck)
                    if hit_m2 is not None:
                        _MASTER_CHECKLIST_CID_FILE_CACHE.move_to_end(m_set_ck)
                        return hit_m2

                # Filtered single-pass scan of Master_Checklist.csv collecting ONLY `target_s_key`
                target_rows: list[dict[str, str]] = []
                disp_set_name = set_clean
                set_key_memo: dict[str, str] = {}
                try:
                    with open(eff_chk, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
                        for row in csv.DictReader(f):
                            if not isinstance(row, dict):
                                continue
                            raw_s_cell = str(row.get("Set") or "").strip()
                            if not raw_s_cell:
                                continue
                            sk_r = set_key_memo.get(raw_s_cell)
                            if sk_r is None:
                                s_v_norm = normalize_set_name(raw_s_cell)
                                sk_r = canonical_set_key(s_v_norm) if s_v_norm else ""
                                set_key_memo[raw_s_cell] = sk_r
                            if sk_r != target_s_key:
                                continue
                            cn_v = str(row.get("Card Number") or row.get("Card_Number") or "").strip().lstrip("#")
                            if not cn_v:
                                continue
                            s_v = normalize_set_name(raw_s_cell)
                            disp_set_name = s_v or disp_set_name
                            target_rows.append(
                                {
                                    "set": disp_set_name,
                                    "subset": str(row.get("Subset") or row.get("Subset_Parallel") or "Base"),
                                    "parallel": str(row.get("Parallel") or ""),
                                    "print_run": str(row.get("Print Run") or row.get("Print_Run") or ""),
                                    "attributes": str(row.get("Attributes") or ""),
                                    "subset_family": str(row.get("Subset_Family") or ""),
                                    "subset_tier": str(row.get("Subset_Tier") or ""),
                                    "card_number": cn_v,
                                    "player": str(row.get("Player") or ""),
                                    "cid": extract_checklist_row_cid(row),
                                }
                            )
                except Exception:
                    target_rows = []

                built_target = (
                    _build_cid_index_from_raw_rows(disp_set_name, target_rows)
                    if target_rows
                    else _empty_set_checklist_cid_index(set_clean)
                )
                with _SET_CHECKLIST_CID_LOCK:
                    stale_m = [k for k in _MASTER_CHECKLIST_CID_FILE_CACHE if k[0] == m_ck[0] and (k[1], k[2]) != (m_ck[1], m_ck[2])]
                    for sm_k in stale_m:
                        _MASTER_CHECKLIST_CID_FILE_CACHE.pop(sm_k, None)
                    _MASTER_CHECKLIST_CID_FILE_CACHE[m_set_ck] = built_target
                    _MASTER_CHECKLIST_CID_FILE_CACHE.move_to_end(m_set_ck)
                    while len(_MASTER_CHECKLIST_CID_FILE_CACHE) > 32:
                        _MASTER_CHECKLIST_CID_FILE_CACHE.popitem(last=False)
                return built_target

    # 3. Fallback: inspect pre-populated `_CHECKLIST_RAM_INDEX_CACHE` safely
    with _CHECKLIST_RAM_INDEX_LOCK:
        items_snap = list(_CHECKLIST_RAM_INDEX_CACHE.items())
    target_low = set_clean.lower()
    for ck_key, ram_val in items_snap:
        ck_raw = ck_key[0] if (isinstance(ck_key, tuple) and len(ck_key) >= 1) else str(ck_key)
        ck_norm = str(ck_raw or "").strip().lower()
        if ck_norm.startswith("set::"):
            ck_norm = ck_norm[5:].strip()
        if ck_norm != target_low and canonical_set_key(ck_norm) != target_s_key:
            continue
        ram_dict = _extract_ram_index_dict_safe(ram_val)
        if isinstance(ram_dict, dict) and ram_dict.get("row_by_cid"):
            cid_by_sub_cnum_r: dict[tuple[str, str], str] = {}
            for (cn_k, sub_ck), cid_v in (ram_dict.get("cid_by_key") or {}).items():
                cid_by_sub_cnum_r[(sub_ck, cn_k)] = cid_v
            has_row_r = {(sub_ck, cn_k) for (cn_k, sub_ck) in (ram_dict.get("has_row_by_key") or set())}
            return {
                "empty": False,
                "set_name": set_clean,
                "subsets": list(ram_dict.get("subsets_sorted") or ram_dict.get("subsets") or []),
                "subsets_by_cnum": {},
                "cid_by_sub_cnum": cid_by_sub_cnum_r,
                "has_row_sub_cnum": has_row_r,
                "row_by_cid": dict(ram_dict.get("row_by_cid") or {}),
                "cids_by_subset": dict(ram_dict.get("cids_by_subset") or {}),
                "canon_to_display": {},
                "root_by_sub_cnum": {},
            }

    return _empty_set_checklist_cid_index(set_clean)


def _resolve_set_library_subdir_cached(base_dir: Path, set_clean: str) -> Optional[Path]:
    """Resolves `<Reference_Library>/<Set>` in `<0.2ms` via direct stat + mtime-cached flat scandir (zero `rglob`)."""
    _sync_reference_caches_if_generation_bumped()
    for direct_name in (sanitize_filename_part(set_clean), set_clean):
        if direct_name:
            cand = base_dir / direct_name
            if cand.is_dir():
                return cand

    try:
        root_mtime = int(base_dir.stat().st_mtime_ns)
    except OSError:
        return None

    root_key = (os.path.normcase(str(base_dir.resolve())), root_mtime)
    with _SET_LIB_ROOT_MAP_LOCK:
        dir_map = _SET_LIB_ROOT_MAP_CACHE.get(root_key)

    if dir_map is None:
        built: dict[str, Path] = {}
        try:
            with os.scandir(base_dir) as it:
                for ent in it:
                    if not ent.is_dir():
                        continue
                    nm_low = ent.name.lower()
                    if nm_low in ("logs", "reports", ".verified_backups") or nm_low.startswith("."):
                        continue
                    sk = canonical_set_key(ent.name.replace("_", " "))
                    if sk and sk not in built:
                        built[sk] = Path(ent.path)
        except OSError:
            return None
        with _SET_LIB_ROOT_MAP_LOCK:
            stale_keys = [k for k in _SET_LIB_ROOT_MAP_CACHE if k[0] == root_key[0] and k != root_key]
            for sk_del in stale_keys:
                _SET_LIB_ROOT_MAP_CACHE.pop(sk_del, None)
            _SET_LIB_ROOT_MAP_CACHE[root_key] = built
        dir_map = built

    return dir_map.get(canonical_set_key(set_clean))


def _index_set_library_folder_for_preview(base_dir: Path, s_dir: Path) -> list[dict[str, Any]]:
    """Builds/returns an mtime-cached in-memory file index for `s_dir` (zero `rglob`)."""
    _sync_reference_caches_if_generation_bumped()
    try:
        st_dir = s_dir.stat()
        mt_ns = int(st_dir.st_mtime_ns)
    except OSError:
        return []

    ck = (os.path.normcase(str(s_dir.resolve())), mt_ns)
    with _SET_LIB_PARALLEL_IDX_LOCK:
        cached = _SET_LIB_PARALLEL_IDX_CACHE.get(ck)
        if cached is not None:
            return cached

    with _get_singleflight_lock("idx_preview", ck):
        with _SET_LIB_PARALLEL_IDX_LOCK:
            cached = _SET_LIB_PARALLEL_IDX_CACHE.get(ck)
            if cached is not None:
                return cached
        rel_prefix = s_dir.relative_to(base_dir).as_posix()
        entries: list[dict[str, Any]] = []
        valid_exts = {".jpg", ".jpeg", ".png", ".webp"}
        try:
            with os.scandir(s_dir) as it:
                for ent in it:
                    if not ent.is_file():
                        continue
                    fname = ent.name
                    suf = os.path.splitext(fname)[1].lower()
                    if suf not in valid_exts:
                        continue
                    parsed = _parse_set_library_filename_any(fname)
                    if not parsed:
                        continue
                    side_c = str(parsed.get("side") or "").upper()
                    if side_c not in ("F", "B"):
                        continue
                    try:
                        st_f = ent.stat()
                        b_size = int(st_f.st_size)
                        f_mtime = int(st_f.st_mtime_ns)
                    except OSError:
                        b_size = 0
                        f_mtime = 0
                    cnum_s = str(parsed.get("card_number") or "").lstrip("#").strip()
                    cid_clean = clean_valid_tcdb_cid(parsed.get("cid") or "")
                    entries.append(
                        {
                            "abs_path": ent.path,
                            "rel_posix": f"{rel_prefix}/{fname}" if rel_prefix and rel_prefix != "." else fname,
                            "name": fname,
                            "subset": str(parsed.get("subset") or "Base"),
                            "subset_bracket": str(parsed.get("subset_bracket") or parsed.get("subset") or ""),
                            "card_number": cnum_s,
                            "cnum_norm": norm(cnum_s),
                            "player": str(parsed.get("player") or "").strip(),
                            "id_tag": str(parsed.get("id_tag") or ""),
                            "cid": cid_clean,
                            "side": side_c,
                            "byte_size": b_size,
                            "mtime_ns": f_mtime,
                        }
                    )
        except OSError:
            return []

        entries.sort(key=lambda e: e["name"])
        with _SET_LIB_PARALLEL_IDX_LOCK:
            stale = [k for k in _SET_LIB_PARALLEL_IDX_CACHE if k[0] == ck[0] and k != ck]
            for sk_del in stale:
                _SET_LIB_PARALLEL_IDX_CACHE.pop(sk_del, None)
            if len(_SET_LIB_PARALLEL_IDX_CACHE) > 256:
                _SET_LIB_PARALLEL_IDX_CACHE.clear()
            _SET_LIB_PARALLEL_IDX_CACHE[ck] = entries
        return entries


def _get_cached_image_pixel_area(abs_path: str, mtime_ns: int, byte_size: int) -> int:
    key = (abs_path, mtime_ns, byte_size)
    with _IMG_PIXEL_AREA_LOCK:
        hit = _IMG_PIXEL_AREA_CACHE.get(key)
        if hit is not None:
            _IMG_PIXEL_AREA_CACHE.move_to_end(key)
            return hit
    area = 0
    try:
        from PIL import Image

        with Image.open(abs_path) as im:
            area = int(im.width) * int(im.height)
    except Exception:
        area = 0
    with _IMG_PIXEL_AREA_LOCK:
        _IMG_PIXEL_AREA_CACHE[key] = area
        _IMG_PIXEL_AREA_CACHE.move_to_end(key)
        while len(_IMG_PIXEL_AREA_CACHE) > 4096:
            _IMG_PIXEL_AREA_CACHE.popitem(last=False)
    return area


def _to_static_template_url(rel_posix: str) -> str:
    if not rel_posix:
        return ""
    return "/static/templates/" + _url_quote(rel_posix, safe="/")


def _get_grouped_set_library_index_cached(base_dir: Path, s_dir: Path) -> dict[str, Any]:
    """
    `<0.5ms` mtime-cached grouped Set Library index for `s_dir`:
      - `by_cid`: `cid -> {"F": best_f_entry, "B": best_b_entry}` (FIRST priority!)
      - `by_cnum`: `cnum_norm -> list[entry]`
      - `by_rel`: `rel_posix -> entry`
      - `rel_set`: `set[rel_posix]`
    """
    try:
        mt_ns = int(s_dir.stat().st_mtime_ns)
    except OSError:
        return {
            "entries": [],
            "by_cid": {},
            "by_cnum": {},
            "by_rel": {},
            "best_sibling_by_subset": {},
            "distinct_subsets": [],
            "rel_set": set(),
        }

    ck = (os.path.normcase(str(s_dir.resolve())), mt_ns)
    with _SET_LIB_PARALLEL_IDX_LOCK:
        hit = _SET_LIB_GROUPED_CARD_CACHE.get(ck)
        if hit is not None:
            return hit

    with _get_singleflight_lock("grouped_idx", ck):
        with _SET_LIB_PARALLEL_IDX_LOCK:
            hit = _SET_LIB_GROUPED_CARD_CACHE.get(ck)
            if hit is not None:
                return hit
        entries = _index_set_library_folder_for_preview(base_dir, s_dir)
        by_cid: dict[str, dict[str, dict[str, Any]]] = {}
        by_cnum: dict[str, list[dict[str, Any]]] = {}
        by_rel: dict[str, dict[str, Any]] = {}
        fronts_by_sub: dict[str, dict[str, Any]] = {}
        backs_by_sub_cn: dict[tuple[str, str], dict[str, Any]] = {}
        rel_set: set[str] = set()

        for it in entries:
            rel_p = it["rel_posix"]
            rel_set.add(rel_p)
            by_rel[rel_p] = it
            cid_c = str(it.get("cid") or "")
            side_c = it["side"]
            if cid_c:
                pair = by_cid.setdefault(cid_c, {})
                prev_c = pair.get(side_c)
                if prev_c is None or int(it["byte_size"]) > int(prev_c["byte_size"]):
                    pair[side_c] = it
            cn_n = it["cnum_norm"]
            sub_s = it["subset"]
            if cn_n:
                by_cnum.setdefault(cn_n, []).append(it)
            if side_c == "F":
                cur_best = fronts_by_sub.get(sub_s)
                if cur_best is None or int(it["byte_size"]) > int(cur_best["byte_size"]):
                    fronts_by_sub[sub_s] = it
            elif side_c == "B" and cn_n:
                bk = (sub_s, cn_n)
                cur_b = backs_by_sub_cn.get(bk)
                if cur_b is None or int(it["byte_size"]) > int(cur_b["byte_size"]):
                    backs_by_sub_cn[bk] = it

        best_sibling_by_subset: dict[str, dict[str, Any]] = {}
        for sub_s, best_f in fronts_by_sub.items():
            sib_b = backs_by_sub_cn.get((sub_s, best_f["cnum_norm"]))
            sib_num = str(best_f.get("card_number") or "").lstrip("#").strip() or "?"
            sib_plr = str(best_f.get("player") or "").strip()
            best_sibling_by_subset[sub_s] = {
                "front_url": _to_static_template_url(best_f["rel_posix"]),
                "back_url": _to_static_template_url(sib_b["rel_posix"]) if sib_b is not None else "",
                "front_rel": best_f["rel_posix"],
                "back_rel": sib_b["rel_posix"] if sib_b is not None else "",
                "exact_card_match": False,
                "match_type": "parallel_sample",
                "sample_card_number": sib_num,
                "sample_player": sib_plr,
                "sample_label": f"Parallel Sample (#{sib_num} {sib_plr})".strip() if sib_plr else f"Parallel Sample (#{sib_num})",
            }

        grouped = {
            "entries": entries,
            "by_cid": by_cid,
            "by_cnum": by_cnum,
            "by_rel": by_rel,
            "best_sibling_by_subset": best_sibling_by_subset,
            "distinct_subsets": sorted(fronts_by_sub.keys()),
            "rel_set": rel_set,
        }
        with _SET_LIB_PARALLEL_IDX_LOCK:
            stale = [k for k in _SET_LIB_GROUPED_CARD_CACHE if k[0] == ck[0] and k != ck]
            for sk_del in stale:
                _SET_LIB_GROUPED_CARD_CACHE.pop(sk_del, None)
            if len(_SET_LIB_GROUPED_CARD_CACHE) > 256:
                _SET_LIB_GROUPED_CARD_CACHE.clear()
            _SET_LIB_GROUPED_CARD_CACHE[ck] = grouped
        return grouped


def _entry_belongs_to_other_subset_by_cid(
    entry: dict[str, Any],
    wanted_sub_canon: str,
    cid_idx: dict[str, Any],
) -> bool:
    ent_cid = str(entry.get("cid") or "")
    if not ent_cid:
        return False
    row_info = (cid_idx.get("row_by_cid") or {}).get(ent_cid)
    if not row_info:
        return False
    return (
        row_info.get("subset_canon") != wanted_sub_canon
        and row_info.get("raw_subset_canon") != wanted_sub_canon
    )


def _non_cid_filename_subset_matches(
    entry: dict[str, Any],
    wanted_sub: str,
    wanted_sub_canon: str,
    set_clean: str,
    cid_idx: dict[str, Any],
) -> bool:
    """
    Strict filename `[Subset]` matcher (only used when the checklist row lacks a `CID`):
      - Rejects any file whose `[TCDB<CID>]` maps in checklist `row_by_cid` to a DIFFERENT subset.
      - When `len(subset_bracket) < 40`, requires 100% exact canonical `[Subset]` equality
        (so `"Holiday"` NEVER matches `"Holiday_Polka_Dots"`, `"Holo_Foil"` NEVER matches
        `"Pink_Holo_Foil"`, and `"Dugout_Peeks"` NEVER matches `"Dugout_Peeks_Gold"`).
      - Only allows 42-char prefix matching when `len(subset_bracket) >= 40`.
    """
    if _entry_belongs_to_other_subset_by_cid(entry, wanted_sub_canon, cid_idx):
        return False
    if canonical_subset_key(entry.get("subset") or "Base", set_clean) == wanted_sub_canon:
        return True
    raw_br = str(entry.get("subset_bracket") or entry.get("subset") or "")
    if len(raw_br) < 40:
        return False
    from Core.scope_filters import subset_matches_truncated_prefix

    return subset_matches_truncated_prefix(entry.get("subset") or "", wanted_sub, set_clean)


def _resolve_base_subset_name_for_card(
    set_clean: str,
    target_sub_clean: str,
    target_sub_canon: str,
    target_cnum_norm: str,
    cid_idx: dict[str, Any],
    grouped: dict[str, Any],
) -> str:
    """Finds the Base (or Insert Design-Family Root) subset name for `(set_clean, card_number)`."""
    if not target_cnum_norm:
        return "Base"

    # 1. Explicit "Base" row for this card number in checklist
    if ("BASE", target_cnum_norm) in (cid_idx.get("has_row_sub_cnum") or set()):
        return "Base"

    # 2. Insert family root from checklist decomposition
    root_k = (cid_idx.get("root_by_sub_cnum") or {}).get((target_sub_canon, target_cnum_norm), "")
    if root_k and canonical_subset_key(root_k, set_clean) != target_sub_canon:
        r_canon = canonical_subset_key(root_k, set_clean)
        if (r_canon, target_cnum_norm) in (cid_idx.get("has_row_sub_cnum") or set()):
            return root_k

    # 3. Longest word-boundary prefix subset belonging to this same card number in checklist
    #    (e.g. "1991 Topps Baseball 35th Anniversary All Stars" for "... All Stars All-Star Game" / "... Pink")
    card_subs = (cid_idx.get("subsets_by_cnum") or {}).get(target_cnum_norm) or []
    t_low = target_sub_clean.strip().lower()
    best_pref = ""
    for cand_s in card_subs:
        c_low = str(cand_s or "").strip().lower()
        if not c_low or c_low == t_low:
            continue
        if t_low.startswith(c_low + " ") or t_low.startswith(c_low + "-") or t_low.startswith(c_low + " - "):
            if len(c_low) > len(best_pref):
                best_pref = cand_s
    if best_pref:
        return best_pref

    # 4. If no checklist loaded, check if disk has an exact non-truncated "Base" file for this card
    for it in (grouped.get("by_cnum") or {}).get(target_cnum_norm) or []:
        if canonical_subset_key(it.get("subset") or "Base", set_clean) == "BASE":
            return "Base"

    return "Base"


def _resolve_exact_only_for_subset(
    set_clean: str,
    sub_name: str,
    target_cnum_norm: str,
    grouped: dict[str, Any],
    cid_idx: dict[str, Any],
    explicit_cid: str = "",
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], str, str]:
    """
    Resolves ONLY an exact card match (Rule 1: CID-first -> STOP if CID missing on disk;
    Rule 2: exact non-truncated filename only when checklist row lacks a CID).
    Returns `(best_f, best_b, match_type, resolved_cid)`.
    """
    sub_clean = str(sub_name or "Base").strip() or "Base"
    sub_canon = canonical_subset_key(sub_clean, set_clean)
    by_cid = grouped.get("by_cid") or {}

    eff_cid = clean_valid_tcdb_cid(explicit_cid)
    # Guard against stale caller CIDs belonging to a different subset (e.g. Base CID passed after dropdown switch)
    if eff_cid:
        r_info = (cid_idx.get("row_by_cid") or {}).get(eff_cid)
        if r_info and r_info.get("subset_canon") != sub_canon and r_info.get("raw_subset_canon") != sub_canon:
            eff_cid = ""

    if not eff_cid and target_cnum_norm:
        eff_cid = str((cid_idx.get("cid_by_sub_cnum") or {}).get((sub_canon, target_cnum_norm)) or "")

    # Rule 1: Checklist row has a CID -> exact CID lookup ONLY; STOP if missing on disk!
    if eff_cid:
        pair = by_cid.get(eff_cid)
        if pair and (pair.get("F") or pair.get("B")):
            return pair.get("F"), pair.get("B"), "exact_cid", eff_cid
        return None, None, "", eff_cid

    # Rule 2: Checklist row lacks a CID -> strict non-truncated filename match
    if not target_cnum_norm:
        return None, None, "", ""

    best_f = None
    best_b = None
    for it in (grouped.get("by_cnum") or {}).get(target_cnum_norm) or []:
        if not _non_cid_filename_subset_matches(it, sub_clean, sub_canon, set_clean, cid_idx):
            continue
        if it["side"] == "F" and (best_f is None or int(it["byte_size"]) > int(best_f["byte_size"])):
            best_f = it
        elif it["side"] == "B" and (best_b is None or int(it["byte_size"]) > int(best_b["byte_size"])):
            best_b = it

    if best_f is not None or best_b is not None:
        found_cid = str((best_f or best_b).get("cid") or "")
        return best_f, best_b, "exact_filename", found_cid
    return None, None, "", ""


def _resolve_card_parallel_strict(
    set_clean: str,
    target_sub: str,
    card_number: str,
    grouped: dict[str, Any],
    cid_idx: dict[str, Any],
    *,
    explicit_cid: str = "",
    precomputed_base_urls: Optional[tuple[str, str]] = None,
) -> dict[str, Any]:
    """
    Unified `TCDB<CID>`-First Exact Parallel Image Resolver implementing all 3 strict rules:
      1. Exact CID match (`exact_card_match=True`, `match_type="exact_cid"`). If checklist row
         has a CID and `[TCDB<CID>]` is NOT on disk -> STOP exact matching (never prefix-collide!).
      2. Exact non-truncated filename match (only when checklist row lacks a CID, requiring 100%
         exact normalized `[Subset]` equality when `len(subset_bracket) < 40`).
      3. Honest fallback: real downloaded sibling card of `(Set, Subset_Parallel)` verified by
         sibling `CID` (`exact_card_match=False`, `match_type="parallel_sample"`,
         `sample_label="Parallel Sample (#<num> <player>)"`) + separate `base_front_url`/`base_back_url`,
         or `match_type="base_fallback"` with `front_url=""` when zero scans of that parallel exist!
    """
    clean_cn = str(card_number or "").strip().lstrip("#")
    target_cnum_norm = norm(clean_cn)
    target_sub_clean = str(target_sub or "Base").strip() or "Base"
    target_sub_canon = canonical_subset_key(target_sub_clean, set_clean)

    # Step 0: Resolve #<Card_Number> [Base] (or design-family root) URLs separately
    if precomputed_base_urls is not None:
        base_f_url, base_b_url = precomputed_base_urls
    else:
        base_sub_nm = _resolve_base_subset_name_for_card(
            set_clean, target_sub_clean, target_sub_canon, target_cnum_norm, cid_idx, grouped
        )
        bf_base, bb_base, _, _ = _resolve_exact_only_for_subset(
            set_clean, base_sub_nm, target_cnum_norm, grouped, cid_idx
        )
        base_f_url = _to_static_template_url(bf_base["rel_posix"]) if bf_base is not None else ""
        base_b_url = _to_static_template_url(bb_base["rel_posix"]) if bb_base is not None else ""

    # Rules 1 & 2: Exact match (CID-first -> STOP if CID missing; else non-truncated exact filename)
    ex_f, ex_b, ex_type, ex_cid = _resolve_exact_only_for_subset(
        set_clean, target_sub_clean, target_cnum_norm, grouped, cid_idx, explicit_cid=explicit_cid
    )
    if ex_type and (ex_f is not None or ex_b is not None):
        return {
            "front_url": _to_static_template_url(ex_f["rel_posix"]) if ex_f is not None else "",
            "back_url": _to_static_template_url(ex_b["rel_posix"]) if ex_b is not None else "",
            "front_rel": ex_f["rel_posix"] if ex_f is not None else "",
            "back_rel": ex_b["rel_posix"] if ex_b is not None else "",
            "cid": ex_cid,
            "cid_tag": f"TCDB{ex_cid}" if ex_cid else str((ex_f or ex_b).get("id_tag") or ""),
            "exact_card_match": True,
            "match_type": ex_type,
            "sample_card_number": clean_cn,
            "sample_player": str((ex_f or ex_b).get("player") or ""),
            "sample_label": "Exact Card Ref",
            "base_front_url": base_f_url,
            "base_back_url": base_b_url,
        }

    # Rule 3: Honest Fallback — real downloaded sibling of THIS exact `(Set, Subset_Parallel)`.
    # NEVER substitute an unrelated Base card when Base is missing, and NEVER substitute an unrelated
    # card when the checklist proves `(target_sub_canon, target_cnum_norm)` does not exist in this set.
    base_canon = canonical_subset_key("Base", set_clean)
    has_row_sub_cnum = cid_idx.get("has_row_sub_cnum") or set()
    subsets_by_cnum = cid_idx.get("subsets_by_cnum") or {}
    cnum_known_in_chk = bool(target_cnum_norm and target_cnum_norm in subsets_by_cnum)
    pair_exists_in_chk = bool(not target_cnum_norm or cid_idx.get("empty") or (target_sub_canon, target_cnum_norm) in has_row_sub_cnum)

    def _build_base_or_cnum_fallback_result() -> dict[str, Any]:
        cnum_fb_f_url = ""
        cnum_fb_b_url = ""
        suggested_sub = ""
        mismatch_hint = ""
        if target_cnum_norm:
            fb_f = None
            fb_b = None
            for it in (grouped.get("by_cnum") or {}).get(target_cnum_norm) or []:
                it_sub = str(it.get("subset") or "Base").strip() or "Base"
                if canonical_subset_key(it_sub, set_clean) == target_sub_canon:
                    continue
                if it["side"] == "F" and (fb_f is None or int(it["byte_size"]) > int(fb_f["byte_size"])):
                    fb_f = it
                elif it["side"] == "B" and (fb_b is None or int(it["byte_size"]) > int(fb_b["byte_size"])):
                    fb_b = it
            if fb_f is not None or fb_b is not None:
                cnum_fb_f_url = _to_static_template_url(fb_f["rel_posix"]) if fb_f is not None else ""
                cnum_fb_b_url = _to_static_template_url(fb_b["rel_posix"]) if fb_b is not None else ""
                suggested_sub = str((fb_f or fb_b).get("subset") or "").strip()
                if suggested_sub:
                    mismatch_hint = f"Reference for #{clean_cn} found under '{suggested_sub}' (requested '{target_sub_clean}')"

        eff_base_f = base_f_url or cnum_fb_f_url
        eff_base_b = base_b_url or cnum_fb_b_url
        has_base = bool(eff_base_f or eff_base_b)
        is_explicit_base_photo = bool(base_f_url or base_b_url)
        return {
            "front_url": "",
            "back_url": "",
            "front_rel": "",
            "back_rel": "",
            "cid": "",
            "cid_tag": "",
            "exact_card_match": False,
            "match_type": "base_fallback" if (has_base and (target_sub_canon != base_canon or bool(cnum_fb_f_url or cnum_fb_b_url))) else "none",
            "sample_card_number": clean_cn if has_base else "",
            "sample_player": "",
            "sample_label": f"Base Photo (#{clean_cn})" if is_explicit_base_photo else (mismatch_hint if has_base else ""),
            "base_front_url": eff_base_f,
            "base_back_url": eff_base_b,
            "card_number_fallback_front_url": cnum_fb_f_url,
            "card_number_fallback_back_url": cnum_fb_b_url,
            "suggested_subset": suggested_sub,
            "mismatch_hint": mismatch_hint,
        }

    if target_sub_canon == base_canon or (cnum_known_in_chk and not pair_exists_in_chk):
        return _build_base_or_cnum_fallback_result()

    by_cid = grouped.get("by_cid") or {}
    sib_candidates: list[tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], str, str, str]] = []
    cid_rows_for_sub = (cid_idx.get("cids_by_subset") or {}).get(target_sub_canon) or []

    # 3a. CID-verified siblings FIRST (eliminates 42-char truncation ambiguity completely)
    if cid_rows_for_sub:
        seen_sib_cids: set[str] = set()
        for s_row in cid_rows_for_sub:
            s_cid = str(s_row.get("cid") or "")
            if not s_cid or s_cid in seen_sib_cids:
                continue
            if target_cnum_norm and s_row.get("cnum_norm") == target_cnum_norm:
                continue
            pair = by_cid.get(s_cid)
            if not pair or not (pair.get("F") or pair.get("B")):
                continue
            seen_sib_cids.add(s_cid)
            sib_f = pair.get("F")
            sib_b = pair.get("B")
            sib_num = str(s_row.get("card_number") or (sib_f or sib_b).get("card_number") or "").lstrip("#").strip()
            sib_plr = str(s_row.get("player") or (sib_f or sib_b).get("player") or "").strip()
            sib_candidates.append((sib_f, sib_b, sib_num, sib_plr, s_cid))

    # 3b. Non-CID exact non-truncated disk siblings ONLY if this subset has no CID rows in checklist
    if not sib_candidates and not cid_rows_for_sub:
        sib_f_by_cn: dict[str, dict[str, Any]] = {}
        sib_b_by_cn: dict[str, dict[str, Any]] = {}
        for it in grouped.get("entries") or []:
            cn_n = it["cnum_norm"]
            if target_cnum_norm and cn_n == target_cnum_norm:
                continue
            if _entry_belongs_to_other_subset_by_cid(it, target_sub_canon, cid_idx):
                continue
            raw_br = str(it.get("subset_bracket") or it.get("subset") or "")
            if len(raw_br) < 40:
                if canonical_subset_key(it.get("subset") or "Base", set_clean) != target_sub_canon:
                    continue
            else:
                from Core.scope_filters import subset_matches_truncated_prefix

                if not subset_matches_truncated_prefix(it.get("subset") or "", target_sub_clean, set_clean):
                    continue
            k_cn = cn_n or it["name"]
            if it["side"] == "F":
                prev = sib_f_by_cn.get(k_cn)
                if prev is None or int(it["byte_size"]) > int(prev["byte_size"]):
                    sib_f_by_cn[k_cn] = it
            elif it["side"] == "B":
                prev_b = sib_b_by_cn.get(k_cn)
                if prev_b is None or int(it["byte_size"]) > int(prev_b["byte_size"]):
                    sib_b_by_cn[k_cn] = it
        for k_cn, sf in sib_f_by_cn.items():
            sb = sib_b_by_cn.get(k_cn)
            sib_num = str(sf.get("card_number") or "").lstrip("#").strip()
            sib_plr = str(sf.get("player") or "").strip()
            sib_candidates.append((sf, sb, sib_num, sib_plr, str(sf.get("cid") or "")))

    if sib_candidates:
        def _sib_rank(cand: tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], str, str, str]) -> tuple[int, int, int]:
            sf, sb, _, _, _ = cand
            has_f = 1 if sf is not None else 0
            has_b = 1 if sb is not None else 0
            b_sz = int((sf or sb)["byte_size"]) if (sf or sb) is not None else 0
            return (has_f, has_b, b_sz)

        best_sf, best_sb, sib_num, sib_plr, sib_cid = max(sib_candidates, key=_sib_rank)
        sib_num_disp = sib_num or "?"
        sample_lbl = (
            f"Parallel Sample (#{sib_num_disp} {sib_plr})".strip()
            if sib_plr
            else f"Parallel Sample (#{sib_num_disp})"
        )
        return {
            "front_url": _to_static_template_url(best_sf["rel_posix"]) if best_sf is not None else "",
            "back_url": _to_static_template_url(best_sb["rel_posix"]) if best_sb is not None else "",
            "front_rel": best_sf["rel_posix"] if best_sf is not None else "",
            "back_rel": best_sb["rel_posix"] if best_sb is not None else "",
            "cid": sib_cid,
            "cid_tag": f"TCDB{sib_cid}" if sib_cid else "",
            "exact_card_match": False,
            "match_type": "parallel_sample",
            "sample_card_number": sib_num_disp,
            "sample_player": sib_plr,
            "sample_label": sample_lbl,
            "base_front_url": base_f_url,
            "base_back_url": base_b_url,
        }

    # Zero images of this parallel exist anywhere in the set -> NEVER return Base unmarked in `front_url`!
    return _build_base_or_cnum_fallback_result()


def resolve_parallel_preview(
    set_name: str,
    card_number: str = "",
    subset_parallel: str = "Base",
    *,
    reference_templates_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    `GET /api/templates/parallel-preview`:
      - `<5ms` mtime-cached `TCDB<CID>`-first Set Library resolver (ZERO `rglob`!).
      - Exact `(Set, Subset_Parallel, Card_Number)` match by `CID` first (stopping if `CID`
        is missing on disk so 42-char `[Subset]` prefixes NEVER collide!), else exact
        non-truncated `[Subset]` equality when `len(subset_bracket) < 40`.
      - Honest sibling `parallel_sample` verified by sibling `CID`, with `base_front_url` /
        `base_back_url` attached separately (never returning Base unmarked as `front_url`).
    """
    empty_out = {
        "ok": True,
        "found": False,
        "exact_card_match": False,
        "match_type": "none",
        "front_url": "",
        "back_url": "",
        "sample_label": "",
        "base_front_url": "",
        "base_back_url": "",
    }
    set_clean = normalize_set_name(str(set_name or "").strip())
    if not set_clean:
        return empty_out

    base_dir = _resolve_live_reference_templates_dir(reference_templates_dir)
    if not base_dir.is_dir():
        return empty_out

    s_dir = _resolve_set_library_subdir_cached(base_dir, set_clean)
    if s_dir is None or not s_dir.is_dir():
        return empty_out

    grouped = _get_grouped_set_library_index_cached(base_dir, s_dir)
    if not grouped.get("entries"):
        return empty_out

    cid_idx = get_set_checklist_cid_index(set_clean)
    res = _resolve_card_parallel_strict(
        set_clean,
        subset_parallel or "Base",
        card_number or "",
        grouped,
        cid_idx,
    )
    has_real_parallel_img = bool(res.get("front_url") or res.get("back_url"))
    return {
        "ok": True,
        "found": has_real_parallel_img,
        "exact_card_match": bool(res.get("exact_card_match")),
        "match_type": str(res.get("match_type") or "none"),
        "front_url": str(res.get("front_url") or ""),
        "back_url": str(res.get("back_url") or ""),
        "sample_card_number": str(res.get("sample_card_number") or ""),
        "sample_player": str(res.get("sample_player") or ""),
        "sample_label": str(res.get("sample_label") or ""),
        "cid_tag": str(res.get("cid_tag") or ""),
        "base_front_url": str(res.get("base_front_url") or ""),
        "base_back_url": str(res.get("base_back_url") or ""),
        "card_number_fallback_front_url": str(res.get("card_number_fallback_front_url") or ""),
        "card_number_fallback_back_url": str(res.get("card_number_fallback_back_url") or ""),
        "suggested_subset": str(res.get("suggested_subset") or ""),
        "mismatch_hint": str(res.get("mismatch_hint") or ""),
    }


def resolve_card_parallels_map(
    set_name: str,
    card_number: str = "",
    *,
    reference_templates_dir: Optional[Path | str] = None,
    extra_subsets: Optional[Sequence[str]] = None,
) -> dict[str, Any]:
    """
    `GET /api/templates/card-parallels-map?set_name=...&card_number=...`:
      - `<5ms` backed by the mtime-cached `by_cid` Set Library index + per-set checklist CID map.
      - Thread-safe, tuple-length-agnostic `_CHECKLIST_RAM_INDEX_CACHE` snapshot iteration.
      - Strict `TCDB<CID>`-first resolution: zero 42-char `[Subset]` collisions and zero
        short-prefix collisions (`"Holiday"` never matches `"Holiday_Polka_Dots"`).
      - Returns honest `exact_card_match`, `match_type` (`exact_cid` | `exact_filename` |
        `parallel_sample` | `base_fallback` | `none`), `sample_label`, `base_front_url`,
        and `base_back_url` for every parallel so Guided Review updates in `0ms`!
    """
    clean_cn = str(card_number or "").strip().lstrip("#")
    set_clean = normalize_set_name(str(set_name or "").strip())
    empty_resp = {
        "ok": True,
        "success": True,
        "set_name": set_clean,
        "card_number": clean_cn,
        "parallels": {},
        "by_parallel": {},
        "normalized": {},
        "map": {},
    }
    if not set_clean or set_clean == "Unknown Set":
        return empty_resp

    # Always exercise safe RAM checklist snapshot even when templates dir is empty
    ram_chk_subs = _iter_checklist_ram_index_subsets_for_set(set_clean)

    base_dir = _resolve_live_reference_templates_dir(reference_templates_dir)
    if not base_dir.is_dir():
        return empty_resp
    s_dir = _resolve_set_library_subdir_cached(base_dir, set_clean)
    if s_dir is None or not s_dir.is_dir():
        return empty_resp

    grouped = _get_grouped_set_library_index_cached(base_dir, s_dir)
    if not grouped.get("entries"):
        return empty_resp

    cid_idx = get_set_checklist_cid_index(set_clean)
    target_cnum_norm = norm(clean_cn)

    try:
        dir_mt_ns = int(s_dir.stat().st_mtime_ns)
    except OSError:
        dir_mt_ns = 0
    extra_sig = tuple(sorted(str(x or "").strip().lower() for x in (extra_subsets or []) if str(x or "").strip()))
    map_ck = (
        os.path.normcase(str(s_dir.resolve())),
        dir_mt_ns,
        target_cnum_norm,
        len(cid_idx.get("subsets") or []),
        extra_sig,
    )
    with _CARD_PARALLELS_MAP_LOCK:
        cached_map = _CARD_PARALLELS_MAP_CACHE.get(map_ck)
        if cached_map is not None:
            _CARD_PARALLELS_MAP_CACHE.move_to_end(map_ck)
            return cached_map

    # Collect canonical candidate subset names:
    # When the card number exists in the checklist, scope to that card's checklist subsets (+ extra_subsets)
    # instead of scanning all 300+ unrelated subsets in the set.
    candidate_subsets: list[str] = []
    seen_sub_low: set[str] = set()

    def _add_sub(raw_s: Any) -> None:
        s_c = str(raw_s or "").strip()
        if not s_c:
            return
        kl = s_c.lower()
        if kl not in seen_sub_low:
            seen_sub_low.add(kl)
            candidate_subsets.append(s_c)

    target_base_norm = base_card_number_key(clean_cn)
    cnum_subs = list((cid_idx.get("subsets_by_cnum") or {}).get(target_cnum_norm) or []) if target_cnum_norm else []
    if target_base_norm:
        for s_b in (cid_idx.get("subsets_by_base_cnum") or {}).get(target_base_norm) or []:
            if s_b not in cnum_subs:
                cnum_subs.append(s_b)
    if not cnum_subs and clean_cn:
        try:
            from Core.catalog_db import query_card_parallels_map_catalog

            sq_pm = query_card_parallels_map_catalog(set_clean, clean_cn, blocking=False)
            for sq_r in sq_pm:
                s_val = str(sq_r.get("subset") or "").strip()
                if s_val and s_val not in cnum_subs:
                    cnum_subs.append(s_val)
        except Exception:
            pass
    if cnum_subs:
        for s_c in cnum_subs:
            _add_sub(s_c)
        for s_c in (extra_subsets or []):
            _add_sub(s_c)
    else:
        for s_c in (cid_idx.get("subsets") or []):
            _add_sub(s_c)
        for s_c in ram_chk_subs:
            _add_sub(s_c)
        for s_c in (extra_subsets or []):
            _add_sub(s_c)

        row_by_cid = cid_idx.get("row_by_cid") or {}
        for it in grouped.get("entries") or []:
            ent_cid = str(it.get("cid") or "")
            if ent_cid and ent_cid in row_by_cid:
                _add_sub(row_by_cid[ent_cid].get("subset"))
            else:
                raw_br = str(it.get("subset_bracket") or it.get("subset") or "")
                if len(raw_br) < 40 or cid_idx.get("empty"):
                    _add_sub(it.get("subset"))

    # Cache base URLs by resolved base_sub_name so we don't recompute per parallel
    base_url_cache: dict[str, tuple[str, str]] = {}
    by_parallel: dict[str, dict[str, Any]] = {}
    card_chk_subs_set = {
        canonical_subset_key(s, set_clean)
        for s in ((cid_idx.get("subsets_by_cnum") or {}).get(target_cnum_norm) or [])
    }

    for sub_nm in candidate_subsets:
        sub_canon = canonical_subset_key(sub_nm, set_clean)
        base_sub_nm = _resolve_base_subset_name_for_card(
            set_clean, sub_nm, sub_canon, target_cnum_norm, cid_idx, grouped
        )
        if base_sub_nm not in base_url_cache:
            bf_b, bb_b, _, _ = _resolve_exact_only_for_subset(
                set_clean, base_sub_nm, target_cnum_norm, grouped, cid_idx
            )
            base_url_cache[base_sub_nm] = (
                _to_static_template_url(bf_b["rel_posix"]) if bf_b is not None else "",
                _to_static_template_url(bb_b["rel_posix"]) if bb_b is not None else "",
            )

        res = _resolve_card_parallel_strict(
            set_clean,
            sub_nm,
            clean_cn,
            grouped,
            cid_idx,
            precomputed_base_urls=base_url_cache[base_sub_nm],
        )
        if (
            res["front_url"]
            or res["back_url"]
            or res["base_front_url"]
            or res["base_back_url"]
            or sub_canon in card_chk_subs_set
        ):
            by_parallel[sub_nm] = res

    normalized_map: dict[str, dict[str, Any]] = {}
    combined_map: dict[str, dict[str, Any]] = {}
    # Insert exact-card matches first, then real parallel samples, then base fallbacks
    ordered_items = sorted(
        by_parallel.items(),
        key=lambda kv: (
            0 if kv[1].get("exact_card_match") else (1 if kv[1].get("match_type") == "parallel_sample" else 2),
            kv[0],
        ),
    )
    for sub_k, val_d in ordered_items:
        combined_map[sub_k] = val_d
        for nk in (
            sub_k.strip().lower(),
            norm(sub_k),
            canonical_subset_key(sub_k, set_clean),
            canonical_subset_key(sub_k, set_clean).lower(),
        ):
            if nk and nk not in normalized_map:
                normalized_map[nk] = val_d
            if nk and nk not in combined_map:
                combined_map[nk] = val_d

    out_map = {
        "ok": True,
        "success": True,
        "set_name": set_clean,
        "card_number": clean_cn,
        "parallels": combined_map,
        "by_parallel": by_parallel,
        "normalized": normalized_map,
        "map": combined_map,
    }
    with _CARD_PARALLELS_MAP_LOCK:
        _CARD_PARALLELS_MAP_CACHE[map_ck] = out_map
        _CARD_PARALLELS_MAP_CACHE.move_to_end(map_ck)
        while len(_CARD_PARALLELS_MAP_CACHE) > 512:
            _CARD_PARALLELS_MAP_CACHE.popitem(last=False)
    return out_map


_SN_SERIAL_CUE_RE = re.compile(
    r"(?:SN_Match|SN_OpposesBase|(?<![A-Za-z0-9])SN(?![A-Za-z0-9])|#\s*/\s*\d{1,4}\b|\b\d{1,4}\s*/\s*\d{1,4}\b)",
    re.IGNORECASE,
)
_SP_VAR_CUE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:sp|ssp|var|short\s+print|super\s+short\s+print|variation|"
    r"image\s+variation|photo\s+variation|design\s+variation|back\s+variation|"
    r"golden\s+mirror|true\s+photo|brooklyn\s+back|a\s*&\s*g\s+back|no\s+number)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_MINI_CUE_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:mini|minis|a\s*&\s*g\s+back|brooklyn\s+back|no\s+number|t206|topps\s+206)(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _compute_subset_attributes(
    subset_name: str,
    *,
    set_name: str = "",
    attributes: str = "",
    print_run: Any = "",
    est_print_run: Optional[int] = None,
) -> dict[str, bool]:
    sub_s = str(subset_name or "").strip()
    attr_s = str(attributes or "").strip()
    pr_fmt = format_print_run(print_run or "")
    combined = f"{sub_s} {attr_s}".strip()
    has_auto = bool(_AUTO_ATTR_RE.search(attr_s) or _AUTO_SUBSET_RE.search(sub_s))
    has_relic = bool(_RELIC_ATTR_RE.search(attr_s) or _RELIC_SUBSET_RE.search(sub_s))
    has_sn = bool(
        pr_fmt
        or (est_print_run is not None and int(est_print_run) >= 1)
        or _extract_print_run_int_from_text("", sub_s) is not None
        or _SN_SERIAL_CUE_RE.search(attr_s)
    )
    has_mini = bool(
        classify_subset_size_family(sub_s, set_name) == "mini"
        or _MINI_CUE_RE.search(combined)
    )
    has_sp_var = bool(_SP_VAR_CUE_RE.search(combined))
    return {
        "auto": has_auto,
        "relic": has_relic,
        "sn": has_sn,
        "mini": has_mini,
        "sp_var": has_sp_var,
    }


def _normalize_subset_rows_input(
    subset_rows: Optional[Sequence[Mapping[str, Any]]],
    checklist_df: Any = None,
    set_clean: str = "",
) -> list[dict[str, Any]]:
    rows_out: list[dict[str, Any]] = []
    raw_seq: list[Mapping[str, Any]] = []
    if subset_rows is not None:
        raw_seq = [r for r in subset_rows if isinstance(r, Mapping)]
    elif checklist_df is not None and not getattr(checklist_df, "empty", True):
        try:
            df_work = checklist_df
            if set_clean and "Set" in df_work.columns:
                df_work = df_work[df_work["Set"].map(normalize_set_name) == set_clean]
            raw_seq = df_work.to_dict(orient="records")
        except Exception:
            raw_seq = []

    for r in raw_seq:
        sub_nm = str(r.get("subset_name") or r.get("Subset") or r.get("subset") or r.get("Subset_Parallel") or "Base").strip() or "Base"
        par_nm = str(r.get("Parallel") or r.get("parallel") or "").strip()
        if par_nm.lower() in ("none", "nan", "null", "n/a", "base", "base set"):
            par_nm = ""
        if par_nm:
            if canonical_subset_key(sub_nm, set_clean) == "BASE":
                sub_nm = par_nm
            else:
                sub_nm = f"{sub_nm} - {par_nm}"
        cn_v = str(r.get("Card Number") or r.get("Card_Number") or r.get("card_number") or "").strip().lstrip("#")
        fam_v = str(r.get("Subset_Family") or r.get("subset_family") or "").strip()
        tier_raw = r.get("Subset_Tier") if "Subset_Tier" in r else r.get("subset_tier")
        tier_v: Optional[int] = None
        if tier_raw is not None and str(tier_raw).strip() in {"0", "1", "2", "3", "4"}:
            tier_v = int(str(tier_raw).strip())
        rows_out.append({
            "subset": sub_nm,
            "card_number": cn_v,
            "cnum_norm": norm(cn_v) if cn_v else "",
            "print_run": format_print_run(r.get("Print Run") or r.get("Print_Run") or r.get("print_run") or ""),
            "attributes": str(r.get("Attributes") or r.get("attributes") or "").strip(),
            "subset_family": fam_v,
            "subset_tier": tier_v,
        })
    return rows_out


def resolve_quick_base(
    set_name: str,
    card_number: str,
    current_subset: str,
    *,
    subset_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    cid_idx: Optional[dict[str, Any]] = None,
    checklist_df: Any = None,
    checklist_path: Optional[Path | str] = None,
    set_checklists_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Context-aware Quick "Base" resolution for Guided Review:
      - If the card belongs to an Insert family (e.g. `Stars of the MLB Crackle Foil`, `#SMLB-14`),
        resolves to that `Subset_Family` at Tier `3` (`Insert`) ->
        `quick_base_target = "Stars of the MLB"`, `quick_base_label = "Base Insert"` (NEVER main-set `"Base"`).
      - If the card belongs to main-set `Base` (Tier `0`..`2`), resolves to Tier `0` (`Base`) ->
        `quick_base_target = "Base"`, `quick_base_label = "Base"`.
    """
    set_clean = normalize_set_name(str(set_name or "").strip())
    cn_clean = str(card_number or "").strip().lstrip("#")
    cn_norm = norm(cn_clean)
    cn_base = base_card_number_key(cn_clean)
    sub_clean = str(current_subset or "").strip() or "Base"

    norm_rows = _normalize_subset_rows_input(subset_rows, checklist_df=checklist_df, set_clean=set_clean)
    if not norm_rows and cid_idx is None and set_clean and set_clean != "Unknown Set":
        try:
            from Core.catalog_db import query_checklist_rows_for_card_catalog, query_set_subsets_catalog

            sq_card_rows = query_checklist_rows_for_card_catalog(
                set_clean, card_number=cn_clean, set_checklists_dir=set_checklists_dir, blocking=False
            ) if cn_clean else []
            sq_set_subs = query_set_subsets_catalog(set_clean, set_checklists_dir=set_checklists_dir, blocking=False)
            combined_sq: list[dict[str, Any]] = []
            if sq_card_rows:
                combined_sq.extend(sq_card_rows)
            if sq_set_subs:
                for ss in sq_set_subs:
                    combined_sq.append({
                        "subset": ss["subset"],
                        "card_number": "",
                        "print_run": ss.get("print_run") or "",
                        "attributes": ss.get("attributes") or "",
                        "subset_family": ss.get("subset_family") or "",
                        "subset_tier": ss.get("subset_tier") or "",
                        "is_auto": bool(ss.get("is_auto")),
                        "auto_type": ss.get("auto_type") or "",
                        "is_relic": bool(ss.get("is_relic")),
                        "relic_type": ss.get("relic_type") or "",
                        "is_rookie": bool(ss.get("is_rookie")),
                    })
            if combined_sq:
                norm_rows = _normalize_subset_rows_input(combined_sq, checklist_df=None, set_clean=set_clean)
        except Exception:
            pass
    if not norm_rows and cid_idx is None and set_clean and set_clean != "Unknown Set":
        cid_idx = get_set_checklist_cid_index(
            set_clean, checklist_path=checklist_path, set_checklists_dir=set_checklists_dir
        )

    base_cnums: set[str] = set()
    all_subs: list[str] = [sub_clean]
    card_rows: list[dict[str, Any]] = []

    if norm_rows:
        for r in norm_rows:
            all_subs.append(r["subset"])
            if r["cnum_norm"] and (canonical_subset_key(r["subset"], set_clean) == "BASE" or r.get("subset_tier") == 0):
                base_cnums.add(r["cnum_norm"])
            if (
                not cn_norm
                or not r["cnum_norm"]
                or r["cnum_norm"] == cn_norm
                or (cn_base and base_card_number_key(r["cnum_norm"]) == cn_base)
            ):
                card_rows.append(r)
    elif isinstance(cid_idx, dict) and not cid_idx.get("empty"):
        base_cnums = set(cid_idx.get("base_cnums") or set())
        exact_cr = list((cid_idx.get("rows_by_cnum") or {}).get(cn_norm) or [])
        base_cr = list((cid_idx.get("rows_by_base_cnum") or {}).get(cn_base) or []) if cn_base else []
        if not exact_cr:
            card_rows = base_cr
        elif base_cr:
            seen_cr = {id(x) for x in exact_cr}
            card_rows = exact_cr + [x for x in base_cr if id(x) not in seen_cr]
        else:
            card_rows = exact_cr
        if "known_insert_roots" in cid_idx:
            known_roots = set(cid_idx.get("known_insert_roots") or set())
        else:
            all_subs.extend(list(cid_idx.get("subsets") or []))
            known_roots = infer_known_insert_roots_from_subsets(
                all_subs, set_name=set_clean, has_base_overlap=bool(base_cnums)
            )
    else:
        known_roots = infer_known_insert_roots_from_subsets(
            all_subs, set_name=set_clean, has_base_overlap=bool(base_cnums)
        )

    if norm_rows:
        known_roots = infer_known_insert_roots_from_subsets(
            all_subs, set_name=set_clean, has_base_overlap=bool(base_cnums)
        )
        if isinstance(cid_idx, dict) and cid_idx.get("known_insert_roots"):
            known_roots = set(known_roots) | set(cid_idx["known_insert_roots"])

    # Determine taxonomy of `current_subset` in card/set context
    sub_canon = canonical_subset_key(sub_clean, set_clean)
    matched_row = next(
        (
            r for r in card_rows
            if str(r.get("subset") or "").strip().lower() == sub_clean.lower()
            or canonical_subset_key(str(r.get("subset") or ""), set_clean) == sub_canon
        ),
        None,
    )
    if matched_row and matched_row.get("subset_family") and matched_row.get("subset_tier") is not None:
        sub_family = str(matched_row["subset_family"])
        sub_tier = int(matched_row["subset_tier"])
    elif isinstance(cid_idx, dict) and sub_clean in (cid_idx.get("subset_taxonomy") or {}):
        st_info = cid_idx["subset_taxonomy"][sub_clean]
        sub_family = str(st_info["subset_family"])
        sub_tier = int(st_info["subset_tier"])
    else:
        tax = classify_subset_taxonomy(
            sub_clean,
            set_name=set_clean,
            card_numbers=[cn_clean] if cn_clean else None,
            base_card_numbers=base_cnums,
            known_insert_roots=known_roots,
        )
        sub_family = str(tax["subset_family"])
        sub_tier = int(tax["subset_tier"])

    # Resolve insert-only card numbers when caller passes `subset='Base'` (e.g. #90AS-8)
    if (
        sub_clean.strip().lower() in ("base", "base set")
        and card_rows
        and matched_row is None
    ):
        has_main_base = False
        best_tier3 = None
        first_insert = None
        for r in card_rows:
            rt_raw = r.get("subset_tier")
            rf_raw = str(r.get("subset_family") or "").strip()
            if rt_raw is None or not rf_raw:
                r_tax = classify_subset_taxonomy(
                    r["subset"],
                    set_name=set_clean,
                    card_numbers=[r["card_number"]] if r.get("card_number") else None,
                    base_card_numbers=base_cnums,
                    known_insert_roots=known_roots,
                )
                rt_i = int(r_tax["subset_tier"])
                rf_raw = str(r_tax["subset_family"])
            else:
                rt_i = int(rt_raw)
            if rt_i in (0, 1, 2) or canonical_subset_key(r["subset"], set_clean) == "BASE":
                has_main_base = True
                break
            if rt_i == 3 and best_tier3 is None:
                best_tier3 = (rf_raw, rt_i)
            if first_insert is None:
                first_insert = (rf_raw, rt_i)
        chosen_insert_row = best_tier3 or first_insert
        if not has_main_base and chosen_insert_row is not None:
            sub_family, sub_tier = chosen_insert_row

    # Resolve target at Tier 0 (Base) or Tier 3 (Base Insert)
    if sub_family.strip().lower() == "base" or sub_tier in (0, 1, 2):
        target_name = "Base"
        for r in card_rows:
            rt = r.get("subset_tier")
            if rt is None:
                rt = int(classify_subset_taxonomy(r["subset"], set_name=set_clean, base_card_numbers=base_cnums, known_insert_roots=known_roots)["subset_tier"])
            if rt == 0:
                target_name = str(r["subset"] or "Base")
                break
        return {
            "quick_base_target": target_name,
            "quick_base_label": "Base",
            "subset_family": "Base",
            "subset_tier": sub_tier,
            "target_tier": 0,
        }

    # Insert family: resolve to Tier 3 Insert in same Subset_Family (NEVER main-set "Base")
    target_insert = sub_family
    fam_low = sub_family.strip().lower()
    for pool in (card_rows, norm_rows):
        found_tier3 = None
        for r in pool:
            rf = str(r.get("subset_family") or "").strip()
            rt = r.get("subset_tier")
            if not rf or rt is None:
                c_tax = classify_subset_taxonomy(
                    r["subset"],
                    set_name=set_clean,
                    card_numbers=[r["card_number"]] if r.get("card_number") else None,
                    base_card_numbers=base_cnums,
                    known_insert_roots=known_roots,
                )
                rf = str(c_tax["subset_family"])
                rt = int(c_tax["subset_tier"])
            if rt == 3 and rf.strip().lower() == fam_low:
                found_tier3 = str(r["subset"])
                break
        if found_tier3:
            target_insert = found_tier3
            break

    return {
        "quick_base_target": target_insert,
        "quick_base_label": "Base Insert",
        "subset_family": sub_family,
        "subset_tier": sub_tier,
        "target_tier": 3,
    }


def extract_card_detected_attributes(
    card: Mapping[str, Any],
    m_entry: Optional[Mapping[str, Any]] = None,
    *,
    checklist_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    cid_idx: Optional[dict[str, Any]] = None,
    set_name: str = "",
    card_number: str = "",
) -> dict[str, bool]:
    """
    Derives `{"auto": bool, "relic": bool, "sn": bool, "mini": bool, "sp_var": bool}` for a scanned
    card from OCR/vision signals intersected/augmented with card-number checklist metadata.
    """
    me = m_entry if isinstance(m_entry, Mapping) else {}
    eff_set = normalize_set_name(str(set_name or card.get("Set") or "").strip())
    eff_cn = str(card_number or card.get("Card_Number") or card.get("Card Number") or "").strip().lstrip("#")
    cn_norm = norm(eff_cn)
    chosen_sub = str(card.get("Subset_Parallel") or card.get("Subset") or "").strip()

    ocr_parts = [
        str(card.get("OCR_Signals") or ""),
        str(me.get("ocr_signals") or ""),
        str(card.get("ocr_text") or ""),
        str(me.get("front_ocr_text") or ""),
        str(me.get("back_ocr_text") or ""),
        str(card.get("Review_Reason") or ""),
    ]
    ocr_blob = " ".join(p for p in ocr_parts if p).strip()
    attr_str = str(card.get("Attributes") or "").strip()
    pr_str = format_print_run(card.get("Print_Run") or card.get("Print Run") or me.get("detected_serial_denom") or "")
    card_size = str(card.get("Card_Size") or me.get("card_size") or "").strip().lower()

    norm_rows = _normalize_subset_rows_input(checklist_rows, set_clean=eff_set)
    card_rows: list[dict[str, Any]] = []
    if norm_rows:
        card_rows = [r for r in norm_rows if not cn_norm or not r["cnum_norm"] or r["cnum_norm"] == cn_norm]
    elif isinstance(cid_idx, dict) and not cid_idx.get("empty") and cn_norm:
        card_rows = list((cid_idx.get("rows_by_cnum") or {}).get(cn_norm) or [])

    row_attrs: list[dict[str, bool]] = []
    chosen_row_attr: Optional[dict[str, bool]] = None
    chosen_canon = canonical_subset_key(chosen_sub, eff_set) if chosen_sub else ""
    for r in card_rows:
        ra = _compute_subset_attributes(
            r["subset"],
            set_name=eff_set,
            attributes=r.get("attributes", ""),
            print_run=r.get("print_run", ""),
        )
        row_attrs.append(ra)
        if chosen_canon and canonical_subset_key(r["subset"], eff_set) == chosen_canon:
            chosen_row_attr = ra

    all_rows_auto = bool(row_attrs) and all(a["auto"] for a in row_attrs)
    all_rows_relic = bool(row_attrs) and all(a["relic"] for a in row_attrs)
    all_rows_mini = bool(row_attrs) and all(a["mini"] for a in row_attrs)
    all_rows_sp_var = bool(row_attrs) and all(a["sp_var"] for a in row_attrs)

    sn_flag = bool(
        pr_str
        or _SN_SERIAL_CUE_RE.search(f"{ocr_blob} {attr_str}")
        or (chosen_row_attr and chosen_row_attr["sn"])
    )
    auto_flag = bool(
        _AUTO_ATTR_RE.search(attr_str)
        or _AUTO_SUBSET_RE.search(ocr_blob)
        or (chosen_row_attr and chosen_row_attr["auto"])
        or all_rows_auto
    )
    relic_flag = bool(
        _RELIC_ATTR_RE.search(attr_str)
        or _RELIC_SUBSET_RE.search(ocr_blob)
        or (chosen_row_attr and chosen_row_attr["relic"])
        or all_rows_relic
    )
    mini_flag = bool(
        card_size == "mini"
        or _MINI_CUE_RE.search(f"{attr_str} {ocr_blob}")
        or (chosen_row_attr and chosen_row_attr["mini"])
        or all_rows_mini
    )
    sp_var_flag = bool(
        _SP_VAR_CUE_RE.search(f"{attr_str} {ocr_blob}")
        or (chosen_row_attr and chosen_row_attr["sp_var"])
        or all_rows_sp_var
    )

    return {
        "auto": auto_flag,
        "relic": relic_flag,
        "sn": sn_flag,
        "mini": mini_flag,
        "sp_var": sp_var_flag,
    }


def build_guided_subset_options(
    set_name: str,
    card_number: str = "",
    *,
    current_subset: str = "Base",
    subset_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    cid_idx: Optional[dict[str, Any]] = None,
    checklist_df: Any = None,
    extra_subsets: Optional[Sequence[str]] = None,
    pack_odds_data: Optional[Mapping[str, Any]] = None,
    pack_odds_path: Optional[Path | str] = None,
    checklist_path: Optional[Path | str] = None,
    set_checklists_dir: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    """
    Builds enriched, common-to-rare sorted Guided Review `subset_options` for `(Set, Card_Number)`.

    Sort order (strict):
      1. `matches_card_number` DESC
      2. `subset_tier` ASC (`0` Base -> `1` Parallel -> `2` Parallel 1 -> `3` Insert -> `4` Insert 1)
      3. `rarity_rank` ASC (`1` = most common; from `Core.pack_odds_engine.get_subset_rarity_info` /
         `Set_Pack_Odds.json`, with deterministic fallback `Subset_Tier ASC -> Serial Print Run DESC -> Alphabetical`)
      4. `subset_name.casefold()` ASC
    """
    set_clean = normalize_set_name(str(set_name or "").strip())
    cn_clean = str(card_number or "").strip().lstrip("#")
    cn_norm = norm(cn_clean)
    cn_base = base_card_number_key(cn_clean)

    norm_rows = _normalize_subset_rows_input(subset_rows, checklist_df=checklist_df, set_clean=set_clean)
    if not norm_rows and cid_idx is None and set_clean and set_clean != "Unknown Set":
        try:
            from Core.catalog_db import query_checklist_rows_for_card_catalog, query_set_subsets_catalog

            sq_card_rows = query_checklist_rows_for_card_catalog(
                set_clean, card_number=cn_clean, set_checklists_dir=set_checklists_dir, blocking=False
            ) if cn_clean else []
            sq_set_subs = query_set_subsets_catalog(set_clean, set_checklists_dir=set_checklists_dir, blocking=False)
            combined_sq: list[dict[str, Any]] = []
            if sq_card_rows:
                combined_sq.extend(sq_card_rows)
            if sq_set_subs:
                for ss in sq_set_subs:
                    combined_sq.append({
                        "subset": ss["subset"],
                        "card_number": "",
                        "print_run": ss.get("print_run") or "",
                        "attributes": ss.get("attributes") or "",
                        "subset_family": ss.get("subset_family") or "",
                        "subset_tier": ss.get("subset_tier") or "",
                        "is_auto": bool(ss.get("is_auto")),
                        "auto_type": ss.get("auto_type") or "",
                        "is_relic": bool(ss.get("is_relic")),
                        "relic_type": ss.get("relic_type") or "",
                        "is_rookie": bool(ss.get("is_rookie")),
                    })
            if combined_sq:
                norm_rows = _normalize_subset_rows_input(combined_sq, checklist_df=None, set_clean=set_clean)
        except Exception:
            pass
    if not norm_rows and cid_idx is None and set_clean and set_clean != "Unknown Set":
        cid_idx = get_set_checklist_cid_index(
            set_clean, checklist_path=checklist_path, set_checklists_dir=set_checklists_dir
        )

    base_cnums: set[str] = set()
    card_match_meta: dict[str, dict[str, Any]] = {}
    set_sub_meta: dict[str, dict[str, Any]] = {}
    all_subs_order: list[str] = []
    seen_low: set[str] = set()

    def _add_sub(nm: str) -> None:
        s = str(nm or "").strip()
        if not s:
            return
        kl = s.lower()
        if kl not in seen_low:
            seen_low.add(kl)
            all_subs_order.append(s)

    if norm_rows:
        for r in norm_rows:
            s_nm = r["subset"]
            _add_sub(s_nm)
            if r["cnum_norm"] and (canonical_subset_key(s_nm, set_clean) == "BASE" or r.get("subset_tier") == 0):
                base_cnums.add(r["cnum_norm"])
            if s_nm not in set_sub_meta:
                set_sub_meta[s_nm] = dict(r)
            if cn_norm and (r["cnum_norm"] == cn_norm or (cn_base and base_card_number_key(r["cnum_norm"]) == cn_base)):
                card_match_meta[s_nm] = dict(r)
    elif isinstance(cid_idx, dict) and not cid_idx.get("empty"):
        base_cnums = set(cid_idx.get("base_cnums") or set())
        for s_nm in (cid_idx.get("subsets") or []):
            _add_sub(s_nm)
        for s_nm, t_info in (cid_idx.get("subset_taxonomy") or {}).items():
            set_sub_meta[s_nm] = {"subset": s_nm, **t_info}
        if cn_norm:
            matched_cid_rows = list((cid_idx.get("rows_by_cnum") or {}).get(cn_norm) or [])
            if cn_base:
                seen_cr_ids = {id(x) for x in matched_cid_rows}
                for r_b in (cid_idx.get("rows_by_base_cnum") or {}).get(cn_base) or []:
                    if id(r_b) not in seen_cr_ids:
                        seen_cr_ids.add(id(r_b))
                        matched_cid_rows.append(r_b)
            for r in matched_cid_rows:
                s_nm = str(r.get("subset") or "").strip()
                if s_nm:
                    _add_sub(s_nm)
                    card_match_meta[s_nm] = dict(r)

    for s_ex in (extra_subsets or ()):
        _add_sub(s_ex)
    if current_subset and str(current_subset).strip() not in ("", "Unknown"):
        _add_sub(current_subset)
    if not all_subs_order:
        _add_sub("Base")

    known_roots = infer_known_insert_roots_from_subsets(
        all_subs_order, set_name=set_clean, has_base_overlap=bool(base_cnums)
    )
    if isinstance(cid_idx, dict) and cid_idx.get("known_insert_roots"):
        known_roots = set(known_roots) | set(cid_idx["known_insert_roots"])

    # Build preliminary records with taxonomy, attributes, and pack odds
    prelim: list[dict[str, Any]] = []
    for sub_nm in all_subs_order:
        cm = card_match_meta.get(sub_nm)
        sm = set_sub_meta.get(sub_nm)
        if cm is None and cn_norm:
            sub_ck = canonical_subset_key(sub_nm, set_clean)
            cm = next(
                (v for k, v in card_match_meta.items() if canonical_subset_key(k, set_clean) == sub_ck),
                None,
            )
        matches_cnum = cm is not None
        ref_meta = cm or sm or {}
        pr_str = str(ref_meta.get("print_run") or "")
        attr_str = str(ref_meta.get("attributes") or "")

        fam = str(ref_meta.get("subset_family") or "").strip()
        tier_raw = ref_meta.get("subset_tier")
        if fam and tier_raw is not None and str(tier_raw).strip() in {"0", "1", "2", "3", "4"}:
            tier = int(str(tier_raw).strip())
        else:
            c_nums_arg = [cn_clean] if (matches_cnum and cn_clean) else None
            tax = classify_subset_taxonomy(
                sub_nm,
                set_name=set_clean,
                print_run=pr_str,
                card_numbers=c_nums_arg,
                base_card_numbers=base_cnums,
                known_insert_roots=known_roots,
            )
            fam = str(tax["subset_family"])
            tier = int(tax["subset_tier"])

        _, po_info = get_subset_pack_odds_info(
            set_clean,
            sub_nm,
            pack_odds_data=pack_odds_data,
            pack_odds_path=pack_odds_path,
        )
        est_pr = po_info.get("est_print_run") if po_info else None
        if est_pr is None:
            est_pr = _extract_print_run_int_from_text(pr_str, sub_nm)
        explicit_rank = po_info.get("rarity_rank") if po_info else None

        attrs_dict = _compute_subset_attributes(
            sub_nm,
            set_name=set_clean,
            attributes=attr_str,
            print_run=pr_str,
            est_print_run=est_pr,
        )
        pr_fmt = format_print_run(pr_str)
        is_auto_b = bool(ref_meta.get("is_auto")) if "is_auto" in ref_meta else bool(attrs_dict.get("auto"))
        auto_type_s = str(ref_meta.get("auto_type") or ("Autograph" if is_auto_b else ""))
        is_relic_b = bool(ref_meta.get("is_relic")) if "is_relic" in ref_meta else bool(attrs_dict.get("relic"))
        relic_type_s = str(ref_meta.get("relic_type") or ("Relic" if is_relic_b else ""))
        is_rookie_b = bool(ref_meta.get("is_rookie")) if "is_rookie" in ref_meta else bool(attrs_dict.get("rc"))
        # Build canonical attribute summary string cleanly without clobbering dict `attributes` (backward-compat for tests)
        attr_text_s = attr_str
        if not attr_text_s:
            toks_s: list[str] = []
            if is_rookie_b:
                toks_s.append("RC")
            if is_auto_b:
                toks_s.append("AU")
            if is_relic_b:
                toks_s.append("MEM")
            if pr_fmt:
                toks_s.append("SN")
            attr_text_s = ", ".join(toks_s)
        prelim.append(
            {
                "name": sub_nm,
                "subset": sub_nm,
                "subset_name": sub_nm,
                "subset_family": fam,
                "subset_tier": tier,
                "_explicit_rarity_rank": int(explicit_rank) if explicit_rank is not None else None,
                "est_print_run": int(est_pr) if est_pr is not None else None,
                "matches_card_number": bool(matches_cnum),
                "card_number": str(ref_meta.get("card_number") or (cn_clean if matches_cnum else "")),
                "print_run": pr_fmt,
                "printRun": pr_fmt,
                "attributes": attrs_dict,
                "attribute_flags": attrs_dict,
                "attributes_text": attr_text_s,
                "is_auto": is_auto_b,
                "auto_type": auto_type_s,
                "is_relic": is_relic_b,
                "relic_type": relic_type_s,
                "is_rookie": is_rookie_b,
            }
        )

    # Deterministic fallback rank: Subset_Tier ASC -> Serial Print Run DESC -> Alphabetical
    fallback_order = sorted(
        range(len(prelim)),
        key=lambda i: (
            int(prelim[i]["subset_tier"]),
            -(int(prelim[i]["est_print_run"]) if prelim[i]["est_print_run"] is not None else 10**9),
            str(prelim[i]["subset_name"]).casefold(),
        ),
    )
    fallback_ranks = {idx: rank for rank, idx in enumerate(fallback_order, start=1)}
    max_exp = max((p["_explicit_rarity_rank"] for p in prelim if p["_explicit_rarity_rank"] is not None), default=0)

    options: list[dict[str, Any]] = []
    for idx, item in enumerate(prelim):
        exp_r = item.pop("_explicit_rarity_rank")
        if exp_r is not None:
            item["rarity_rank"] = int(exp_r)
        elif max_exp > 0:
            item["rarity_rank"] = int(max_exp + fallback_ranks[idx])
        else:
            item["rarity_rank"] = int(fallback_ranks[idx])
        options.append(item)

    options.sort(
        key=lambda opt: (
            0 if opt["matches_card_number"] else 1,
            int(opt["subset_tier"]),
            int(opt["rarity_rank"]),
            str(opt["subset_name"]).casefold(),
        )
    )
    return options


def enrich_batch_cards_for_guided_review(
    b_dir: Path,
    b_name: str,
    cards: list[dict[str, Any]],
    items_meta: Optional[dict[str, dict[str, Any]]] = None,
    *,
    reference_templates_dir: Optional[Path | str] = None,
    checklist_path: Optional[Path | str] = None,
    set_checklists_dir: Optional[Path | str] = None,
    pack_odds_path: Optional[Path | str] = None,
    include_subset_options: bool = True,
    allow_master_csv_scan: bool = True,
) -> list[dict[str, Any]]:
    """
    Pre-resolves `tcdb_front_url`, `tcdb_back_url`, `scan_front_url`, `scan_back_url`, and
    `?v=<mtime_ns>` across all `cards` in `b_dir` in `<3ms` using flat `os.scandir` mtime maps
    and the mtime-cached Set Library index (ZERO `rglob`, ZERO per-card `Path.stat()` storm).
    """
    if not cards:
        return cards
    from Core.scope_filters import subset_matches_truncated_prefix

    meta_map = items_meta if isinstance(items_meta, dict) else {}
    batch_mtimes: dict[str, int] = {}
    prev_mtimes: dict[str, int] = {}

    if b_dir.is_dir():
        try:
            with os.scandir(b_dir) as it_b:
                for ent in it_b:
                    if ent.is_file():
                        try:
                            batch_mtimes[ent.name] = int(ent.stat().st_mtime_ns)
                        except OSError:
                            pass
        except OSError:
            pass
        prev_dir = b_dir / "_previews"
        if prev_dir.is_dir():
            try:
                with os.scandir(prev_dir) as it_p:
                    for ent in it_p:
                        if ent.is_file():
                            try:
                                prev_mtimes[ent.name] = int(ent.stat().st_mtime_ns)
                            except OSError:
                                pass
            except OSError:
                pass

    base_tmpl_dir = _resolve_live_reference_templates_dir(reference_templates_dir)
    has_tmpl_root = base_tmpl_dir.is_dir()
    grouped_by_set: dict[str, Optional[dict[str, Any]]] = {}
    cid_idx_by_set: dict[str, dict[str, Any]] = {}
    b_enc = _url_quote(str(b_name or b_dir.name), safe="")
    batch_mtimes_low = {k.lower(): v for k, v in batch_mtimes.items()} if os.name == "nt" else {}

    for card in cards:
        sku_s = str(card.get("SKU") or "").strip()
        m_e = meta_map.get(sku_s) if sku_s else None
        _normalize_card_stack_fields_inplace(card, m_e)
        is_swapped = bool(
            card.get("is_fb_swapped")
            if card.get("is_fb_swapped") is not None
            else (m_e or {}).get("is_fb_swapped", False)
        )
        f_file = str(card.get("Front_File") or "").strip()
        b_file = str(card.get("Back_File") or "").strip()
        c_file = str(card.get("Corners_File") or "").strip()

        def _resolve_side_mtime_and_url(side_ch: str, file_nm: str) -> tuple[int, str]:
            eff_p_side = ("B" if side_ch == "F" else "F") if is_swapped else side_ch
            p_key = "preview_b_path" if side_ch == "B" else "preview_f_path"
            p_rel = str((m_e or {}).get(p_key) or "").strip().replace("\\", "/").lstrip("/")
            p_mt = 0
            if p_rel.startswith("_previews/"):
                p_mt = prev_mtimes.get(p_rel[len("_previews/"):], 0)
            elif p_rel:
                p_mt = batch_mtimes.get(p_rel, 0)
            if not p_mt and sku_s:
                for ext_c in (".webp", ".jpg", ".jpeg", ".png"):
                    cand_nm = f"{sku_s}_{eff_p_side}{ext_c}"
                    if cand_nm in prev_mtimes:
                        p_mt = prev_mtimes[cand_nm]
                        break
            if not p_mt and file_nm:
                st = Path(file_nm).stem
                p_mt = prev_mtimes.get(f"{st}_preview.webp", 0) or batch_mtimes.get(f"{st}_preview.webp", 0)
            full_mt = batch_mtimes.get(file_nm, 0) or (batch_mtimes_low.get(file_nm.lower(), 0) if os.name == "nt" else 0) if file_nm else 0
            comb_mt = max(p_mt, full_mt)
            v_qs = f"?v={comb_mt}" if comb_mt > 0 else ""
            if file_nm:
                url_s = f"/static/batches/{b_enc}/{_url_quote(file_nm, safe='')}{v_qs}"
            elif sku_s and (p_mt > 0 or bool((m_e or {}).get("raw_back_path" if side_ch == "B" else "raw_front_path"))):
                amp_v = f"&v={comb_mt}" if comb_mt > 0 else ""
                url_s = f"/api/batches/card-image?batch={b_enc}&sku={_url_quote(sku_s, safe='')}&side={side_ch}{amp_v}"
            else:
                url_s = ""
            return comb_mt, url_s

        f_mt, scan_f_url = _resolve_side_mtime_and_url("F", f_file)
        b_mt, scan_b_url = _resolve_side_mtime_and_url("B", b_file)
        c_mt = (batch_mtimes.get(c_file, 0) or (batch_mtimes_low.get(c_file.lower(), 0) if os.name == "nt" else 0)) if c_file else 0
        eff_c_file = c_file if c_mt > 0 else ""
        if not eff_c_file and m_e and m_e.get("raw_corners_path"):
            rc_name = Path(str(m_e["raw_corners_path"])).name
            rc_mt = batch_mtimes.get(rc_name, 0) or (batch_mtimes_low.get(rc_name.lower(), 0) if os.name == "nt" else 0)
            if rc_mt > 0:
                eff_c_file = rc_name
                c_mt = rc_mt
        if not eff_c_file and sku_s:
            sku_c_tag = f"_[{sku_s}]_c.jpg"
            for cand_fn, cand_mt in batch_mtimes.items():
                if cand_mt > 0 and cand_fn.lower().endswith(sku_c_tag.lower()):
                    eff_c_file = cand_fn
                    c_mt = cand_mt
                    break
        c_v_qs = f"?v={c_mt}" if c_mt > 0 else ""
        corners_url = f"/static/batches/{b_enc}/{_url_quote(eff_c_file, safe='')}{c_v_qs}" if (eff_c_file and c_mt > 0) else ""

        card["front_mtime_ns"] = f_mt
        card["back_mtime_ns"] = b_mt
        card["corners_mtime_ns"] = c_mt
        card["scan_front_url"] = scan_f_url
        card["scan_back_url"] = scan_b_url
        card["corners_url"] = corners_url
        card["has_corners_file"] = bool(corners_url)

        # Pre-resolve TCDB Front / Back URLs using strict `TCDB<CID>`-first resolution
        tcdb_f_url = ""
        tcdb_b_url = ""
        tcdb_exact = False
        tcdb_match_type = "none"
        tcdb_sample_label = ""
        tcdb_base_f_url = ""
        tcdb_base_b_url = ""
        tcdb_cid_tag = ""
        set_clean = normalize_set_name(str(card.get("Set") or "").strip())
        sub_val = str(card.get("Subset_Parallel") or card.get("Subset") or "Base").strip() or "Base"
        cn_str = str(card.get("Card_Number") or card.get("Card Number") or "").strip().lstrip("#")

        cid_idx_s: Optional[dict[str, Any]] = None
        if set_clean and set_clean != "Unknown Set":
            if set_clean not in cid_idx_by_set:
                cid_idx_by_set[set_clean] = get_set_checklist_cid_index(
                    set_clean,
                    checklist_path=checklist_path,
                    set_checklists_dir=set_checklists_dir,
                    allow_master_csv_scan=allow_master_csv_scan,
                )
            cid_idx_s = cid_idx_by_set[set_clean]

        if has_tmpl_root and set_clean and set_clean != "Unknown Set":
            if set_clean not in grouped_by_set:
                s_dir = _resolve_set_library_subdir_cached(base_tmpl_dir, set_clean)
                grouped_by_set[set_clean] = (
                    _get_grouped_set_library_index_cached(base_tmpl_dir, s_dir)
                    if (s_dir is not None and s_dir.is_dir())
                    else None
                )
            grp = grouped_by_set.get(set_clean)
            if grp is not None:
                if cid_idx_s is None:
                    if set_clean not in cid_idx_by_set:
                        cid_idx_by_set[set_clean] = get_set_checklist_cid_index(
                            set_clean,
                            checklist_path=checklist_path,
                            set_checklists_dir=set_checklists_dir,
                            allow_master_csv_scan=allow_master_csv_scan,
                        )
                    cid_idx_s = cid_idx_by_set[set_clean]
                ref_res = _resolve_card_parallel_strict(
                    set_clean,
                    sub_val,
                    cn_str,
                    grp,
                    cid_idx_s,
                    explicit_cid=str(card.get("TCDB_CID") or ""),
                )
                tcdb_f_url = str(ref_res.get("front_url") or "")
                tcdb_b_url = str(ref_res.get("back_url") or "")
                tcdb_exact = bool(ref_res.get("exact_card_match"))
                tcdb_match_type = str(ref_res.get("match_type") or "none")
                tcdb_sample_label = str(ref_res.get("sample_label") or "")
                tcdb_base_f_url = str(ref_res.get("base_front_url") or "")
                tcdb_base_b_url = str(ref_res.get("base_back_url") or "")
                tcdb_cid_tag = str(ref_res.get("cid_tag") or "")

                # Only fall back to manifest `Matched_Template_Front`/`Back` when NO checklist exists
                # AND the referenced file's own `[Subset]`/`[TCDB<CID>]` genuinely matches `sub_val`.
                if tcdb_match_type == "none" and cid_idx_s.get("empty"):
                    sub_canon = canonical_subset_key(sub_val, set_clean)
                    by_rel = grp.get("by_rel") or {}
                    mt_f_rel = str(card.get("Matched_Template_Front") or "").strip().replace("\\", "/").lstrip("/")
                    if mt_f_rel and mt_f_rel in by_rel:
                        if _non_cid_filename_subset_matches(by_rel[mt_f_rel], sub_val, sub_canon, set_clean, cid_idx_s):
                            tcdb_f_url = _to_static_template_url(mt_f_rel)
                            tcdb_exact = True
                            tcdb_match_type = "exact_filename"
                    mt_b_rel = str(card.get("Matched_Template_Back") or "").strip().replace("\\", "/").lstrip("/")
                    if mt_b_rel and mt_b_rel in by_rel:
                        if _non_cid_filename_subset_matches(by_rel[mt_b_rel], sub_val, sub_canon, set_clean, cid_idx_s):
                            tcdb_b_url = _to_static_template_url(mt_b_rel)

        card["tcdb_front_url"] = tcdb_f_url
        card["tcdb_back_url"] = tcdb_b_url
        card["tcdb_exact_match"] = tcdb_exact
        card["tcdb_match_type"] = tcdb_match_type
        card["tcdb_sample_label"] = tcdb_sample_label
        card["tcdb_base_front_url"] = tcdb_base_f_url
        card["tcdb_base_back_url"] = tcdb_base_b_url
        card["tcdb_cid_tag"] = tcdb_cid_tag

        # v0.29.0-beta.11: Context-aware Quick Base, Common-to-Rare subset_options & detected_attributes
        valid_subs_raw = str(card.get("Valid_Checklist_Subsets") or "")
        extra_subs_list = [s.strip() for s in valid_subs_raw.split("|") if s.strip()]
        qb_info = resolve_quick_base(
            set_clean,
            cn_str,
            sub_val,
            cid_idx=cid_idx_s,
            checklist_path=checklist_path,
            set_checklists_dir=set_checklists_dir,
        )
        card["quick_base_target"] = qb_info["quick_base_target"]
        card["quick_base_label"] = qb_info["quick_base_label"]
        card["subset_family"] = qb_info["subset_family"]
        card["subset_tier"] = qb_info["subset_tier"]
        card["Subset_Family"] = str(card.get("Subset_Family") or qb_info["subset_family"])
        if str(card.get("Subset_Tier") or "").strip() not in {"0", "1", "2", "3", "4"}:
            card["Subset_Tier"] = str(qb_info["subset_tier"])
        if include_subset_options:
            card["subset_options"] = build_guided_subset_options(
                set_clean,
                cn_str,
                current_subset=sub_val,
                cid_idx=cid_idx_s,
                extra_subsets=extra_subs_list,
                pack_odds_path=pack_odds_path,
                checklist_path=checklist_path,
                set_checklists_dir=set_checklists_dir,
            )
        card["detected_attributes"] = extract_card_detected_attributes(
            card,
            m_e,
            cid_idx=cid_idx_s,
            set_name=set_clean,
            card_number=cn_str,
        )

    return cards


# ------------------------------------------------------------------------------
# Instant `<15ms` Deep-Dive Save + Per-SKU Background Geometry Regrade Engine
# ------------------------------------------------------------------------------
_INV_FAST_MEM_LOCK = threading.Lock()
_INV_FAST_MEM_CACHE: dict[str, tuple[int, int, list[str], list[dict[str, str]], dict[str, int]]] = {}

_DIAG_FAST_MEM_LOCK = threading.Lock()
_DIAG_FAST_MEM_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}

_DEEP_DIVE_TASKS_GUARD = threading.Lock()
_DEEP_DIVE_SKU_LOCKS: dict[str, threading.RLock] = {}
_DEEP_DIVE_SKU_GEN: dict[str, int] = {}
_ACTIVE_DEEP_DIVE_THREADS: set[threading.Thread] = set()
_DEEP_DIVE_IDLE_COND = threading.Condition(_DEEP_DIVE_TASKS_GUARD)


def _get_deep_dive_sku_lock(lock_key: str) -> threading.RLock:
    with _DEEP_DIVE_TASKS_GUARD:
        lk = _DEEP_DIVE_SKU_LOCKS.get(lock_key)
        if lk is None:
            lk = threading.RLock()
            _DEEP_DIVE_SKU_LOCKS[lock_key] = lk
        return lk


def _bump_deep_dive_sku_gen(lock_key: str) -> int:
    with _DEEP_DIVE_TASKS_GUARD:
        nxt = int(_DEEP_DIVE_SKU_GEN.get(lock_key, 0)) + 1
        _DEEP_DIVE_SKU_GEN[lock_key] = nxt
        return nxt


def _get_deep_dive_sku_gen(lock_key: str) -> int:
    with _DEEP_DIVE_TASKS_GUARD:
        return int(_DEEP_DIVE_SKU_GEN.get(lock_key, 0))


def _persist_inventory_row_sqlite_atomic(
    row_d: dict[str, Any],
    fieldnames: Optional[Sequence[str]] = None,
    *,
    inv_path: Optional[Path] = None,
) -> None:
    """Atomically upserts a single inventory SKU row directly into `inventory.sqlite3`,
    schedules a coalesced CSV mirror flush, and patches hub RAM caches in-place.
    """
    import sys as _sys
    from Core.inventory_db import schedule_inventory_csv_mirror_flush, upsert_inventory_rows

    clean_row = {k: ("" if v is None else str(v)) for k, v in row_d.items() if k != "_updated_at"}
    sku_s = str(clean_row.get("SKU") or "").strip()
    cols = [c for c in (fieldnames or list(clean_row.keys())) if c != "_updated_at"]
    upsert_inventory_rows([clean_row], columns=cols, mark_dirty=True)
    schedule_inventory_csv_mirror_flush(inv_path=inv_path or _resolve_live_inventory_csv_path())
    if sku_s:
        hub_mod = _sys.modules.get("launch_tabulas_hub")
        patch_fn = getattr(hub_mod, "_patch_inventory_mem_caches_in_place", None) if hub_mod is not None else None
        if callable(patch_fn):
            try:
                patch_fn({sku_s: clean_row})
            except Exception:
                pass


def _rotate_norm_box_cw(rect_xywh: Sequence[float], delta_deg: int) -> list[float]:
    d = int(round(float(delta_deg))) % 360
    x, y, w, h = [float(v) for v in rect_xywh]
    if d == 90:
        nx, ny, nw, nh = 1.0 - (y + h), x, h, w
    elif d == 180:
        nx, ny, nw, nh = 1.0 - (x + w), 1.0 - (y + h), w, h
    elif d == 270:
        nx, ny, nw, nh = y, 1.0 - (x + w), h, w
    else:
        nx, ny, nw, nh = x, y, w, h
    nx = float(max(0.0, min(0.96, nx)))
    ny = float(max(0.0, min(0.96, ny)))
    nw = float(max(0.02, min(1.0 - nx, nw)))
    nh = float(max(0.02, min(1.0 - ny, nh)))
    return [round(nx, 4), round(ny, 4), round(nw, 4), round(nh, 4)]


def _rotate_norm_corners_cw(corners: dict[str, list[float]], delta_deg: int) -> dict[str, list[float]]:
    d = int(round(float(delta_deg))) % 360
    if d not in (90, 180, 270):
        return {k: [round(float(v[0]), 4), round(float(v[1]), 4)] for k, v in corners.items()}

    def _rot_pt(pt: Sequence[float]) -> list[float]:
        px, py = float(pt[0]), float(pt[1])
        if d == 90:
            rx, ry = 1.0 - py, px
        elif d == 180:
            rx, ry = 1.0 - px, 1.0 - py
        else:
            rx, ry = py, 1.0 - px
        return [round(max(0.0, min(1.0, rx)), 4), round(max(0.0, min(1.0, ry)), 4)]

    if d == 90:
        return {
            "tl": _rot_pt(corners["bl"]),
            "tr": _rot_pt(corners["tl"]),
            "bl": _rot_pt(corners["br"]),
            "br": _rot_pt(corners["tr"]),
        }
    if d == 180:
        return {
            "tl": _rot_pt(corners["br"]),
            "tr": _rot_pt(corners["bl"]),
            "bl": _rot_pt(corners["tr"]),
            "br": _rot_pt(corners["tl"]),
        }
    return {
        "tl": _rot_pt(corners["tr"]),
        "tr": _rot_pt(corners["br"]),
        "bl": _rot_pt(corners["tl"]),
        "br": _rot_pt(corners["bl"]),
    }


def wait_for_async_deep_dive_tasks(timeout: float = 5.0) -> bool:
    """Blocks up to `timeout` seconds until all background Deep-Dive geometry/regrade threads finish."""
    deadline = time.monotonic() + max(0.05, float(timeout))
    with _DEEP_DIVE_IDLE_COND:
        while True:
            alive = {t for t in _ACTIVE_DEEP_DIVE_THREADS if t.is_alive()}
            _ACTIVE_DEEP_DIVE_THREADS.intersection_update(alive)
            if not _ACTIVE_DEEP_DIVE_THREADS:
                return True
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            _DEEP_DIVE_IDLE_COND.wait(timeout=min(0.1, rem))


def _resolve_live_inventory_csv_path() -> Path:
    import sys as _sys
    import Core.config as _cfg_iv

    init_base = Path(getattr(_cfg_iv, "_INITIAL_BASE_DIR", _cfg_iv.BASE_DIR))
    orig_inv = init_base / "Data" / "Inventory_Management" / "Inventory.csv"
    cfg_inv = Path(getattr(_cfg_iv, "INVENTORY_FILE", orig_inv))
    if cfg_inv != orig_inv:
        return cfg_inv
    for mod_nm in ("Core.database", "launch_tabulas_hub"):
        m = _sys.modules.get(mod_nm)
        cand = getattr(m, "INVENTORY_FILE", None) if m is not None else None
        if cand is not None and Path(cand) != orig_inv:
            return Path(cand)
    live_base = _cfg_iv.get_live_base_dir()
    if live_base != init_base:
        return live_base / "Data" / "Inventory_Management" / "Inventory.csv"
    return cfg_inv


def _resolve_live_reviewed_cards_dir() -> Path:
    import sys as _sys
    import Core.config as _cfg_rc

    init_sl = Path(getattr(_cfg_rc, "_INITIAL_SET_LIBRARY_ROOT", _cfg_rc.SET_LIBRARY_ROOT))
    orig_rev = init_sl / "_My_Collection"
    cfg_rev = Path(getattr(_cfg_rc, "REVIEWED_CARDS_DIR", orig_rev))
    if cfg_rev != orig_rev:
        return cfg_rev
    for mod_nm in ("Core.database", "launch_tabulas_hub"):
        m = _sys.modules.get(mod_nm)
        cand = getattr(m, "REVIEWED_CARDS_DIR", None) if m is not None else None
        if cand is not None and Path(cand) != orig_rev:
            return Path(cand)
    live_sl = _cfg_rc.get_live_set_library_root()
    if live_sl != init_sl:
        return live_sl / "_My_Collection"
    return cfg_rev


def _resolve_live_batches_root_dir() -> Path:
    import sys as _sys
    import Core.config as _cfg_bd

    init_sl = Path(getattr(_cfg_bd, "_INITIAL_SET_LIBRARY_ROOT", _cfg_bd.SET_LIBRARY_ROOT))
    orig_b = init_sl / "Unprocessed_Cards" / "Batches"
    cfg_b = Path(getattr(_cfg_bd, "BATCHES_DIR", orig_b))
    if cfg_b != orig_b:
        return cfg_b
    for mod_nm in ("launch_tabulas_hub", "Core.vision_grader"):
        m = _sys.modules.get(mod_nm)
        cand = getattr(m, "BATCHES_DIR", None) if m is not None else None
        if cand is not None and Path(cand) != orig_b:
            return Path(cand)
    live_sl = _cfg_bd.get_live_set_library_root()
    if live_sl != init_sl:
        return live_sl / "Unprocessed_Cards" / "Batches"
    return cfg_b


def _resolve_live_diagnostics_dir() -> Path:
    import sys as _sys
    import Core.config as _cfg_dd

    init_base = Path(getattr(_cfg_dd, "_INITIAL_BASE_DIR", _cfg_dd.BASE_DIR))
    orig_diag = init_base / "Cache" / "Grading_Diagnostics"
    vg_mod = _sys.modules.get("Core.vision_grader")
    if vg_mod is not None:
        vg_d = getattr(vg_mod, "CACHE_GRADING_DIAGNOSTICS_DIR", None)
        if vg_d is not None and Path(vg_d) != orig_diag:
            return Path(vg_d)
    live_base = _cfg_dd.get_live_base_dir()
    return live_base / "Cache" / "Grading_Diagnostics"


def _compute_live_diagnostics_path(
    sku: str,
    target_type: str = "inventory",
    batch_name: str = "",
    front_file: str = "",
) -> Path:
    diag_dir = _resolve_live_diagnostics_dir()
    if not diag_dir.is_dir():
        diag_dir.mkdir(parents=True, exist_ok=True)
    sku_clean = sanitize_filename_part(str(sku or "").strip())
    if str(target_type).lower() == "batch":
        b_clean = sanitize_filename_part(str(batch_name or "batch").strip())
        stem_clean = sanitize_filename_part(Path(str(front_file or "")).stem) if front_file else ""
        key_part = sku_clean or stem_clean or "card"
        if not sku_clean or stem_clean:
            fname = f"batch_{b_clean}_{stem_clean or key_part}.json"
        else:
            fname = f"batch_{b_clean}_{key_part}.json"
        return diag_dir / fname
    return diag_dir / f"{sku_clean or 'unknown_sku'}.json"


def _read_inventory_csv_fast(inv_path: Path) -> tuple[list[str], list[dict[str, str]], dict[str, int]]:
    key = os.path.normcase(os.path.abspath(str(inv_path)))
    try:
        st = inv_path.stat()
    except OSError:
        return [], [], {}
    with _INV_FAST_MEM_LOCK:
        cached = _INV_FAST_MEM_CACHE.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return list(cached[2]), [dict(r) for r in cached[3]], dict(cached[4])

    with open(inv_path, "r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        fieldnames = list(reader.fieldnames or [])
        rows = [{k: ("" if v is None else str(v)) for k, v in r.items() if k is not None} for r in reader]
    idx_map = {str(r.get("SKU") or "").strip(): i for i, r in enumerate(rows) if str(r.get("SKU") or "").strip()}
    with _INV_FAST_MEM_LOCK:
        if len(_INV_FAST_MEM_CACHE) > 16:
            _INV_FAST_MEM_CACHE.clear()
        _INV_FAST_MEM_CACHE[key] = (
            int(st.st_mtime_ns),
            int(st.st_size),
            list(fieldnames),
            [dict(r) for r in rows],
            dict(idx_map),
        )
    return fieldnames, rows, idx_map


def _write_inventory_csv_fast(
    inv_path: Path,
    fieldnames: list[str],
    rows: list[dict[str, Any]],
    idx_map: dict[str, int],
) -> None:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    data = buf.getvalue().encode("utf-8-sig")
    _fast_locked_write_bytes(inv_path, data)
    try:
        st = inv_path.stat()
        key = os.path.normcase(os.path.abspath(str(inv_path)))
        with _INV_FAST_MEM_LOCK:
            _INV_FAST_MEM_CACHE[key] = (
                int(st.st_mtime_ns),
                int(st.st_size),
                list(fieldnames),
                [{k: ("" if v is None else str(v)) for k, v in r.items() if k in fieldnames} for r in rows],
                dict(idx_map),
            )
    except OSError:
        pass


def _load_diag_fast(diag_path: Path) -> Optional[dict[str, Any]]:
    key = os.path.normcase(os.path.abspath(str(diag_path)))
    try:
        st = diag_path.stat()
    except OSError:
        return None
    with _DIAG_FAST_MEM_LOCK:
        cached = _DIAG_FAST_MEM_CACHE.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return json.loads(json.dumps(cached[2]))
    try:
        raw = json.loads(diag_path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            with _DIAG_FAST_MEM_LOCK:
                if len(_DIAG_FAST_MEM_CACHE) > 256:
                    _DIAG_FAST_MEM_CACHE.clear()
                _DIAG_FAST_MEM_CACHE[key] = (int(st.st_mtime_ns), int(st.st_size), raw)
            return json.loads(json.dumps(raw))
    except Exception:
        pass
    return None


def _save_diag_fast(diag_path: Path, data: dict[str, Any]) -> None:
    raw_bytes = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    _fast_locked_write_bytes(diag_path, raw_bytes)
    try:
        st = diag_path.stat()
        key = os.path.normcase(os.path.abspath(str(diag_path)))
        with _DIAG_FAST_MEM_LOCK:
            _DIAG_FAST_MEM_CACHE[key] = (int(st.st_mtime_ns), int(st.st_size), copy.deepcopy(data))
    except OSError:
        pass


_INV_IMG_LOC_LOCK = threading.Lock()
_INV_IMG_LOC_CACHE: dict[tuple[str, str, str, str, str], tuple[Optional[Path], Optional[Path], Optional[Path]]] = {}


def _locate_inventory_images_fast(row: dict[str, str], sku: str) -> tuple[Optional[Path], Optional[Path], Optional[Path]]:
    rev_root = _resolve_live_reviewed_cards_dir()
    set_nm = str(row.get("Set") or "").strip()
    f_fn = str(row.get("Front_File") or "").strip()
    b_fn = str(row.get("Back_File") or "").strip()
    c_fn = str(row.get("Corners_File") or "").strip()
    ck = (os.path.normcase(str(rev_root)), sku, f_fn, b_fn, c_fn)
    with _INV_IMG_LOC_LOCK:
        hit = _INV_IMG_LOC_CACHE.get(ck)
    if hit is not None:
        h_f, h_b, h_c = hit
        if h_f is not None and h_f.is_file():
            return h_f, h_b, h_c

    cand_dirs: list[Path] = []
    if set_nm:
        for d_nm in (sanitize_filename_part(set_nm), set_nm):
            if d_nm:
                d_p = rev_root / d_nm
                if d_p.is_dir() and d_p not in cand_dirs:
                    cand_dirs.append(d_p)
    if rev_root.is_dir():
        cand_dirs.append(rev_root)

    f_p: Optional[Path] = None
    b_p: Optional[Path] = None
    c_p: Optional[Path] = None
    for d_c in cand_dirs:
        if f_p is None and f_fn and (d_c / f_fn).is_file():
            f_p = d_c / f_fn
        if b_p is None and b_fn and (d_c / b_fn).is_file():
            b_p = d_c / b_fn
        if c_p is None and c_fn and (d_c / c_fn).is_file():
            c_p = d_c / c_fn
    if f_p is None and sku and cand_dirs:
        sku_tag = f"[{sku}]"
        for d_c in cand_dirs:
            try:
                with os.scandir(d_c) as it:
                    for ent in it:
                        if not ent.is_file() or sku_tag not in ent.name:
                            continue
                        up_n = ent.name.upper()
                        if "_F." in up_n and f_p is None:
                            f_p = Path(ent.path)
                        elif "_B." in up_n and b_p is None:
                            b_p = Path(ent.path)
                        elif "_C." in up_n and c_p is None:
                            c_p = Path(ent.path)
            except OSError:
                continue
            if f_p is not None:
                break
    with _INV_IMG_LOC_LOCK:
        if len(_INV_IMG_LOC_CACHE) > 2048:
            _INV_IMG_LOC_CACHE.clear()
        _INV_IMG_LOC_CACHE[ck] = (f_p, b_p, c_p)
    return f_p, b_p, c_p


def _fast_image_wh(img_p: Optional[Path], fallback: tuple[int, int] = (1000, 1400)) -> tuple[int, int]:
    if img_p is None or not img_p.is_file():
        return fallback
    try:
        from PIL import Image

        with Image.open(img_p) as im:
            return max(1, int(im.width)), max(1, int(im.height))
    except Exception:
        return fallback


def _coerce_norm_xywh_box(
    raw_box: Any,
    *,
    is_xyxy_hint: bool = False,
    iw: int = 1000,
    ih: int = 1400,
) -> Optional[list[float]]:
    if raw_box is None:
        return None
    if isinstance(raw_box, dict):
        if "w" in raw_box or "width" in raw_box:
            vals = [
                float(raw_box.get("x", 0.0)),
                float(raw_box.get("y", 0.0)),
                float(raw_box.get("w", raw_box.get("width", 1.0))),
                float(raw_box.get("h", raw_box.get("height", 1.0))),
            ]
            is_xyxy_hint = False
        elif all(k in raw_box for k in ("x1", "y1", "x2", "y2")):
            vals = [float(raw_box["x1"]), float(raw_box["y1"]), float(raw_box["x2"]), float(raw_box["y2"])]
            is_xyxy_hint = True
        else:
            return None
    elif isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
        try:
            vals = [float(v) for v in raw_box]
        except Exception:
            return None
    else:
        return None

    # Convert pixel coordinates (> 1.5) to normalized [0..1]
    if max(abs(v) for v in vals) > 1.5:
        a, b, c, d = vals
        if is_xyxy_hint or (c > a and d > b and ((a + c) > iw + 1.0 or (b + d) > ih + 1.0)):
            x, y, w, h = a / iw, b / ih, (c - a) / iw, (d - b) / ih
        else:
            x, y, w, h = a / iw, b / ih, c / iw, d / ih
    elif is_xyxy_hint:
        x1, y1, x2, y2 = vals
        x, y, w, h = x1, y1, x2 - x1, y2 - y1
    else:
        x, y, w, h = vals

    x = float(max(0.0, min(0.96, x)))
    y = float(max(0.0, min(0.96, y)))
    w = float(max(0.02, min(1.0 - x, w)))
    h = float(max(0.02, min(1.0 - y, h)))
    return [round(x, 4), round(y, 4), round(w, 4), round(h, 4)]


def _compute_fast_centering_metrics(
    outer_xywh: Sequence[float],
    inner_xywh: Sequence[float],
) -> dict[str, Any]:
    from Core.centering_calibration import _centering_subgrade

    ox, oy, ow, oh = [float(v) for v in outer_xywh]
    ix, iy, iw, ih = [float(v) for v in inner_xywh]
    dl = max(0.001, ix - ox)
    dr = max(0.001, (ox + ow) - (ix + iw))
    dt = max(0.001, iy - oy)
    db = max(0.001, (oy + oh) - (iy + ih))

    lr_l = int(max(15, min(85, round(100.0 * dl / max(1e-6, dl + dr)))))
    lr_r = 100 - lr_l
    tb_t = int(max(15, min(85, round(100.0 * dt / max(1e-6, dt + db)))))
    tb_b = 100 - tb_t
    sub_c = float(_centering_subgrade(lr_l, lr_r, tb_t, tb_b))

    return {
        "outer_card_rect": [round(ox, 4), round(oy, 4), round(ow, 4), round(oh, 4)],
        "inner_frame_rect": [round(ix, 4), round(iy, 4), round(iw, 4), round(ih, 4)],
        "inner_design_rect": [round(ix, 4), round(iy, 4), round(iw, 4), round(ih, 4)],
        "lr_left": lr_l,
        "lr_right": lr_r,
        "tb_top": tb_t,
        "tb_bottom": tb_b,
        "left_pct": lr_l,
        "right_pct": lr_r,
        "top_pct": tb_t,
        "bottom_pct": tb_b,
        "lr_ratio": [lr_l, lr_r],
        "tb_ratio": [tb_t, tb_b],
        "lr": f"{lr_l}/{lr_r}",
        "tb": f"{tb_t}/{tb_b}",
        "lr_text": f"{lr_l}/{lr_r}",
        "tb_text": f"{tb_t}/{tb_b}",
        "sub_centering": sub_c,
        "centering_subgrade": sub_c,
    }


def _clean_corners_fast(raw_c: Any) -> Optional[dict[str, list[float]]]:
    if not isinstance(raw_c, dict):
        return None
    out: dict[str, list[float]] = {}
    for k in ("tl", "tr", "bl", "br"):
        pt = raw_c.get(k)
        if isinstance(pt, dict) and "x" in pt and "y" in pt:
            out[k] = [round(float(pt["x"]), 4), round(float(pt["y"]), 4)]
        elif isinstance(pt, (list, tuple)) and len(pt) >= 2:
            out[k] = [round(float(pt[0]), 4), round(float(pt[1]), 4)]
        else:
            return None
    return out


def _corners_differ(c_a: Optional[dict[str, list[float]]], c_b: Optional[dict[str, list[float]]], tol: float = 1.5e-3) -> bool:
    if c_a is None or c_b is None:
        return (c_a is not None) != (c_b is not None)
    for k in ("tl", "tr", "bl", "br"):
        pa = c_a.get(k)
        pb = c_b.get(k)
        if not pa or not pb or len(pa) < 2 or len(pb) < 2:
            return True
        if abs(float(pa[0]) - float(pb[0])) > tol or abs(float(pa[1]) - float(pb[1])) > tol:
            return True
    return False


def _corners_are_non_rectangular(c: dict[str, list[float]], tol: float = 2.0e-3) -> bool:
    return (
        abs(c["tl"][0] - c["bl"][0]) > tol
        or abs(c["tr"][0] - c["br"][0]) > tol
        or abs(c["tl"][1] - c["tr"][1]) > tol
        or abs(c["bl"][1] - c["br"][1]) > tol
    )


def _format_grade_str(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.1f}"


def _recompute_fast_grades_from_diag(diag: dict[str, Any], row: dict[str, str]) -> dict[str, str]:
    cent = diag.get("centering") or {}
    f_c = cent.get("front") or {}
    b_c = cent.get("back") or {}
    sub_cent = float(f_c.get("sub_centering", 10.0))
    b_worst = max(
        int(b_c.get("lr_left", 50)),
        int(b_c.get("lr_right", 50)),
        int(b_c.get("tb_top", 50)),
        int(b_c.get("tb_bottom", 50)),
    )
    if b_worst > 80 and sub_cent > 8.5:
        sub_cent = 8.5
    elif b_worst > 75 and sub_cent > 9.0:
        sub_cent = 9.0

    def _sub_or(col: str, key: str, default: float = 9.5) -> float:
        subgrades_d = diag.get("subgrades") if isinstance(diag.get("subgrades"), dict) else {}
        if key in subgrades_d and subgrades_d[key] is not None:
            try:
                return float(subgrades_d[key])
            except Exception:
                pass
        raw_s = str(row.get(col) or "").strip()
        if raw_s:
            try:
                return float(raw_s)
            except Exception:
                pass
        return default

    sub_corn = _sub_or("Sub_Corners", "corners", 9.5)
    sub_edge = _sub_or("Sub_Edges", "edges", 9.5)
    sub_surf = _sub_or("Sub_Surface", "surface", 9.5)

    ov = diag.get("overrides") if isinstance(diag.get("overrides"), dict) else {}
    sub_ov = ov.get("subgrade_overrides") if isinstance(ov.get("subgrade_overrides"), dict) else {}
    if sub_ov.get("centering") is not None:
        sub_cent = float(sub_ov["centering"])
    if sub_ov.get("corners") is not None:
        sub_corn = float(sub_ov["corners"])
    if sub_ov.get("edges") is not None:
        sub_edge = float(sub_ov["edges"])
    if sub_ov.get("surface") is not None:
        sub_surf = float(sub_ov["surface"])

    subs_sorted = sorted([sub_cent, sub_corn, sub_edge, sub_surf])
    min_sub = subs_sorted[0]
    avg_sub = sum(subs_sorted) / 4.0
    raw_bgs = min(avg_sub, min_sub + 1.0)
    est_bgs = max(1.0, min(10.0, round(raw_bgs * 2.0) / 2.0))
    if est_bgs >= 9.5 and sub_cent >= 9.5 and min_sub >= 9.0:
        est_psa = 10.0
    elif est_bgs >= 9.0:
        est_psa = 9.0
    else:
        est_psa = est_bgs

    active_defs = diag.get("confirmed_defects") or []
    if len(active_defs) >= 1:
        est_psa = min(est_psa, 9.0)
        est_bgs = min(est_bgs, 9.5)
    if len(active_defs) >= 3:
        est_psa = min(est_psa, 8.0)
        est_bgs = min(est_bgs, 8.5)

    diag["subgrades"] = {
        "centering": sub_cent,
        "corners": sub_corn,
        "edges": sub_edge,
        "surface": sub_surf,
    }
    diag["est_psa"] = est_psa
    diag["est_bgs"] = est_bgs
    if isinstance(diag.get("grades"), dict):
        psa_obj = dict(diag["grades"].get("psa") or {})
        psa_obj["overall"] = int(round(est_psa)) if abs(est_psa - round(est_psa)) < 1e-6 else est_psa
        psa_subs = dict(psa_obj.get("subgrades") or {})
        psa_subs.update({"centering": sub_cent, "corners": sub_corn, "edges": sub_edge, "surface": sub_surf})
        psa_obj["subgrades"] = psa_subs
        bgs_obj = dict(diag["grades"].get("bgs") or {})
        bgs_obj["overall"] = est_bgs
        bgs_subs = dict(bgs_obj.get("subgrades") or {})
        bgs_subs.update({"centering": sub_cent, "corners": sub_corn, "edges": sub_edge, "surface": sub_surf})
        bgs_obj["subgrades"] = bgs_subs
        grades_upd = dict(diag["grades"])
        grades_upd["psa"] = psa_obj
        grades_upd["bgs"] = bgs_obj
        diag["grades"] = grades_upd
    lr_str = str(f_c.get("lr") or f"{int(f_c.get('lr_left', 50))}/{int(f_c.get('lr_right', 50))}")
    tb_str = str(f_c.get("tb") or f"{int(f_c.get('tb_top', 50))}/{int(f_c.get('tb_bottom', 50))}")
    psa_str = _format_grade_str(est_psa)
    bgs_str = f"{est_bgs:.1f}" if est_bgs < 10.0 else "10"
    tier = "Gem Mint" if est_psa >= 10.0 else ("Mint" if est_psa >= 9.0 else ("NM-MT" if est_psa >= 8.0 else "NM"))
    return {
        "Centering_LR": lr_str,
        "Centering_TB": tb_str,
        "Sub_Centering": f"{sub_cent:.1f}",
        "Sub_Corners": f"{sub_corn:.1f}",
        "Sub_Edges": f"{sub_edge:.1f}",
        "Sub_Surface": f"{sub_surf:.1f}",
        "Est_PSA": psa_str,
        "Est_BGS": bgs_str,
        "Est_Grade": f"PSA {psa_str} ({tier})",
    }


def _baseline_diag_dict(
    sku: str,
    f_p: Optional[Path],
    b_p: Optional[Path],
    row: dict[str, str],
) -> dict[str, Any]:
    fw, fh = _fast_image_wh(f_p)
    bw, bh = _fast_image_wh(b_p, fallback=(fw, fh))
    base_f = _compute_fast_centering_metrics([0.05, 0.05, 0.90, 0.90], [0.10, 0.10, 0.80, 0.80])
    base_b = _compute_fast_centering_metrics([0.05, 0.05, 0.90, 0.90], [0.10, 0.10, 0.80, 0.80])
    base_f["corners"] = {"tl": [0.05, 0.05], "tr": [0.95, 0.05], "bl": [0.05, 0.95], "br": [0.95, 0.95]}
    base_b["corners"] = {"tl": [0.05, 0.05], "tr": [0.95, 0.05], "bl": [0.05, 0.95], "br": [0.95, 0.95]}
    return {
        "sku": sku,
        "centering": {"front": base_f, "back": base_b},
        "transform_state": {
            "front": {
                "coarse_rot_deg": 0,
                "straighten_deg": 0.0,
                "crop_mode": "none",
                "manual_crop_box_norm": None,
                "expand_manual_border": True,
            },
            "back": {
                "coarse_rot_deg": 0,
                "straighten_deg": 0.0,
                "crop_mode": "none",
                "manual_crop_box_norm": None,
                "expand_manual_border": True,
            },
        },
        "overrides": {
            "dismissed_defect_ids": [],
            "manual_defects": [],
            "sleeve_inset_pct": 0.0,
            "light_border_mode": False,
            "subgrade_overrides": {},
            "manual_geometry": {},
        },
        "confirmed_defects": [],
        "raw_confirmed_defects": [],
        "_used_fallback_heuristics": True,
        "_fallback_subgrades": {"corners": 9.5, "edges": 9.5, "surface": 9.5},
        "source_images": {
            "front_file": f_p.name if f_p is not None else str(row.get("Front_File") or ""),
            "front_mtime": round(f_p.stat().st_mtime, 3) if (f_p is not None and f_p.is_file()) else 0.0,
            "front_size": [fw, fh],
            "back_file": b_p.name if b_p is not None else str(row.get("Back_File") or ""),
            "back_mtime": round(b_p.stat().st_mtime, 3) if (b_p is not None and b_p.is_file()) else 0.0,
            "back_size": [bw, bh],
        },
    }


def _spawn_async_deep_dive_regrade_task(
    *,
    lock_key: str,
    sku: str,
    target_type: str,
    batch_name: str,
    session_id: Optional[str],
    f_path: Optional[Path],
    b_path: Optional[Path],
    c_path: Optional[Path],
    preview_dir: Optional[Path],
    diag_path: Path,
    sides_to_render: list[str],
    transform_state: dict[str, dict[str, Any]],
    cent_state: dict[str, dict[str, Any]],
    card_size_hint: str,
    expected_gen: Optional[int] = None,
    delta_straighten_by_side: Optional[dict[str, float]] = None,
    use_raw_by_side: Optional[dict[str, bool]] = None,
    inv_path: Optional[Path] = None,
) -> None:
    sku_lock = _get_deep_dive_sku_lock(lock_key)

    def _worker() -> None:
        bg_rid = ""
        try:
            from Core.maintenance_scheduler import register_background_task, finish_background_task

            bg_rid = register_background_task(
                task_id=f"deep_dive_regrade_{sku}",
                job_type="deep_dive_regrade",
                title=f"Deep-Dive Re-Grade ({sku})",
                icon="🔬",
                trigger="background",
                detail=f"Re-rendering & grading {sku}...",
            )
        except Exception:
            bg_rid = ""
        try:
            with sku_lock:
                if expected_gen is not None and _get_deep_dive_sku_gen(lock_key) != expected_gen:
                    return

                from PIL import Image
                from Core.image_deskew import (
                    ensure_deep_dive_session_snapshot,
                    rect_xywh_to_xyxy,
                    render_non_destructive_card_transform,
                )
                import Core.vision_grader as vg

                if session_id:
                    try:
                        ensure_deep_dive_session_snapshot(
                            session_id,
                            sku,
                            f_path,
                            b_path,
                            corner_path=c_path,
                            diag_path=diag_path,
                        )
                    except Exception:
                        pass

                for s_k in sides_to_render:
                    if expected_gen is not None and _get_deep_dive_sku_gen(lock_key) != expected_gen:
                        return
                    s_p = b_path if s_k == "back" else f_path
                    if s_p is None or not s_p.is_file():
                        continue
                    ts_s = transform_state.get(s_k) or {}
                    sc_s = cent_state.get(s_k) or {}
                    o_rect = sc_s.get("outer_card_rect")
                    o_norm = rect_xywh_to_xyxy(o_rect) if (isinstance(o_rect, list) and len(o_rect) == 4) else None
                    use_raw = bool((use_raw_by_side or {}).get(s_k, False))
                    if use_raw:
                        r_coarse = int(ts_s.get("coarse_rot_deg") or 0)
                        r_straighten = float(ts_s.get("straighten_deg") or 0.0)
                    else:
                        r_coarse = 0
                        r_straighten = float((delta_straighten_by_side or {}).get(s_k, 0.0))
                    try:
                        render_non_destructive_card_transform(
                            s_p,
                            coarse_rot_deg=r_coarse,
                            straighten_deg=r_straighten,
                            crop_mode=str(ts_s.get("crop_mode") or "none"),
                            manual_crop_box_norm=ts_s.get("manual_crop_box_norm"),
                            outer_card_rect_norm=o_norm,
                            card_size=card_size_hint,
                            expand_manual_border=bool(ts_s.get("expand_manual_border", True)),
                            save_to_path=s_p,
                            use_raw_original=use_raw,
                        )
                        vg.invalidate_image_caches(s_p)
                    except Exception:
                        pass

                    # Refresh `.webp` preview inside `Batches/<batch>/_previews/` if batch target
                    if preview_dir is not None and preview_dir.is_dir():
                        side_code = "B" if s_k == "back" else "F"
                        prev_webp = preview_dir / f"{sku}_{side_code}.webp"
                        try:
                            with Image.open(s_p) as pim:
                                rgb_p = pim.convert("RGB")
                                rgb_p.thumbnail((800, 800), Image.Resampling.LANCZOS)
                                rgb_p.save(prev_webp, format="WEBP", quality=82)
                        except Exception:
                            pass

                # Rebuild `_C.jpg` corner inspection sheet when both sides exist
                eff_c_path = c_path
                if eff_c_path is None and f_path is not None and f_path.is_file():
                    stem_f = f_path.stem
                    if stem_f.upper().endswith("_F"):
                        eff_c_path = f_path.with_name(f"{stem_f[:-2]}_C.jpg")
                if eff_c_path is not None and f_path is not None and f_path.is_file():
                    if expected_gen is not None and _get_deep_dive_sku_gen(lock_key) != expected_gen:
                        return
                    eff_b = b_path if (b_path is not None and b_path.is_file()) else f_path
                    try:
                        def _norm_rect_to_px_box(rect_v: Any, im_obj: Any) -> Optional[tuple[int, int, int, int]]:
                            if not (isinstance(rect_v, (list, tuple)) and len(rect_v) == 4):
                                return None
                            w_i, h_i = max(20, int(im_obj.width)), max(20, int(im_obj.height))
                            rx, ry, rw, rh = [float(v) for v in rect_v]
                            x1_p = max(0, min(w_i - 10, int(round(rx * w_i))))
                            y1_p = max(0, min(h_i - 10, int(round(ry * h_i))))
                            x2_p = max(x1_p + 10, min(w_i, int(round((rx + rw) * w_i))))
                            y2_p = max(y1_p + 10, min(h_i, int(round((ry + rh) * h_i))))
                            return (x1_p, y1_p, x2_p, y2_p)

                        with Image.open(f_path) as fim_c:
                            f_im_c = fim_c.convert("RGB")
                        with Image.open(eff_b) as bim_c:
                            b_im_c = bim_c.convert("RGB")
                        f_bx = _norm_rect_to_px_box((cent_state.get("front") or {}).get("outer_card_rect"), f_im_c) or vg.detect_physical_card_box(f_im_c)
                        b_bx = _norm_rect_to_px_box((cent_state.get("back") or {}).get("outer_card_rect"), b_im_c) or vg.detect_physical_card_box(b_im_c)
                        c_im = vg.build_corners_inspection_sheet(f_im_c, b_im_c, front_box=f_bx, back_box=b_bx)
                        atomic_write_bytes(eff_c_path, lambda tmp_c: c_im.save(tmp_c, format="JPEG", quality=92))
                        vg.invalidate_image_caches(eff_c_path)
                    except Exception:
                        pass

                # Abort cleanly before committing diagnostics or DB writes if superseded by a newer save
                if expected_gen is not None and _get_deep_dive_sku_gen(lock_key) != expected_gen:
                    return

                # Refresh diagnostics & DB grades while strictly preserving manual centering & overrides
                cur_diag = _load_diag_fast(diag_path)
                if isinstance(cur_diag, dict):
                    fw_n, fh_n = _fast_image_wh(f_path)
                    bw_n, bh_n = _fast_image_wh(b_path, fallback=(fw_n, fh_n))
                    src_im = dict(cur_diag.get("source_images") or {})
                    if f_path is not None and f_path.is_file():
                        src_im["front_file"] = f_path.name
                        src_im["front_size"] = [fw_n, fh_n]
                        src_im["front_mtime"] = round(f_path.stat().st_mtime, 3)
                    else:
                        src_im["front_size"] = [fw_n, fh_n]
                    if b_path is not None and b_path.is_file():
                        src_im["back_file"] = b_path.name
                        src_im["back_size"] = [bw_n, bh_n]
                        src_im["back_mtime"] = round(b_path.stat().st_mtime, 3)
                    else:
                        src_im["back_size"] = [bw_n, bh_n]
                    cur_diag["source_images"] = src_im
                    try:
                        csv_g, upd_d = vg.recompute_grades_from_diagnostics(cur_diag, overrides=cur_diag.get("overrides"))
                        upd_d["centering_manual_override"] = bool(cur_diag.get("centering_manual_override", True))
                    except Exception:
                        upd_d = cur_diag
                        csv_g = _recompute_fast_grades_from_diag(upd_d, {})

                    if expected_gen is not None and _get_deep_dive_sku_gen(lock_key) != expected_gen:
                        return
                    _save_diag_fast(diag_path, upd_d)

                    if target_type == "batch" and batch_name:
                        b_dir = _resolve_live_batches_root_dir() / batch_name
                        man_p = b_dir / "Batch_Inventory_Manifest.csv"
                        if man_p.is_file():
                            with _batch_manifest_atomic_lock(b_dir):
                                fns, rws = read_manifest_csv_rows(man_p)
                                for gk in csv_g:
                                    if gk not in fns:
                                        fns.append(gk)
                                if eff_c_path is not None and eff_c_path.is_file() and "Corners_File" not in fns:
                                    fns.append("Corners_File")
                                for rr in rws:
                                    if str(rr.get("SKU") or "").strip() == sku:
                                        for gk, gv in csv_g.items():
                                            rr[gk] = str(gv)
                                        if eff_c_path is not None and eff_c_path.is_file():
                                            rr["Corners_File"] = eff_c_path.name
                                        break
                                write_manifest_csv_rows(man_p, fns, rws)
                    else:
                        from Core.inventory_db import get_inventory_row_by_sku

                        eff_inv_p = inv_path or _resolve_live_inventory_csv_path()
                        row_cur = get_inventory_row_by_sku(sku, inv_path=eff_inv_p)
                        if isinstance(row_cur, dict):
                            row_cur.pop("_updated_at", None)
                            for gk, gv in csv_g.items():
                                row_cur[gk] = str(gv)
                            if eff_c_path is not None and eff_c_path.is_file():
                                row_cur["Corners_File"] = eff_c_path.name
                            _persist_inventory_row_sqlite_atomic(
                                row_cur,
                                fieldnames=list(row_cur.keys()),
                                inv_path=eff_inv_p,
                            )
        finally:
            if bg_rid:
                try:
                    finish_background_task(bg_rid, status="COMPLETED", detail=f"Finished re-grade for {sku}")
                except Exception:
                    pass
            with _DEEP_DIVE_IDLE_COND:
                _ACTIVE_DEEP_DIVE_THREADS.discard(threading.current_thread())
                _DEEP_DIVE_IDLE_COND.notify_all()

    th = threading.Thread(target=_worker, daemon=True, name=f"deep-dive-regrade-{sku}")
    with _DEEP_DIVE_IDLE_COND:
        _ACTIVE_DEEP_DIVE_THREADS.add(th)
    th.start()


def fast_deep_dive_save(
    sku: str,
    payload: Optional[dict[str, Any]] = None,
    *,
    session_id: Optional[str] = None,
    default_target_type: str = "inventory",
) -> dict[str, Any]:
    """
    Instant `<15ms` synchronous Deep-Dive save handler for BOTH:
      - `POST /api/batches/deep-dive-save`
      - `POST /api/grading/deep-dive-save`
    Synchronously patches metadata + manual centering/crop boxes (`Centering_Manual_Override="True"`),
    records learned centering calibration prior in `Cache/System/centering_priors.json`, and
    dispatches a non-blocking per-SKU background worker ONLY when crop/rotation/corner geometry
    actually changed!
    """
    import Core.config as _cfg_dd
    from Core.centering_calibration import record_manual_centering_calibration

    p = payload if isinstance(payload, dict) else {}
    sku_s = str(sku or p.get("sku") or p.get("SKU") or "").strip()
    if not sku_s:
        return {"ok": False, "success": False, "error": "SKU is required."}

    batch_name = str(p.get("batch_name") or p.get("batchName") or p.get("batch") or "").strip()
    raw_tt = str(p.get("target_type") or p.get("targetType") or "").strip().lower()
    if raw_tt in ("batch", "inventory"):
        target_type = raw_tt
    else:
        target_type = "batch" if batch_name else str(default_target_type or "inventory").lower()

    side_raw = str(p.get("side") or "Front").strip().lower()
    side_key = "back" if side_raw in ("back", "b") else "front"
    opp_key = "front" if side_key == "back" else "back"
    side_label = "Back" if side_key == "back" else "Front"
    eff_session_id = str(session_id or p.get("session_id") or p.get("sessionId") or "").strip() or None

    lock_key = f"{target_type}::{batch_name}::{sku_s}"
    my_gen = _bump_deep_dive_sku_gen(lock_key)
    sku_lock = _get_deep_dive_sku_lock(lock_key)

    with sku_lock, contextlib.ExitStack() as _rmw_stack:
        b_dir: Optional[Path] = None
        man_p: Optional[Path] = None
        inv_p: Optional[Path] = None
        items_meta: dict[str, dict[str, Any]] = {}
        m_entry: dict[str, Any] = {}

        if target_type == "batch":
            if not batch_name:
                return {"ok": False, "success": False, "error": "batch_name is required for batch Deep-Dive save."}
            b_dir = _resolve_live_batches_root_dir() / batch_name
            man_p = b_dir / "Batch_Inventory_Manifest.csv"
            if not man_p.is_file():
                return {"ok": False, "success": False, "error": f"Batch manifest not found: {batch_name}"}
            _rmw_stack.enter_context(_batch_manifest_atomic_lock(b_dir))
            fieldnames, rows = read_manifest_csv_rows(man_p)
            r_idx = next((i for i, r in enumerate(rows) if str(r.get("SKU") or "").strip() == sku_s), None)
            if r_idx is None:
                return {"ok": False, "success": False, "error": f"SKU {sku_s} not found in batch '{batch_name}'."}
            row_d = rows[r_idx]
            items_meta = load_batch_items_metadata(b_dir)
            m_entry = items_meta.setdefault(sku_s, {"sku": sku_s, "batch_name": batch_name})
            f_fn_orig = str(row_d.get("Front_File") or "").strip()
            b_fn_orig = str(row_d.get("Back_File") or "").strip()
            c_fn_orig = str(row_d.get("Corners_File") or "").strip()
            f_p = (b_dir / f_fn_orig) if (f_fn_orig and (b_dir / f_fn_orig).is_file()) else _find_preview_file(b_dir, sku_s, "F", m_entry)
            b_p = (b_dir / b_fn_orig) if (b_fn_orig and (b_fn_orig != "") and (b_dir / b_fn_orig).is_file()) else _find_preview_file(b_dir, sku_s, "B", m_entry)
            c_p = (b_dir / c_fn_orig) if (c_fn_orig and (b_dir / c_fn_orig).is_file()) else None
            if f_p is None and m_entry.get("raw_front_path") and Path(str(m_entry["raw_front_path"])).is_file():
                f_p = Path(str(m_entry["raw_front_path"]))
            if b_p is None and m_entry.get("raw_back_path") and Path(str(m_entry["raw_back_path"])).is_file():
                b_p = Path(str(m_entry["raw_back_path"]))
        else:
            from Core.inventory_db import get_inventory_db_path, get_inventory_row_by_sku

            inv_p = _resolve_live_inventory_csv_path()
            db_p = get_inventory_db_path()
            if not inv_p.is_file() and (db_p is None or not db_p.is_file()):
                return {"ok": False, "success": False, "error": "Inventory is empty."}
            row_hit = get_inventory_row_by_sku(sku_s, inv_path=inv_p)
            if row_hit is None:
                if not inv_p.is_file():
                    return {"ok": False, "success": False, "error": "Inventory is empty."}
                return {"ok": False, "success": False, "error": f"SKU {sku_s} not found in Inventory."}
            row_hit.pop("_updated_at", None)
            row_d = {k: ("" if v is None else str(v)) for k, v in row_hit.items()}
            fieldnames = list(row_d.keys())
            f_fn_orig = str(row_d.get("Front_File") or "").strip()
            f_p, b_p, c_p = _locate_inventory_images_fast(row_d, sku_s)

        eff_f_p = f_p or b_p
        eff_b_p = b_p or f_p
        opp_exists = bool(
            f_p is not None
            and b_p is not None
            and f_p.is_file()
            and b_p.is_file()
            and os.path.normcase(os.path.abspath(str(f_p))) != os.path.normcase(os.path.abspath(str(b_p)))
        )

        old_diag_path = _compute_live_diagnostics_path(
            sku=sku_s,
            target_type=target_type,
            batch_name=batch_name,
            front_file=f_fn_orig or (eff_f_p.name if eff_f_p is not None else ""),
        )
        diag = _load_diag_fast(old_diag_path)
        if diag is None:
            diag = _baseline_diag_dict(sku_s, eff_f_p, eff_b_p, row_d)

        # Apply any card metadata edits included in payload
        meta_src: dict[str, Any] = {}
        if isinstance(p.get("card_edits"), dict):
            meta_src.update(p["card_edits"])
        if isinstance(p.get("metadata"), dict):
            meta_src.update(p["metadata"])
        for mk in (
            "Set",
            "Subset_Parallel",
            "Subset",
            "Parallel",
            "Card_Number",
            "Card Number",
            "Player",
            "Team",
            "Print_Run",
            "Print Run",
            "Attributes",
            "Needs_Review",
            "Unknown_Card",
            "Holder_Type",
        ):
            if mk in p and p[mk] is not None:
                meta_src[mk] = p[mk]

        identity_edited = False
        for mk, mv in meta_src.items():
            canon_col = _MANIFEST_COLUMN_ALIASES.get(mk, mk)
            if target_type == "inventory" and canon_col == "Subset_Parallel" and "Subset" in fieldnames and "Subset_Parallel" not in fieldnames:
                canon_col = "Subset"
            if target_type == "inventory" and canon_col == "Card_Number" and "Card Number" in fieldnames and "Card_Number" not in fieldnames:
                canon_col = "Card Number"
            if canon_col not in fieldnames:
                fieldnames.append(canon_col)
            if canon_col in ("Print_Run", "Print Run"):
                val_s = "" if _is_explicit_print_run_clear(mv) else format_print_run(mv)
                if target_type == "batch":
                    m_entry["explicit_print_run_cleared"] = (val_s == "")
            elif canon_col == "Set":
                val_s = normalize_set_name(str(mv))
            elif isinstance(mv, bool):
                val_s = "True" if mv else "False"
            else:
                val_s = str(mv)
            if row_d.get(canon_col, "") != val_s:
                row_d[canon_col] = val_s
                if canon_col in ("Set", "Subset_Parallel", "Subset", "Card_Number", "Card Number", "Player", "Print_Run", "Print Run"):
                    identity_edited = True

        for req_flag_col in ("Manual_Override", "Centering_Manual_Override"):
            if req_flag_col not in fieldnames:
                fieldnames.append(req_flag_col)
        row_d["Manual_Override"] = "True"
        if target_type == "batch":
            m_entry["manual_override"] = True
            maybe_autoclear_unknown_and_parked_flags(row_d, m_entry, fieldnames)
            if identity_edited and b_dir is not None:
                _sync_member_filenames_preserving_own_assets(
                    b_dir,
                    row_d,
                    m_entry,
                    set_name=str(row_d.get("Set") or ""),
                    subset_name=str(row_d.get("Subset_Parallel") or row_d.get("Subset") or "Base"),
                    card_number=str(row_d.get("Card_Number") or row_d.get("Card Number") or "0"),
                    player_name=str(row_d.get("Player") or "Unknown Player"),
                )
                # Re-resolve f_p / b_p if renamed in-place
                nf_s = str(row_d.get("Front_File") or "").strip()
                nb_s = str(row_d.get("Back_File") or "").strip()
                if nf_s and (b_dir / nf_s).is_file():
                    f_p = b_dir / nf_s
                    eff_f_p = f_p
                if nb_s and (b_dir / nb_s).is_file():
                    b_p = b_dir / nb_s
                    eff_b_p = b_p

        # Merge transform_state & detect whether physical crop/rotation/corner geometry changed
        ts_all = diag.get("transform_state") if isinstance(diag.get("transform_state"), dict) else {}
        for sk_init in ("front", "back"):
            ts_s = dict(ts_all.get(sk_init) or {})
            ts_s.setdefault("coarse_rot_deg", 0)
            ts_s.setdefault("straighten_deg", 0.0)
            ts_s.setdefault("crop_mode", "none")
            ts_s.setdefault("manual_crop_box_norm", None)
            ts_s.setdefault("expand_manual_border", True)
            ts_all[sk_init] = ts_s
        prev_ts = json.loads(json.dumps(ts_all))

        ts_in = p.get("transform_state") if isinstance(p.get("transform_state"), dict) else {}
        ts_side_in = ts_in.get(side_key) if isinstance(ts_in.get(side_key), dict) else {}
        ts_opp_in = ts_in.get(opp_key) if isinstance(ts_in.get(opp_key), dict) else {}

        rot_delta_by_side: dict[str, int] = {"front": 0, "back": 0}
        raw_rot_90 = p.get("rotate_90") if p.get("rotate_90") is not None else p.get("rotate90")
        if raw_rot_90 is not None:
            try:
                delta_90 = int(round(float(raw_rot_90))) % 360
                ts_all[side_key]["coarse_rot_deg"] = (int(ts_all[side_key]["coarse_rot_deg"]) + delta_90) % 360
                rot_delta_by_side[side_key] = delta_90
            except Exception:
                pass
        elif p.get("coarse_rot_deg") is not None:
            new_c = int(round(float(p["coarse_rot_deg"]))) % 360
            rot_delta_by_side[side_key] = (new_c - int(prev_ts[side_key]["coarse_rot_deg"])) % 360
            ts_all[side_key]["coarse_rot_deg"] = new_c
        elif ts_side_in.get("coarse_rot_deg") is not None:
            new_c = int(round(float(ts_side_in["coarse_rot_deg"]))) % 360
            rot_delta_by_side[side_key] = (new_c - int(prev_ts[side_key]["coarse_rot_deg"])) % 360
            ts_all[side_key]["coarse_rot_deg"] = new_c

        coarse_by_side = p.get("coarse_rot_by_side") if isinstance(p.get("coarse_rot_by_side"), dict) else {}
        for sk_c in ("front", "back"):
            if coarse_by_side.get(sk_c) is not None:
                new_c = int(round(float(coarse_by_side[sk_c]))) % 360
                rot_delta_by_side[sk_c] = (new_c - int(prev_ts[sk_c]["coarse_rot_deg"])) % 360
                ts_all[sk_c]["coarse_rot_deg"] = new_c
        if ts_opp_in.get("coarse_rot_deg") is not None and opp_key not in coarse_by_side:
            new_c = int(round(float(ts_opp_in["coarse_rot_deg"]))) % 360
            rot_delta_by_side[opp_key] = (new_c - int(prev_ts[opp_key]["coarse_rot_deg"])) % 360
            ts_all[opp_key]["coarse_rot_deg"] = new_c

        mirror_straighten = bool(p.get("mirror_straighten", True))
        mirror_outer_corners = bool(p.get("mirror_outer_corners", False))
        mirror_crop = bool(p.get("mirror_crop", False))

        straighten_in = p.get("straighten_deg") if p.get("straighten_deg") is not None else ts_side_in.get("straighten_deg")
        if straighten_in is not None:
            s_deg = round(max(-15.0, min(15.0, float(straighten_in))), 2)
            ts_all[side_key]["straighten_deg"] = s_deg
            if opp_exists and mirror_straighten:
                ts_all[opp_key]["straighten_deg"] = round(-s_deg, 2)
        elif opp_exists and ts_opp_in.get("straighten_deg") is not None:
            ts_all[opp_key]["straighten_deg"] = round(max(-15.0, min(15.0, float(ts_opp_in["straighten_deg"]))), 2)

        raw_cm = p.get("crop_mode") if "crop_mode" in p else ts_side_in.get("crop_mode")
        if raw_cm is not None:
            cm_s = str(raw_cm).strip().lower()
            if cm_s in ("none", "auto", "manual"):
                ts_all[side_key]["crop_mode"] = cm_s
                if cm_s == "none":
                    ts_all[side_key]["manual_crop_box_norm"] = None
        raw_mcb = p.get("manual_crop_box_norm") if "manual_crop_box_norm" in p else ts_side_in.get("manual_crop_box_norm")
        if isinstance(raw_mcb, (list, tuple)) and len(raw_mcb) == 4:
            mcb_v = [round(float(v), 4) for v in raw_mcb]
            if mcb_v[2] > mcb_v[0] + 0.01 and mcb_v[3] > mcb_v[1] + 0.01:
                ts_all[side_key]["manual_crop_box_norm"] = mcb_v
                if raw_cm is None:
                    ts_all[side_key]["crop_mode"] = "manual"
        if "expand_manual_border" in p:
            ts_all[side_key]["expand_manual_border"] = bool(p.get("expand_manual_border", True))
        if opp_exists and mirror_crop and (raw_cm is not None or raw_mcb is not None):
            ts_all[opp_key]["crop_mode"] = ts_all[side_key]["crop_mode"]
            ts_all[opp_key]["expand_manual_border"] = ts_all[side_key]["expand_manual_border"]
            if ts_all[side_key]["crop_mode"] == "manual" and ts_all[side_key]["manual_crop_box_norm"]:
                x1m, y1m, x2m, y2m = ts_all[side_key]["manual_crop_box_norm"]
                ts_all[opp_key]["manual_crop_box_norm"] = [round(1.0 - x2m, 4), y1m, round(1.0 - x1m, 4), y2m]

        # Parse outer_box / inner_box / corners
        src_imgs = diag.get("source_images") if isinstance(diag.get("source_images"), dict) else {}
        side_sz_key = "back_size" if side_key == "back" else "front_size"
        side_sz = src_imgs.get(side_sz_key)
        if isinstance(side_sz, (list, tuple)) and len(side_sz) == 2 and int(side_sz[0]) > 0 and int(side_sz[1]) > 0:
            side_w, side_h = int(side_sz[0]), int(side_sz[1])
        else:
            side_w, side_h = _fast_image_wh(eff_b_p if side_key == "back" else eff_f_p)

        cent_all = dict(diag.get("centering") or {})
        sc = dict(cent_all.get(side_key) or {})
        ov = dict(diag.get("overrides") or {})
        man_geom = dict(ov.get("manual_geometry") or {})
        side_geom = dict(man_geom.get(side_key) or {})

        raw_outer_any = (
            p.get("outer_box")
            if p.get("outer_box") is not None
            else (
                p.get("outerBox")
                if p.get("outerBox") is not None
                else (
                    p.get("outer_card_rect_norm")
                    if p.get("outer_card_rect_norm") is not None
                    else p.get("outer_card_rect")
                )
            )
        )
        raw_inner_any = (
            p.get("inner_box")
            if p.get("inner_box") is not None
            else (
                p.get("innerBox")
                if p.get("innerBox") is not None
                else (
                    p.get("inner_frame_rect_norm")
                    if p.get("inner_frame_rect_norm") is not None
                    else (
                        p.get("inner_frame_rect")
                        if p.get("inner_frame_rect") is not None
                        else p.get("inner_design_rect")
                    )
                )
            )
        )

        outer_xywh: Optional[list[float]] = None
        inner_xywh: Optional[list[float]] = None
        if raw_outer_any is not None and raw_inner_any is not None:
            from Core.centering_calibration import _parse_box_representation

            try:
                o_xyxy, i_xyxy, fmt_b = _parse_box_representation(raw_outer_any, raw_inner_any)
                if fmt_b.startswith("pixel") or max(abs(v) for v in o_xyxy + i_xyxy) > 1.5:
                    outer_xywh = [
                        round(o_xyxy[0] / side_w, 4),
                        round(o_xyxy[1] / side_h, 4),
                        round((o_xyxy[2] - o_xyxy[0]) / side_w, 4),
                        round((o_xyxy[3] - o_xyxy[1]) / side_h, 4),
                    ]
                    inner_xywh = [
                        round(i_xyxy[0] / side_w, 4),
                        round(i_xyxy[1] / side_h, 4),
                        round((i_xyxy[2] - i_xyxy[0]) / side_w, 4),
                        round((i_xyxy[3] - i_xyxy[1]) / side_h, 4),
                    ]
                else:
                    outer_xywh = [
                        round(o_xyxy[0], 4),
                        round(o_xyxy[1], 4),
                        round(o_xyxy[2] - o_xyxy[0], 4),
                        round(o_xyxy[3] - o_xyxy[1], 4),
                    ]
                    inner_xywh = [
                        round(i_xyxy[0], 4),
                        round(i_xyxy[1], 4),
                        round(i_xyxy[2] - i_xyxy[0], 4),
                        round(i_xyxy[3] - i_xyxy[1], 4),
                    ]
            except Exception:
                outer_xywh = _coerce_norm_xywh_box(
                    raw_outer_any,
                    is_xyxy_hint=(p.get("outer_card_rect_norm") is not None),
                    iw=side_w,
                    ih=side_h,
                )
                inner_xywh = _coerce_norm_xywh_box(
                    raw_inner_any,
                    is_xyxy_hint=(p.get("inner_frame_rect_norm") is not None),
                    iw=side_w,
                    ih=side_h,
                )
        else:
            if raw_outer_any is not None:
                outer_xywh = _coerce_norm_xywh_box(
                    raw_outer_any,
                    is_xyxy_hint=(p.get("outer_card_rect_norm") is not None),
                    iw=side_w,
                    ih=side_h,
                )
            if raw_inner_any is not None:
                inner_xywh = _coerce_norm_xywh_box(
                    raw_inner_any,
                    is_xyxy_hint=(p.get("inner_frame_rect_norm") is not None),
                    iw=side_w,
                    ih=side_h,
                )

        raw_corners_in = p.get("corners_norm") if p.get("corners_norm") is not None else p.get("corners")
        prev_corners = _clean_corners_fast(sc.get("corners"))
        clean_corners = _clean_corners_fast(raw_corners_in)
        if outer_xywh is None and clean_corners is not None:
            xs_c = [clean_corners[k][0] for k in ("tl", "tr", "bl", "br")]
            ys_c = [clean_corners[k][1] for k in ("tl", "tr", "bl", "br")]
            outer_xywh = [
                round(min(xs_c), 4),
                round(min(ys_c), 4),
                round(max(0.02, max(xs_c) - min(xs_c)), 4),
                round(max(0.02, max(ys_c) - min(ys_c)), 4),
            ]

        eff_outer = outer_xywh or sc.get("outer_card_rect") or [0.05, 0.05, 0.90, 0.90]
        eff_inner = inner_xywh or sc.get("inner_frame_rect") or [
            round(eff_outer[0] + eff_outer[2] * 0.05, 4),
            round(eff_outer[1] + eff_outer[3] * 0.05, 4),
            round(eff_outer[2] * 0.90, 4),
            round(eff_outer[3] * 0.90, 4),
        ]

        if outer_xywh is not None:
            side_geom["outer_card_rect"] = list(eff_outer)
        if inner_xywh is not None:
            side_geom["inner_frame_rect"] = list(eff_inner)
        if clean_corners is not None:
            side_geom["corners"] = dict(clean_corners)
            sc["corners"] = dict(clean_corners)
        elif outer_xywh is not None or not isinstance(sc.get("corners"), dict):
            ox_c, oy_c, ow_c, oh_c = eff_outer
            sc["corners"] = {
                "tl": [ox_c, oy_c],
                "tr": [round(ox_c + ow_c, 4), oy_c],
                "bl": [ox_c, round(oy_c + oh_c, 4)],
                "br": [round(ox_c + ow_c, 4), round(oy_c + oh_c, 4)],
            }
            side_geom["corners"] = dict(sc["corners"])

        cent_metrics = _compute_fast_centering_metrics(eff_outer, eff_inner)
        sc.update(cent_metrics)
        sc["skew_deg"] = float(ts_all[side_key]["straighten_deg"])
        sc["geometry_source"] = "manual_override"
        sc["centering_manual_override"] = True
        cent_all[side_key] = sc
        man_geom[side_key] = side_geom

        applied_sides: list[str] = [side_key]
        if opp_exists and mirror_outer_corners and outer_xywh is not None:
            ox_m, oy_m, ow_m, oh_m = eff_outer
            opp_outer = [round(max(0.0, 1.0 - (ox_m + ow_m)), 4), oy_m, ow_m, oh_m]
            opp_sc = dict(cent_all.get(opp_key) or {})
            opp_in = opp_sc.get("inner_frame_rect") or [
                round(opp_outer[0] + opp_outer[2] * 0.05, 4),
                round(opp_outer[1] + opp_outer[3] * 0.05, 4),
                round(opp_outer[2] * 0.90, 4),
                round(opp_outer[3] * 0.90, 4),
            ]
            opp_sc.update(_compute_fast_centering_metrics(opp_outer, opp_in))
            opp_sc["geometry_source"] = "mirrored_override"
            cent_all[opp_key] = opp_sc
            opp_geom = dict(man_geom.get(opp_key) or {})
            opp_geom["outer_card_rect"] = opp_outer
            man_geom[opp_key] = opp_geom
            if opp_key not in applied_sides:
                applied_sides.append(opp_key)

        # Merge in-place defect/subgrade overrides without triggering any image transform
        if isinstance(p.get("defect_overrides"), dict):
            d_ov = p["defect_overrides"]
            if isinstance(d_ov.get("dismissed_defect_ids"), list):
                ov["dismissed_defect_ids"] = list(dict.fromkeys(str(x) for x in d_ov["dismissed_defect_ids"]))
            if isinstance(d_ov.get("manual_defects"), list):
                ov["manual_defects"] = list(d_ov["manual_defects"])
            if isinstance(d_ov.get("subgrade_overrides"), dict):
                sub_ov_cur = dict(ov.get("subgrade_overrides") or {})
                sub_ov_cur.update(d_ov["subgrade_overrides"])
                ov["subgrade_overrides"] = sub_ov_cur
            raw_defs = diag.get("raw_confirmed_defects")
            if not isinstance(raw_defs, list):
                raw_defs = list(diag.get("confirmed_defects") or [])
            dismissed_set = {str(x) for x in (ov.get("dismissed_defect_ids") or [])}
            kept_defs = [d for d in raw_defs if str((d or {}).get("id") or "") not in dismissed_set]
            manual_defs = list(ov.get("manual_defects") or [])
            diag["confirmed_defects"] = kept_defs + manual_defs
        if isinstance(p.get("dismissed_defect_ids"), list):
            ov["dismissed_defect_ids"] = list(dict.fromkeys(str(x) for x in p["dismissed_defect_ids"]))
            raw_defs = diag.get("raw_confirmed_defects")
            if not isinstance(raw_defs, list):
                raw_defs = list(diag.get("confirmed_defects") or [])
            dismissed_set = {str(x) for x in ov["dismissed_defect_ids"]}
            diag["confirmed_defects"] = [d for d in raw_defs if str((d or {}).get("id") or "") not in dismissed_set] + list(ov.get("manual_defects") or [])
        if isinstance(p.get("manual_defects"), list):
            ov["manual_defects"] = list(p["manual_defects"])
            raw_defs = diag.get("raw_confirmed_defects")
            if not isinstance(raw_defs, list):
                raw_defs = list(diag.get("confirmed_defects") or [])
            dismissed_set = {str(x) for x in (ov.get("dismissed_defect_ids") or [])}
            diag["confirmed_defects"] = [d for d in raw_defs if str((d or {}).get("id") or "") not in dismissed_set] + list(ov["manual_defects"])
        if isinstance(p.get("subgrade_overrides"), dict):
            sub_ov_cur = dict(ov.get("subgrade_overrides") or {})
            sub_ov_cur.update(p["subgrade_overrides"])
            ov["subgrade_overrides"] = sub_ov_cur

        # Synchronous lossless quarter-turn rotation directly on working image (never _Raw_Originals)
        sync_rotated_sides: list[str] = []
        has_raw_after_sync = False
        has_snap_after_sync = False
        for sk_r in (side_key, opp_key):
            d_rot = int(rot_delta_by_side.get(sk_r, 0)) % 360
            if d_rot not in (90, 180, 270):
                continue
            s_img_p = (b_p if sk_r == "back" else f_p) if (sk_r == "back" and opp_exists) else (f_p if sk_r == "front" else None)
            if s_img_p is None or not s_img_p.is_file():
                continue
            from PIL import Image as _PilImage
            from Core.image_deskew import (
                ensure_deep_dive_session_snapshot,
                ensure_raw_original_backup,
                has_deep_dive_session_snapshot,
                has_raw_original_backup,
                save_card_image_atomic,
            )

            if eff_session_id:
                try:
                    ensure_deep_dive_session_snapshot(
                        eff_session_id,
                        sku_s,
                        f_p,
                        b_p,
                        corner_path=c_p,
                        diag_path=old_diag_path,
                    )
                    has_snap_after_sync = bool(has_deep_dive_session_snapshot(eff_session_id, sku_s))
                except Exception:
                    pass
            try:
                ensure_raw_original_backup(s_img_p)
                has_raw_after_sync = bool(has_raw_after_sync or has_raw_original_backup(s_img_p))
            except Exception:
                pass
            with _PilImage.open(s_img_p) as im_r:
                im_rgb_r = im_r.convert("RGB")
                if d_rot == 90:
                    rot_im = im_rgb_r.transpose(_PilImage.Transpose.ROTATE_270)
                elif d_rot == 180:
                    rot_im = im_rgb_r.transpose(_PilImage.Transpose.ROTATE_180)
                else:
                    rot_im = im_rgb_r.transpose(_PilImage.Transpose.ROTATE_90)
                new_rw, new_rh = int(rot_im.width), int(rot_im.height)
            save_card_image_atomic(rot_im, s_img_p, jpeg_quality=96)
            try:
                import Core.vision_grader as _vg_rot

                _vg_rot.invalidate_image_caches(s_img_p)
            except Exception:
                pass
            if target_type == "batch" and b_dir is not None and (b_dir / "_previews").is_dir():
                try:
                    side_code = "B" if sk_r == "back" else "F"
                    prev_webp = b_dir / "_previews" / f"{sku_s}_{side_code}.webp"
                    rgb_p = rot_im.copy()
                    rgb_p.thumbnail((800, 800), _PilImage.Resampling.LANCZOS)
                    rgb_p.save(prev_webp, format="WEBP", quality=82)
                except Exception:
                    pass
            src_imgs_mut = dict(diag.get("source_images") or {})
            src_imgs_mut[f"{sk_r}_file"] = s_img_p.name
            src_imgs_mut[f"{sk_r}_size"] = [new_rw, new_rh]
            try:
                src_imgs_mut[f"{sk_r}_mtime"] = round(s_img_p.stat().st_mtime, 3)
            except OSError:
                pass
            diag["source_images"] = src_imgs_mut
            if sk_r == side_key:
                side_w, side_h = new_rw, new_rh

            # Rotate normalized centering coordinates consistently when caller did not supply post-rotation boxes
            caller_supplied_geom = (sk_r == side_key) and (raw_outer_any is not None or raw_inner_any is not None or raw_corners_in is not None)
            if not caller_supplied_geom:
                tgt_sc = sc if sk_r == side_key else dict(cent_all.get(sk_r) or {})
                tgt_mg = side_geom if sk_r == side_key else dict(man_geom.get(sk_r) or {})
                if isinstance(tgt_sc.get("outer_card_rect"), (list, tuple)) and len(tgt_sc["outer_card_rect"]) == 4:
                    rot_o = _rotate_norm_box_cw(tgt_sc["outer_card_rect"], d_rot)
                    tgt_sc["outer_card_rect"] = rot_o
                    tgt_mg["outer_card_rect"] = list(rot_o)
                if isinstance(tgt_sc.get("inner_frame_rect"), (list, tuple)) and len(tgt_sc["inner_frame_rect"]) == 4:
                    rot_i = _rotate_norm_box_cw(tgt_sc["inner_frame_rect"], d_rot)
                    tgt_sc["inner_frame_rect"] = rot_i
                    tgt_sc["inner_design_rect"] = list(rot_i)
                    tgt_mg["inner_frame_rect"] = list(rot_i)
                cur_c = _clean_corners_fast(tgt_sc.get("corners"))
                if cur_c is not None:
                    rot_c = _rotate_norm_corners_cw(cur_c, d_rot)
                    tgt_sc["corners"] = rot_c
                    tgt_mg["corners"] = dict(rot_c)
                if isinstance(tgt_sc.get("outer_card_rect"), list) and isinstance(tgt_sc.get("inner_frame_rect"), list):
                    tgt_sc.update(_compute_fast_centering_metrics(tgt_sc["outer_card_rect"], tgt_sc["inner_frame_rect"]))
                if sk_r == side_key:
                    sc = tgt_sc
                    side_geom = tgt_mg
                else:
                    cent_all[sk_r] = tgt_sc
                    man_geom[sk_r] = tgt_mg
            sync_rotated_sides.append(sk_r)
            if sk_r not in applied_sides:
                applied_sides.append(sk_r)

        # Ensure source_images keeps existing front_mtime/back_mtime/size intact on centering-only edits
        ov["manual_geometry"] = man_geom
        diag["overrides"] = ov
        diag["centering"] = cent_all
        diag["transform_state"] = ts_all
        diag["centering_manual_override"] = True

        row_d["Centering_Manual_Override"] = "True"
        if target_type == "batch":
            m_entry["centering_manual_override"] = True

        grade_updates = _recompute_fast_grades_from_diag(diag, row_d)
        for gk, gv in grade_updates.items():
            if gk not in fieldnames:
                fieldnames.append(gk)
            row_d[gk] = gv

        # Record learned centering calibration prior in `<2ms` when outer/inner boxes are provided
        eff_set_name = str(row_d.get("Set") or "").strip()
        eff_subset_name = str(row_d.get("Subset_Parallel") or row_d.get("Subset") or "Base").strip() or "Base"
        eff_holder = str(p.get("holder_type") or p.get("holderType") or row_d.get("Holder_Type") or "auto").strip()
        eff_ori = str(p.get("orientation") or ("landscape" if side_w > side_h * 1.05 else "portrait"))
        if (raw_outer_any is not None or raw_inner_any is not None) and eff_set_name and eff_set_name != "Unknown Set":
            try:
                record_manual_centering_calibration(
                    set_name=eff_set_name,
                    design_family=eff_subset_name,
                    orientation=eff_ori,
                    holder_type=eff_holder,
                    outer_box=eff_outer,
                    inner_box=eff_inner,
                    base_dir=_cfg_dd.get_live_base_dir(),
                )
            except Exception:
                pass

        # Persist diagnostics sidecar & SQLite/manifest row atomically
        new_front_fn = str(row_d.get("Front_File") or "").strip() or (eff_f_p.name if eff_f_p is not None else "")
        diag_path = _compute_live_diagnostics_path(
            sku=sku_s,
            target_type=target_type,
            batch_name=batch_name,
            front_file=new_front_fn,
        )
        _save_diag_fast(diag_path, diag)

        if target_type == "batch" and man_p is not None and b_dir is not None:
            write_manifest_csv_rows(man_p, fieldnames, rows)
            save_batch_items_metadata(b_dir, items_meta)
            _rmw_stack.close()
            try:
                from Core.global_scan_queue import sync_user_card_edits_to_queue

                sync_user_card_edits_to_queue(batch_name, {sku_s: row_d}, {sku_s: m_entry})
            except Exception:
                pass
            if any(
                k in meta_src
                for k in ("Set", "Subset_Parallel", "Subset", "Card_Number", "Card Number", "Player", "Print_Run", "Print Run", "Needs_Review", "Manual_Override")
            ):
                try:
                    from Core.copy_stacker import recompute_batch_copy_stacks

                    recompute_batch_copy_stacks(
                        batch_name,
                        respect_detached=True,
                        batch_dir=b_dir,
                        edited_skus_clear_detach=[sku_s],
                    )
                    _, rows_ref = read_manifest_csv_rows(man_p)
                    items_meta_ref = load_batch_items_metadata(b_dir)
                    ref_r = next((r for r in rows_ref if str(r.get("SKU") or "").strip() == sku_s), None)
                    if ref_r is not None:
                        row_d = ref_r
                        m_entry = items_meta_ref.get(sku_s, m_entry)
                except Exception:
                    pass
            updated_card_out = hydrate_card_dict(row_d, batch_name, m_entry)
        elif inv_p is not None:
            try:
                if any(
                    k in meta_src
                    for k in (
                        "Set", "Subset_Parallel", "Subset", "Card_Number", "Card Number",
                        "Player", "Print_Run", "Print Run", "Is_Auto", "Auto_Type",
                        "Is_Relic", "Relic_Type", "Is_Rookie", "Attributes",
                    )
                ):
                    for nr_c in ("Needs_Revalue", "Needs_Revalue_Reason"):
                        if nr_c not in fieldnames:
                            fieldnames.append(nr_c)
                    row_d["Needs_Revalue"] = "True"
                    row_d["Needs_Revalue_Reason"] = "Deep-Dive metadata edit"
                    from Core.valuation_engine import build_stack_cache_key, invalidate_stack_cache_key

                    invalidate_stack_cache_key(build_stack_cache_key(row_d))
                    try:
                        from Core.vision_grader import record_attribute_training_label

                        is_a = str(row_d.get("Is_Auto") or "").strip().lower() in ("true", "1", "yes")
                        is_rel = str(row_d.get("Is_Relic") or "").strip().lower() in ("true", "1", "yes")
                        has_pr = bool(str(row_d.get("Print Run") or row_d.get("Print_Run") or "").strip())
                        if is_a or is_rel or has_pr:
                            record_attribute_training_label(row_d, source="deep_dive")
                    except Exception:
                        pass
            except Exception:
                pass
            _persist_inventory_row_sqlite_atomic(row_d, fieldnames=fieldnames, inv_path=inv_p)
            _rmw_stack.close()
            updated_card_out = dict(row_d)
        else:
            _rmw_stack.close()
            updated_card_out = dict(row_d)

        # Centering-Only Invariant: NEVER rewrite _F.png / _B.png / _C.jpg or queue async regrade
        # on outer_card_rect / inner_frame_rect / corners / defect_overrides edits alone!
        sides_needing_render: list[str] = []
        delta_straighten_by_side: dict[str, float] = {}
        for sk_chk in ([side_key, opp_key] if opp_exists else [side_key]):
            d_str = round(
                float(ts_all[sk_chk].get("straighten_deg") or 0.0) - float(prev_ts[sk_chk].get("straighten_deg") or 0.0),
                4,
            )
            delta_straighten_by_side[sk_chk] = d_str
            straighten_changed = abs(d_str) >= 1e-4
            crop_mode_changed = str(ts_all[sk_chk].get("crop_mode") or "none") != str(prev_ts[sk_chk].get("crop_mode") or "none")
            manual_crop_changed = (
                str(ts_all[sk_chk].get("crop_mode") or "none") == "manual"
                and (
                    ts_all[sk_chk].get("manual_crop_box_norm") != prev_ts[sk_chk].get("manual_crop_box_norm")
                    or bool(ts_all[sk_chk].get("expand_manual_border", True)) != bool(prev_ts[sk_chk].get("expand_manual_border", True))
                )
            )
            if straighten_changed or crop_mode_changed or manual_crop_changed:
                sides_needing_render.append(sk_chk)

        reapply_crop = bool(p.get("reapply_crop", False))
        force_render = bool(p.get("force_render", False))
        if (force_render or reapply_crop) and side_key not in sides_needing_render:
            sides_needing_render.append(side_key)

        # Optional explicit _C.jpg refresh strictly from working _F.png / _B.png (never _Raw_Originals)
        if (
            not sides_needing_render
            and bool(p.get("rebuild_corners", False) or p.get("refresh_corners_sheet", False))
            and eff_f_p is not None
            and eff_f_p.is_file()
        ):
            try:
                import Core.vision_grader as _vg_c

                eff_c_p = c_p
                if eff_c_p is None and eff_f_p.stem.upper().endswith("_F"):
                    eff_c_p = eff_f_p.with_name(f"{eff_f_p.stem[:-2]}_C.jpg")
                if eff_c_p is not None:
                    _vg_c._rebuild_corners_sheet_safe(
                        eff_f_p,
                        eff_b_p,
                        eff_c_p,
                        (cent_all.get("front") or {}).get("outer_card_rect"),
                        (cent_all.get("back") or {}).get("outer_card_rect"),
                    )
            except Exception:
                pass

        fmt_raw = p.get("card_format") if p.get("card_format") is not None else p.get("card_size")
        fmt_s = str(fmt_raw or "").strip().lower()
        card_size_hint = fmt_s if fmt_s in ("standard", "mini", "oversized", "non_standard") else "auto"

        has_physical_img = eff_f_p is not None and eff_f_p.is_file()
        async_regrade_queued = bool(has_physical_img and sides_needing_render)
        if async_regrade_queued:
            from Core.image_deskew import should_use_raw_original_for_transform_state

            explicit_use_raw = bool(p.get("use_raw_original", False))
            use_raw_by_side = {
                s_ren: bool(
                    explicit_use_raw
                    or should_use_raw_original_for_transform_state(
                        (eff_b_p if s_ren == "back" else eff_f_p),  # type: ignore[arg-type]
                        prev_ts.get(s_ren),
                    )
                )
                for s_ren in sides_needing_render
            }
            prev_dir = (b_dir / "_previews") if (target_type == "batch" and b_dir is not None) else None
            _spawn_async_deep_dive_regrade_task(
                lock_key=lock_key,
                sku=sku_s,
                target_type=target_type,
                batch_name=batch_name,
                session_id=eff_session_id,
                f_path=eff_f_p,
                b_path=eff_b_p,
                c_path=c_p,
                preview_dir=prev_dir,
                diag_path=diag_path,
                sides_to_render=list(sides_needing_render),
                transform_state=json.loads(json.dumps(ts_all)),
                cent_state=json.loads(json.dumps(cent_all)),
                card_size_hint=card_size_hint,
                expected_gen=my_gen,
                delta_straighten_by_side=delta_straighten_by_side,
                use_raw_by_side=use_raw_by_side,
                inv_path=inv_p,
            )
            for s_ren in sides_needing_render:
                if s_ren not in applied_sides:
                    applied_sides.append(s_ren)

        bust = int(time.time() * 1000)
        front_img_touched = ("front" in sync_rotated_sides) or ("front" in sides_needing_render)
        back_img_touched = ("back" in sync_rotated_sides) or ("back" in sides_needing_render)
        return {
            "ok": True,
            "success": True,
            "sku": sku_s,
            "saved_sku": sku_s,
            "side": side_label,
            "async_regrade_queued": async_regrade_queued,
            "card": updated_card_out,
            "diagnostics": diag,
            "transform_state": ts_all,
            "applied_sides": applied_sides,
            "imageCacheBust": bust,
            "frontCacheBust": bust if front_img_touched else 0,
            "backCacheBust": bust if back_img_touched else 0,
            "has_session_snapshot": has_snap_after_sync,
            "has_raw_original": has_raw_after_sync,
        }



# ==============================================================================
# v0.29.0-beta.9 GUIDED REVIEW: TOP-5 POTENTIAL MATCHES, STACK RE-VALIDATION,
# AUTO-BUMP / SPLIT & BOUNDED PER-BATCH UNDO STACK (contract C6)
# ==============================================================================
TOP_MATCHES_MAX = 5
GUIDED_UNDO_STACK_FILENAME = ".guided_undo_stack.json"
GUIDED_UNDO_MAX_DEPTH = 50
GUIDED_PRESWEEP_SIDECAR = ".front_presweep.json"
_GUIDED_SCORED_SEG_RE = re.compile(r"^\s*([^\(\[]+?)\s*(?:\(\s*([0-9]*\.?[0-9]+)[^)]*\))?\s*$")


def _should_skip_testing_batch_dir(name: Any) -> bool:
    """`___Testing` trap for processed-batch enumeration (delegates to `Core.batch_processor`)."""
    if "___testing" not in str(name or "").lower():
        return False
    try:
        from Core.batch_processor import should_skip_testing_batch

        return bool(should_skip_testing_batch(name))
    except Exception:
        dbg = str(os.environ.get("TABULAS_DEBUG_MODE", "") or "").strip().lower() in ("1", "true", "yes", "on")
        sbx = str(os.environ.get("APP_MODE", "") or "").strip().lower() == "sandbox"
        return not (dbg or sbx)


def _parse_scored_candidates_string(raw: Any) -> list[tuple[str, Optional[float]]]:
    """Parses `Subset(0.892) | Base(0.845)` style strings into `[(subset, score|None)]`."""
    out: list[tuple[str, Optional[float]]] = []
    for seg in str(raw or "").replace("||", "|").split("|"):
        seg_s = seg.strip()
        if not seg_s:
            continue
        m = _GUIDED_SCORED_SEG_RE.match(seg_s)
        if not m:
            continue
        name = m.group(1).strip()
        if not name:
            continue
        sc: Optional[float] = None
        if m.group(2):
            try:
                sc = float(m.group(2))
            except ValueError:
                sc = None
        out.append((name, sc))
    return out


def _static_template_url_to_abs_path(url: str, ref_dir: Optional[Path]) -> str:
    """Inverts `_to_static_template_url` back to an absolute Reference_Library path ('' if unresolvable)."""
    from urllib.parse import unquote as _url_unquote

    u = str(url or "")
    pref = "/static/templates/"
    if not u.startswith(pref) or ref_dir is None:
        return ""
    try:
        rel = _url_unquote(u[len(pref):])
        base = Path(ref_dir).resolve()
        cand = (base / rel).resolve()
        if cand.is_relative_to(base) and cand.is_file():
            return str(cand)
    except Exception:
        return ""
    return ""


def _clamp_conf(val: Any) -> float:
    try:
        f = float(val)
        if f != f:  # NaN
            return 0.0
        return round(max(0.0, min(1.0, f)), 4)
    except Exception:
        return 0.0


def build_structured_top_matches(
    *,
    set_name: str,
    card_number: str,
    player: str = "",
    chosen_subset: str = "Base",
    top3_str: str = "",
    extra_candidates: Optional[Sequence[Any]] = None,
    valid_subsets: Optional[Sequence[str]] = None,
    matched_template_front: str = "",
    rank1_confidence: Any = None,
    max_items: int = TOP_MATCHES_MAX,
    resolve_previews: bool = True,
    reference_templates_dir: Optional[Path | str] = None,
    cid_index: Optional[dict[str, Any]] = None,
    sku_id: str = "",
) -> list[dict[str, Any]]:
    """
    Builds structured Guided Review potential matches (ranks 1..`max_items`, Candidate shape C6):
    `{rank, template_path, front_image_url, set_name, subset_parallel, card_number, player,
      tcdb_id, sku_id, confidence_score, preview_exact}`.
      - Rank 1 == the current chosen identity; ranks 2.. from scored `top3_str`, then the pipeline's
        clean `parallel_candidates`, then remaining valid checklist subsets for the card number.
      - Checklist lookups are ANCHORED ON TCDB CID (`get_set_checklist_cid_index`): the subset display
        name and player come from the CID row (never truncated `[Subset]` filename prefixes).
      - `front_image_url` via the CID-first `resolve_parallel_preview` (None when no image).
    Never raises; returns `[]` for unknown cards.
    """
    try:
        set_clean = normalize_set_name(str(set_name or "").strip())
        cnum = str(card_number or "").strip().lstrip("#").strip()
        if not set_clean or set_clean in ("Unknown", "Unknown Set") or not cnum or cnum == "0":
            return []
        lim = max(1, int(max_items or TOP_MATCHES_MAX))

        parsed = _parse_scored_candidates_string(top3_str)
        sc_by_canon: dict[str, float] = {}
        for nm, sc in parsed:
            if sc is not None:
                sc_by_canon.setdefault(canonical_subset_key(nm, set_clean), float(sc))

        ordered: list[list[Any]] = []
        idx_by_canon: dict[str, int] = {}

        def _push(sub_raw: Any, sc: Optional[float]) -> None:
            sub_s = str(sub_raw or "").strip()
            if not sub_s or sub_s.lower() in ("unknown",):
                return
            ck = canonical_subset_key(sub_s, set_clean)
            if ck in idx_by_canon:
                cur = ordered[idx_by_canon[ck]]
                if cur[1] is None and sc is not None:
                    cur[1] = sc
                return
            idx_by_canon[ck] = len(ordered)
            ordered.append([sub_s, sc])

        chosen_s = str(chosen_subset or "Base").strip() or "Base"
        r1_sc: Optional[float]
        try:
            r1_sc = float(rank1_confidence) if rank1_confidence is not None and str(rank1_confidence).strip() != "" else None
        except (TypeError, ValueError):
            r1_sc = None
        if r1_sc is None:
            r1_sc = sc_by_canon.get(canonical_subset_key(chosen_s, set_clean))
        _push(chosen_s, r1_sc)
        for nm, sc in sorted(parsed, key=lambda kv: -(kv[1] if kv[1] is not None else -1.0)):
            _push(nm, sc)
        for ec in extra_candidates or []:
            nm_e = ec.get("subset") if isinstance(ec, dict) else ec
            _push(nm_e, sc_by_canon.get(canonical_subset_key(str(nm_e or ""), set_clean)))
        for vs in valid_subsets or []:
            _push(vs, None)
        ordered = ordered[:lim]

        cid_idx = cid_index
        if cid_idx is None:
            try:
                cid_idx = get_set_checklist_cid_index(set_clean)
            except Exception:
                cid_idx = {}
        cid_by_sub_cnum = (cid_idx or {}).get("cid_by_sub_cnum") or {}
        row_by_cid = (cid_idx or {}).get("row_by_cid") or {}
        cnum_n = norm(cnum)

        ref_dir: Optional[Path] = None
        if resolve_previews:
            try:
                ref_dir = _resolve_live_reference_templates_dir(reference_templates_dir)
            except Exception:
                ref_dir = None

        out: list[dict[str, Any]] = []
        for rank_i, (sub_s, sc) in enumerate(ordered, start=1):
            canon = canonical_subset_key(sub_s, set_clean)
            cid = str(cid_by_sub_cnum.get((canon, cnum_n)) or "")
            rec = row_by_cid.get(cid) if cid else None
            disp_sub = str((rec or {}).get("subset") or sub_s)
            plr = str((rec or {}).get("player") or player or "").strip()
            front_url: Optional[str] = None
            preview_exact = False
            tpath = ""
            if resolve_previews:
                try:
                    pv = resolve_parallel_preview(
                        set_clean, cnum, disp_sub, reference_templates_dir=reference_templates_dir
                    )
                    if pv.get("found") and pv.get("front_url"):
                        front_url = str(pv.get("front_url"))
                        preview_exact = bool(pv.get("exact_card_match"))
                        if preview_exact:
                            tpath = _static_template_url_to_abs_path(front_url, ref_dir)
                except Exception:
                    front_url = None
            if rank_i == 1 and not tpath and matched_template_front:
                tpath = str(matched_template_front)
            cand_sku_id = str(sku_id or "")
            if tpath and (not cid or not cand_sku_id):
                try:
                    parsed_tp = _parse_set_library_filename_any(Path(tpath).name)
                    if parsed_tp:
                        if not cid and parsed_tp.get("cid"):
                            cid = str(parsed_tp["cid"])
                        if not cand_sku_id and parsed_tp.get("sku"):
                            cand_sku_id = str(parsed_tp["sku"])
                except Exception:
                    pass
            out.append(
                {
                    "rank": rank_i,
                    "template_path": tpath,
                    "front_image_url": front_url,
                    "set_name": set_clean,
                    "subset_parallel": disp_sub,
                    "card_number": cnum,
                    "player": plr,
                    "tcdb_id": cid,
                    "sku_id": cand_sku_id,
                    "confidence_score": _clamp_conf(sc) if sc is not None else 0.0,
                    "preview_exact": preview_exact,
                }
            )
        return out
    except Exception:
        return []


def _guided_norm_candidate(raw: Any, fallback_row: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
    """Sanitizes a client/stored candidate dict into the C6 Candidate shape."""
    if not isinstance(raw, dict):
        return None
    fr = fallback_row if isinstance(fallback_row, dict) else {}
    set_n = normalize_set_name(str(raw.get("set_name") or raw.get("Set") or fr.get("Set") or "").strip())
    cnum = str(raw.get("card_number") or raw.get("Card_Number") or fr.get("Card_Number") or "").strip().lstrip("#")
    sub = str(raw.get("subset_parallel") or raw.get("Subset_Parallel") or "Base").strip() or "Base"
    if not set_n or not cnum:
        return None
    tcdb_id = str(raw.get("tcdb_id") or "").strip()
    plr = str(raw.get("player") or raw.get("Player") or "").strip()
    if tcdb_id:
        try:
            rec = (get_set_checklist_cid_index(set_n).get("row_by_cid") or {}).get(clean_valid_tcdb_cid(tcdb_id))
            if rec:
                sub = str(rec.get("subset") or sub)
                cnum = str(rec.get("card_number") or cnum)
                plr = plr or str(rec.get("player") or "")
        except Exception:
            pass
    try:
        rank_v = int(raw.get("rank") or 0)
    except (TypeError, ValueError):
        rank_v = 0
    fiu = raw.get("front_image_url")
    return {
        "rank": rank_v,
        "template_path": str(raw.get("template_path") or ""),
        "front_image_url": str(fiu) if fiu else None,
        "set_name": set_n,
        "subset_parallel": sub,
        "card_number": cnum,
        "player": plr or str(fr.get("Player") or ""),
        "tcdb_id": tcdb_id,
        "sku_id": str(raw.get("sku_id") or ""),
        "confidence_score": _clamp_conf(raw.get("confidence_score")),
        "preview_exact": bool(raw.get("preview_exact", False)),
    }


def _candidate_identity_key(cand: dict[str, Any]) -> tuple[str, str, str, str]:
    from Core.copy_stacker import stack_identity_key

    return stack_identity_key(
        {
            "Set": cand.get("set_name"),
            "Subset_Parallel": cand.get("subset_parallel"),
            "Card_Number": cand.get("card_number"),
            "Player": cand.get("player"),
        }
    )


def _candidate_ident_no_player(cand: dict[str, Any]) -> tuple[str, str, str]:
    k = _candidate_identity_key(cand)
    return (k[0], k[1], k[2])


def _row_ident_no_player(row: dict[str, Any]) -> tuple[str, str, str]:
    from Core.copy_stacker import stack_identity_key

    k = stack_identity_key(row)
    return (k[0], k[1], k[2])


def _guided_resolve_batch_dir(batches_dir: Path | str, b_name: str) -> Optional[Path]:
    try:
        root = Path(batches_dir).resolve()
        bn = str(b_name or "").strip()
        if not bn:
            return None
        cand = (root / bn).resolve()
        if cand.is_relative_to(root) and cand.is_dir() and (cand / "Batch_Inventory_Manifest.csv").is_file():
            return cand
    except Exception:
        return None
    return None


def _guided_build_top_from_row(row: dict[str, Any], m_entry: dict[str, Any], *, resolve_previews: bool = True) -> list[dict[str, Any]]:
    vs_raw = str(row.get("Valid_Checklist_Subsets") or "")
    return build_structured_top_matches(
        set_name=str(row.get("Set") or ""),
        card_number=str(row.get("Card_Number") or ""),
        player=str(row.get("Player") or ""),
        chosen_subset=str(row.get("Subset_Parallel") or "Base"),
        top3_str=str(row.get("Top_3_Template_Candidates") or ""),
        valid_subsets=[s.strip() for s in vs_raw.split("|") if s.strip()],
        matched_template_front=str(row.get("Matched_Template_Front") or ""),
        rank1_confidence=row.get("Template_Similarity"),
        resolve_previews=resolve_previews,
    )


def _guided_aligned_matches(row: dict[str, Any], m_entry: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Returns `[active(rank1), candidates rank2..5]` aligned with the row's CURRENT identity
    (rebuilding from the manifest when `top_matches` is absent or stale after user edits).
    """
    stored = [c for c in (m_entry.get("top_matches") or []) if isinstance(c, dict)]
    cands = [_guided_norm_candidate(c, row) for c in stored]
    cands = [c for c in cands if c]
    if not cands:
        cands = _guided_build_top_from_row(row, m_entry)
    if not cands:
        return []
    row_key = _row_ident_no_player(row)
    active_idx = next((i for i, c in enumerate(cands) if _candidate_ident_no_player(c) == row_key), None)
    if active_idx is None:
        rebuilt = _guided_build_top_from_row(row, m_entry)
        active = rebuilt[0] if rebuilt else None
        if active is None:
            return []
        rest = [c for c in cands if _candidate_ident_no_player(c) != row_key]
        merged = [active] + rest
    else:
        merged = [cands[active_idx]] + [c for i, c in enumerate(cands) if i != active_idx]
    seen: set[tuple[str, str, str]] = set()
    uniq: list[dict[str, Any]] = []
    for c in merged:
        k = _candidate_ident_no_player(c)
        if k in seen:
            continue
        seen.add(k)
        uniq.append(dict(c))
    uniq = uniq[:TOP_MATCHES_MAX]
    for i, c in enumerate(uniq, start=1):
        c["rank"] = i
    return uniq


def _guided_presweep_sidecar(b_dir: Path) -> dict[str, Any]:
    try:
        p = b_dir / GUIDED_PRESWEEP_SIDECAR
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _guided_pre_cluster_id(row: dict[str, Any], m_entry: dict[str, Any], sidecar: dict[str, Any]) -> Optional[str]:
    pc = m_entry.get("pre_cluster_id") if isinstance(m_entry, dict) else None
    if pc:
        return str(pc)
    if not sidecar:
        return None
    by_sk = sidecar.get("by_source_key") or {}
    by_fn = sidecar.get("by_front_name") or {}
    sk = str(row.get("Source_PDF") or "").strip().lower()
    if sk and by_sk.get(sk):
        return str(by_sk[sk])
    rf = str((m_entry or {}).get("raw_front_path") or "").strip()
    if rf:
        fn = Path(rf).name.lower()
        if by_fn.get(fn):
            return str(by_fn[fn])
    return None


def _guided_stack_id(row: dict[str, Any], m_entry: Optional[dict[str, Any]]) -> str:
    return str(row.get("Stack_ID") or (m_entry or {}).get("stack_id") or "").strip()


def _guided_rebalance_stack(rows: list[dict[str, Any]], items_meta: dict[str, dict], stack_id: str, b_name: str) -> list[str]:
    """Re-sequences a Copy Stack in exact physical Scan_Order (leader = earliest); returns touched SKUs."""
    if not stack_id:
        return []
    members = sorted(
        [(i, r) for i, r in enumerate(rows) if _guided_stack_id(r, items_meta.get(str(r.get("SKU") or "").strip())) == stack_id],
        key=lambda pr: _row_scan_order_tuple(pr[1], pr[0]),
    )
    cnt = len(members)
    touched: list[str] = []
    for seq_i, (_, r) in enumerate(members, start=1):
        sk = str(r.get("SKU") or "").strip()
        role = "leader" if seq_i == 1 else "member"
        r["Stack_ID"] = stack_id
        r["Stack_Role"] = role
        r["Stack_Count"] = str(cnt)
        r["Stack_Seq"] = str(seq_i)
        m = items_meta.setdefault(sk, {"sku": sk, "batch_name": b_name})
        m["stack_id"] = stack_id
        m["stack_role"] = role
        m["stack_count"] = cnt
        m["stack_seq"] = seq_i
        touched.append(sk)
    return touched


def _guided_apply_identity(
    b_dir: Path,
    row: dict[str, Any],
    m_entry: dict[str, Any],
    cand: dict[str, Any],
    *,
    applied_rank: int = 0,
) -> None:
    """Applies a Candidate identity onto a manifest row + meta (manual override, own SKU files kept)."""
    row["Set"] = str(cand.get("set_name") or row.get("Set") or "")
    row["Subset_Parallel"] = str(cand.get("subset_parallel") or "Base")
    row["Card_Number"] = f"#{str(cand.get('card_number') or '').lstrip('#')}"
    if str(cand.get("player") or "").strip():
        row["Player"] = str(cand.get("player")).strip()
    try:
        from Core.database import resolve_checklist_attributes

        chk_attr = resolve_checklist_attributes(row["Set"], row["Card_Number"], row["Subset_Parallel"])
        if chk_attr.get("found"):
            row["Print_Run"] = str(chk_attr.get("Print_Run") or "")
            row["Attributes"] = str(chk_attr.get("Attributes") or "")
            row["Is_Auto"] = "True" if chk_attr["Is_Auto"] else "False"
            row["Auto_Type"] = str(chk_attr.get("Auto_Type") or "")
            row["Is_Relic"] = "True" if chk_attr["Is_Relic"] else "False"
            row["Relic_Type"] = str(chk_attr.get("Relic_Type") or "")
            row["Is_Rookie"] = "True" if chk_attr["Is_Rookie"] else "False"
    except Exception:
        pass
    row["Manual_Override"] = "True"
    row["Unknown_Card"] = "False"
    m_entry["manual_override"] = True
    m_entry["unknown_card"] = False
    m_entry["stack_discrepancy"] = False
    m_entry["stack_discrepancy_score"] = None
    m_entry["guided_applied_match"] = {
        "rank": int(applied_rank or cand.get("rank") or 0),
        "tcdb_id": str(cand.get("tcdb_id") or ""),
        "subset_parallel": row["Subset_Parallel"],
        "applied_at": datetime.now().isoformat(timespec="seconds"),
    }
    # Promote applied candidate to rank 1 in the persisted structured list
    cur_top = [c for c in (m_entry.get("top_matches") or []) if isinstance(c, dict)]
    cand_key = _candidate_ident_no_player(cand)
    new_top = [dict(cand)] + [dict(c) for c in cur_top if _candidate_ident_no_player(_guided_norm_candidate(c, row) or c) != cand_key]
    new_top = new_top[:TOP_MATCHES_MAX]
    for i, c in enumerate(new_top, start=1):
        c["rank"] = i
    m_entry["top_matches"] = new_top
    _sync_member_filenames_preserving_own_assets(
        b_dir,
        row,
        m_entry,
        set_name=row["Set"],
        subset_name=row["Subset_Parallel"],
        card_number=row["Card_Number"],
        player_name=str(row.get("Player") or "Unknown Player"),
    )


# ------------------------------ Undo stack IO ---------------------------------
def _guided_load_undo_entries(b_dir: Path) -> list[dict[str, Any]]:
    p = b_dir / GUIDED_UNDO_STACK_FILENAME
    try:
        if not p.is_file():
            return []
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        ents = data.get("entries") if isinstance(data, dict) else data
        return [e for e in (ents or []) if isinstance(e, dict)]
    except Exception:
        return []


def _guided_save_undo_entries(b_dir: Path, entries: list[dict[str, Any]]) -> None:
    trimmed = list(entries)[-GUIDED_UNDO_MAX_DEPTH:]
    payload = json.dumps(
        {"schema_version": 1, "max_depth": GUIDED_UNDO_MAX_DEPTH, "entries": trimmed},
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    _fast_locked_write_bytes(b_dir / GUIDED_UNDO_STACK_FILENAME, payload)


def _guided_push_undo(
    b_dir: Path,
    b_name: str,
    action: str,
    fieldnames_before: list[str],
    rows_before: list[dict[str, Any]],
    meta_before: dict[str, dict],
    rows_after: list[dict[str, Any]],
    meta_after: dict[str, dict],
    extra: Optional[dict[str, Any]] = None,
) -> tuple[str, list[str]]:
    """Diffs pre/post state and pushes a bounded undo entry holding ONLY changed SKUs' snapshots."""
    before_by = {str(r.get("SKU") or "").strip(): r for r in rows_before if str(r.get("SKU") or "").strip()}
    after_by = {str(r.get("SKU") or "").strip(): r for r in rows_after if str(r.get("SKU") or "").strip()}
    changed: list[str] = []
    for sk in after_by:
        if before_by.get(sk) != after_by.get(sk) or meta_before.get(sk) != meta_after.get(sk):
            changed.append(sk)
    token = f"gu_{int(time.time() * 1000)}_{os.getpid() % 1000:03d}_{len(changed)}"
    entry = {
        "undo_token": token,
        "action": str(action),
        "batch": b_name,
        "skus": changed,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "created_ts": time.time(),
        "fieldnames_before": list(fieldnames_before),
        "rows_before": {sk: dict(before_by[sk]) for sk in changed if sk in before_by},
        "meta_before": {sk: (copy.deepcopy(meta_before[sk]) if sk in meta_before else None) for sk in changed},
        "extra": dict(extra or {}),
    }
    ents = _guided_load_undo_entries(b_dir)
    ents.append(entry)
    _guided_save_undo_entries(b_dir, ents)
    return token, changed


def _guided_sqlite_sync_safe(b_name: str, rows: list[dict[str, Any]], items_meta: dict[str, dict], skus: Sequence[str], db_path: Optional[Path]) -> None:
    try:
        by_sku = {str(r.get("SKU") or "").strip(): r for r in rows if str(r.get("SKU") or "").strip()}
        _sync_sqlite_stack_rows(b_name, by_sku, items_meta, list(skus), db_path=db_path)
    except Exception:
        pass


def _guided_pre_cluster_map(b_dir: Path, rows: list[dict[str, Any]], items_meta: dict[str, dict]) -> dict[str, Optional[str]]:
    side = _guided_presweep_sidecar(b_dir)
    out: dict[str, Optional[str]] = {}
    for r in rows:
        sk = str(r.get("SKU") or "").strip()
        if sk:
            out[sk] = _guided_pre_cluster_id(r, items_meta.get(sk) or {}, side)
    return out


# ------------------------------ Public operations ------------------------------
def guided_get_potential_matches(batches_dir: Path | str, b_name: str, sku: str) -> tuple[int, dict[str, Any]]:
    """`GET /api/review/guided/potential-matches` (C6)."""
    b_dir = _guided_resolve_batch_dir(batches_dir, b_name)
    sku_s = str(sku or "").strip()
    if b_dir is None or not sku_s:
        return 404, {"ok": False, "error": "batch_not_found", "message": f"Batch not found: {b_name}"}
    _, rows = read_manifest_csv_rows(b_dir / "Batch_Inventory_Manifest.csv")
    items_meta = load_batch_items_metadata(b_dir)
    row = next((r for r in rows if str(r.get("SKU") or "").strip() == sku_s), None)
    if row is None:
        return 404, {"ok": False, "error": "sku_not_found", "message": f"SKU '{sku_s}' not found in '{b_name}'"}
    m_entry = items_meta.get(sku_s) or {}
    aligned = _guided_aligned_matches(row, m_entry)
    active = aligned[0] if aligned else None
    cands = aligned[1:]

    pc_map = _guided_pre_cluster_map(b_dir, rows, items_meta)
    pc_id = pc_map.get(sku_s)
    stack_id = _guided_stack_id(row, m_entry) or None
    stack_size = (
        sum(1 for r in rows if _guided_stack_id(r, items_meta.get(str(r.get("SKU") or "").strip())) == stack_id)
        if stack_id
        else 1
    )

    # Pre-cluster prioritization: identities the user already confirmed on visually-similar siblings
    if pc_id and active is not None:
        active_key = _candidate_ident_no_player(active)
        hint_keys: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
        for r in rows:
            sk = str(r.get("SKU") or "").strip()
            if not sk or sk == sku_s or pc_map.get(sk) != pc_id:
                continue
            mm = items_meta.get(sk) or {}
            if not (bool(mm.get("manual_override")) or _parse_bool_flag(r.get("Manual_Override"))):
                continue
            k = _row_ident_no_player(r)
            if k != active_key and all(k != hk for hk, _ in hint_keys):
                hint_keys.append((k, r))
        for hk, hr in reversed(hint_keys):
            idx = next((i for i, c in enumerate(cands) if _candidate_ident_no_player(c) == hk), None)
            if idx is not None:
                c = cands.pop(idx)
            else:
                built = build_structured_top_matches(
                    set_name=str(hr.get("Set") or ""),
                    card_number=str(hr.get("Card_Number") or ""),
                    player=str(hr.get("Player") or ""),
                    chosen_subset=str(hr.get("Subset_Parallel") or "Base"),
                    max_items=1,
                )
                if not built:
                    continue
                c = built[0]
            c["pre_cluster_hint"] = True
            cands.insert(0, c)
        cands = cands[: TOP_MATCHES_MAX - 1]
        for i, c in enumerate(cands, start=2):
            c["rank"] = i

    return 200, {
        "ok": True,
        "batch": b_name,
        "sku": sku_s,
        "active": active,
        "candidates": cands,
        "stack_id": stack_id,
        "stack_size": int(stack_size),
        "pre_cluster_id": pc_id,
    }


def guided_apply_match(
    batches_dir: Path | str,
    b_name: str,
    sku: str,
    *,
    rank: Any = None,
    candidate: Optional[dict[str, Any]] = None,
    scope: str = "single",
    db_path: Optional[Path] = None,
    embed_fn: Optional[Callable] = None,
) -> tuple[int, dict[str, Any]]:
    """
    `POST /api/review/guided/apply-match` (C6).
      - `scope="single"`: applies the candidate to `sku` only. If it now diverges from its Copy Stack
        consensus (or it was a singleton), it is auto-bumped: merged into an existing stack with the
        same identity (closest by scan order) or detached to a standalone stack. `Scan_Order` /
        `queue_order` / `scan_index` are NEVER modified.
      - `scope="stack"`: applies the candidate to every stack member (each keeps its own SKU/files),
        then fast-verifies remaining members against the new parallel reference front (DINOv2 /
        phash cosine + inner-border HSV/LAB delta) and flags low-similarity members
        `stack_discrepancy: true` with `stack_discrepancy_score`.
      - Pushes one bounded undo entry (pre-edit snapshots of all changed rows + meta).
    """
    from Core.copy_stacker import make_stack_id, stack_identity_key, verify_stack_members_against_reference

    scope_s = str(scope or "single").strip().lower()
    if scope_s not in ("single", "stack"):
        return 400, {"ok": False, "error": "invalid_scope", "message": "scope must be 'single' or 'stack'"}
    b_dir = _guided_resolve_batch_dir(batches_dir, b_name)
    sku_s = str(sku or "").strip()
    if b_dir is None or not sku_s:
        return 404, {"ok": False, "error": "batch_not_found", "message": f"Batch not found: {b_name}"}
    man_p = b_dir / "Batch_Inventory_Manifest.csv"

    # Resolve the chosen candidate
    st_pm, pm = guided_get_potential_matches(batches_dir, b_name, sku_s)
    if st_pm != 200:
        return st_pm, pm
    chosen: Optional[dict[str, Any]] = None
    if isinstance(candidate, dict) and candidate:
        _, rows_peek = read_manifest_csv_rows(man_p)
        row_peek = next((r for r in rows_peek if str(r.get("SKU") or "").strip() == sku_s), {})
        chosen = _guided_norm_candidate(candidate, row_peek)
    elif rank is not None:
        try:
            rank_i = int(rank)
        except (TypeError, ValueError):
            rank_i = -1
        pool = ([pm.get("active")] if pm.get("active") else []) + list(pm.get("candidates") or [])
        chosen = next((dict(c) for c in pool if int(c.get("rank") or 0) == rank_i), None)
    if not chosen:
        return 400, {"ok": False, "error": "invalid_candidate", "message": "Provide rank (2..5) or a candidate object."}
    applied_rank = int(chosen.get("rank") or 0)

    bumped: list[dict[str, Any]] = []
    member_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    ref_path: Optional[str] = None
    ref_is_template = True
    with _batch_manifest_atomic_lock(b_dir):
        fieldnames, rows = read_manifest_csv_rows(man_p)
        fieldnames = _ensure_stack_columns_in_fieldnames(fieldnames)
        for extra_col in ("Stack_Detached", "Manual_Override"):
            if extra_col not in fieldnames:
                fieldnames.append(extra_col)
        items_meta = load_batch_items_metadata(b_dir)
        fieldnames_before = list(fieldnames)
        rows_before = copy.deepcopy(rows)
        meta_before = copy.deepcopy(items_meta)

        target = next((r for r in rows if str(r.get("SKU") or "").strip() == sku_s), None)
        if target is None:
            return 404, {"ok": False, "error": "sku_not_found", "message": f"SKU '{sku_s}' not found"}
        m_t = items_meta.setdefault(sku_s, {"sku": sku_s, "batch_name": b_name})
        old_sid = _guided_stack_id(target, m_t)
        stack_rows = [
            r for r in rows
            if old_sid and _guided_stack_id(r, items_meta.get(str(r.get("SKU") or "").strip())) == old_sid
        ]
        others = [r for r in stack_rows if str(r.get("SKU") or "").strip() != sku_s]

        if scope_s == "stack":
            for r in stack_rows or [target]:
                sk = str(r.get("SKU") or "").strip()
                mm = items_meta.setdefault(sk, {"sku": sk, "batch_name": b_name})
                _guided_apply_identity(b_dir, r, mm, chosen, applied_rank=applied_rank)
                if sk != sku_s:
                    member_pairs.append((dict(r), dict(mm)))
            tp = str(chosen.get("template_path") or "")
            if tp and Path(tp).is_file():
                ref_path, ref_is_template = tp, True
            else:
                try:
                    from Core.copy_stacker import _guided_front_source_path

                    own = _guided_front_source_path(b_dir, target, m_t)
                except Exception:
                    own = None
                ref_path, ref_is_template = (str(own) if own else None), False
        else:
            _guided_apply_identity(b_dir, target, m_t, chosen, applied_rank=applied_rank)
            new_key = stack_identity_key(target)
            consensus_key = None
            if others:
                lead = next((r for r in others if str(r.get("Stack_Role") or "") == "leader"), others[0])
                consensus_key = stack_identity_key(lead)
            diverges = consensus_key is not None and consensus_key != new_key
            if diverges or not others:
                # Find an existing matching stack (closest by scan order) outside the old stack
                tgt_so = _row_scan_order_tuple(target, rows.index(target))[0]
                best_sid, best_dist = "", None
                for i_r, r in enumerate(rows):
                    sk_r = str(r.get("SKU") or "").strip()
                    sid_r = _guided_stack_id(r, items_meta.get(sk_r))
                    if not sid_r or sid_r == old_sid or sk_r == sku_s:
                        continue
                    if stack_identity_key(r) != new_key:
                        continue
                    dist = abs(_row_scan_order_tuple(r, i_r)[0] - tgt_so)
                    if best_dist is None or dist < best_dist:
                        best_sid, best_dist = sid_r, dist
                if best_sid:
                    target["Stack_ID"] = best_sid
                    target["Stack_Detached"] = ""
                    m_t["stack_id"] = best_sid
                    m_t["stack_detached"] = False
                    _guided_rebalance_stack(rows, items_meta, best_sid, b_name)
                    if old_sid:
                        _guided_rebalance_stack(rows, items_meta, old_sid, b_name)
                    bumped.append({
                        "sku": sku_s,
                        "scan_order_index": tgt_so,
                        "new_stack_id": None,
                        "merged_into_stack_id": best_sid,
                    })
                elif diverges:
                    fresh = make_stack_id(b_name, sku_s, suffix=f"gr{int(time.time() * 1000) % 100000}")
                    target["Stack_ID"] = fresh
                    target["Stack_Detached"] = "True"
                    m_t["stack_id"] = fresh
                    m_t["stack_detached"] = True
                    _guided_rebalance_stack(rows, items_meta, fresh, b_name)
                    if old_sid:
                        _guided_rebalance_stack(rows, items_meta, old_sid, b_name)
                    bumped.append({
                        "sku": sku_s,
                        "scan_order_index": tgt_so,
                        "new_stack_id": fresh,
                        "merged_into_stack_id": None,
                    })

        write_manifest_csv_rows(man_p, fieldnames, rows)
        save_batch_items_metadata(b_dir, items_meta)
        token, changed = _guided_push_undo(
            b_dir, b_name, f"apply_match_{scope_s}", fieldnames_before, rows_before, meta_before, rows, items_meta,
            extra={"applied_rank": applied_rank, "tcdb_id": str(chosen.get("tcdb_id") or "")},
        )
        _guided_sqlite_sync_safe(b_name, rows, items_meta, changed, db_path)

    # Stack-scope visual re-validation (outside the lock; images only)
    discrepancies: list[dict[str, Any]] = []
    if scope_s == "stack" and member_pairs and ref_path:
        ver = verify_stack_members_against_reference(
            b_dir, member_pairs, reference_path=ref_path, reference_is_template=ref_is_template, embed_fn=embed_fn
        )
        if ver:
            with _batch_manifest_atomic_lock(b_dir):
                items_meta2 = load_batch_items_metadata(b_dir)
                for v in ver:
                    sk_v = str(v.get("sku") or "")
                    if not sk_v:
                        continue
                    mm2 = items_meta2.setdefault(sk_v, {"sku": sk_v, "batch_name": b_name})
                    mm2["stack_discrepancy"] = bool(v.get("stack_discrepancy"))
                    mm2["stack_discrepancy_score"] = v.get("similarity")
                    if v.get("stack_discrepancy"):
                        discrepancies.append({"sku": sk_v, "similarity": v.get("similarity"), "stack_discrepancy": True})
                save_batch_items_metadata(b_dir, items_meta2)

    _, final_rows = read_manifest_csv_rows(man_p)
    final_meta = load_batch_items_metadata(b_dir)
    final_row = next((r for r in final_rows if str(r.get("SKU") or "").strip() == sku_s), None) or {}
    pc_map = _guided_pre_cluster_map(b_dir, final_rows, final_meta)
    pc_id = pc_map.get(sku_s)
    new_sid = _guided_stack_id(final_row, final_meta.get(sku_s))
    pc_sibs = [
        sk for sk, pc in pc_map.items()
        if pc_id and pc == pc_id and sk != sku_s
        and _guided_stack_id(next((r for r in final_rows if str(r.get("SKU") or "").strip() == sk), {}), final_meta.get(sk)) != new_sid
    ]
    applied_out = dict(chosen)
    applied_out["rank"] = 1
    hydrated_card = hydrate_card_dict(final_row, b_name, final_meta.get(sku_s))
    try:
        enrich_batch_cards_for_guided_review(b_dir, b_name, [hydrated_card], final_meta)
    except Exception:
        pass
    return 200, {
        "ok": True,
        "batch": b_name,
        "sku": sku_s,
        "scope": scope_s,
        "undo_token": token,
        "applied": applied_out,
        "bumped": bumped,
        "discrepancies": discrepancies,
        "pre_cluster_id": pc_id,
        "pre_cluster_siblings": pc_sibs,
        "card": hydrated_card,
    }


def guided_split_card(batches_dir: Path | str, b_name: str, sku: str, *, db_path: Optional[Path] = None) -> tuple[int, dict[str, Any]]:
    """`POST /api/review/guided/split` (C6): detaches `sku` from its Copy Stack (identity unchanged)."""
    from Core.copy_stacker import make_stack_id

    b_dir = _guided_resolve_batch_dir(batches_dir, b_name)
    sku_s = str(sku or "").strip()
    if b_dir is None or not sku_s:
        return 404, {"ok": False, "error": "batch_not_found", "message": f"Batch not found: {b_name}"}
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    with _batch_manifest_atomic_lock(b_dir):
        fieldnames, rows = read_manifest_csv_rows(man_p)
        fieldnames = _ensure_stack_columns_in_fieldnames(fieldnames)
        if "Stack_Detached" not in fieldnames:
            fieldnames.append("Stack_Detached")
        items_meta = load_batch_items_metadata(b_dir)
        fieldnames_before, rows_before, meta_before = list(fieldnames), copy.deepcopy(rows), copy.deepcopy(items_meta)
        target = next((r for r in rows if str(r.get("SKU") or "").strip() == sku_s), None)
        if target is None:
            return 404, {"ok": False, "error": "sku_not_found", "message": f"SKU '{sku_s}' not found"}
        m_t = items_meta.setdefault(sku_s, {"sku": sku_s, "batch_name": b_name})
        old_sid = _guided_stack_id(target, m_t)
        size = sum(1 for r in rows if old_sid and _guided_stack_id(r, items_meta.get(str(r.get("SKU") or "").strip())) == old_sid)
        if size <= 1:
            return 409, {"ok": False, "error": "not_in_stack", "message": f"SKU '{sku_s}' is not part of a multi-card stack."}
        fresh = make_stack_id(b_name, sku_s, suffix=f"sp{int(time.time() * 1000) % 100000}")
        target["Stack_ID"] = fresh
        target["Stack_Detached"] = "True"
        m_t["stack_id"] = fresh
        m_t["stack_detached"] = True
        m_t["stack_discrepancy"] = False
        _guided_rebalance_stack(rows, items_meta, fresh, b_name)
        _guided_rebalance_stack(rows, items_meta, old_sid, b_name)
        write_manifest_csv_rows(man_p, fieldnames, rows)
        save_batch_items_metadata(b_dir, items_meta)
        token, changed = _guided_push_undo(b_dir, b_name, "split", fieldnames_before, rows_before, meta_before, rows, items_meta)
        _guided_sqlite_sync_safe(b_name, rows, items_meta, changed, db_path)
    return 200, {
        "ok": True,
        "batch": b_name,
        "sku": sku_s,
        "undo_token": token,
        "bumped": [{
            "sku": sku_s,
            "scan_order_index": _row_scan_order_tuple(target, rows.index(target))[0],
            "new_stack_id": fresh,
            "merged_into_stack_id": None,
        }],
    }


def _guided_iter_batch_dirs_with_undo(batches_dir: Path | str) -> list[Path]:
    out: list[Path] = []
    try:
        root = Path(batches_dir)
        if not root.is_dir():
            return []
        for d in root.iterdir():
            if d.is_dir() and not _should_skip_testing_batch_dir(d.name) and (d / GUIDED_UNDO_STACK_FILENAME).is_file():
                out.append(d)
    except Exception:
        return out
    return out


def guided_undo_stack_listing(batches_dir: Path | str, b_name: Optional[str] = None) -> tuple[int, dict[str, Any]]:
    """`GET /api/review/guided/undo-stack[?batch=]` (C6) — most recent first, bounded to 50."""
    dirs: list[Path] = []
    if str(b_name or "").strip():
        bd = _guided_resolve_batch_dir(batches_dir, str(b_name))
        if bd is None:
            return 404, {"ok": False, "error": "batch_not_found", "message": f"Batch not found: {b_name}"}
        dirs = [bd]
    else:
        dirs = _guided_iter_batch_dirs_with_undo(batches_dir)
    all_e: list[dict[str, Any]] = []
    for d in dirs:
        for e in _guided_load_undo_entries(d):
            all_e.append(e)
    all_e.sort(key=lambda e: float(e.get("created_ts") or 0.0), reverse=True)
    all_e = all_e[:GUIDED_UNDO_MAX_DEPTH]
    return 200, {
        "ok": True,
        "depth": len(all_e),
        "entries": [
            {
                "undo_token": e.get("undo_token"),
                "action": e.get("action"),
                "batch": e.get("batch"),
                "skus": list(e.get("skus") or []),
                "created_at": e.get("created_at"),
            }
            for e in all_e
        ],
    }


def guided_undo(batches_dir: Path | str, b_name: Optional[str] = None, *, db_path: Optional[Path] = None) -> tuple[int, dict[str, Any]]:
    """`POST /api/review/guided/undo` (C6): reverts the most recent Guided Review edit in one call."""
    if str(b_name or "").strip():
        bd = _guided_resolve_batch_dir(batches_dir, str(b_name))
        if bd is None:
            return 404, {"ok": False, "error": "batch_not_found", "message": f"Batch not found: {b_name}"}
        cand_dirs = [bd]
    else:
        cand_dirs = _guided_iter_batch_dirs_with_undo(batches_dir)
    best_dir, best_ts = None, None
    for d in cand_dirs:
        ents = _guided_load_undo_entries(d)
        if ents:
            ts = float(ents[-1].get("created_ts") or 0.0)
            if best_ts is None or ts > best_ts:
                best_dir, best_ts = d, ts
    if best_dir is None:
        return 404, {"ok": False, "error": "undo_stack_empty", "message": "Nothing to undo."}

    man_p = best_dir / "Batch_Inventory_Manifest.csv"
    with _batch_manifest_atomic_lock(best_dir):
        ents = _guided_load_undo_entries(best_dir)
        if not ents:
            return 404, {"ok": False, "error": "undo_stack_empty", "message": "Nothing to undo."}
        entry = ents.pop()
        fieldnames, rows = read_manifest_csv_rows(man_p)
        items_meta = load_batch_items_metadata(best_dir)
        fb = [str(f) for f in (entry.get("fieldnames_before") or [])]
        merged_fields = list(fieldnames) + [f for f in fb if f not in fieldnames]
        rows_before = entry.get("rows_before") or {}
        meta_before = entry.get("meta_before") or {}
        for i, r in enumerate(rows):
            sk = str(r.get("SKU") or "").strip()
            if sk not in rows_before:
                continue
            prev = dict(rows_before[sk])
            # Revert any working-file renames performed by identity sync
            for col in ("Front_File", "Back_File", "Corners_File"):
                cur_fn = str(r.get(col) or "").strip()
                old_fn = str(prev.get(col) or "").strip()
                if cur_fn and old_fn and cur_fn != old_fn:
                    src_p, dst_p = best_dir / cur_fn, best_dir / old_fn
                    is_case_only_u = cur_fn.lower() == old_fn.lower()
                    try:
                        if src_p.is_file() and (is_case_only_u or not dst_p.exists()):
                            case_safe_rename_path(src_p, dst_p)
                    except OSError:
                        pass
            rows[i] = {k: prev.get(k, "") for k in merged_fields}
        for sk, mb in meta_before.items():
            if mb is None:
                items_meta.pop(sk, None)
            else:
                items_meta[sk] = mb
        write_manifest_csv_rows(man_p, merged_fields, rows)
        save_batch_items_metadata(best_dir, items_meta)
        _guided_save_undo_entries(best_dir, ents)
        _guided_sqlite_sync_safe(str(entry.get("batch") or best_dir.name), rows, items_meta, list(entry.get("skus") or []), db_path)
    return 200, {
        "ok": True,
        "undone": {
            "undo_token": entry.get("undo_token"),
            "action": entry.get("action"),
            "batch": entry.get("batch") or best_dir.name,
            "skus": list(entry.get("skus") or []),
        },
        "remaining": len(ents),
    }


def bulk_update_batch_cards(
    b_dir: Path,
    b_name: str,
    skus: Sequence[str],
    fields: Mapping[str, Any],
    *,
    apply_to_stack: bool = False,
) -> dict[str, Any]:
    """
    Atomic single-write bulk updater for Uncommitted Batch Review.
    Reads `Batch_Inventory_Manifest.csv` & `items_meta.json` ONCE under `_batch_manifest_atomic_lock`,
    applies `fields` across all target SKUs (plus Copy-Stack siblings when `apply_to_stack=True`),
    and persists both files ONCE atomically.
    """
    b_dir = Path(b_dir)
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    if not man_p.is_file():
        return {"ok": False, "success": False, "error": f"Batch manifest not found: {b_name}"}

    target_skus = {str(s or "").strip() for s in (skus or []) if str(s or "").strip()}
    if not target_skus:
        return {"ok": False, "success": False, "error": "No target SKUs provided."}

    f_map = dict(fields or {})
    has_set = any(k in f_map for k in ("Set", "set"))
    raw_set = str(f_map.get("Set") if "Set" in f_map else (f_map.get("set") or "")).strip()
    has_sub = any(k in f_map for k in ("Subset_Parallel", "Subset", "Parallel", "subset"))
    raw_sub = str(
        f_map.get("Subset_Parallel")
        if "Subset_Parallel" in f_map
        else (f_map.get("Subset") if "Subset" in f_map else (f_map.get("Parallel") if "Parallel" in f_map else (f_map.get("subset") or "")))
    ).strip()
    has_attr = any(k in f_map for k in ("Attributes", "attributes"))
    raw_attr = str(f_map.get("Attributes") if "Attributes" in f_map else (f_map.get("attributes") or "")).strip()
    clear_pr_flag = bool(f_map.get("clearPrintRun") or f_map.get("clear_print_run"))
    has_pr = clear_pr_flag or any(k in f_map for k in ("Print_Run", "Print Run", "print_run", "printRun"))
    raw_pr = "" if clear_pr_flag else str(
        f_map.get("Print_Run")
        if "Print_Run" in f_map
        else (f_map.get("Print Run") if "Print Run" in f_map else (f_map.get("print_run") if "print_run" in f_map else (f_map.get("printRun") or "")))
    ).strip()

    has_review = any(k in f_map for k in ("Needs_Review", "needs_review", "review_status", "reviewStatus"))
    raw_rev = (
        f_map.get("Needs_Review")
        if "Needs_Review" in f_map
        else (
            f_map.get("needs_review")
            if "needs_review" in f_map
            else (f_map.get("review_status") if "review_status" in f_map else f_map.get("reviewStatus"))
        )
    )
    rev_str = str(raw_rev or "").strip().lower()
    rev_is_confirmed = rev_str in ("false", "0", "no", "confirmed", "ready", "ok")

    updated_skus: list[str] = []
    stack_expanded_count = 0
    renamed_count = 0
    tax_memo: dict[tuple[str, str, str], tuple[str, int]] = {}

    with _batch_manifest_atomic_lock(b_dir):
        fieldnames, rows = read_manifest_csv_rows(man_p)
        items_meta = load_batch_items_metadata(b_dir)

        effective_skus = set(target_skus)
        if apply_to_stack:
            selected_stacks: set[str] = set()
            for r in rows:
                sk = str(r.get("SKU") or "").strip()
                if sk in target_skus:
                    m_e = items_meta.get(sk) or {}
                    sid = str(r.get("Stack_ID") or m_e.get("stack_id") or "").strip()
                    if sid:
                        selected_stacks.add(sid)
            if selected_stacks:
                for r in rows:
                    sk = str(r.get("SKU") or "").strip()
                    if not sk or sk in effective_skus:
                        continue
                    m_e = items_meta.get(sk) or {}
                    sid = str(r.get("Stack_ID") or m_e.get("stack_id") or "").strip()
                    if sid and sid in selected_stacks:
                        effective_skus.add(sk)
                        stack_expanded_count += 1

        for extra_col in ("Subset_Parallel", "Manual_Override", "Print_Run", "Attributes", "Needs_Review", "Subset_Family", "Subset_Tier"):
            if extra_col not in fieldnames:
                fieldnames.append(extra_col)

        for row in rows:
            sku = str(row.get("SKU") or "").strip()
            if not sku or sku not in effective_skus:
                continue
            m_e = items_meta.setdefault(sku, {})
            old_f = str(row.get("Front_File") or "").strip()
            old_b = str(row.get("Back_File") or "").strip()
            old_c = str(row.get("Corners_File") or "").strip()

            identity_changed = False
            if has_set and raw_set:
                norm_s = normalize_set_name(raw_set)
                if norm_s and norm_s != str(row.get("Set") or "").strip():
                    row["Set"] = norm_s
                    identity_changed = True
                if norm_s and norm_s != "Unknown Set" and "Unknown_Card" in fieldnames:
                    row["Unknown_Card"] = "False"
                    m_e["unknown_card"] = False

            if has_sub and raw_sub:
                if raw_sub != str(row.get("Subset_Parallel") or row.get("Subset") or "").strip():
                    identity_changed = True
                row["Subset_Parallel"] = raw_sub
                if "Subset" in fieldnames:
                    row["Subset"] = raw_sub
                if "Parallel" in fieldnames:
                    row["Parallel"] = raw_sub

            if has_attr:
                row["Attributes"] = raw_attr

            cur_set = normalize_set_name(row.get("Set", ""))
            cur_sub = str(row.get("Subset_Parallel") or row.get("Subset") or "Base").strip() or "Base"
            is_base_sub = canonical_subset_key(cur_sub, cur_set) == "BASE"

            if has_pr:
                if clear_pr_flag or _is_explicit_print_run_clear(raw_pr):
                    pr_final = ""
                    m_e["explicit_print_run_cleared"] = True
                else:
                    pr_final = "" if is_base_sub else format_print_run(raw_pr)
                    m_e["explicit_print_run_cleared"] = (pr_final == "")
                row["Print_Run"] = pr_final
                if "Print Run" in fieldnames:
                    row["Print Run"] = pr_final
                identity_changed = True
            elif has_sub and is_base_sub:
                # Switching to Base automatically clears stale parallel Print_Run
                row["Print_Run"] = ""
                if "Print Run" in fieldnames:
                    row["Print Run"] = ""
                m_e["explicit_print_run_cleared"] = True

            if (has_set or has_sub) and not has_pr:
                try:
                    from Core.database import resolve_checklist_attributes

                    chk_b = resolve_checklist_attributes(
                        cur_set,
                        str(row.get("Card_Number") or row.get("Card Number") or "").strip().lstrip("#"),
                        cur_sub,
                    )
                    if chk_b.get("found"):
                        row["Print_Run"] = str(chk_b.get("Print_Run") or "")
                        if "Print Run" in fieldnames:
                            row["Print Run"] = row["Print_Run"]
                        if not has_attr:
                            row["Attributes"] = str(chk_b.get("Attributes") or "")
                        for a_col in ("Is_Auto", "Auto_Type", "Is_Relic", "Relic_Type", "Is_Rookie"):
                            if a_col not in fieldnames:
                                fieldnames.append(a_col)
                        row["Is_Auto"] = "True" if chk_b["Is_Auto"] else "False"
                        row["Auto_Type"] = str(chk_b.get("Auto_Type") or "")
                        row["Is_Relic"] = "True" if chk_b["Is_Relic"] else "False"
                        row["Relic_Type"] = str(chk_b.get("Relic_Type") or "")
                        row["Is_Rookie"] = "True" if chk_b["Is_Rookie"] else "False"
                except Exception:
                    pass

            if has_review:
                if rev_is_confirmed:
                    row["Needs_Review"] = "False"
                    if "Review_Reason" in fieldnames:
                        row["Review_Reason"] = ""
                    sig_now = str(row.get("OCR_Signals") or "").strip()
                    if "UserConfirmed" not in sig_now:
                        row["OCR_Signals"] = f"{sig_now}+UserConfirmed".strip("+")
                else:
                    row["Needs_Review"] = "True"

            if has_set or has_sub or has_pr or has_attr:
                row["Manual_Override"] = "True"
                m_e["manual_override"] = True

            maybe_autoclear_unknown_and_parked_flags(row, m_e, fieldnames)

            pr_cur = str(row.get("Print_Run") or "").strip()
            cn_cur = str(row.get("Card_Number") or row.get("Card Number") or "").strip().lstrip("#")
            plr_cur = str(row.get("Player") or "").strip()

            t_key = (cur_set, cur_sub, pr_cur)
            t_hit = tax_memo.get(t_key)
            if t_hit is None:
                t_res = classify_subset_taxonomy(
                    cur_sub,
                    set_name=cur_set,
                    print_run=pr_cur,
                    card_numbers=[cn_cur] if cn_cur else None,
                )
                t_hit = (str(t_res["subset_family"]), int(t_res["subset_tier"]))
                tax_memo[t_key] = t_hit
            m_e["subset_family"] = t_hit[0]
            m_e["subset_tier"] = t_hit[1]
            row["Subset_Family"] = t_hit[0]
            row["Subset_Tier"] = str(t_hit[1])

            if identity_changed or has_set or has_sub:
                f_ext = _extract_img_ext(old_f or str(m_e.get("raw_front_path") or ""), ".jpg")
                b_ext = _extract_img_ext(old_b or str(m_e.get("raw_back_path") or "") or old_f, f_ext)
                new_f, new_b, new_c = build_card_image_filenames(
                    cur_set, cur_sub, cn_cur, plr_cur, sku, ext=f_ext
                )
                if b_ext != f_ext:
                    _, new_b, _ = build_card_image_filenames(
                        cur_set, cur_sub, cn_cur, plr_cur, sku, ext=b_ext
                    )
                if not m_e.get("raw_front_path") and old_f and old_f != new_f and (b_dir / old_f).is_file():
                    m_e["raw_front_path"] = str(b_dir / old_f)
                if not m_e.get("raw_back_path") and old_b and old_b != new_b and (b_dir / old_b).is_file():
                    m_e["raw_back_path"] = str(b_dir / old_b)
                row["Front_File"] = new_f
                row["Back_File"] = new_b
                row["Corners_File"] = new_c
                renamed_materialized = False
                for o_fn, n_fn in ((old_f, new_f), (old_b, new_b), (old_c, new_c)):
                    if o_fn and n_fn and o_fn != n_fn:
                        src_mat = b_dir / o_fn
                        dst_mat = b_dir / n_fn
                        is_case_mat = o_fn.lower() == n_fn.lower()
                        if src_mat.is_file() and (is_case_mat or not dst_mat.exists()):
                            try:
                                if case_safe_rename_path(src_mat, dst_mat):
                                    renamed_materialized = True
                            except OSError:
                                pass
                m_e["deferred_front_file"] = new_f
                m_e["deferred_back_file"] = new_b
                m_e["pending_rename"] = not renamed_materialized
                if (old_f, old_b, old_c) != (new_f, new_b, new_c):
                    renamed_count += 1

            updated_skus.append(sku)

        write_manifest_csv_rows(man_p, fieldnames, rows)
        save_batch_items_metadata(b_dir, items_meta)
        _guided_sqlite_sync_safe(b_name, rows, items_meta, updated_skus, None)

    out_cards = [hydrate_card_dict(r, b_name, items_meta.get(str(r.get("SKU") or "").strip())) for r in rows]
    enrich_batch_cards_for_guided_review(b_dir, b_name, out_cards, items_meta, include_subset_options=False)
    return {
        "ok": True,
        "success": True,
        "batchName": b_name,
        "updatedCount": len(updated_skus),
        "updatedSkus": updated_skus,
        "stackExpandedCount": stack_expanded_count,
        "renamedCount": renamed_count,
        "cards": out_cards,
    }
