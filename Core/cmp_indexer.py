from __future__ import annotations

"""
Core/cmp_indexer.py — Topps CMP Code (`CMP\\d{6,9}`) Extractor, Persistent Index & 2-Pass Consensus Harvester.

Provides:
  - OCR-confusion-tolerant extraction (`O->0`, `I/l/|->1`, `S->5`, `B->8`, `Z->2`, `G->6` after `CMP`)
  - Dynamic index storage at `get_live_base_dir() / "Cache" / "Checklists" / "cmp_code_index.json"`
  - Real-time auto-harvest from confirmed scans and local `Reference_Library` / `_My_Collection` / `Scanner_Prototypes` backs
  - Offline 2-pass consensus OCR (Pass 1: raw strip; Pass 2: CLAHE + unsharp top & bottom 22% strips)
"""

from datetime import datetime
import json
from pathlib import Path
import re
import threading
from typing import Any, Callable, Optional

import cv2
import numpy as np
from PIL import Image

from Core.config import (
    CMP_SUBSET_HINTS,
    atomic_write_text,
    canonical_set_key,
    get_live_base_dir,
    get_live_set_library_root,
    interprocess_file_lock,
    norm,
    parse_unified_card_filename,
    prepare_sandbox_cow_write_path,
    resolve_sandbox_read_path,
    resolve_sandbox_write_path,
)

__version__ = "0.25.0-w2"

_CMP_DIGIT_TRANSLATION = str.maketrans(
    {
        "O": "0",
        "o": "0",
        "Q": "0",
        "D": "0",
        "I": "1",
        "l": "1",
        "|": "1",
        "!": "1",
        "S": "5",
        "s": "5",
        "B": "8",
        "Z": "2",
        "z": "2",
        "G": "6",
    }
)

# Boundary-aware CMP token pattern allowing optional punctuation/spaces between CMP and 6-9 digit/confused chars
_CMP_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])CMP[\s\-.:#]*([0-9OoQDIl|!SsBZzG]{6,9})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# Spaced-digits variant inside legal lines (e.g. "CMP 085 123" or "CMP O85 I23")
_CMP_SPACED_RE = re.compile(
    r"(?<![A-Za-z0-9])CMP[\s\-.:#]*([0-9OoQDIl|!SsBZzG]{3,5}[\s\-][0-9OoQDIl|!SsBZzG]{3,5})(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# Normalized-blob fallback (when spaces/punctuation were already stripped by `norm()`)
_CMP_BLOB_EXACT_RE = re.compile(r"CMP(\d{6,9})(?!\d)", re.IGNORECASE)
_CMP_BLOB_CONFUSED_RE = re.compile(r"CMP([0-9OISLBZG]{6,9})(?![0-9])", re.IGNORECASE)

_BACK_USEFUL_TOKEN_RE = re.compile(
    r"\b(?:MLBPA|MLB|NBPA|NBA|WNBA|NFLPA|NFL|NHLPA|NHL|FIA|UEFA|MLS|FIFA|"
    r"TOPPS|BOWMAN|STADIUM\s+CLUB|ALLEN\s*(?:&|AND)\s*GINTER|CHROME|FINEST|HERITAGE|"
    r"SERIES\s+ONE|SERIES\s+TWO|UPDATE\s+SERIES|(?:19|20)\d{2}|[A-Z]{1,4}-\d{1,4}|\d{1,4})\b",
    re.IGNORECASE,
)

_INDEX_LOCK = threading.RLock()
_MEM_CMP_CACHE: dict[tuple[str, int], dict[str, dict[str, Any]]] = {}
_HARVESTED_BACK_PATHS_MEMO: set[str] = set()


def _get_prod_cmp_index_path() -> Path:
    return get_live_base_dir() / "Cache" / "Checklists" / "cmp_code_index.json"


def get_cmp_index_path() -> Path:
    """Returns active `cmp_code_index.json` path (sandbox copy if present, else Prod seed)."""
    return resolve_sandbox_read_path(_get_prod_cmp_index_path())


def get_cmp_index_write_path() -> Path:
    """Returns writable `cmp_code_index.json` path (strictly inside `Sandbox_Data` when sandbox is active)."""
    return resolve_sandbox_write_path(_get_prod_cmp_index_path())


def _normalize_cmp_tail(raw_tail: str, min_real_digits: int = 2) -> Optional[str]:
    cleaned = re.sub(r"[\s\-.:#]+", "", str(raw_tail or ""))
    if not (6 <= len(cleaned) <= 9):
        return None
    real_digits = sum(1 for ch in cleaned if "0" <= ch <= "9")
    if real_digits < min_real_digits:
        return None
    mapped = cleaned.translate(_CMP_DIGIT_TRANSLATION)
    if mapped.isdigit() and 6 <= len(mapped) <= 9:
        return f"CMP{mapped}"
    return None


def extract_cmp_codes_from_text(text_or_lines: Any) -> list[str]:
    """
    Extracts all canonical `CMP\\d{6,9}` codes from raw OCR lines or text blobs,
    correcting common post-`CMP` OCR digit confusions (`O->0`, `I/l->1`, `S->5`, etc.).
    """
    if text_or_lines is None:
        return []
    if isinstance(text_or_lines, (list, tuple)):
        raw_text = "\n".join(str(x or "") for x in text_or_lines)
    else:
        raw_text = str(text_or_lines or "")
    if not raw_text:
        return []

    found: list[str] = []
    seen: set[str] = set()

    def _add(code_opt: Optional[str]) -> None:
        if code_opt and code_opt not in seen:
            seen.add(code_opt)
            found.append(code_opt)

    for m in _CMP_TOKEN_RE.finditer(raw_text):
        _add(_normalize_cmp_tail(m.group(1), min_real_digits=2))

    for m in _CMP_SPACED_RE.finditer(raw_text):
        _add(_normalize_cmp_tail(m.group(1), min_real_digits=3))

    # Fallback for pre-normalized alphanumeric blobs (`norm(...)`)
    if not found and "CMP" in raw_text.upper():
        up_blob = re.sub(r"[^A-Z0-9]", "", raw_text.upper())
        for m in _CMP_BLOB_EXACT_RE.finditer(up_blob):
            _add(f"CMP{m.group(1)}")
        if not found:
            for m in _CMP_BLOB_CONFUSED_RE.finditer(up_blob):
                _add(_normalize_cmp_tail(m.group(1), min_real_digits=3))

    return found


def extract_cmp_code_from_text(text_or_lines: Any) -> str:
    """Returns the primary `CMP\\d{6,9}` code from `text_or_lines`, or `""` when absent."""
    codes = extract_cmp_codes_from_text(text_or_lines)
    return codes[0] if codes else ""


def _seed_entries_from_config() -> dict[str, dict[str, Any]]:
    seeded: dict[str, dict[str, Any]] = {}
    for raw_code, (s_name, sub_name) in (CMP_SUBSET_HINTS or {}).items():
        canon_c = extract_cmp_code_from_text(raw_code) or str(raw_code).strip().upper()
        if canon_c:
            seeded[canon_c] = {
                "set": str(s_name).strip(),
                "subset": str(sub_name).strip() or "Base",
                "confidence": 0.99,
                "count": 1,
                "source": "builtin_hint",
                "back_tokens": [],
            }
    return seeded


def _coerce_index_dict(raw_data: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(raw_data, dict):
        return out
    src_map = raw_data.get("entries") if isinstance(raw_data.get("entries"), dict) else raw_data
    for k, v in src_map.items():
        code_k = extract_cmp_code_from_text(k) or str(k or "").strip().upper()
        if not code_k.startswith("CMP") or not isinstance(v, dict):
            continue
        s_name = str(v.get("set") or "").strip()
        sub_name = str(v.get("subset") or "Base").strip() or "Base"
        if not s_name:
            continue
        try:
            conf = float(v.get("confidence", 0.85))
        except Exception:
            conf = 0.85
        try:
            cnt = max(1, int(v.get("count", 1)))
        except Exception:
            cnt = 1
        toks = [str(t).strip() for t in (v.get("back_tokens") or []) if str(t).strip()]
        out[code_k] = {
            "set": s_name,
            "subset": sub_name,
            "confidence": round(float(np.clip(conf, 0.0, 1.0)), 4),
            "count": cnt,
            "source": str(v.get("source") or "learned"),
            "back_tokens": toks[:24],
        }
        if v.get("updated_at"):
            out[code_k]["updated_at"] = str(v["updated_at"])
    return out


def load_cmp_code_index(
    index_path: Optional[Path | str] = None,
    force_reload: bool = False,
) -> dict[str, dict[str, Any]]:
    """Loads the CMP code index from disk (merged over built-in hints), cached by `(path, mtime_ns)`."""
    path = resolve_sandbox_read_path(index_path) if index_path is not None else get_cmp_index_path()
    resolved_str = str(path.resolve())
    mtime_ns = int(path.stat().st_mtime_ns) if path.exists() else -1
    cache_key = (resolved_str, mtime_ns)

    with _INDEX_LOCK:
        if not force_reload and cache_key in _MEM_CMP_CACHE:
            return dict(_MEM_CMP_CACHE[cache_key])

        merged = _seed_entries_from_config()
        if path.exists() and path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                merged.update(_coerce_index_dict(raw))
            except Exception:
                pass

        # Prune older mtime entries for the same path
        stale_keys = [ck for ck in _MEM_CMP_CACHE if ck[0] == resolved_str and ck != cache_key]
        for sk in stale_keys:
            _MEM_CMP_CACHE.pop(sk, None)
        _MEM_CMP_CACHE[cache_key] = merged
        return dict(merged)


def lookup_cmp_code(
    cmp_code: str,
    index_path: Optional[Path | str] = None,
) -> Optional[dict[str, Any]]:
    """Looks up a `CMP\\d{6,9}` code in `cmp_code_index.json` (plus built-in hints)."""
    canon = extract_cmp_code_from_text(cmp_code) or str(cmp_code or "").strip().upper()
    if not canon:
        return None
    idx = load_cmp_code_index(index_path=index_path)
    hit = idx.get(canon)
    return dict(hit) if isinstance(hit, dict) else None


def record_cmp_code_observation(
    cmp_code: str,
    set_name: str,
    subset_name: str = "Base",
    *,
    confidence: float = 0.90,
    source: str = "confirmed_scan",
    back_tokens: Optional[list[str]] = None,
    index_path: Optional[Path | str] = None,
) -> Optional[dict[str, Any]]:
    """
    Records/updates `(cmp_code -> {set, subset, confidence, count, source})` atomically in
    `get_live_base_dir() / "Cache" / "Checklists" / "cmp_code_index.json"`.
    """
    canon = extract_cmp_code_from_text(cmp_code)
    s_clean = " ".join(str(set_name or "").split()).strip()
    sub_clean = " ".join(str(subset_name or "Base").split()).strip() or "Base"
    if not canon or not s_clean:
        return None

    prod_path = Path(index_path) if index_path is not None else _get_prod_cmp_index_path()
    write_target = resolve_sandbox_write_path(prod_path)
    path = prepare_sandbox_cow_write_path(prod_path, copy_if_missing=True)
    if path != write_target:
        path = write_target
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_p = path.with_suffix(".json.lock")
    conf_clamped = round(float(np.clip(confidence, 0.05, 1.0)), 4)
    now_iso = datetime.now().isoformat(timespec="seconds")
    clean_toks = list(dict.fromkeys(str(t).strip().upper() for t in (back_tokens or []) if str(t).strip()))

    with _INDEX_LOCK, interprocess_file_lock(lock_p, timeout=10.0):
        disk_entries: dict[str, dict[str, Any]] = {}
        if path.exists() and path.is_file():
            try:
                disk_entries = _coerce_index_dict(json.loads(path.read_text(encoding="utf-8-sig")))
            except Exception:
                disk_entries = {}

        prev = disk_entries.get(canon)
        if prev is not None:
            same_mapping = (
                canonical_set_key(prev.get("set", "")) == canonical_set_key(s_clean)
                and norm(prev.get("subset", "Base")) == norm(sub_clean)
            )
            if same_mapping:
                new_count = int(prev.get("count", 1)) + 1
                # Confidence grows asymptotically toward 0.99 as repeated independent observations agree
                new_conf = round(float(min(0.995, max(float(prev.get("confidence", 0.0)), conf_clamped) + 0.015)), 4)
                merged_toks = list(dict.fromkeys(list(prev.get("back_tokens") or []) + clean_toks))[:24]
                entry = {
                    "set": s_clean,
                    "subset": sub_clean,
                    "confidence": new_conf,
                    "count": new_count,
                    "source": str(source or prev.get("source") or "confirmed_scan"),
                    "back_tokens": merged_toks,
                    "updated_at": now_iso,
                }
            elif conf_clamped > float(prev.get("confidence", 0.0)) + 0.10 and int(prev.get("count", 1)) <= 1:
                entry = {
                    "set": s_clean,
                    "subset": sub_clean,
                    "confidence": conf_clamped,
                    "count": 1,
                    "source": str(source or "confirmed_scan"),
                    "back_tokens": clean_toks[:24],
                    "updated_at": now_iso,
                }
            else:
                entry = prev
        else:
            entry = {
                "set": s_clean,
                "subset": sub_clean,
                "confidence": conf_clamped,
                "count": 1,
                "source": str(source or "confirmed_scan"),
                "back_tokens": clean_toks[:24],
                "updated_at": now_iso,
            }

        disk_entries[canon] = entry
        atomic_write_text(path, json.dumps(disk_entries, indent=2, ensure_ascii=False), encoding="utf-8")

        resolved_str = str(path.resolve())
        prod_resolved_str = str(prod_path.resolve())
        for ck in [k for k in _MEM_CMP_CACHE if k[0] in (resolved_str, prod_resolved_str)]:
            _MEM_CMP_CACHE.pop(ck, None)
        merged_mem = _seed_entries_from_config()
        merged_mem.update(disk_entries)
        st_ns = int(path.stat().st_mtime_ns) if path.exists() else 0
        _MEM_CMP_CACHE[(resolved_str, st_ns)] = merged_mem

    return dict(entry)


def _coerce_rgb_uint8(img: Any) -> Optional[np.ndarray]:
    if img is None:
        return None
    if isinstance(img, (str, Path)):
        p = Path(img)
        if not p.exists() or not p.is_file():
            return None
        try:
            with Image.open(p) as im:
                return np.ascontiguousarray(im.convert("RGB"), dtype=np.uint8)
        except Exception:
            return None
    if isinstance(img, Image.Image):
        return np.ascontiguousarray(img.convert("RGB"), dtype=np.uint8)
    arr = np.asarray(img)
    if arr.size == 0:
        return None
    if arr.ndim == 2:
        arr = np.stack([arr, arr, arr], axis=-1)
    elif arr.ndim == 3 and arr.shape[2] == 4:
        arr = arr[:, :, :3]
    if arr.ndim != 3 or arr.shape[2] != 3:
        return None
    return np.ascontiguousarray(arr, dtype=np.uint8)


def _default_ocr_lines_fn(img_np: np.ndarray) -> list[str]:
    from Core.compute_backend import demote_to_cpu_on_error, get_accelerated_rapidocr

    if img_np is None or img_np.size == 0:
        return []
    ocr_engine = get_accelerated_rapidocr()
    if ocr_engine is None:
        return []
    for attempt in range(2):
        try:
            res, _ = ocr_engine(img_np)
            if not res:
                return []
            return [str(it[1]).strip() for it in res if len(it) >= 2 and it[1] and str(it[1]).strip()]
        except Exception as exc:
            if attempt == 0:
                demote_to_cpu_on_error(exc)
                ocr_engine = get_accelerated_rapidocr()
                if ocr_engine is None:
                    return []
            else:
                return []
    return []


def enhance_strip_clahe_unsharp(strip_rgb: np.ndarray) -> np.ndarray:
    """
    Applies CLAHE local contrast enhancement on CIELAB luminance + unsharp masking
    (upscaling tiny reference strips so 4pt legal/CMP text is sharp for Pass-2 OCR).
    """
    arr = np.ascontiguousarray(strip_rgb, dtype=np.uint8)
    h, w = arr.shape[:2]
    if h < 140 and h > 0 and w > 0:
        scale = min(2.5, max(1.5, 160.0 / float(h)))
        arr = cv2.resize(
            arr,
            (max(32, int(round(w * scale))), max(32, int(round(h * scale)))),
            interpolation=cv2.INTER_CUBIC,
        )
    lab = cv2.cvtColor(arr, cv2.COLOR_RGB2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=2.6, tileGridSize=(8, 8))
    l_enh = clahe.apply(l_ch)
    merged_rgb = cv2.cvtColor(cv2.merge([l_enh, a_ch, b_ch]), cv2.COLOR_LAB2RGB)
    blurred = cv2.GaussianBlur(merged_rgb, (0, 0), sigmaX=1.2)
    sharpened = cv2.addWeighted(merged_rgb, 1.55, blurred, -0.55, 0)
    return np.ascontiguousarray(sharpened, dtype=np.uint8)


def _extract_back_tokens_from_lines(lines: list[str]) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for line in lines:
        for m in _BACK_USEFUL_TOKEN_RE.finditer(str(line or "")):
            tok = " ".join(m.group(0).upper().split())
            if tok and tok not in seen:
                seen.add(tok)
                tokens.append(tok)
    return tokens


def run_two_pass_consensus_back_ocr(
    back_img: Any,
    ocr_lines_fn: Optional[Callable[[np.ndarray], list[str]]] = None,
    strip_ratio: float = 0.22,
) -> dict[str, Any]:
    """
    Runs offline 2-pass consensus OCR over a card back image:
      - Pass 1: Raw top 22% & bottom 22% strips (plus full raw fallback if strips return empty)
      - Pass 2: CLAHE + unsharp contrast-enhanced top 22% & bottom 22% strips

    Returns `{cmp_code, pass1_cmp, pass2_cmp, consensus, confidence, back_tokens, pass1_lines, pass2_lines}`.
    """
    rgb = _coerce_rgb_uint8(back_img)
    if rgb is None or rgb.size == 0:
        return {
            "cmp_code": "",
            "pass1_cmp": "",
            "pass2_cmp": "",
            "consensus": False,
            "confidence": 0.0,
            "back_tokens": [],
            "pass1_lines": [],
            "pass2_lines": [],
        }

    run_ocr = ocr_lines_fn or _default_ocr_lines_fn
    h, w = rgb.shape[:2]
    band_h = max(12, int(round(h * float(np.clip(strip_ratio, 0.10, 0.45)))))

    top_raw = rgb[:band_h, :, :]
    bot_raw = rgb[max(0, h - band_h) :, :, :]

    # Pass 1: Raw strips (bottom legal strip prioritized first for CMP)
    p1_bot = list(run_ocr(bot_raw) or [])
    p1_top = list(run_ocr(top_raw) or [])
    p1_lines = p1_bot + p1_top
    if not p1_lines:
        p1_lines = list(run_ocr(rgb) or [])
    p1_cmp = extract_cmp_code_from_text(p1_bot) or extract_cmp_code_from_text(p1_lines)

    # Pass 2: CLAHE + Unsharp contrast-enhanced top & bottom 22% strips
    bot_enh = enhance_strip_clahe_unsharp(bot_raw)
    top_enh = enhance_strip_clahe_unsharp(top_raw)
    p2_bot = list(run_ocr(bot_enh) or [])
    p2_top = list(run_ocr(top_enh) or [])
    p2_lines = p2_bot + p2_top
    p2_cmp = extract_cmp_code_from_text(p2_bot) or extract_cmp_code_from_text(p2_lines)

    p1_toks = _extract_back_tokens_from_lines(p1_lines)
    p2_toks = _extract_back_tokens_from_lines(p2_lines)
    consensus_toks = [t for t in p1_toks if t in set(p2_toks)]
    merged_toks = list(dict.fromkeys(consensus_toks + p1_toks + p2_toks))[:24]

    if p1_cmp and p2_cmp and p1_cmp == p2_cmp:
        chosen_cmp = p1_cmp
        consensus = True
        conf = 0.98
    elif p2_cmp and not p1_cmp:
        chosen_cmp = p2_cmp
        consensus = False
        conf = 0.82
    elif p1_cmp and not p2_cmp:
        chosen_cmp = p1_cmp
        consensus = False
        conf = 0.80
    elif p1_cmp and p2_cmp and p1_cmp != p2_cmp:
        # Prefer enhanced high-res strip pass on digit ambiguity, with reduced confidence
        chosen_cmp = p2_cmp
        consensus = False
        conf = 0.68
    else:
        chosen_cmp = ""
        consensus = False
        conf = 0.0

    return {
        "cmp_code": chosen_cmp,
        "pass1_cmp": p1_cmp,
        "pass2_cmp": p2_cmp,
        "consensus": consensus,
        "confidence": conf,
        "back_tokens": merged_toks,
        "pass1_lines": p1_lines,
        "pass2_lines": p2_lines,
    }


def auto_harvest_cmp_from_back_path(
    back_path: Optional[Path | str],
    set_name: str,
    subset_name: str = "Base",
    *,
    source: str = "reference_back",
    ocr_lines_fn: Optional[Callable[[np.ndarray], list[str]]] = None,
    index_path: Optional[Path | str] = None,
) -> Optional[str]:
    """
    Lazily extracts and caches a CMP code from a local reference/collection/prototype back image
    at most once per path per process. Returns the harvested `CMP...` code if found.
    """
    if not back_path or not set_name:
        return None
    p = Path(back_path)
    if not p.exists() or not p.is_file():
        return None
    memo_k = str(p.resolve()).lower()
    with _INDEX_LOCK:
        if memo_k in _HARVESTED_BACK_PATHS_MEMO:
            return None
        _HARVESTED_BACK_PATHS_MEMO.add(memo_k)
        if len(_HARVESTED_BACK_PATHS_MEMO) > 8192:
            _HARVESTED_BACK_PATHS_MEMO.clear()

    res = run_two_pass_consensus_back_ocr(p, ocr_lines_fn=ocr_lines_fn)
    cmp_c = str(res.get("cmp_code") or "").strip()
    if cmp_c:
        record_cmp_code_observation(
            cmp_c,
            set_name=set_name,
            subset_name=subset_name or "Base",
            confidence=float(res.get("confidence", 0.85)),
            source=source,
            back_tokens=res.get("back_tokens"),
            index_path=index_path,
        )
        return cmp_c
    return None


def _discover_local_back_images(
    reference_dir: Optional[Path] = None,
    reviewed_dir: Optional[Path] = None,
    prototypes_dir: Optional[Path] = None,
    set_filter: Optional[str] = None,
) -> list[tuple[Path, str, str, str]]:
    """
    Discovers local `_B` back images across `Reference_Library`, `_My_Collection`, and
    `Scanner_Prototypes` (100% offline local filesystem only).
    Returns `[(img_path, set_name, subset_name, source_label), ...]`.
    """
    lib_root = get_live_set_library_root()
    live_base = get_live_base_dir()
    ref_root = Path(reference_dir) if reference_dir is not None else (lib_root / "Reference_Library")
    rev_root = Path(reviewed_dir) if reviewed_dir is not None else (lib_root / "_My_Collection")
    proto_root = Path(prototypes_dir) if prototypes_dir is not None else (live_base / "Cache" / "Scanner_Prototypes")

    target_sk = canonical_set_key(set_filter) if (set_filter and str(set_filter).strip()) else ""
    discovered: list[tuple[Path, str, str, str]] = []
    seen_paths: set[str] = set()

    for root_p, src_lbl in (
        (ref_root, "reference_library_2pass"),
        (rev_root, "reviewed_collection_2pass"),
        (proto_root, "scanner_prototypes_2pass"),
    ):
        if not root_p.exists() or not root_p.is_dir():
            continue

        # Check flat or set-subfolder back images
        candidate_files: list[Path] = []
        for entry in sorted(root_p.iterdir(), key=lambda x: x.name.lower()):
            if entry.is_dir():
                if target_sk and canonical_set_key(entry.name.replace("_", " ")) != target_sk:
                    continue
                for sub_f in sorted(entry.iterdir(), key=lambda x: x.name.lower()):
                    if sub_f.is_file() and sub_f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                        candidate_files.append(sub_f)
            elif entry.is_file() and entry.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                candidate_files.append(entry)

        for img_p in candidate_files:
            parsed = parse_unified_card_filename(img_p.name)
            if parsed is not None:
                if parsed.get("side") != "B":
                    continue
                s_name = str(parsed.get("set") or img_p.parent.name.replace("_", " ")).strip()
                sub_name = str(parsed.get("subset") or "Base").strip() or "Base"
            else:
                if not img_p.stem.upper().endswith("_B"):
                    continue
                s_name = img_p.parent.name.replace("_", " ").strip() if img_p.parent != root_p else ""
                sub_name = "Base"

            if not s_name:
                continue
            if target_sk and canonical_set_key(s_name) != target_sk:
                continue
            rk = str(img_p.resolve()).lower()
            if rk in seen_paths:
                continue
            seen_paths.add(rk)
            discovered.append((img_p, s_name, sub_name, src_lbl))

    return discovered


def harvest_cmp_codes_from_library(
    *,
    reference_dir: Optional[Path | str] = None,
    reviewed_dir: Optional[Path | str] = None,
    prototypes_dir: Optional[Path | str] = None,
    set_filter: Optional[str] = None,
    max_images: Optional[int] = None,
    max_per_subset: int = 3,
    require_consensus: bool = False,
    dry_run: bool = False,
    index_path: Optional[Path | str] = None,
    ocr_lines_fn: Optional[Callable[[np.ndarray], list[str]]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Runs offline 2-pass consensus OCR over local back images in `Reference_Library`,
    `_My_Collection`, and `Scanner_Prototypes` to populate `cmp_code_index.json` (zero web calls).
    """
    candidates = _discover_local_back_images(
        reference_dir=Path(reference_dir) if reference_dir is not None else None,
        reviewed_dir=Path(reviewed_dir) if reviewed_dir is not None else None,
        prototypes_dir=Path(prototypes_dir) if prototypes_dir is not None else None,
        set_filter=set_filter,
    )

    subset_attempts: dict[tuple[str, str], int] = {}
    subset_locked: set[tuple[str, str]] = set()
    scanned_count = 0
    harvested_count = 0
    consensus_count = 0
    harvested_codes: dict[str, dict[str, Any]] = {}

    for img_p, s_name, sub_name, src_lbl in candidates:
        if max_images is not None and scanned_count >= int(max_images):
            break
        sub_key = (canonical_set_key(s_name), norm(sub_name))
        if sub_key in subset_locked:
            continue
        if max_per_subset > 0 and subset_attempts.get(sub_key, 0) >= max_per_subset:
            continue

        subset_attempts[sub_key] = subset_attempts.get(sub_key, 0) + 1
        scanned_count += 1

        ocr_res = run_two_pass_consensus_back_ocr(img_p, ocr_lines_fn=ocr_lines_fn)
        cmp_code = str(ocr_res.get("cmp_code") or "").strip()
        is_cons = bool(ocr_res.get("consensus"))
        if not cmp_code:
            continue
        if require_consensus and not is_cons:
            continue

        if is_cons:
            consensus_count += 1
            subset_locked.add(sub_key)

        harvested_count += 1
        entry_preview = {
            "set": s_name,
            "subset": sub_name,
            "confidence": float(ocr_res.get("confidence", 0.85)),
            "consensus": is_cons,
            "source": src_lbl,
            "back_tokens": list(ocr_res.get("back_tokens") or []),
            "image": str(img_p),
        }
        harvested_codes[cmp_code] = entry_preview

        if not dry_run:
            record_cmp_code_observation(
                cmp_code=cmp_code,
                set_name=s_name,
                subset_name=sub_name,
                confidence=float(ocr_res.get("confidence", 0.85)),
                source=src_lbl,
                back_tokens=ocr_res.get("back_tokens"),
                index_path=index_path,
            )
        if log_cb:
            log_cb(
                f"  [CMP] {cmp_code} -> {s_name} / {sub_name} "
                f"(consensus={is_cons}, conf={ocr_res.get('confidence', 0.0):.2f})"
            )

    if not dry_run:
        out_path = resolve_sandbox_write_path(index_path) if index_path is not None else get_cmp_index_write_path()
    else:
        out_path = Path(index_path) if index_path is not None else get_cmp_index_path()
    return {
        "ok": True,
        "success": True,
        "dry_run": bool(dry_run),
        "candidates_found": len(candidates),
        "images_scanned": scanned_count,
        "harvested_count": harvested_count,
        "consensus_count": consensus_count,
        "harvested_codes": harvested_codes,
        "index_path": str(out_path),
    }


__all__ = [
    "auto_harvest_cmp_from_back_path",
    "enhance_strip_clahe_unsharp",
    "extract_cmp_code_from_text",
    "extract_cmp_codes_from_text",
    "get_cmp_index_path",
    "harvest_cmp_codes_from_library",
    "load_cmp_code_index",
    "lookup_cmp_code",
    "record_cmp_code_observation",
    "run_two_pass_consensus_back_ocr",
]
