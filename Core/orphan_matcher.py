from __future__ import annotations
# ==============================================================================
# Core/orphan_matcher.py - SAFE ORPHAN SCAN DISCOVERY & ATOMIC MANUAL PAIRING
# ==============================================================================
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from PIL import Image

import Core.config as cfg
from Core.batch_processor import (
    atomic_write_json,
    detect_holder_type,
    pair_scan_folder_inputs,
)
from Core.config import sanitize_filename_part

__version__ = "0.25.0-beta.1"
__last_updated__ = "2026-12-01 00:00:00"

ALLOWED_ORPHAN_EXTENSIONS = (".png", ".jpg", ".jpeg")
_ALLOWED_ORPHAN_EXT_SET = frozenset(ALLOWED_ORPHAN_EXTENSIONS)

RECOMMENDED_SCAN_PATTERN = "scan_$(nnnn)"
RECOMMENDED_PAPERSTREAM_PATTERN = "<Prefix>_[Document Counter]_[Output Side]"
PAIRED_PREFIX = "paired_"
FRONT_ONLY_TOKEN = "FRONT_ONLY"

_EXPLICIT_SIDE_SUFFIX_RE = re.compile(
    r"^(?P<base>.+?)[_\-\s](?P<side>F|B|FRONT|BACK|FRONT[_\-\s]?ONLY|FO)$",
    re.IGNORECASE,
)
_COMPACT_SIDE_SUFFIX_RE = re.compile(
    r"^(?P<base>.*?\d)(?P<side>[FB])$",
    re.IGNORECASE,
)
_DOC_PAGE_SIDE_RE = re.compile(
    r"^(?P<base>.+?\d)[_\-](?P<side>[12])$",
)
_WORD_SIDE_RE = re.compile(r"(?:^|[_\-\s])(front|back)(?:$|[_\-\s])", re.IGNORECASE)
_TRAILING_INT_RE = re.compile(r"^(?P<prefix>.*?)(?P<num>\d+)$")
_PAIRED_INDEX_RE = re.compile(r"^paired_(\d+)(?:_[A-Za-z0-9_]+)?$", re.IGNORECASE)


# ==============================================================================
# 1. PATH SAFETY & ROOT CONFINEMENT HELPERS
# ==============================================================================
def _natural_sort_key(text: str) -> list[Any]:
    parts = re.split(r"(\d+)", str(text or "").lower())
    return [int(p) if p.isdigit() else p for p in parts]


def _is_within_root(candidate: Path, root: Path, *, allow_equal: bool = True) -> bool:
    """Case-aware Windows/POSIX containment check using resolved paths."""
    try:
        cand_norm = os.path.normcase(os.path.abspath(str(candidate.resolve())))
        root_norm = os.path.normcase(os.path.abspath(str(root.resolve())))
        if not allow_equal and cand_norm == root_norm:
            return False
        return os.path.commonpath([cand_norm, root_norm]) == root_norm
    except ValueError:
        # Different drives on Windows (e.g., C: vs D:)
        return False
    except Exception:
        return False


def _configured_roots(
    *,
    input_root: Optional[Path] = None,
    batches_root: Optional[Path] = None,
) -> tuple[list[Path], list[Path], list[Path]]:
    """
    Returns `(scan_roots, output_roots, all_allowed_roots)`.
    When explicit `input_root` / `batches_root` are supplied, strictly confines
    resolution to those explicit roots. Otherwise uses canonical `Core.config` roots.
    """
    scan_roots: list[Path] = []
    output_roots: list[Path] = []

    if input_root is not None or batches_root is not None:
        if input_root is not None:
            scan_roots.append(Path(input_root))
        if batches_root is not None:
            output_roots.append(Path(batches_root))
    else:
        if getattr(cfg, "INPUT_PATH", None) is not None:
            scan_roots.append(Path(cfg.INPUT_PATH))
        if getattr(cfg, "FALLBACK_SCAN_PATH", None) is not None:
            fb = Path(cfg.FALLBACK_SCAN_PATH)
            if all(os.path.normcase(str(fb)) != os.path.normcase(str(r)) for r in scan_roots):
                scan_roots.append(fb)
        if getattr(cfg, "BATCHES_DIR", None) is not None:
            output_roots.append(Path(cfg.BATCHES_DIR))

    all_roots: list[Path] = []
    seen_norm: set[str] = set()
    for r in scan_roots + output_roots:
        rk = os.path.normcase(os.path.abspath(str(r)))
        if rk not in seen_norm:
            seen_norm.add(rk)
            all_roots.append(r)

    return scan_roots, output_roots, all_roots


def _validate_safe_basename(filename: str) -> str:
    """
    Validates that `filename` is a strict single-segment basename (no traversal,
    no directory separators, no drive colons, no null bytes) with an allowed
    orphan image extension (`.png`, `.jpg`, `.jpeg`).
    """
    if not isinstance(filename, str):
        raise ValueError("Filename must be a string.")
    raw = filename.strip()
    if not raw or "\x00" in raw:
        raise ValueError("Invalid empty or null-byte filename.")
    if raw in (".", "..") or ".." in raw:
        raise ValueError(f"Path traversal is not allowed in filename: {filename!r}")
    if "/" in raw or "\\" in raw or ":" in raw:
        raise ValueError(f"Directory separators or drive specifiers are not allowed in filename: {filename!r}")
    p = Path(raw)
    if p.name != raw:
        raise ValueError(f"Filename must be a plain basename: {filename!r}")
    if p.suffix.lower() not in _ALLOWED_ORPHAN_EXT_SET:
        raise ValueError(
            f"Unsupported image extension for {filename!r}; allowed: {', '.join(ALLOWED_ORPHAN_EXTENSIONS)}"
        )
    return raw


def _find_matching_output_batch_dir(
    batch_name: str,
    batch_dir: Path,
    output_roots: list[Path],
) -> Optional[Path]:
    """Finds the corresponding processed output folder under `batches_root` if present."""
    if not batch_name or not output_roots:
        return None
    sanitized = sanitize_filename_part(batch_name)
    cand_names = [batch_name]
    if sanitized and sanitized != batch_name:
        cand_names.append(sanitized)

    batch_dir_norm = os.path.normcase(os.path.abspath(str(batch_dir.resolve())))
    for out_root in output_roots:
        if not out_root.exists() or not out_root.is_dir():
            continue
        for cname in cand_names:
            if not cname or "/" in cname or "\\" in cname or ".." in cname or cname in (".", ".."):
                continue
            cand = (out_root / cname).resolve()
            if not _is_within_root(cand, out_root, allow_equal=False):
                continue
            if cand.exists() and cand.is_dir():
                if os.path.normcase(os.path.abspath(str(cand))) != batch_dir_norm:
                    return cand
    return None


def _read_report_json_safe(report_path: Path) -> Optional[dict]:
    if not report_path or not report_path.exists() or not report_path.is_file():
        return None
    try:
        raw = json.loads(report_path.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def resolve_orphan_batch_dir(
    batch_name_or_dir: str | Path,
    *,
    input_root: Optional[Path] = None,
    batches_root: Optional[Path] = None,
) -> tuple[str, Path, Optional[Path]]:
    """
    Safely resolves a batch folder name or explicit directory path strictly within
    the configured roots (`input_root` / `batches_root`, or `Core.config` defaults).

    Returns `(batch_name, resolved_batch_dir, matching_output_batch_dir)`.
    Raises:
      - `ValueError` on empty input, path traversal (`..`), or paths escaping roots.
      - `FileNotFoundError` when a safe batch name/path does not exist.
    """
    if batch_name_or_dir is None:
        raise ValueError("Batch name or directory is required.")
    raw_str = str(batch_name_or_dir).strip()
    if not raw_str or "\x00" in raw_str:
        raise ValueError("Batch name or directory is empty or contains invalid characters.")

    raw_path = Path(raw_str)
    if ".." in raw_path.parts or raw_str in (".", ".."):
        raise ValueError(f"Path traversal is not permitted in batch identifier: {raw_str!r}")

    scan_roots, output_roots, all_roots = _configured_roots(
        input_root=input_root,
        batches_root=batches_root,
    )
    if not all_roots:
        raise ValueError("No configured batch roots available.")

    is_plain_name = (
        not isinstance(batch_name_or_dir, Path)
        and not raw_path.is_absolute()
        and "/" not in raw_str
        and "\\" not in raw_str
        and ":" not in raw_str
    )

    # Also treat single-segment relative Path (e.g. Path("My_Batch")) as plain name
    if (
        isinstance(batch_name_or_dir, Path)
        and not raw_path.is_absolute()
        and len(raw_path.parts) == 1
        and ":" not in raw_str
    ):
        is_plain_name = True

    if is_plain_name:
        batch_name = raw_str
        # 1. Prefer incoming scan folder in scan_roots (where raw scan & orphan images live)
        for s_root in scan_roots:
            if not s_root.exists() or not s_root.is_dir():
                continue
            cand = (s_root / batch_name).resolve()
            if not _is_within_root(cand, s_root, allow_equal=False):
                raise ValueError(f"Batch path escapes configured scan root: {raw_str!r}")
            if cand.exists() and cand.is_dir():
                out_dir = _find_matching_output_batch_dir(batch_name, cand, output_roots)
                return cand.name, cand, out_dir

        # 2. Check processed output batch folders under output_roots
        sanitized = sanitize_filename_part(batch_name)
        name_variants = [batch_name] + ([sanitized] if sanitized and sanitized != batch_name else [])
        for o_root in output_roots:
            if not o_root.exists() or not o_root.is_dir():
                continue
            for nv in name_variants:
                if not nv or "/" in nv or "\\" in nv or ".." in nv or nv in (".", ".."):
                    continue
                cand = (o_root / nv).resolve()
                if not _is_within_root(cand, o_root, allow_equal=False):
                    raise ValueError(f"Batch path escapes configured batches root: {raw_str!r}")
                if cand.exists() and cand.is_dir():
                    # If batch_ingest_report.json points to a safe source_folder inside allowed roots, use it!
                    rep = _read_report_json_safe(cand / "batch_ingest_report.json")
                    if rep and rep.get("source_folder"):
                        src_p = Path(str(rep["source_folder"])).resolve()
                        if src_p.exists() and src_p.is_dir() and any(
                            _is_within_root(src_p, ar, allow_equal=True) for ar in all_roots
                        ):
                            out_match = cand if os.path.normcase(str(cand)) != os.path.normcase(str(src_p)) else None
                            return str(rep.get("batch_name") or src_p.name), src_p, out_match
                    return cand.name, cand, None

        raise FileNotFoundError(f"Batch directory not found: {batch_name!r}")

    # Explicit path mode: must be absolute (never ambiguous relative traversal) and inside allowed_roots
    if not raw_path.is_absolute():
        raise ValueError(
            f"Relative multi-segment batch paths are not permitted: {raw_str!r}"
        )

    resolved = raw_path.resolve()
    if not any(_is_within_root(resolved, ar, allow_equal=True) for ar in all_roots):
        raise ValueError(f"Batch directory escapes allowed roots: {raw_str!r}")

    if not resolved.exists() or not resolved.is_dir():
        raise FileNotFoundError(f"Batch directory not found: {resolved}")

    batch_name = resolved.name
    out_dir = _find_matching_output_batch_dir(batch_name, resolved, output_roots)
    return batch_name, resolved, out_dir


def resolve_orphan_image_path(
    batch_name_or_dir: str | Path,
    filename: str,
    *,
    input_root: Optional[Path] = None,
    batches_root: Optional[Path] = None,
) -> Optional[Path]:
    """
    Safely resolves an orphan image file strictly inside the target batch directory.
    Rejects any path traversal (`..`), directory separators, non-image extensions,
    symlinks escaping `batch_dir`, or missing files, returning `None`.
    """
    try:
        safe_name = _validate_safe_basename(filename)
        _, batch_dir, _ = resolve_orphan_batch_dir(
            batch_name_or_dir,
            input_root=input_root,
            batches_root=batches_root,
        )
        batch_resolved = batch_dir.resolve()
        candidate = (batch_resolved / safe_name).resolve()
        if os.path.normcase(str(candidate.parent)) != os.path.normcase(str(batch_resolved)):
            return None
        if not candidate.exists() or not candidate.is_file():
            return None
        return candidate
    except Exception:
        return None


# ==============================================================================
# 2. METADATA & SIDE-HINT INFERENCE
# ==============================================================================
def infer_orphan_side_hint(filename: str, reason: str = "") -> str:
    """
    Infers `"front"`, `"back"`, or `"unknown"` for an orphan scan image using:
      1. Explicit side suffix/tokens in filename (`_F`/`_B`, `_front`/`_back`, compact `0001F`/`0001B`,
         and `_1`/`_2` document stems like `PS_0001_1`/`PS_0001_2`)
      2. Pairing reason (`missing_even_back_for_odd_front`, `missing_odd_front_for_even_back`, etc.)
      3. Trailing numeric index parity (`odd -> front`, `even -> back`).
    """
    stem = Path(str(filename or "")).stem
    rsn = str(reason or "").strip().lower()

    # 1a. Explicit separator-delimited side suffix in filename stem
    m_suf = _EXPLICIT_SIDE_SUFFIX_RE.match(stem)
    if m_suf:
        tok = m_suf.group("side").strip().upper()
        if tok in ("F", "FRONT", "FO") or tok.startswith("FRONT"):
            return "front"
        if tok in ("B", "BACK"):
            return "back"

    # 1b. Compact digit-anchored PaperStream F/B suffix (e.g., PS_0001F / PS_0001B)
    m_compact = _COMPACT_SIDE_SUFFIX_RE.match(stem)
    if m_compact:
        return "front" if m_compact.group("side").upper() == "F" else "back"

    # 1c. Explicit `_1` / `_2` document-stem suffix (e.g., PS_0001_1 / PS_0001_2)
    m_doc12 = _DOC_PAGE_SIDE_RE.match(stem)
    if m_doc12:
        return "front" if m_doc12.group("side") == "1" else "back"

    # 2. Explicit word token ("front" / "back") in stem
    m_word = _WORD_SIDE_RE.search(stem)
    if m_word:
        return m_word.group(1).lower()

    # 3. Orphan reason from pair_scan_folder_inputs / report
    if rsn in ("missing_even_back_for_odd_front", "missing_explicit_back"):
        return "front"
    if rsn in ("missing_odd_front_for_even_back", "missing_explicit_front"):
        return "back"
    if "odd_front" in rsn and "missing_odd_front" not in rsn:
        return "front"
    if "even_back" in rsn and "missing_even_back" not in rsn:
        return "back"

    # 4. Trailing integer parity (odd = front, even = back)
    m_num = _TRAILING_INT_RE.match(stem)
    if m_num:
        try:
            num_val = int(m_num.group("num"))
            return "front" if (num_val % 2 == 1) else "back"
        except Exception:
            pass

    return "unknown"


def _extract_side_overrides(report_paths: list[Path]) -> dict[str, str]:
    """Reads and merges persisted `orphan_side_overrides` from report JSON files."""
    overrides: dict[str, str] = {}
    for rep_path in report_paths:
        rep_data = _read_report_json_safe(rep_path)
        if not isinstance(rep_data, dict):
            continue
        raw_ov = rep_data.get("orphan_side_overrides")
        if not isinstance(raw_ov, dict):
            continue
        for k, v in raw_ov.items():
            k_low = str(k or "").strip().lower()
            v_low = str(v or "").strip().lower()
            if k_low and v_low in ("front", "back") and k_low not in overrides:
                overrides[k_low] = v_low
    return overrides


def _inspect_orphan_file_metadata(
    img_path: Path,
    *,
    batch_name: str,
    batch_dir: Path,
    reason: str,
    side_overrides: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    width: Optional[int] = None
    height: Optional[int] = None
    try:
        with Image.open(img_path) as im:
            w, h = im.size
            width, height = int(w), int(h)
    except Exception:
        width, height = None, None

    size_bytes = 0
    mtime_iso = ""
    try:
        st = img_path.stat()
        size_bytes = int(st.st_size)
        mtime_iso = datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")
    except Exception:
        pass

    holder_hint = detect_holder_type(img_path, parent_folder=batch_dir)
    inferred_side_hint = infer_orphan_side_hint(img_path.name, reason=reason)
    override_side = (side_overrides or {}).get(img_path.name.lower())
    if override_side in ("front", "back"):
        side_hint = override_side
        side_flipped = override_side != inferred_side_hint
    else:
        side_hint = inferred_side_hint
        side_flipped = False
    safe_rel = f"{batch_name}/{img_path.name}"

    return {
        "filename": img_path.name,
        "original_path": str(img_path),
        "rel_path": safe_rel,
        "side_hint": side_hint,
        "inferred_side_hint": inferred_side_hint,
        "side_flipped": side_flipped,
        "reason": str(reason or "unrecognized_single_image_naming"),
        "width": width,
        "height": height,
        "size_bytes": size_bytes,
        "mtime_iso": mtime_iso,
        "holder_hint": holder_hint,
        "preview_rel_path": safe_rel,
    }


def _collect_existing_report_paths(
    batch_dir: Path,
    out_batch_dir: Optional[Path],
) -> list[Path]:
    paths: list[Path] = []
    p_in = batch_dir / "batch_ingest_report.json"
    if p_in.exists() and p_in.is_file():
        paths.append(p_in)
    if out_batch_dir is not None:
        p_out = out_batch_dir / "batch_ingest_report.json"
        if p_out.exists() and p_out.is_file():
            if not paths or os.path.normcase(str(p_out.resolve())) != os.path.normcase(str(paths[0].resolve())):
                paths.append(p_out)
    return paths


def _extract_report_orphans(report_dict: Optional[dict]) -> list[tuple[str, str]]:
    """Extracts `(filename, reason)` pairs safely from a parsed `batch_ingest_report.json`."""
    if not isinstance(report_dict, dict):
        return []
    raw_list = report_dict.get("orphans")
    if not isinstance(raw_list, list):
        return []
    out: list[tuple[str, str]] = []
    for item in raw_list:
        if isinstance(item, str):
            fname = item.strip()
            rsn = ""
        elif isinstance(item, dict):
            fname = str(item.get("file") or item.get("filename") or "").strip()
            if not fname and item.get("path"):
                fname = Path(str(item["path"])).name
            rsn = str(item.get("reason") or "").strip()
        else:
            continue
        if fname:
            out.append((fname, rsn))
    return out


# ==============================================================================
# 3. READ-ONLY ORPHAN DISCOVERY (`list_batch_orphans`)
# ==============================================================================
def list_batch_orphans(
    batch_name_or_dir: str | Path,
    *,
    input_root: Optional[Path] = None,
    batches_root: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Read-only discovery of all orphan scan images in a batch directory.
    Inspects both `batch_ingest_report.json` (if present in `batch_dir` or matching
    `batches_root` output folder) AND live `pair_scan_folder_inputs(batch_dir)`,
    deduplicating by filename and filtering to existing allowed image files.
    """
    batch_name, batch_dir, out_batch_dir = resolve_orphan_batch_dir(
        batch_name_or_dir,
        input_root=input_root,
        batches_root=batches_root,
    )

    units, live_orphans = pair_scan_folder_inputs(batch_dir)

    # Track all filenames already paired into valid ScanCardUnits so stale report
    # entries for newly-paired files are never falsely surfaced as orphans.
    paired_filenames_low: set[str] = set()
    for u in units:
        if u.front_path is not None:
            paired_filenames_low.add(u.front_path.name.lower())
        if u.back_path is not None:
            paired_filenames_low.add(u.back_path.name.lower())

    # Deduplicated map: lowercased filename -> (Path, reason)
    orphan_records: dict[str, tuple[Path, str]] = {}

    for o in live_orphans:
        try:
            _validate_safe_basename(o.path.name)
        except ValueError:
            continue
        if o.path.exists() and o.path.is_file():
            orphan_records[o.path.name.lower()] = (o.path, o.reason)

    existing_reports = _collect_existing_report_paths(batch_dir, out_batch_dir)
    primary_report_path: Optional[Path] = existing_reports[0] if existing_reports else None
    side_overrides = _extract_side_overrides(existing_reports)

    for rep_path in existing_reports:
        rep_data = _read_report_json_safe(rep_path)
        for rep_fname, rep_reason in _extract_report_orphans(rep_data):
            try:
                safe_fname = _validate_safe_basename(rep_fname)
            except ValueError:
                continue
            low_key = safe_fname.lower()
            if low_key in paired_filenames_low:
                continue
            cand = (batch_dir / safe_fname).resolve()
            if os.path.normcase(str(cand.parent)) != os.path.normcase(str(batch_dir.resolve())):
                continue
            if not cand.exists() or not cand.is_file():
                continue

            if low_key not in orphan_records:
                orphan_records[low_key] = (cand, rep_reason or "unrecognized_single_image_naming")
            else:
                # Preserve more specific report reason if live reason was generic
                existing_p, existing_rsn = orphan_records[low_key]
                if existing_rsn == "unrecognized_single_image_naming" and rep_reason:
                    orphan_records[low_key] = (existing_p, rep_reason)

    orphan_items: list[dict[str, Any]] = []
    for _, (img_p, reason) in sorted(orphan_records.items(), key=lambda kv: _natural_sort_key(kv[1][0].name)):
        orphan_items.append(
            _inspect_orphan_file_metadata(
                img_p,
                batch_name=batch_name,
                batch_dir=batch_dir,
                reason=reason,
                side_overrides=side_overrides,
            )
        )

    return {
        "batch_name": batch_name,
        "batch_dir": str(batch_dir),
        "orphan_count": len(orphan_items),
        "orphans": orphan_items,
        "paired_count": len(units),
        "report_path": str(primary_report_path) if primary_report_path is not None else None,
        "recommended_pattern": RECOMMENDED_SCAN_PATTERN,
        "recommended_paperstream_pattern": RECOMMENDED_PAPERSTREAM_PATTERN,
    }


# ==============================================================================
# 4. ATOMIC MANUAL ORPHAN PAIRING (`pair_orphan_scans`)
# ==============================================================================
def _validate_existing_image_in_batch(batch_dir: Path, filename: str) -> Path:
    """
    Strictly validates `filename` as a plain basename inside `batch_dir`, verifies
    it exists on disk, and confirms PIL can parse its image header.
    """
    safe_name = _validate_safe_basename(filename)
    batch_resolved = batch_dir.resolve()
    candidate = (batch_resolved / safe_name).resolve()
    if os.path.normcase(str(candidate.parent)) != os.path.normcase(str(batch_resolved)):
        raise ValueError(f"File path escapes batch directory: {filename!r}")
    if not candidate.exists() or not candidate.is_file():
        raise FileNotFoundError(f"Orphan scan file not found in batch '{batch_dir.name}': {safe_name}")
    try:
        with Image.open(candidate) as im:
            im.verify()
    except Exception as exc:
        raise ValueError(f"File is not a valid image ({safe_name}): {exc}") from exc
    return candidate


def _scan_used_paired_indices(batch_dir: Path) -> tuple[set[int], set[str]]:
    used_indices: set[int] = set()
    existing_names_low: set[str] = set()
    for entry in batch_dir.iterdir():
        existing_names_low.add(entry.name.lower())
        m = _PAIRED_INDEX_RE.match(entry.stem)
        if m:
            try:
                used_indices.add(int(m.group(1)))
            except Exception:
                pass
    return used_indices, existing_names_low


def _allocate_next_pair_index(
    used_indices: set[int],
    existing_names_low: set[str],
    planned_dst_names_low: set[str],
    candidate_suffixes: tuple[str, ...],
) -> int:
    for idx in range(1, 10000):
        if idx in used_indices:
            continue
        pair_id = f"{PAIRED_PREFIX}{idx:04d}"
        collision = False
        for suf in candidate_suffixes:
            fname_low = f"{pair_id}{suf}".lower()
            if fname_low in existing_names_low or fname_low in planned_dst_names_low:
                collision = True
                break
        if not collision:
            used_indices.add(idx)
            for suf in candidate_suffixes:
                planned_dst_names_low.add(f"{pair_id}{suf}".lower())
            return idx
    raise ValueError("Exhausted paired_0001..paired_9999 index range in batch directory.")


def _update_ingest_report_atomic(
    report_path: Path,
    *,
    batch_name: str,
    batch_dir: Path,
    remaining_live_orphans: list,
    consumed_originals_low: set[str],
    audit_entries: list[dict[str, Any]],
    paired_at_iso: str,
) -> None:
    existing = _read_report_json_safe(report_path) or {}
    report: dict[str, Any] = dict(existing)
    report.setdefault("schema_version", 1)
    report.setdefault("batch_name", batch_name)
    report.setdefault("source_folder", str(batch_dir))
    report.setdefault("generated_at", paired_at_iso)

    # Rebuild authoritative orphan list from live remaining orphans, ensuring
    # no consumed original filename remains.
    new_orphans = [
        {"file": o.path.name, "path": str(o.path), "reason": o.reason}
        for o in remaining_live_orphans
        if o.path.name.lower() not in consumed_originals_low
    ]
    report["orphans"] = new_orphans
    report["orphan_count"] = len(new_orphans)

    existing_manual = report.get("manual_pairings")
    if not isinstance(existing_manual, list):
        existing_manual = []
    report["manual_pairings"] = existing_manual + list(audit_entries)

    # Clean up consumed original filenames from persisted orphan_side_overrides
    existing_overrides = report.get("orphan_side_overrides")
    if isinstance(existing_overrides, dict):
        cleaned_overrides = {
            str(k).strip().lower(): str(v).strip().lower()
            for k, v in existing_overrides.items()
            if str(k or "").strip().lower() not in consumed_originals_low
            and str(v or "").strip().lower() in ("front", "back")
        }
        report["orphan_side_overrides"] = cleaned_overrides

    report["updated_at"] = paired_at_iso

    atomic_write_json(report_path, report)


def flip_orphan_side(
    batch_name_or_dir: str | Path,
    filename: str,
    target_side: Optional[str] = None,
    *,
    input_root: Optional[Path] = None,
    batches_root: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Flips (or explicitly sets) an orphan scan image's side assignment (`"front"` <-> `"back"`)
    and persists the override atomically in `batch_ingest_report.json` under
    `orphan_side_overrides[filename.lower()]`.
    """
    batch_name, resolved_dir, out_batch_dir = resolve_orphan_batch_dir(
        batch_name_or_dir,
        input_root=input_root,
        batches_root=batches_root,
    )
    validated_path = _validate_existing_image_in_batch(resolved_dir, filename)
    fname_key = validated_path.name.lower()

    existing_reports = _collect_existing_report_paths(resolved_dir, out_batch_dir)
    side_overrides = _extract_side_overrides(existing_reports)

    # Determine current side from persisted override or live inferred side hint
    if fname_key in side_overrides:
        previous_side = side_overrides[fname_key]
    else:
        live_reason = ""
        try:
            _, live_orphans = pair_scan_folder_inputs(resolved_dir)
            for o in live_orphans:
                if o.path.name.lower() == fname_key:
                    live_reason = o.reason
                    break
        except Exception:
            pass
        previous_side = infer_orphan_side_hint(validated_path.name, reason=live_reason)

    if target_side is not None:
        ts = str(target_side).strip().lower()
        if ts not in ("front", "back"):
            raise ValueError(f"Invalid target_side {target_side!r}; expected 'front' or 'back'.")
        new_side = ts
    else:
        new_side = "back" if previous_side == "front" else "front"

    now_iso = datetime.now().isoformat(timespec="seconds")
    report_targets = list(existing_reports) if existing_reports else [resolved_dir / "batch_ingest_report.json"]

    for rep_target in report_targets:
        existing = _read_report_json_safe(rep_target) or {}
        report: dict[str, Any] = dict(existing)
        report.setdefault("schema_version", 1)
        report.setdefault("batch_name", batch_name)
        report.setdefault("source_folder", str(resolved_dir))
        report.setdefault("generated_at", now_iso)

        raw_ov = report.get("orphan_side_overrides")
        ov_map: dict[str, str] = {}
        if isinstance(raw_ov, dict):
            for k, v in raw_ov.items():
                k_low = str(k or "").strip().lower()
                v_low = str(v or "").strip().lower()
                if k_low and v_low in ("front", "back"):
                    ov_map[k_low] = v_low
        ov_map[fname_key] = new_side
        report["orphan_side_overrides"] = ov_map
        report["updated_at"] = now_iso
        atomic_write_json(rep_target, report)

    refreshed = list_batch_orphans(
        resolved_dir,
        input_root=input_root,
        batches_root=batches_root,
    )

    return {
        "success": True,
        "batch_name": batch_name,
        "filename": validated_path.name,
        "previous_side": previous_side,
        "side_hint": new_side,
        "orphans": refreshed["orphans"],
    }


def pair_orphan_scans(
    batch_dir: str | Path,
    pairs: list[dict],
    front_only: Optional[list[str]] = None,
    *,
    input_root: Optional[Path] = None,
    batches_root: Optional[Path] = None,
) -> dict[str, Any]:
    """
    Atomically pairs selected orphan scans into deterministic `paired_XXXX_F<ext>` /
    `paired_XXXX_B<ext>` pairs and/or confirms single-sided `paired_XXXX_FRONT_ONLY<ext>`
    units via lossless same-filesystem renames, then updates `batch_ingest_report.json`
    atomically with a `manual_pairings` audit trail.

    All validation occurs BEFORE any filesystem mutation; any validation error leaves
    the batch directory 100% untouched. Any unexpected OS error mid-rename rolls back
    all completed renames in reverse order.
    """
    batch_name, resolved_dir, out_batch_dir = resolve_orphan_batch_dir(
        batch_dir,
        input_root=input_root,
        batches_root=batches_root,
    )

    pairs_in = list(pairs) if pairs is not None else []
    front_only_in = list(front_only) if front_only is not None else []

    if not pairs_in and not front_only_in:
        raise ValueError("At least one front/back pair or front_only filename must be provided.")

    # 1. Full atomic pre-flight validation (ZERO filesystem mutations!)
    seen_files_low: set[str] = set()
    validated_front_back: list[tuple[Path, Path]] = []
    validated_front_only: list[Path] = []

    for idx_p, item in enumerate(pairs_in):
        if not isinstance(item, dict):
            raise ValueError(f"Pair entry #{idx_p} must be a dict with 'front' and optional 'back'.")
        front_raw = str(item.get("front") or "").strip()
        if not front_raw:
            raise ValueError(f"Pair entry #{idx_p} is missing a 'front' filename.")
        front_path = _validate_existing_image_in_batch(resolved_dir, front_raw)
        f_key = front_path.name.lower()
        if f_key in seen_files_low:
            raise ValueError(f"Duplicate filename referenced in pairing request: {front_path.name}")
        seen_files_low.add(f_key)

        back_val = item.get("back")
        back_raw = str(back_val).strip() if back_val is not None else ""
        if back_raw:
            back_path = _validate_existing_image_in_batch(resolved_dir, back_raw)
            b_key = back_path.name.lower()
            if b_key in seen_files_low:
                raise ValueError(f"Duplicate filename referenced in pairing request: {back_path.name}")
            seen_files_low.add(b_key)
            validated_front_back.append((front_path, back_path))
        else:
            # Empty / None back is gracefully treated as front-only
            validated_front_only.append(front_path)

    for idx_fo, fo_raw in enumerate(front_only_in):
        fo_name = str(fo_raw or "").strip()
        if not fo_name:
            raise ValueError(f"front_only entry #{idx_fo} must be a non-empty filename.")
        fo_path = _validate_existing_image_in_batch(resolved_dir, fo_name)
        fo_key = fo_path.name.lower()
        if fo_key in seen_files_low:
            raise ValueError(f"Duplicate filename referenced in pairing request: {fo_path.name}")
        seen_files_low.add(fo_key)
        validated_front_only.append(fo_path)

    # 2. Plan deterministic non-colliding paired_0001..paired_9999 target names
    used_indices, existing_names_low = _scan_used_paired_indices(resolved_dir)
    planned_dst_names_low: set[str] = set()
    paired_at_iso = datetime.now().isoformat(timespec="seconds")

    rename_ops: list[tuple[Path, Path]] = []
    paired_units_out: list[dict[str, Any]] = []
    front_only_units_out: list[dict[str, Any]] = []

    for front_src, back_src in validated_front_back:
        f_ext = front_src.suffix.lower()
        b_ext = back_src.suffix.lower()
        slot_idx = _allocate_next_pair_index(
            used_indices,
            existing_names_low,
            planned_dst_names_low,
            (f"_F{f_ext}", f"_B{b_ext}"),
        )
        pair_id = f"{PAIRED_PREFIX}{slot_idx:04d}"
        front_dst = resolved_dir / f"{pair_id}_F{f_ext}"
        back_dst = resolved_dir / f"{pair_id}_B{b_ext}"

        holder_hint = detect_holder_type(front_src, parent_folder=resolved_dir)
        rename_ops.append((front_src, front_dst))
        rename_ops.append((back_src, back_dst))
        paired_units_out.append(
            {
                "pair_id": pair_id,
                "front_original": front_src.name,
                "back_original": back_src.name,
                "front_paired": front_dst.name,
                "back_paired": back_dst.name,
                "mode": "front_back",
                "holder_hint": holder_hint,
                "paired_at": paired_at_iso,
            }
        )

    for front_src in validated_front_only:
        f_ext = front_src.suffix.lower()
        slot_idx = _allocate_next_pair_index(
            used_indices,
            existing_names_low,
            planned_dst_names_low,
            (f"_{FRONT_ONLY_TOKEN}{f_ext}",),
        )
        pair_id = f"{PAIRED_PREFIX}{slot_idx:04d}"
        front_dst = resolved_dir / f"{pair_id}_{FRONT_ONLY_TOKEN}{f_ext}"

        holder_hint = detect_holder_type(front_src, parent_folder=resolved_dir)
        rename_ops.append((front_src, front_dst))
        front_only_units_out.append(
            {
                "pair_id": pair_id,
                "front_original": front_src.name,
                "back_original": None,
                "front_paired": front_dst.name,
                "back_paired": None,
                "mode": "front_only",
                "holder_hint": holder_hint,
                "paired_at": paired_at_iso,
            }
        )

    # Final no-overwrite safety check right before renaming
    for _, dst_p in rename_ops:
        if dst_p.exists():
            raise FileExistsError(f"Refusing to overwrite existing paired file: {dst_p.name}")

    # 3. Execute lossless atomic same-filesystem renames with full rollback on error
    completed_renames: list[tuple[Path, Path]] = []
    try:
        for src_p, dst_p in rename_ops:
            os.rename(src_p, dst_p)
            completed_renames.append((src_p, dst_p))
    except Exception:
        for src_p, dst_p in reversed(completed_renames):
            try:
                if dst_p.exists() and not src_p.exists():
                    os.rename(dst_p, src_p)
            except Exception:
                pass
        raise

    # 4. Re-scan live directory and atomically update batch_ingest_report.json
    _, remaining_live_orphans = pair_scan_folder_inputs(resolved_dir)
    all_audit_entries = paired_units_out + front_only_units_out

    report_targets = _collect_existing_report_paths(resolved_dir, out_batch_dir)
    if not report_targets:
        report_targets = [resolved_dir / "batch_ingest_report.json"]

    for rep_target in report_targets:
        _update_ingest_report_atomic(
            rep_target,
            batch_name=batch_name,
            batch_dir=resolved_dir,
            remaining_live_orphans=remaining_live_orphans,
            consumed_originals_low=seen_files_low,
            audit_entries=all_audit_entries,
            paired_at_iso=paired_at_iso,
        )

    # 5. Return refreshed orphan view + pairing summary
    refreshed = list_batch_orphans(
        resolved_dir,
        input_root=input_root,
        batches_root=batches_root,
    )

    return {
        "success": True,
        "batch_name": batch_name,
        "batch_dir": str(resolved_dir),
        "paired_units": paired_units_out,
        "front_only_units": front_only_units_out,
        "remaining_orphan_count": refreshed["orphan_count"],
        "remaining_orphans": refreshed["orphans"],
        "report_path": str(report_targets[0]),
    }
