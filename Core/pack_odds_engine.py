from __future__ import annotations

"""
Core/pack_odds_engine.py — Persistent Pack Odds & Derived Print-Run Store.

Supports:
  1. Topps Odds PDF extraction (via `pdfplumber` when installed, with `pymupdf`/`fitz`
     coordinate/table/text extraction as seamless primary/fallback).
  2. Manual Odds & Third-Party Print-Run Guide PDF drop-ins (e.g. SlabSquatch
     Substack lines like `Base Foil Filagree- ~820 ea`, `Gold /2026`, etc.).
  3. Serial-numbered anchor print-run derivation:
       total_packs[fmt] = serial_max * card_count * odds_denom
       est_print_run    = round(sum(total_packs[fmt] / odds_denom[fmt]) / card_count)
  4. Universal deterministic fallback for non-odds / Panini / Vintage sets:
       Subset_Tier ASC -> Serial Print Run DESC (Unnumbered -> /2026 -> ... -> /1) -> Alphabetical
  5. Persistent storage in:
       Data/Checklists_and_Resources/Set_Pack_Odds.json
       Data/Checklists_and_Resources/Set_Pack_Odds.csv
"""

from collections import OrderedDict
import csv
from datetime import datetime, timezone
from difflib import SequenceMatcher
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
from statistics import median
import threading
from typing import Any, Callable, Iterable, Mapping, Optional, Union
import xml.etree.ElementTree as ET

import Core.config as _cfg

try:
    import pdfplumber  # type: ignore
except ImportError:
    pdfplumber = None

try:
    import pymupdf  # type: ignore
except ImportError:
    pymupdf = None

__version__ = "0.29.0-beta.11"

SCHEMA_VERSION = 1
TOPPS_ODDS_INDEX_URL = "https://www.topps.com/pages/odds"
DEFAULT_GDRIVE_SLABSQUATCH_DIR = Path(r"G:\My Drive\Tabulas Card Hub\SlabSquatch_Imports")
DEFAULT_PENDING_REMINDER_HOURS = 48.0

_ORIG_CHECKLIST_DIR = Path(getattr(_cfg, "CHECKLIST_DIR", Path(_cfg._INITIAL_BASE_DIR) / "Data" / "Checklists_and_Resources"))
_ORIG_SET_CHECKLISTS_DIR = Path(getattr(_cfg, "SET_CHECKLISTS_DIR", _ORIG_CHECKLIST_DIR / "Set_Checklists"))

_PACK_ODDS_STORE_LOCK = threading.Lock()
_PACK_ODDS_STORE_CACHE: OrderedDict[tuple[str, int, int], dict[str, Any]] = OrderedDict()
_PACK_ODDS_FUZZY_CACHE: OrderedDict[tuple[str, int, int, str, str], str] = OrderedDict()


def clear_pack_odds_cache() -> None:
    """Clears in-memory mtime-validated `Set_Pack_Odds.json` and fuzzy-match caches."""
    with _PACK_ODDS_STORE_LOCK:
        _PACK_ODDS_STORE_CACHE.clear()
        _PACK_ODDS_FUZZY_CACHE.clear()

DEFAULT_PACK_CONFIGS: dict[str, int] = {
    "Hobby": 12,
    "Jumbo": 40,
    "Value": 12,
    "Blaster": 12,
    "Fat Pack": 36,
    "Hanger": 59,
    "Mega": 16,
    "Super Box": 14,
    "Retail": 12,
}

_FORMAT_ALIASES: dict[str, str] = {
    "hobby": "Hobby",
    "hby": "Hobby",
    "jumbo": "Jumbo",
    "hta": "Jumbo",
    "hta jumbo": "Jumbo",
    "hobby jumbo": "Jumbo",
    "value": "Value",
    "value box": "Value",
    "blaster": "Blaster",
    "blaster box": "Blaster",
    "fat pack": "Fat Pack",
    "cello": "Fat Pack",
    "value pack": "Fat Pack",
    "hanger": "Hanger",
    "hanger box": "Hanger",
    "mega": "Mega",
    "mega box": "Mega",
    "monster": "Mega",
    "monster box": "Mega",
    "super box": "Super Box",
    "retail": "Retail",
    "collector": "Collector",
    "breaker": "Breaker",
    "fanatics": "Fanatics",
}

_ODDS_RATIO_RE = re.compile(
    r"(?:1\s*[:]\s*(\d[\d,]*(?:\.\d+)?)|\b1\s+in\s+(\d[\d,]*(?:\.\d+)?))",
    re.IGNORECASE,
)
_SERIAL_SLASH_RE = re.compile(
    r"(?<![A-Za-z0-9:/])(?:#\s*/\s*|/\s*|to\s*/\s*)(\d{1,5})\b|\b1\s*/\s*(1)\b",
    re.IGNORECASE,
)
_PACK_CARDS_RE = re.compile(
    r"\b(hobby|jumbo|hta|value|blaster|fat\s*pack|hanger|mega|super\s*box|retail|collector)\b"
    r"[^0-9]{0,25}(\d{1,3})\s*cards?\s*(?:per\s*pack|/\s*pack)",
    re.IGNORECASE,
)
_GUIDE_PR_RE = re.compile(
    r"(?:~|approx\.?|est\.?|about)\s*(\d[\d,]*)\s*(?:ea\.?|each|copies|printed|cards?(?!\s*(?:cl|checklist)\b)|only)?\b"
    r"|(\d[\d,]*)\s*(?:ea\.?|each|copies|printed|cards?(?!\s*(?:cl|checklist)\b))\b"
    r"|(?:[-–—:]\s*)(\d[\d,]*)\s*only\b"
    r"|print\s*run\s*[:\-]\s*~?\s*(\d[\d,]*)\b",
    re.IGNORECASE,
)
_GUIDE_TILDE_NUM_RE = re.compile(r"~\s*(\d[\d,]*)\b")
_GUIDE_CHECKLIST_PAREN_RE = re.compile(
    r"\(\s*(\d[\d,]*)\s*[- ]?\s*cards?\s*(?:cl|checklist)\s*\)",
    re.IGNORECASE,
)
_GUIDE_FORMAT_ONLY_PAREN_RE = re.compile(
    r"\(\s*(?:[^()]*\b(?:only|exclusive|excl\.?)\b[^()]*)\)",
    re.IGNORECASE,
)
_BASE_PROD_LABEL_RE = re.compile(
    r"^base(?:\s+card)?\s+production$",
    re.IGNORECASE,
)
_PENDING_HEADER_IGNORE_RE = re.compile(
    r"^(?:subject|from|to|date|sent|http|https|note|notes|source|link)\b",
    re.IGNORECASE,
)

_AUTO_RE = re.compile(
    r"\b(?:autographs?|autos?|signatures?|signed|cut\s+sig(?:nature)?s?|ink)\b",
    re.IGNORECASE,
)
_RELIC_RE = re.compile(
    r"\b(?:relics?|memorabilia|patch(?:es)?|jerseys?|swatch(?:es)?|materials?|bats?|artifacts?|leather|wood)\b",
    re.IGNORECASE,
)
_BASE_EXACT_RE = re.compile(
    r"^(?:base(?:\s+set|\s+cards?|\s+paper)?|paper\s+base)$",
    re.IGNORECASE,
)
_PARALLEL_HINT_RE = re.compile(
    r"\b(?:foil|refractor|x[\s\-]?fractor|superfractor|foilfractor|logofractor|prism|wave|"
    r"shimmer|speckle|sparkle|mojo|lava|sapphire|diamante|sandglitter|filigree|filagree|"
    r"holo|rainbow|sepia|border|printing\s+plate|vintage\s+stock|independence\s+day|"
    r"mother'?s\s+day|father'?s\s+day|memorial\s+day|camo|clear|acetate|canvas|mini|"
    r"red|blue|green|gold|orange|purple|pink|black|silver|yellow|aqua|teal|magenta)\b",
    re.IGNORECASE,
)
_SP_HINT_RE = re.compile(
    r"\b(?:ssp|sp|short\s+prints?|golden\s+mirror|true\s+photo|heavy\s+lumber|"
    r"home\s+field\s+advantage|all\s+kings|image\s+variation|photo\s+variation)\b",
    re.IGNORECASE,
)


# ==============================================================================
# 1. PATHS & STORE PERSISTENCE
# ==============================================================================
def get_pack_odds_json_path(store_path: Optional[Path | str] = None) -> Path:
    """Resolves `Data/Checklists_and_Resources/Set_Pack_Odds.json` dynamically."""
    if store_path is not None:
        return Path(store_path)
    cfg_dir = Path(getattr(_cfg, "CHECKLIST_DIR", _ORIG_CHECKLIST_DIR))
    if cfg_dir != _ORIG_CHECKLIST_DIR:
        return cfg_dir / "Set_Pack_Odds.json"
    return _cfg.get_live_base_dir() / "Data" / "Checklists_and_Resources" / "Set_Pack_Odds.json"


def get_pack_odds_csv_path(store_path: Optional[Path | str] = None) -> Path:
    """Resolves the flat CSV summary path alongside `Set_Pack_Odds.json`."""
    return get_pack_odds_json_path(store_path).with_suffix(".csv")


def get_slabsquatch_imports_dir(imports_dir: Optional[Path | str] = None) -> Path:
    """Resolves `Data/Checklists_and_Resources/SlabSquatch_Imports` dynamically via `Core.config`."""
    if imports_dir is not None:
        return Path(imports_dir)
    cfg_dir = Path(getattr(_cfg, "CHECKLIST_DIR", _ORIG_CHECKLIST_DIR))
    if cfg_dir != _ORIG_CHECKLIST_DIR:
        return cfg_dir / "SlabSquatch_Imports"
    return _cfg.resolve_sandbox_write_path(
        _cfg.get_live_base_dir() / "Data" / "Checklists_and_Resources" / "SlabSquatch_Imports"
    )


def get_slabsquatch_gdrive_dir(gdrive_dir: Optional[Path | str] = None) -> Optional[Path]:
    """
    Resolves the optional Google Drive SlabSquatch mirror folder
    (default `G:\\My Drive\\Tabulas Card Hub\\SlabSquatch_Imports`).
    Returns `None` when absent or when running in isolated pytest mode (`TABULAS_TEST_VAULT_DIR`)
    without an explicit `gdrive_dir`. Allowed read-only in `APP_MODE=sandbox`.
    """
    if gdrive_dir is not None and str(gdrive_dir).strip():
        cand = Path(gdrive_dir)
        return cand if cand.is_dir() else None

    if str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip():
        return None

    env_dir = str(os.environ.get("TABULAS_SLABSQUATCH_GDRIVE_DIR") or "").strip()

    try:
        from Core.pricing_policy import load_pricing_policy

        pol = load_pricing_policy()
        sq_cfg = pol.get("slabsquatch_automation") if isinstance(pol.get("slabsquatch_automation"), Mapping) else {}
        pol_gd = str(sq_cfg.get("watched_gdrive_dir") or "").strip()
        if pol_gd:
            cand = Path(pol_gd)
            is_default_pol = os.path.normcase(str(cand)) == os.path.normcase(str(DEFAULT_GDRIVE_SLABSQUATCH_DIR))
            if is_default_pol and env_dir and Path(env_dir).is_dir():
                return Path(env_dir)
            if cand.is_dir():
                return cand
    except Exception:
        pass

    if env_dir:
        cand = Path(env_dir)
        return cand if cand.is_dir() else None

    try:
        settings = _cfg.load_scraper_settings()
        cfg_gd = str(settings.get("slabsquatch_gdrive_dir") or "").strip()
        if cfg_gd:
            cand = Path(cfg_gd)
            return cand if cand.is_dir() else None
    except Exception:
        pass

    return DEFAULT_GDRIVE_SLABSQUATCH_DIR if DEFAULT_GDRIVE_SLABSQUATCH_DIR.is_dir() else None


def _empty_store() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": "",
        "sets": {},
    }


def _store_cache_sig(path: Path) -> Optional[tuple[str, int, int]]:
    try:
        st = path.stat()
    except OSError:
        return None
    return (os.path.normcase(str(path.resolve())), int(st.st_mtime_ns), int(st.st_size))


def load_pack_odds_store(store_path: Optional[Path | str] = None) -> dict[str, Any]:
    """Loads `Set_Pack_Odds.json` safely with mtime+size LRU caching."""
    path = _cfg.resolve_sandbox_read_path(get_pack_odds_json_path(store_path))
    sig = _store_cache_sig(path)
    if sig is None:
        return _empty_store()
    with _PACK_ODDS_STORE_LOCK:
        hit = _PACK_ODDS_STORE_CACHE.get(sig)
        if hit is not None:
            _PACK_ODDS_STORE_CACHE.move_to_end(sig)
            return hit
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            data = _empty_store()
        else:
            sets = raw.get("sets")
            data = {
                "schema_version": int(raw.get("schema_version") or SCHEMA_VERSION),
                "updated_at": str(raw.get("updated_at") or ""),
                "sets": dict(sets) if isinstance(sets, dict) else {},
            }
    except Exception:
        data = _empty_store()

    with _PACK_ODDS_STORE_LOCK:
        stale = [k for k in _PACK_ODDS_STORE_CACHE if k[0] == sig[0] and k != sig]
        for sk in stale:
            _PACK_ODDS_STORE_CACHE.pop(sk, None)
        _PACK_ODDS_STORE_CACHE[sig] = data
        _PACK_ODDS_STORE_CACHE.move_to_end(sig)
        while len(_PACK_ODDS_STORE_CACHE) > 8:
            _PACK_ODDS_STORE_CACHE.popitem(last=False)
    return data


def save_pack_odds_store(
    store: dict[str, Any],
    store_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Atomically writes `Set_Pack_Odds.json` AND flat `Set_Pack_Odds.csv` summary."""
    json_path = _cfg.prepare_sandbox_cow_write_path(get_pack_odds_json_path(store_path), copy_if_missing=True)
    csv_path = get_pack_odds_csv_path(json_path)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = json_path.with_suffix(".json.lock")

    now_iso = datetime.now().isoformat(timespec="seconds")
    out_store: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": now_iso,
        "sets": dict(store.get("sets") or {}),
    }

    csv_cols = [
        "Set",
        "Subset",
        "Subset_Family",
        "Subset_Tier",
        "Serial_Max",
        "Est_Print_Run",
        "Rarity_Rank",
        "Odds_By_Format",
        "Source",
        "Updated_At",
        "Format_EV_Summary",
    ]
    csv_rows: list[dict[str, Any]] = []
    for set_key in sorted(out_store["sets"].keys()):
        set_rec = out_store["sets"][set_key]
        if not isinstance(set_rec, dict):
            continue
        set_disp = str(set_rec.get("set_name") or set_key)
        set_upd = str(set_rec.get("updated_at") or now_iso)
        fmt_ev_map = set_rec.get("format_ev") if isinstance(set_rec.get("format_ev"), dict) else {}
        fmt_ev_str = "; ".join(f"{k}: {v}" for k, v in sorted(fmt_ev_map.items())) if fmt_ev_map else ""
        subs_map = set_rec.get("subsets") or {}
        ordered_subs = sorted(
            (s for s in subs_map.values() if isinstance(s, dict)),
            key=lambda s: (int(s.get("rarity_rank") or 999999), str(s.get("subset_name") or "").casefold()),
        )
        for sub_rec in ordered_subs:
            odds_fmt = sub_rec.get("odds_by_format") or {}
            odds_str = "; ".join(f"{k}: 1:{v}" for k, v in sorted(odds_fmt.items())) if isinstance(odds_fmt, dict) else ""
            csv_rows.append({
                "Set": set_disp,
                "Subset": str(sub_rec.get("subset_name") or ""),
                "Subset_Family": str(sub_rec.get("subset_family") or ""),
                "Subset_Tier": int(sub_rec.get("subset_tier") or 0),
                "Serial_Max": "" if sub_rec.get("serial_max") is None else int(sub_rec["serial_max"]),
                "Est_Print_Run": "" if sub_rec.get("est_print_run") is None else int(sub_rec["est_print_run"]),
                "Rarity_Rank": int(sub_rec.get("rarity_rank") or 0),
                "Odds_By_Format": odds_str,
                "Source": str(sub_rec.get("source") or set_rec.get("source") or ""),
                "Updated_At": set_upd,
                "Format_EV_Summary": fmt_ev_str,
            })

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=csv_cols, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(csv_rows)

    with _cfg.interprocess_file_lock(lock_path):
        _cfg.atomic_write_text(json_path, json.dumps(out_store, indent=2), encoding="utf-8")
        _cfg.atomic_write_text(csv_path, buf.getvalue(), encoding="utf-8-sig")

    try:
        norm_p = os.path.normcase(str(json_path.resolve()))
        with _PACK_ODDS_STORE_LOCK:
            for k in [k for k in _PACK_ODDS_STORE_CACHE if k[0] == norm_p]:
                _PACK_ODDS_STORE_CACHE.pop(k, None)
            for fk in [fk for fk in _PACK_ODDS_FUZZY_CACHE if fk[0] == norm_p]:
                _PACK_ODDS_FUZZY_CACHE.pop(fk, None)
    except Exception:
        pass

    return out_store


# ==============================================================================
# 2. TEXT, TOKEN & PDF EXTRACTION HELPERS
# ==============================================================================
def _clean_label(val: Any) -> str:
    return " ".join(str(val or "").replace("\u00a0", " ").split()).strip()


def _normalize_format_name(fmt: str) -> str:
    s = _clean_label(fmt).lower()
    if not s:
        return "Hobby"
    for alias, canon in _FORMAT_ALIASES.items():
        if alias in s:
            return canon
    return _clean_label(fmt).title()


def parse_odds_ratio(raw: str) -> Optional[float]:
    """Parses `'1:18'`, `'1 : 24'`, `'1:1,250'`, `'1 in 24'` -> denominator float."""
    if not raw:
        return None
    m = _ODDS_RATIO_RE.search(str(raw))
    if not m:
        return None
    num_s = (m.group(1) or m.group(2) or "").replace(",", "").strip()
    try:
        val = float(num_s)
        return val if math.isfinite(val) and val > 0 else None
    except Exception:
        return None


def extract_serial_max(text: str) -> Optional[int]:
    """Extracts serial print run cap from text like `'Gold /2026'`, `'Red /5'`, `'1/1'`."""
    if not text:
        return None
    # Strip odds ratios first so `1:50` isn't mistaken for serial
    cleaned = _ODDS_RATIO_RE.sub(" ", str(text))
    matches: list[int] = []
    for m in _SERIAL_SLASH_RE.finditer(cleaned):
        grp = m.group(1) or m.group(2)
        if not grp:
            continue
        try:
            v = int(grp)
            if 1 <= v <= 25000:
                matches.append(v)
        except Exception:
            continue
    if not matches:
        return None
    return min(matches)


def infer_subset_tier(subset_name: str, serial_max: Optional[int] = None) -> int:
    """
    Infers deterministic subset rarity tier:
      0 = Base
      1 = Unnumbered Parallel / Unnumbered Insert
      2 = Serial-Numbered Parallel or Short Print / SSP
      3 = Autograph / Relic / 1-of-1 Superfractor / Printing Plate
    """
    s = _clean_label(subset_name)
    if not s or _BASE_EXACT_RE.match(s):
        return 0
    if _AUTO_RE.search(s) or _RELIC_RE.search(s):
        return 3
    if serial_max is not None and serial_max <= 1:
        return 3
    if re.search(r"\b(?:superfractor|foilfractor|printing\s+plate|1\s*/\s*1)\b", s, re.IGNORECASE):
        return 3
    if serial_max is not None or _SP_HINT_RE.search(s):
        return 2
    if _PARALLEL_HINT_RE.search(s):
        return 1
    return 1


def infer_subset_family(subset_name: str) -> str:
    """Extracts root subset family (`Base`, `Beam Team`, etc.)."""
    s = _clean_label(subset_name) or "Base"
    try:
        from Core.scope_filters import decompose_checklist_subset_and_parallel

        root_sub, _par_qual, is_base = decompose_checklist_subset_and_parallel(s, "")
        return "Base" if is_base else (root_sub or s)
    except Exception:
        return "Base" if _BASE_EXACT_RE.match(s) else s


def _norm_match_tokens(text: str) -> list[str]:
    s = re.sub(r"\b(?:base|cards?|parallels?|inserts?|autographs?|relics?)\b", " ", str(text or ""), flags=re.IGNORECASE)
    # Normalize minor spelling differences (e.g., Filagree vs Filigree)
    s = s.lower().replace("filagree", "filigree")
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return [t for t in s.split() if t]


def match_subset_to_checklist(
    raw_label: str,
    checklist_subsets: Optional[Iterable[str]] = None,
) -> str:
    """Fuzzy/token-matches a parsed PDF row label to canonical TCDB checklist subset names."""
    clean = _clean_label(raw_label)
    if not clean or not checklist_subsets:
        return clean

    candidates = [_clean_label(c) for c in checklist_subsets if _clean_label(c)]
    if not candidates:
        return clean

    cf_map = {c.casefold(): c for c in candidates}
    if clean.casefold() in cf_map:
        return cf_map[clean.casefold()]

    raw_toks = set(_norm_match_tokens(clean))
    best_cand = clean
    best_score = 0.0
    for cand in candidates:
        c_toks = set(_norm_match_tokens(cand))
        seq_ratio = SequenceMatcher(None, clean.casefold(), cand.casefold()).ratio()
        if raw_toks and c_toks:
            jacc = len(raw_toks & c_toks) / float(len(raw_toks | c_toks))
            score = 0.55 * jacc + 0.45 * seq_ratio
        else:
            score = seq_ratio
        if score > best_score:
            best_score = score
            best_cand = cand

    return best_cand if best_score >= 0.68 else clean


def _reconstruct_lines_from_pymupdf_page(page: Any) -> list[str]:
    """Reconstructs table/wrapped rows from PyMuPDF word coordinates (`get_text('words')`)."""
    lines_out: list[str] = []
    try:
        words = page.get_text("words") or []
    except Exception:
        words = []

    if words:
        # Group words by y0 band (tolerance 3.5 pt)
        words_sorted = sorted(words, key=lambda w: (round(float(w[1]) / 3.5), float(w[0])))
        rows: list[list[tuple[float, float, str]]] = []
        cur_y: Optional[float] = None
        for w in words_sorted:
            x0, y0, x1, _y1, txt = float(w[0]), float(w[1]), float(w[2]), float(w[3]), str(w[4])
            if not txt.strip():
                continue
            if cur_y is None or abs(y0 - cur_y) > 3.5:
                rows.append([(x0, x1, txt)])
                cur_y = y0
            else:
                rows[-1].append((x0, x1, txt))

        for row in rows:
            row.sort(key=lambda item: item[0])
            parts: list[str] = []
            prev_x1: Optional[float] = None
            for x0, x1, txt in row:
                if prev_x1 is not None and (x0 - prev_x1) > 16.0:
                    parts.append(" | ")
                elif parts:
                    parts.append(" ")
                parts.append(txt)
                prev_x1 = x1
            line_s = "".join(parts).strip()
            if line_s:
                lines_out.append(line_s)

    if not lines_out:
        try:
            raw_txt = page.get_text("text") or ""
            lines_out = [ln.strip() for ln in raw_txt.splitlines() if ln.strip()]
        except Exception:
            pass
    return lines_out


def extract_pdf_lines(pdf_source: Union[str, Path, bytes]) -> list[str]:
    """
    Extracts text lines from a PDF (Path, bytes, or plain text string).
    Uses `pdfplumber` when installed, with `pymupdf` (`fitz`) as primary/fallback.
    """
    if isinstance(pdf_source, str):
        p_cand = Path(pdf_source)
        if not (p_cand.exists() and p_cand.is_file()):
            return [ln.strip() for ln in pdf_source.splitlines() if ln.strip()]
        pdf_bytes = p_cand.read_bytes()
    elif isinstance(pdf_source, Path):
        if pdf_source.suffix.lower() in (".txt", ".md", ".csv"):
            return [ln.strip() for ln in pdf_source.read_text(encoding="utf-8-sig").splitlines() if ln.strip()]
        pdf_bytes = pdf_source.read_bytes()
    elif isinstance(pdf_source, (bytes, bytearray)):
        pdf_bytes = bytes(pdf_source)
        if not pdf_bytes.lstrip().startswith(b"%PDF"):
            return [ln.strip() for ln in pdf_bytes.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    else:
        return []

    lines: list[str] = []

    if pdfplumber is not None:
        try:
            with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
                for page in pdf.pages:
                    tables = page.extract_tables() or []
                    if tables:
                        for tbl in tables:
                            for row in tbl:
                                cells = [_clean_label(c) for c in (row or []) if _clean_label(c)]
                                if cells:
                                    lines.append(" | ".join(cells))
                    txt = page.extract_text() or ""
                    for ln in txt.splitlines():
                        if ln.strip():
                            lines.append(ln.strip())
            if lines:
                return lines
        except Exception:
            lines = []

    if pymupdf is not None:
        try:
            doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
            try:
                for page in doc:
                    lines.extend(_reconstruct_lines_from_pymupdf_page(page))
            finally:
                doc.close()
        except Exception:
            pass

    return lines


# ==============================================================================
# 3. PRINT-RUN DERIVATION & RANKING MATH
# ==============================================================================
def compute_derived_print_runs(
    subsets_list: list[dict[str, Any]],
    *,
    default_card_count: int = 350,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """
    Computes `total_packs_by_format` from serial-numbered anchor subsets (`/50`,
    `/25`, `/10`, `/5`, `/1`, `/2026`, etc.), then derives `est_print_run` per card
    for unnumbered subsets using pack odds and checklist card counts.
    """
    anchors_by_fmt: dict[str, list[float]] = {}
    base_cc = max(1, int(default_card_count or 350))

    for sub in subsets_list:
        s_max = sub.get("serial_max")
        if s_max is None or int(s_max) <= 0:
            continue
        card_cnt = max(1, int(sub.get("card_count") or base_cc))
        odds_map = sub.get("odds_by_format") or {}
        if not isinstance(odds_map, dict):
            continue
        for fmt, denom in odds_map.items():
            try:
                d_val = float(denom)
                if d_val > 0:
                    packs_est = float(s_max) * float(card_cnt) * d_val
                    anchors_by_fmt.setdefault(str(fmt), []).append(packs_est)
            except Exception:
                continue

    total_packs_by_fmt: dict[str, int] = {
        fmt: int(round(median(vals)))
        for fmt, vals in anchors_by_fmt.items()
        if vals
    }

    updated: list[dict[str, Any]] = []
    for sub in subsets_list:
        rec = dict(sub)
        s_max = rec.get("serial_max")
        explicit_pr = rec.get("est_print_run")
        card_cnt = max(1, int(rec.get("card_count") or base_cc))

        if explicit_pr is not None and int(explicit_pr) > 0:
            rec["est_print_run"] = int(explicit_pr)
        elif s_max is not None and int(s_max) > 0:
            rec["est_print_run"] = int(s_max)
        else:
            odds_map = rec.get("odds_by_format") or {}
            total_copies = 0.0
            matched_any = False
            if isinstance(odds_map, dict):
                for fmt, denom in odds_map.items():
                    tot_packs = total_packs_by_fmt.get(str(fmt))
                    try:
                        d_val = float(denom)
                    except Exception:
                        d_val = 0.0
                    if tot_packs and d_val > 0:
                        total_copies += float(tot_packs) / d_val
                        matched_any = True
            if matched_any and total_copies > 0:
                rec["est_print_run"] = max(1, int(round(total_copies / float(card_cnt))))
            else:
                rec["est_print_run"] = None
        updated.append(rec)

    return updated, total_packs_by_fmt


def assign_rarity_ranks(
    subsets_list: list[dict[str, Any]],
    *,
    has_odds_data: Optional[bool] = None,
) -> list[dict[str, Any]]:
    """
    Assigns 1-based `rarity_rank` (`1` = most common) deterministically.

    - When odds/print-run data is present: sorts by effective commonality
      (unnumbered Base first -> highest `est_print_run` / `serial_max` -> lowest min odds ratio ->
      lowest `subset_tier` -> alphabetical).
    - Universal fallback (Panini / Vintage / non-odds sets): sorts strictly by
      `subset_tier` ASC -> Serial Print Run DESC (Unnumbered -> `/2026` -> `/999` -> ... -> `/1`) ->
      Alphabetical.
    """
    if not subsets_list:
        return []

    if has_odds_data is None:
        has_odds_data = any(
            (s.get("est_print_run") is not None) or bool(s.get("odds_by_format"))
            for s in subsets_list
        )

    def _min_odds(s: dict[str, Any]) -> float:
        om = s.get("odds_by_format") or {}
        if not isinstance(om, dict) or not om:
            return float("inf")
        vals = []
        for v in om.values():
            try:
                fv = float(v)
                if fv > 0:
                    vals.append(fv)
            except Exception:
                continue
        return min(vals) if vals else float("inf")

    def _fallback_sort_key(s: dict[str, Any]) -> tuple:
        tier = int(s.get("subset_tier") if s.get("subset_tier") is not None else infer_subset_tier(str(s.get("subset_name") or ""), s.get("serial_max")))
        s_max = s.get("serial_max")
        pr_sort = float("inf") if s_max is None else float(s_max)
        return (tier, -pr_sort, str(s.get("subset_name") or "").casefold())

    def _odds_sort_key(s: dict[str, Any]) -> tuple:
        name = str(s.get("subset_name") or "")
        s_max = s.get("serial_max")
        tier = int(s.get("subset_tier") if s.get("subset_tier") is not None else infer_subset_tier(name, s_max))
        est_pr = s.get("est_print_run")
        eff_pr = est_pr if est_pr is not None else s_max
        # Plain unnumbered Base always ranks #1 when it has no lower serial cap
        is_plain_base = 0 if (tier == 0 and s_max is None and (est_pr is None or est_pr >= 10000)) else 1
        pr_rank_val = float(eff_pr) if eff_pr is not None else (1e12 if tier == 0 else -1.0)
        min_odd = _min_odds(s)
        return (is_plain_base, -pr_rank_val, min_odd, tier, name.casefold())

    sort_fn = _odds_sort_key if has_odds_data else _fallback_sort_key
    ordered = sorted((dict(s) for s in subsets_list), key=sort_fn)
    for idx, item in enumerate(ordered, 1):
        item["rarity_rank"] = idx
    return ordered


# ==============================================================================
# 4. TOPPS ODDS PDF & THIRD-PARTY PRINT-RUN GUIDE PARSERS
# ==============================================================================
def _detect_format_columns(header_line: str) -> list[str]:
    low = header_line.lower()
    found: list[tuple[int, str]] = []
    for alias, canon in _FORMAT_ALIASES.items():
        m = re.search(rf"\b{re.escape(alias)}\b", low)
        if m:
            found.append((m.start(), canon))
    if not found:
        return []
    found.sort(key=lambda pair: pair[0])
    ordered: list[str] = []
    for _, canon in found:
        if canon not in ordered:
            ordered.append(canon)
    return ordered


def parse_topps_odds_pdf(
    pdf_source: Union[str, Path, bytes],
    *,
    set_name: str = "",
    checklist_subsets: Optional[Iterable[str]] = None,
    pack_configs: Optional[dict[str, int]] = None,
    default_card_count: int = 350,
    subset_card_counts: Optional[dict[str, int]] = None,
) -> dict[str, Any]:
    """
    Parses a Topps Odds PDF (or extracted text) handling wrapped labels and
    scrambled colon ratios (`1:18`, `1 : 24`, `1:1,250`), fuzzy-matches rows to
    TCDB subset names, derives total packs & `est_print_run`, and assigns `rarity_rank`.
    """
    lines = extract_pdf_lines(pdf_source)
    cfg_packs = dict(DEFAULT_PACK_CONFIGS)
    if pack_configs:
        cfg_packs.update({str(k): int(v) for k, v in pack_configs.items() if int(v) > 0})

    active_formats: list[str] = []
    parsed_rows: dict[str, dict[str, Any]] = {}
    label_buffer: list[str] = []

    for raw_ln in lines:
        ln = _clean_label(raw_ln)
        if not ln:
            continue

        # Detect pack configuration lines
        for m_pk in _PACK_CARDS_RE.finditer(ln):
            fmt_k = _normalize_format_name(m_pk.group(1))
            cfg_packs[fmt_k] = int(m_pk.group(2))

        # Detect format column header lines (no odds ratios on header line)
        ratios = list(_ODDS_RATIO_RE.finditer(ln))
        if not ratios:
            detected_fmts = _detect_format_columns(ln)
            if len(detected_fmts) >= 2 or (
                len(detected_fmts) == 1
                and any(w in ln.lower() for w in ("odds", "pack", "format", "hobby", "jumbo", "blaster", "value"))
                and len(ln) <= 90
            ):
                active_formats = detected_fmts
                label_buffer.clear()
                continue
            # Ignore obvious page boilerplate
            if re.match(r"^(?:page\s+\d+|no\s+purchase\s+necessary|\*?odds\s+stated)", ln, re.IGNORECASE):
                continue
            # Wrapped label continuation
            clean_cont = ln.replace("|", " ").strip(" -:")
            if clean_cont and len(clean_cont) <= 80:
                label_buffer.append(clean_cont)
                if len(label_buffer) > 3:
                    label_buffer.pop(0)
            continue

        # Line has odds ratios: extract label before first ratio
        first_ratio_pos = ratios[0].start()
        inline_label = ln[:first_ratio_pos].replace("|", " ").strip(" -:")
        if label_buffer and inline_label:
            full_label = f"{' '.join(label_buffer)} {inline_label}".strip()
        elif inline_label:
            full_label = inline_label
        else:
            full_label = " ".join(label_buffer).strip()
        label_buffer.clear()

        full_label = _clean_label(full_label)
        if not full_label:
            continue

        denom_vals: list[float] = []
        for rm in ratios:
            d_val = parse_odds_ratio(rm.group(0))
            if d_val is not None:
                denom_vals.append(d_val)
        if not denom_vals:
            continue

        fmt_names = active_formats if len(active_formats) >= len(denom_vals) else (
            ["Hobby", "Jumbo", "Value", "Blaster", "Fat Pack", "Hanger"][: len(denom_vals)]
            if len(denom_vals) > 1
            else ([active_formats[0]] if active_formats else ["Hobby"])
        )

        # Check if inline text mentions explicit format alongside single ratio (e.g. "Hobby 1:24")
        if len(denom_vals) == 1:
            inline_fmts = _detect_format_columns(inline_label)
            if inline_fmts:
                fmt_names = [inline_fmts[0]]
                # Strip trailing format token from label if it was a format tag
                full_label = re.sub(rf"\b{re.escape(inline_fmts[0])}\b\s*$", "", full_label, flags=re.IGNORECASE).strip(" -:")

        s_max = extract_serial_max(full_label)
        clean_sub_label = re.sub(r"\s*#\s*/\s*\d+|\s*/\s*\d+\b", "", full_label).strip(" -:")
        clean_sub_label = clean_sub_label or full_label
        matched_name = match_subset_to_checklist(clean_sub_label, checklist_subsets=checklist_subsets)

        key_cf = matched_name.casefold()
        entry = parsed_rows.setdefault(
            key_cf,
            {
                "subset_name": matched_name,
                "subset_family": infer_subset_family(matched_name),
                "subset_tier": infer_subset_tier(matched_name, s_max),
                "odds_by_format": {},
                "est_print_run": None,
                "serial_max": s_max,
                "card_count": (subset_card_counts or {}).get(key_cf, default_card_count),
                "source": "topps_odds_pdf",
            },
        )
        if s_max is not None and (entry["serial_max"] is None or s_max < entry["serial_max"]):
            entry["serial_max"] = s_max
            entry["subset_tier"] = infer_subset_tier(matched_name, entry["serial_max"])
        for fmt_n, d_v in zip(fmt_names, denom_vals):
            entry["odds_by_format"][fmt_n] = d_v

    derived_list, total_packs = compute_derived_print_runs(
        list(parsed_rows.values()),
        default_card_count=default_card_count,
    )
    ranked = assign_rarity_ranks(derived_list, has_odds_data=True)
    subsets_out = {}
    for item in ranked:
        sk = str(item["subset_name"]).casefold()
        item.pop("card_count", None)
        subsets_out[sk] = item

    return {
        "set_name": _clean_label(set_name) or "Unknown Set",
        "source": "topps_odds_pdf",
        "pack_configs": cfg_packs,
        "total_packs_by_format": total_packs,
        "subsets": subsets_out,
    }


def parse_print_run_guide_pdf(
    pdf_source: Union[str, Path, bytes],
    *,
    set_name: str = "",
    checklist_subsets: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """
    Parses third-party print-run guide PDFs/text (e.g. SlabSquatch Substack lines like
    `'Base Foil Filagree- ~820 ea'`, `'Gold /2026'`, `'Rainbow Foil ~1,500 copies'`).
    """
    lines = extract_pdf_lines(pdf_source)
    parsed_rows: dict[str, dict[str, Any]] = {}
    pending_label: Optional[str] = None

    for raw_ln in lines:
        ln = _clean_label(raw_ln).replace("|", " ")
        if not ln:
            continue

        work_ln = _GUIDE_CHECKLIST_PAREN_RE.sub(" ", ln)
        work_ln = _GUIDE_FORMAT_ONLY_PAREN_RE.sub(" ", work_ln)
        work_ln = _clean_label(work_ln)
        if not work_ln:
            continue

        s_max = extract_serial_max(work_ln)
        m_guide = _GUIDE_PR_RE.search(work_ln)
        m_tilde = _GUIDE_TILDE_NUM_RE.search(work_ln) if not m_guide else None

        est_pr: Optional[int] = None
        cut_pos = len(work_ln)
        if m_guide:
            try:
                num_tok = next((g for g in m_guide.groups() if g), "").replace(",", "")
                est_pr = int(num_tok)
                cut_pos = min(cut_pos, m_guide.start())
            except Exception:
                est_pr = None
        elif m_tilde:
            try:
                est_pr = int(m_tilde.group(1).replace(",", ""))
                cut_pos = min(cut_pos, m_tilde.start())
            except Exception:
                est_pr = None

        if est_pr is None and s_max is not None:
            est_pr = s_max

        if est_pr is None:
            stripped_hdr = work_ln.rstrip(": ").strip()
            if (
                len(work_ln) <= 80
                and not _PENDING_HEADER_IGNORE_RE.match(work_ln)
                and (work_ln.endswith(":") or _BASE_PROD_LABEL_RE.match(stripped_hdr))
            ):
                pending_label = work_ln.rstrip(" :-–—").strip()
            else:
                pending_label = None
            continue

        label_part = work_ln[:cut_pos]
        label_part = re.sub(r"\s*#\s*/\s*\d+|\s*/\s*\d+\b", "", label_part)
        label_part = re.sub(r"[\s\-\–\—:•\*]+$", "", label_part).strip()
        label_part = _clean_label(label_part)
        if not label_part and pending_label:
            label_part = pending_label
        pending_label = None
        if not label_part or len(label_part) > 90:
            continue
        if _BASE_PROD_LABEL_RE.match(label_part):
            label_part = "Base"

        matched_name = match_subset_to_checklist(label_part, checklist_subsets=checklist_subsets)
        key_cf = matched_name.casefold()
        parsed_rows[key_cf] = {
            "subset_name": matched_name,
            "subset_family": infer_subset_family(matched_name),
            "subset_tier": infer_subset_tier(matched_name, s_max),
            "odds_by_format": {},
            "est_print_run": int(est_pr),
            "serial_max": s_max,
            "source": "print_run_guide_pdf",
        }

    ranked = assign_rarity_ranks(list(parsed_rows.values()), has_odds_data=True)
    subsets_out = {str(it["subset_name"]).casefold(): it for it in ranked}
    return {
        "set_name": _clean_label(set_name) or "Unknown Set",
        "source": "print_run_guide_pdf",
        "pack_configs": {},
        "total_packs_by_format": {},
        "subsets": subsets_out,
    }


def _detect_pdf_source_type(lines: list[str], source_type: str = "auto") -> str:
    st = str(source_type or "auto").strip().lower()
    if st in ("topps_odds", "topps_odds_pdf", "odds"):
        return "topps_odds"
    if st in ("print_run_guide", "print_run_guide_pdf", "guide", "slabsquatch"):
        return "print_run_guide"
    blob = "\n".join(lines[:120])
    odds_hits = len(_ODDS_RATIO_RE.findall(blob))
    guide_hits = len(_GUIDE_PR_RE.findall(blob)) + len(_GUIDE_TILDE_NUM_RE.findall(blob))
    return "topps_odds" if odds_hits >= max(1, guide_hits) else "print_run_guide"


def _get_checklist_subsets_for_set(set_name: str) -> tuple[list[str], dict[str, int]]:
    """Reads subset names & card counts for `set_name` from local checklists if present."""
    clean_set = _clean_label(set_name)
    if not clean_set:
        return [], {}
    subsets: list[str] = []
    counts: dict[str, int] = {}
    try:
        import pandas as pd

        chk_dir = Path(getattr(_cfg, "SET_CHECKLISTS_DIR", _ORIG_CHECKLIST_DIR / "Set_Checklists"))
        cand = chk_dir / f"{_cfg.sanitize_filename_part(clean_set)}.csv"
        if not cand.exists() and chk_dir.exists():
            low_stem = _cfg.sanitize_filename_part(clean_set).lower()
            cand = next((p for p in chk_dir.glob("*.csv") if p.stem.lower() == low_stem), cand)
        df_s = None
        if cand.exists():
            df_s = pd.read_csv(cand, dtype=str, keep_default_na=False, usecols=lambda c: c in ("Set", "Subset"))
        else:
            master_p = Path(getattr(_cfg, "CHECKLIST_PATH", _ORIG_CHECKLIST_DIR / "Master_Checklist.csv"))
            if master_p.exists():
                df_m = pd.read_csv(master_p, dtype=str, keep_default_na=False, usecols=lambda c: c in ("Set", "Subset"))
                if not df_m.empty and "Set" in df_m.columns:
                    df_s = df_m[df_m["Set"].astype(str).str.strip().str.casefold() == clean_set.casefold()]
        if df_s is not None and not df_s.empty and "Subset" in df_s.columns:
            vc = df_s["Subset"].astype(str).str.strip().value_counts()
            for sub_nm, cnt in vc.items():
                if sub_nm:
                    subsets.append(sub_nm)
                    counts[sub_nm.casefold()] = int(cnt)
    except Exception:
        pass
    return subsets, counts


def ingest_uploaded_pdf(
    pdf_source: Union[str, Path, bytes],
    *,
    filename: str = "",
    set_name: str = "",
    source_type: str = "auto",
    checklist_subsets: Optional[Iterable[str]] = None,
    store_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Ingests an uploaded Topps Odds PDF or third-party Print-Run Guide PDF,
    merges overrides into `Set_Pack_Odds.json` & `.csv`, and returns summary + sample.
    """
    eff_set = _clean_label(set_name)
    if not eff_set and filename:
        eff_set = _clean_label(Path(filename).stem.replace("_", " ").replace("-", " "))
    if not eff_set:
        eff_set = "Unknown Set"

    lines = extract_pdf_lines(pdf_source)
    detected_type = _detect_pdf_source_type(lines, source_type=source_type)

    known_subs, sub_counts = _get_checklist_subsets_for_set(eff_set)
    eff_subs = list(checklist_subsets) if checklist_subsets is not None else known_subs
    base_cc = sub_counts.get("base", 350)

    if detected_type == "topps_odds":
        parsed = parse_topps_odds_pdf(
            pdf_source,
            set_name=eff_set,
            checklist_subsets=eff_subs,
            default_card_count=base_cc,
            subset_card_counts=sub_counts,
        )
    else:
        parsed = parse_print_run_guide_pdf(
            pdf_source,
            set_name=eff_set,
            checklist_subsets=eff_subs,
        )

    store = load_pack_odds_store(store_path=store_path)
    sets_map = store.setdefault("sets", {})
    set_key = eff_set.casefold()
    now_iso = datetime.now().isoformat(timespec="seconds")

    existing_set = sets_map.get(set_key) if isinstance(sets_map.get(set_key), dict) else {}
    merged_subs: dict[str, dict[str, Any]] = dict(existing_set.get("subsets") or {})
    merged_packs: dict[str, int] = dict(existing_set.get("pack_configs") or {})
    merged_packs.update(parsed.get("pack_configs") or {})

    new_subs = parsed.get("subsets") or {}
    for sk, s_rec in new_subs.items():
        prev_s = merged_subs.get(sk) if isinstance(merged_subs.get(sk), dict) else {}
        combined_odds = dict(prev_s.get("odds_by_format") or {})
        combined_odds.update(s_rec.get("odds_by_format") or {})
        merged_subs[sk] = {
            "subset_name": s_rec.get("subset_name") or prev_s.get("subset_name") or sk,
            "subset_family": s_rec.get("subset_family") or prev_s.get("subset_family") or infer_subset_family(sk),
            "subset_tier": int(s_rec.get("subset_tier") if s_rec.get("subset_tier") is not None else prev_s.get("subset_tier", 1)),
            "odds_by_format": combined_odds,
            "est_print_run": s_rec.get("est_print_run") if s_rec.get("est_print_run") is not None else prev_s.get("est_print_run"),
            "rarity_rank": int(s_rec.get("rarity_rank") or prev_s.get("rarity_rank") or 1),
            "serial_max": s_rec.get("serial_max") if s_rec.get("serial_max") is not None else prev_s.get("serial_max"),
            "source": s_rec.get("source") or parsed.get("source") or detected_type,
        }

    ranked_all = assign_rarity_ranks(list(merged_subs.values()))
    final_subs = {str(it["subset_name"]).casefold(): it for it in ranked_all}

    sets_map[set_key] = {
        "set_name": eff_set,
        "source": parsed.get("source") or detected_type,
        "updated_at": now_iso,
        "pack_configs": merged_packs,
        "subsets": final_subs,
    }
    save_pack_odds_store(store, store_path=store_path)

    sample = ranked_all[:8]
    return {
        "success": True,
        "set_name": eff_set,
        "source_type": detected_type,
        "subsets_updated": len(new_subs),
        "total_subsets": len(final_subs),
        "sample": sample,
        "message": f"Ingested {len(new_subs)} subset(s) for '{eff_set}' ({detected_type}).",
    }


def fetch_topps_odds_index(timeout: int = 15) -> list[dict[str, str]]:
    """
    Fetches the Topps Odds index page (`https://www.topps.com/pages/odds`) and
    returns discovered PDF links `[{'title': ..., 'url': ...}, ...]`.
    """
    import requests

    resp = requests.get(
        TOPPS_ODDS_INDEX_URL,
        timeout=timeout,
        headers={"User-Agent": "Mozilla/5.0 (compatible; TabulasCardHub/0.29)"},
    )
    resp.raise_for_status()
    html = resp.text or ""
    links: list[dict[str, str]] = []
    seen: set[str] = set()
    for m in re.finditer(r'<a[^>]+href=["\']([^"\']+\.pdf[^"\']*)["\'][^>]*>(.*?)</a>', html, re.IGNORECASE | re.DOTALL):
        href = _clean_label(m.group(1))
        title = _clean_label(re.sub(r"<[^>]+>", " ", m.group(2)))
        if href.startswith("/"):
            href = f"https://www.topps.com{href}"
        if href and href not in seen:
            seen.add(href)
            links.append({"title": title or Path(href).stem, "url": href})
    return links


# ==============================================================================
# 5. WORKER 2 QUERY & RANKING APIs
# ==============================================================================
def get_set_pack_odds(
    set_name: str,
    *,
    store_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Returns the persisted pack odds record for `set_name` (or empty skeleton)."""
    clean_set = _clean_label(set_name)
    if not clean_set:
        return {"set_name": "", "source": "", "updated_at": "", "pack_configs": {}, "subsets": {}}
    store = load_pack_odds_store(store_path=store_path)
    sets_map = store.get("sets") or {}
    hit = sets_map.get(clean_set.casefold())
    if isinstance(hit, dict):
        return dict(hit)
    return {
        "set_name": clean_set,
        "source": "fallback",
        "updated_at": "",
        "pack_configs": {},
        "subsets": {},
    }


def get_subset_rarity_info(
    set_name: str,
    subset_name: str,
    *,
    subset_tier: Optional[int] = None,
    serial_max: Optional[int] = None,
    store_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Returns `{subset_name, subset_family, subset_tier, odds_by_format, est_print_run,
    rarity_rank, serial_max, source}` for a `(set_name, subset_name)` pair, falling back
    deterministically when not present in `Set_Pack_Odds.json`.
    """
    clean_set = _clean_label(set_name)
    clean_sub = _clean_label(subset_name) or "Base"
    set_rec = get_set_pack_odds(clean_set, store_path=store_path)
    subs_map = set_rec.get("subsets") or {}

    hit = subs_map.get(clean_sub.casefold())
    if not isinstance(hit, dict) and subs_map and len(subs_map) <= 250:
        sig = _store_cache_sig(get_pack_odds_json_path(store_path)) or ("", 0, 0)
        f_key = (sig[0], sig[1], sig[2], clean_set.casefold(), clean_sub.casefold())
        matched_key: Optional[str] = None
        with _PACK_ODDS_STORE_LOCK:
            matched_key = _PACK_ODDS_FUZZY_CACHE.get(f_key)
            if matched_key is not None:
                _PACK_ODDS_FUZZY_CACHE.move_to_end(f_key)
        if matched_key is None:
            matched_key = match_subset_to_checklist(
                clean_sub,
                checklist_subsets=[v.get("subset_name", k) for k, v in subs_map.items()],
            )
            with _PACK_ODDS_STORE_LOCK:
                _PACK_ODDS_FUZZY_CACHE[f_key] = matched_key
                _PACK_ODDS_FUZZY_CACHE.move_to_end(f_key)
                while len(_PACK_ODDS_FUZZY_CACHE) > 2048:
                    _PACK_ODDS_FUZZY_CACHE.popitem(last=False)
        hit = subs_map.get(matched_key.casefold())

    if isinstance(hit, dict):
        s_max = serial_max if serial_max is not None else hit.get("serial_max")
        tier = int(subset_tier) if subset_tier is not None else int(hit.get("subset_tier") if hit.get("subset_tier") is not None else infer_subset_tier(clean_sub, s_max))
        return {
            "subset_name": str(hit.get("subset_name") or clean_sub),
            "subset_family": str(hit.get("subset_family") or infer_subset_family(clean_sub)),
            "subset_tier": tier,
            "odds_by_format": dict(hit.get("odds_by_format") or {}),
            "est_print_run": hit.get("est_print_run"),
            "rarity_rank": int(hit.get("rarity_rank") or (1 if tier == 0 else tier + 1)),
            "serial_max": s_max,
            "source": str(hit.get("source") or set_rec.get("source") or "pack_odds_store"),
        }

    eff_serial = serial_max if serial_max is not None else extract_serial_max(clean_sub)
    eff_tier = int(subset_tier) if subset_tier is not None else infer_subset_tier(clean_sub, eff_serial)
    est_pr = int(eff_serial) if eff_serial is not None else None
    return {
        "subset_name": clean_sub,
        "subset_family": infer_subset_family(clean_sub),
        "subset_tier": eff_tier,
        "odds_by_format": {},
        "est_print_run": est_pr,
        "rarity_rank": 1 if eff_tier == 0 else (eff_tier * 100 + (0 if eff_serial is None else max(1, 100000 - int(eff_serial)))),
        "serial_max": eff_serial,
        "source": "deterministic_fallback",
    }


def rank_subsets_for_set(
    set_name: str,
    subsets: list[dict[str, Any]],
    *,
    store_path: Optional[Path | str] = None,
) -> list[dict[str, Any]]:
    """
    Enriches and deterministically ranks a list of subset dicts for `set_name`,
    merging persisted odds/print-run overrides when available and using universal
    fallback (`Subset_Tier` ASC -> Serial Print Run DESC -> Alphabetical) otherwise.
    """
    if not subsets:
        return []
    set_rec = get_set_pack_odds(set_name, store_path=store_path)
    subs_map = set_rec.get("subsets") or {}
    has_odds_data = any(
        isinstance(v, dict) and ((v.get("est_print_run") is not None) or bool(v.get("odds_by_format")))
        for v in subs_map.values()
    )

    enriched: list[dict[str, Any]] = []
    for raw_item in subsets:
        if isinstance(raw_item, str):
            item: dict[str, Any] = {"subset_name": raw_item}
        else:
            item = dict(raw_item or {})
        sub_nm = _clean_label(item.get("subset_name") or item.get("Subset") or item.get("name") or "Base") or "Base"
        in_serial = item.get("serial_max")
        if in_serial is None and item.get("Print Run"):
            try:
                in_serial = int(str(item.get("Print Run")).strip().lstrip("/"))
            except Exception:
                in_serial = None
        if in_serial is None:
            in_serial = extract_serial_max(sub_nm)

        in_tier = item.get("subset_tier")
        if in_tier is None:
            in_tier = item.get("Subset_Tier")
        if in_tier is not None:
            try:
                in_tier = int(in_tier)
            except Exception:
                in_tier = None

        stored = subs_map.get(sub_nm.casefold())
        if isinstance(stored, dict):
            eff_serial = in_serial if in_serial is not None else stored.get("serial_max")
            eff_tier = in_tier if in_tier is not None else int(stored.get("subset_tier") if stored.get("subset_tier") is not None else infer_subset_tier(sub_nm, eff_serial))
            est_pr = item.get("est_print_run") if item.get("est_print_run") is not None else stored.get("est_print_run")
            odds_fmt = dict(stored.get("odds_by_format") or {})
            src = str(stored.get("source") or set_rec.get("source") or "pack_odds_store")
            fam = str(stored.get("subset_family") or infer_subset_family(sub_nm))
        else:
            eff_serial = in_serial
            eff_tier = in_tier if in_tier is not None else infer_subset_tier(sub_nm, eff_serial)
            est_pr = item.get("est_print_run") if item.get("est_print_run") is not None else (int(eff_serial) if eff_serial is not None else None)
            odds_fmt = dict(item.get("odds_by_format") or {})
            src = str(item.get("source") or "deterministic_fallback")
            fam = str(item.get("subset_family") or infer_subset_family(sub_nm))

        item.update({
            "subset_name": sub_nm,
            "subset_family": fam,
            "subset_tier": eff_tier,
            "odds_by_format": odds_fmt,
            "est_print_run": est_pr,
            "serial_max": eff_serial,
            "source": src,
        })
        enriched.append(item)

    if any((e.get("est_print_run") is not None and e.get("source") != "deterministic_fallback") or bool(e.get("odds_by_format")) for e in enriched):
        has_odds_data = True

    return assign_rarity_ranks(enriched, has_odds_data=has_odds_data)


def refresh_all_pack_odds(
    *,
    set_names: Optional[Iterable[str]] = None,
    fetch_online: bool = False,
    store_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Refreshes `Set_Pack_Odds.json` and `Set_Pack_Odds.csv` across local checklists
    and existing pack-odds entries (with optional online Topps index fetch when
    `fetch_online=True`).
    """
    store = load_pack_odds_store(store_path=store_path)
    sets_map = store.setdefault("sets", {})
    now_iso = datetime.now().isoformat(timespec="seconds")

    target_sets: dict[str, str] = {}
    if set_names is not None:
        for sn in set_names:
            c = _clean_label(sn)
            if c:
                target_sets[c.casefold()] = c
    else:
        for sk, srec in sets_map.items():
            if isinstance(srec, dict):
                sn = _clean_label(srec.get("set_name") or sk)
                if sn:
                    target_sets[sn.casefold()] = sn
        try:
            chk_dir = Path(getattr(_cfg, "SET_CHECKLISTS_DIR", _ORIG_CHECKLIST_DIR / "Set_Checklists"))
            if chk_dir.exists():
                for csv_p in sorted(chk_dir.glob("*.csv")):
                    sn = _clean_label(csv_p.stem.replace("_", " "))
                    if sn:
                        target_sets.setdefault(sn.casefold(), sn)
        except Exception:
            pass

    online_links: list[dict[str, str]] = []
    if fetch_online:
        try:
            online_links = fetch_topps_odds_index()
        except Exception:
            online_links = []

    sets_processed = 0
    subsets_ranked = 0
    for s_cf, s_disp in sorted(target_sets.items()):
        existing_set = sets_map.get(s_cf) if isinstance(sets_map.get(s_cf), dict) else {}
        subs_map = dict(existing_set.get("subsets") or {})
        chk_subs, sub_counts = _get_checklist_subsets_for_set(s_disp)

        for sub_nm in chk_subs:
            sub_cf = sub_nm.casefold()
            if sub_cf not in subs_map:
                s_max = extract_serial_max(sub_nm)
                subs_map[sub_cf] = {
                    "subset_name": sub_nm,
                    "subset_family": infer_subset_family(sub_nm),
                    "subset_tier": infer_subset_tier(sub_nm, s_max),
                    "odds_by_format": {},
                    "est_print_run": int(s_max) if s_max is not None else None,
                    "serial_max": s_max,
                    "source": "checklist_fallback",
                }

        if not subs_map:
            continue

        for sub_cf, s_rec in subs_map.items():
            if isinstance(s_rec, dict) and sub_cf in sub_counts:
                s_rec["card_count"] = sub_counts[sub_cf]

        derived, total_packs = compute_derived_print_runs(
            [v for v in subs_map.values() if isinstance(v, dict)],
            default_card_count=sub_counts.get("base", 350),
        )
        ranked = assign_rarity_ranks(derived)
        clean_subs: dict[str, dict[str, Any]] = {}
        for item in ranked:
            item.pop("card_count", None)
            clean_subs[str(item["subset_name"]).casefold()] = item

        sets_map[s_cf] = {
            "set_name": str(existing_set.get("set_name") or s_disp),
            "source": str(existing_set.get("source") or "checklist_fallback"),
            "updated_at": now_iso,
            "pack_configs": dict(existing_set.get("pack_configs") or {}),
            "subsets": clean_subs,
        }
        if total_packs:
            sets_map[s_cf]["total_packs_by_format"] = total_packs
        sets_processed += 1
        subsets_ranked += len(clean_subs)

    saved = save_pack_odds_store(store, store_path=store_path)
    return {
        "success": True,
        "setsProcessed": sets_processed,
        "subsetsRanked": subsets_ranked,
        "updatedAt": saved.get("updated_at", now_iso),
        "onlineLinksFound": len(online_links),
        "message": f"Refreshed pack odds & rarity ranks across {sets_processed} set(s) ({subsets_ranked} subset(s)).",
    }


# ==============================================================================
# 6. SLABSQUATCH .XLSX / .CSV ETL, WATCHED FOLDER & RSS HOOK (v0.30.0)
# ==============================================================================
def _coerce_source_bytes(source: Union[str, Path, bytes]) -> tuple[bytes, str]:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source), ""
    if isinstance(source, Path):
        return source.read_bytes(), source.name
    if isinstance(source, str):
        cand = Path(source)
        try:
            if cand.exists() and cand.is_file():
                return cand.read_bytes(), cand.name
        except OSError:
            pass
        return source.encode("utf-8"), ""
    return b"", ""


def _parse_int_or_none(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    s = re.sub(r"[^0-9.\-]", "", str(val).replace("~", "").replace(",", "").strip())
    if not s or s in (".", "-", "-."):
        return None
    try:
        v = int(round(float(s)))
        return v if v > 0 else None
    except Exception:
        return None


def _parse_float_or_none(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    s = re.sub(r"[^0-9.\-]", "", str(val).replace("$", "").replace(",", "").strip())
    if not s or s in (".", "-", "-."):
        return None
    try:
        v = float(s)
        return round(v, 4) if math.isfinite(v) else None
    except Exception:
        return None


def _detect_sheet_columns(headers: list[str]) -> dict[str, Any]:
    col_map: dict[str, Any] = {
        "subset": None,
        "print_run": None,
        "serial_max": None,
        "card_count": None,
        "odds_cols": {},
        "ev_cols": {},
    }
    for idx, raw_h in enumerate(headers):
        h = _clean_label(raw_h).lower()
        if not h:
            continue
        if col_map["subset"] is None and any(k in h for k in ("subset", "parallel", "insert", "card type", "variation", "name")):
            col_map["subset"] = idx
            continue
        if col_map["print_run"] is None and any(k in h for k in ("est print run", "est_print_run", "print run", "print_run", "copies", "per card")):
            col_map["print_run"] = idx
            continue
        if col_map["serial_max"] is None and any(k in h for k in ("serial", "numbered", "cap", "/#")):
            col_map["serial_max"] = idx
            continue
        if col_map["card_count"] is None and any(k in h for k in ("card count", "card_count", "checklist size", "cards in set")):
            col_map["card_count"] = idx
            continue

        # Check Format EV / Hit Rate / Cost-per-Auto columns BEFORE plain format odds
        if any(k in h for k in ("cost per auto", "cost_per_auto", "hit rate", "hit_rate", "box ev", "format ev", "box price", "autos per box", "ev")):
            col_map["ev_cols"][idx] = _clean_label(raw_h)
            continue

        # Match Format Odds columns (e.g. "Hobby", "Jumbo Odds", "Blaster 1:X")
        for alias, canon in _FORMAT_ALIASES.items():
            if re.search(rf"\b{re.escape(alias)}\b", h):
                col_map["odds_cols"][idx] = canon
                break

    if col_map["subset"] is None and headers:
        col_map["subset"] = 0
    return col_map


_SLABSQUATCH_ADMIN_FILENAME_RE = re.compile(
    r"\b(?:verification\s+code|verify\s+your\s+email|payment\s+receipt|subscription\s+receipt|"
    r"billing\s+receipt|sign\s+in|log\s+in|magic\s+link|login\s+link|password\s+reset|"
    r"reset\s+your\s+password|one[\s-]+time\s+(?:code|passcode)|account\s+verification)\b",
    re.IGNORECASE,
)
_SLABSQUATCH_ADMIN_BODY_RE = re.compile(
    r"\b(?:verification\s+code|payment\s+receipt|your\s+receipt\s+from|sign\s+in\s+to\s+substack|"
    r"log\s+in\s+to\s+substack|magic\s+link|confirm\s+your\s+email|one[\s-]+time\s+passcode)\b",
    re.IGNORECASE,
)
_SLABSQUATCH_LEADING_DATE_RE = re.compile(
    r"^(?:19|20)\d{2}[-_]?(?:0[1-9]|1[0-2])[-_]?(?:0[1-9]|[12]\d|3[01])[\s_-]+"
)
_SLABSQUATCH_DESCRIPTOR_TAIL_RE = re.compile(
    r"(?:^|\s)(?:"
    r"early\s+acc(?:ess|\w*)?"
    r"|production\s+(?:numbers?|runs?|n\w*|r\w*)?"
    r"|print\s+(?:runs?|r\w*)?"
    r"|pack\s+odds"
    r"|deep\s+d(?:ive|\w*)?"
    r"|parallels?"
    r"|inserts?"
    r"|guide"
    r"|breakdown"
    r"|checklist"
    r"|analysis"
    r"|preview"
    r"|spreadsheet"
    r"|slabsquatch"
    r"|substack"
    r"|newsletter"
    r"|full\s+list"
    r")\b.*$",
    re.IGNORECASE,
)
_SPORT_ALIAS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bNBA\b", re.IGNORECASE), "Basketball"),
    (re.compile(r"\bMLB\b", re.IGNORECASE), "Baseball"),
    (re.compile(r"\bNFL\b", re.IGNORECASE), "Football"),
    (re.compile(r"\bNHL\b", re.IGNORECASE), "Hockey"),
    (re.compile(r"\bF1\b", re.IGNORECASE), "Formula 1 Racing"),
)
_SPORT_CANON_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("basketball", ("basketball", "nba", "wnba")),
    ("baseball", ("baseball", "mlb")),
    ("football", ("football", "nfl")),
    ("hockey", ("hockey", "nhl")),
    ("formula1", ("formula 1", "f1", "formula 1 racing")),
    ("soccer", ("soccer", "mls", "uefa", "fifa", "premier league")),
    ("golf", ("golf", "pga")),
    ("ufc", ("ufc", "mma")),
)
_SET_MATCH_STOPWORDS: frozenset[str] = frozenset(
    {"and", "the", "of", "cards", "trading", "basketball", "baseball", "football", "hockey", "soccer", "golf", "formula", "racing"}
)


def _normalize_split_season_years(text: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        y1 = int(m.group(1))
        y2 = int(m.group(2))
        if y2 == (y1 + 1) % 100:
            return f"{y1}-{m.group(2)}"
        return m.group(0)

    return re.sub(r"(?<![0-9A-Za-z])((?:19|20)\d{2})[_/\s](\d{2})(?![0-9])", _repl, str(text or ""))


def _extract_set_years(text: str) -> set[str]:
    norm = _normalize_split_season_years(text)
    years: set[str] = set()
    for m in re.finditer(r"\b((?:19|20)\d{2}(?:-\d{2})?)\b", norm):
        years.add(m.group(1))
    return years


def _extract_set_sport(text: str) -> str:
    low = f" {str(text or '').lower()} "
    for sport_key, kws in _SPORT_CANON_KEYWORDS:
        for kw in kws:
            if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", low):
                return sport_key
    return ""


def _collect_known_local_set_names(store_path: Optional[Path | str] = None) -> list[str]:
    """
    Collects canonical set names from local `Set_Checklists/*.csv` and `Set_Pack_Odds.json`.
    Respects `TABULAS_TEST_VAULT_DIR` isolation so tests never read live `C:\\Tabulas Card Hub\\Data`.
    """
    out: list[str] = []
    seen_cf: set[str] = set()

    def _add(raw_name: str) -> None:
        cleaned = _clean_label(_normalize_split_season_years(str(raw_name or "").replace("_", " ")))
        if cleaned and cleaned.casefold() not in seen_cf:
            seen_cf.add(cleaned.casefold())
            out.append(cleaned)

    chk_dirs: list[Path] = []
    is_test_iso = bool(str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip())
    if is_test_iso:
        cur_chk = Path(getattr(_cfg, "SET_CHECKLISTS_DIR", _ORIG_SET_CHECKLISTS_DIR))
        if cur_chk != _ORIG_SET_CHECKLISTS_DIR and cur_chk.is_dir():
            chk_dirs.append(cur_chk)
        if store_path is not None:
            sp_chk = Path(store_path).parent / "Set_Checklists"
            if sp_chk.is_dir() and sp_chk not in chk_dirs:
                chk_dirs.append(sp_chk)
    else:
        try:
            if hasattr(_cfg, "get_set_checklists_read_dirs"):
                chk_dirs.extend([Path(d) for d in _cfg.get_set_checklists_read_dirs() if Path(d).is_dir()])
            else:
                cur_chk = Path(getattr(_cfg, "SET_CHECKLISTS_DIR", _ORIG_SET_CHECKLISTS_DIR))
                if cur_chk.is_dir():
                    chk_dirs.append(cur_chk)
        except Exception:
            pass

    for cdir in chk_dirs:
        try:
            for csv_p in sorted(cdir.glob("*.csv")):
                _add(csv_p.stem)
        except Exception:
            continue

    try:
        store = load_pack_odds_store(store_path=store_path)
        for sk, srec in (store.get("sets") or {}).items():
            if isinstance(srec, Mapping):
                _add(str(srec.get("set_name") or sk))
            else:
                _add(str(sk))
    except Exception:
        pass

    return out


def _is_non_set_slabsquatch_admin_source(
    filename: str = "",
    text_lines: Sequence[str] = (),
) -> bool:
    """
    Returns True for non-set Substack admin emails/files (verification codes,
    payment receipts, sign-in links) so folder scans never pollute `Set_Pack_Odds.json`.
    """
    stem = Path(str(filename or "")).stem
    stem_norm = _clean_label(stem.replace("_", " ").replace("-", " "))
    if stem_norm and _SLABSQUATCH_ADMIN_FILENAME_RE.search(stem_norm):
        return True

    non_empty = [str(ln).strip() for ln in (text_lines or ()) if str(ln).strip()]
    if not non_empty:
        return False

    head_blob = "\n".join(non_empty[:15])
    if _SLABSQUATCH_ADMIN_BODY_RE.search(head_blob):
        full_blob = "\n".join(non_empty[:120])
        has_odds_or_pr = bool(
            _GUIDE_PR_RE.search(full_blob)
            or _GUIDE_TILDE_NUM_RE.search(full_blob)
            or _ODDS_RATIO_RE.search(full_blob)
            or _SERIAL_SLASH_RE.search(full_blob)
        )
        if not has_odds_or_pr:
            return True
    return False


def _infer_canonical_set_name_from_slabsquatch_source(
    filename: str = "",
    text_lines: Sequence[str] = (),
    known_sets: Optional[Iterable[str]] = None,
) -> str:
    """
    Normalizes SlabSquatch email/spreadsheet filenames into canonical TCDB set names:
      - Strips leading `YYYYMMDD_` date prefixes
      - Normalizes split years (`2026_27` -> `2026-27`, `2025_26` -> `2025-26`)
      - Strips trailing post descriptors (`Early Access`, `Production Numbers`, `Print Runs`,
        `Deep Dive`, `Parallels`, `Inserts`, `Guide`, truncated trailing words)
      - Normalizes sport aliases (`NBA` -> `Basketball`, `MLB` -> `Baseball`,
        `NFL` -> `Football`, `NHL` -> `Hockey`, `F1` -> `Formula 1 Racing`)
      - Matches against `known_sets` using token overlap + `SequenceMatcher`, falling back
        to the cleaned set title when no local checklist exists yet.
    """
    raw_stem = Path(str(filename or "")).stem.strip()
    if not raw_stem and text_lines:
        for ln in text_lines[:10]:
            s_ln = str(ln or "").strip()
            if not s_ln:
                continue
            if s_ln.lower().startswith("subject:"):
                raw_stem = s_ln.split(":", 1)[1].strip()
                break
            if not _PENDING_HEADER_IGNORE_RE.match(s_ln):
                raw_stem = s_ln
                break

    work = _SLABSQUATCH_LEADING_DATE_RE.sub("", raw_stem).strip()
    work = _normalize_split_season_years(work)
    work = work.replace("_", " ")
    work = re.sub(r"\s+[-–—]\s+", " ", work)
    work = _clean_label(work)

    # Strip trailing Substack/newsletter descriptors (including truncated tails like `Production N`)
    stripped = _SLABSQUATCH_DESCRIPTOR_TAIL_RE.sub("", work).strip()
    if stripped:
        work = _clean_label(stripped)

    # Drop truncated single-letter trailing token on long filenames (e.g. "... Production N" if missed)
    toks = work.split()
    if len(raw_stem) >= 40 and len(toks) >= 3 and len(toks[-1]) == 1 and toks[-1].upper() not in ("U", "X", "A"):
        work = " ".join(toks[:-1])

    for pat, repl in _SPORT_ALIAS_PATTERNS:
        work = pat.sub(repl, work)
    cleaned_title = _clean_label(work)
    if not cleaned_title:
        return "Unknown Set"

    known_list = [_clean_label(s) for s in (known_sets or ()) if _clean_label(s)]
    if not known_list:
        return cleaned_title

    cand_cf = cleaned_title.casefold()
    for ks in known_list:
        if ks.casefold() == cand_cf:
            return ks

    cand_years = _extract_set_years(cleaned_title)
    cand_sport = _extract_set_sport(cleaned_title)
    hint_sport = cand_sport
    if not hint_sport and text_lines:
        hint_sport = _extract_set_sport(" ".join(str(x) for x in list(text_lines)[:25]))

    def _core_tokens(s: str) -> list[str]:
        norm = _normalize_split_season_years(s).lower()
        raw_t = re.findall(r"[a-z0-9]+(?:-[0-9]{2})?", norm)
        return [t for t in raw_t if t not in _SET_MATCH_STOPWORDS]

    cand_core = _core_tokens(cleaned_title)
    cand_core_set = set(cand_core)
    if not cand_core_set:
        return cleaned_title

    scored: list[tuple[float, str, str]] = []
    for ks in known_list:
        ks_years = _extract_set_years(ks)
        if cand_years and ks_years and cand_years.isdisjoint(ks_years):
            continue
        ks_sport = _extract_set_sport(ks)
        if cand_sport and ks_sport and cand_sport != ks_sport:
            continue

        ks_core = _core_tokens(ks)
        ks_core_set = set(ks_core)
        if not ks_core_set:
            continue

        inter = cand_core_set & ks_core_set
        if not inter:
            continue

        union = cand_core_set | ks_core_set
        core_jaccard = len(inter) / float(len(union))
        cand_cov = len(inter) / float(len(cand_core_set))
        ks_cov = len(inter) / float(len(ks_core_set))
        seq_ratio = SequenceMatcher(None, cand_cf, ks.casefold()).ratio()
        core_seq = SequenceMatcher(None, " ".join(cand_core), " ".join(ks_core)).ratio()

        exact_core_match = (cand_core_set == ks_core_set) and len(cand_core_set) >= 2
        fuzzy_match = (cand_cov >= 0.75 and ks_cov >= 0.75 and core_jaccard >= 0.80 and seq_ratio >= 0.68)
        if not (exact_core_match or fuzzy_match):
            continue

        sport_bonus = 0.08 if (hint_sport and ks_sport == hint_sport) else 0.0
        score = (0.50 * core_jaccard) + (0.25 * seq_ratio) + (0.25 * core_seq) + sport_bonus
        scored.append((score, ks, ks_sport))

    if not scored:
        return cleaned_title

    scored.sort(key=lambda it: it[0], reverse=True)
    if len(scored) >= 2 and abs(scored[0][0] - scored[1][0]) < 1e-6 and scored[0][2] != scored[1][2]:
        return cleaned_title
    return scored[0][1]


def parse_slabsquatch_spreadsheet(
    source: Union[str, Path, bytes],
    *,
    filename: str = "",
    set_name: str = "",
    checklist_subsets: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """
    Parses SlabSquatch breakdowns from `.xlsx`, `.csv`, `.pdf`, or `.txt`/Markdown:
      - Auto-detects Subset/Parallel, Est Print Run, Serial Cap, Format Odds,
        Hit Rates, and Cost-Per-Auto / Format EV benchmarks.
      - Derives missing print runs via `compute_derived_print_runs()` and ranks via `assign_rarity_ranks()`.
    """
    raw_bytes, detected_name = _coerce_source_bytes(source)
    eff_filename = _clean_label(filename or detected_name)
    ext = Path(eff_filename).suffix.lower() if eff_filename else ""

    if not ext and raw_bytes.lstrip().startswith(b"%PDF"):
        ext = ".pdf"
    elif not ext and raw_bytes[:2] == b"PK":
        ext = ".xlsx"

    eff_set = _clean_label(set_name)
    if not eff_set and eff_filename:
        preview_lines: list[str] = []
        if ext in (".txt", ".md", ""):
            preview_lines = raw_bytes.decode("utf-8-sig", errors="replace").splitlines()[:30]
        eff_set = _infer_canonical_set_name_from_slabsquatch_source(
            eff_filename,
            preview_lines,
            _collect_known_local_set_names(),
        )
    eff_set = eff_set or "Unknown Set"

    if ext == ".pdf":
        lines = extract_pdf_lines(raw_bytes)
        if _detect_pdf_source_type(lines, source_type="auto") == "topps_odds":
            res = parse_topps_odds_pdf(raw_bytes, set_name=eff_set, checklist_subsets=checklist_subsets)
        else:
            res = parse_print_run_guide_pdf(raw_bytes, set_name=eff_set, checklist_subsets=checklist_subsets)
        res.setdefault("format_ev", {})
        res["source"] = "slabsquatch_etl"
        return res

    if ext in (".txt", ".md"):
        res = parse_print_run_guide_pdf(
            raw_bytes.decode("utf-8-sig", errors="replace"),
            set_name=eff_set,
            checklist_subsets=checklist_subsets,
        )
        res.setdefault("format_ev", {})
        res["source"] = "slabsquatch_etl"
        return res

    # Tabular extraction (.xlsx or .csv)
    tables: list[tuple[str, list[list[Any]]]] = []
    if ext == ".xlsx":
        import openpyxl  # type: ignore

        wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
        try:
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                rows_raw = [[cell for cell in row] for row in ws.iter_rows(values_only=True)]
                if rows_raw:
                    tables.append((sheet_name, rows_raw))
        finally:
            wb.close()
    else:
        txt = raw_bytes.decode("utf-8-sig", errors="replace")
        reader = csv.reader(io.StringIO(txt))
        rows_raw = [list(r) for r in reader if any(str(c or "").strip() for c in r)]
        if rows_raw:
            tables.append(("csv", rows_raw))

    parsed_rows: dict[str, dict[str, Any]] = {}
    format_ev: dict[str, Any] = {}

    for sheet_name, tbl_rows in tables:
        # Find header row (first row with >= 2 non-empty cells)
        hdr_idx = 0
        for r_i, row in enumerate(tbl_rows[:10]):
            if sum(1 for c in row if _clean_label(c)) >= 2:
                hdr_idx = r_i
                break
        if hdr_idx >= len(tbl_rows):
            continue
        headers = [_clean_label(c) for c in tbl_rows[hdr_idx]]
        col_map = _detect_sheet_columns(headers)

        # Sheet-level Format EV summary tab (e.g. sheet named "Format EV" or "Box EV")
        is_ev_sheet = any(k in sheet_name.lower() for k in ("ev", "summary", "box", "cost"))
        if is_ev_sheet and col_map["ev_cols"] and len(col_map["odds_cols"]) == 0:
            for row in tbl_rows[hdr_idx + 1 :]:
                if not row or not _clean_label(row[0]):
                    continue
                fmt_label = _normalize_format_name(str(row[0]))
                ev_entry: dict[str, Any] = {}
                for c_idx, c_hdr in col_map["ev_cols"].items():
                    if c_idx < len(row) and row[c_idx] is not None and _clean_label(row[c_idx]):
                        num_v = _parse_float_or_none(row[c_idx])
                        ev_entry[c_hdr] = num_v if num_v is not None else _clean_label(row[c_idx])
                if ev_entry:
                    format_ev[fmt_label] = ev_entry
            continue

        for row in tbl_rows[hdr_idx + 1 :]:
            sub_idx = col_map["subset"]
            if sub_idx is None or sub_idx >= len(row):
                continue
            raw_sub = _clean_label(row[sub_idx])
            if not raw_sub:
                continue

            s_max = (
                _parse_int_or_none(row[col_map["serial_max"]])
                if col_map["serial_max"] is not None and col_map["serial_max"] < len(row)
                else None
            )
            if s_max is None:
                s_max = extract_serial_max(raw_sub)

            est_pr = (
                _parse_int_or_none(row[col_map["print_run"]])
                if col_map["print_run"] is not None and col_map["print_run"] < len(row)
                else None
            )
            card_cnt = (
                _parse_int_or_none(row[col_map["card_count"]])
                if col_map["card_count"] is not None and col_map["card_count"] < len(row)
                else None
            )

            odds_by_fmt: dict[str, float] = {}
            for c_idx, fmt_canon in col_map["odds_cols"].items():
                if c_idx >= len(row) or row[c_idx] is None:
                    continue
                cell_s = _clean_label(row[c_idx])
                if not cell_s:
                    continue
                denom = parse_odds_ratio(cell_s)
                if denom is None:
                    denom = _parse_float_or_none(cell_s)
                if denom is not None and denom > 0:
                    odds_by_fmt[fmt_canon] = denom

            row_ev: dict[str, Any] = {}
            for c_idx, c_hdr in col_map["ev_cols"].items():
                if c_idx < len(row) and row[c_idx] is not None and _clean_label(row[c_idx]):
                    num_v = _parse_float_or_none(row[c_idx])
                    row_ev[c_hdr] = num_v if num_v is not None else _clean_label(row[c_idx])
            if row_ev:
                format_ev[raw_sub] = row_ev

            clean_sub_label = re.sub(r"\s*#\s*/\s*\d+|\s*/\s*\d+\b", "", raw_sub).strip(" -:") or raw_sub
            matched_name = match_subset_to_checklist(clean_sub_label, checklist_subsets=checklist_subsets)
            key_cf = matched_name.casefold()
            entry = parsed_rows.setdefault(
                key_cf,
                {
                    "subset_name": matched_name,
                    "subset_family": infer_subset_family(matched_name),
                    "subset_tier": infer_subset_tier(matched_name, s_max),
                    "odds_by_format": {},
                    "est_print_run": est_pr,
                    "serial_max": s_max,
                    "card_count": card_cnt or 350,
                    "source": "slabsquatch_etl",
                },
            )
            if est_pr is not None:
                entry["est_print_run"] = est_pr
            if s_max is not None and (entry["serial_max"] is None or s_max < entry["serial_max"]):
                entry["serial_max"] = s_max
                entry["subset_tier"] = infer_subset_tier(matched_name, s_max)
            entry["odds_by_format"].update(odds_by_fmt)

    derived_list, total_packs = compute_derived_print_runs(list(parsed_rows.values()))
    ranked = assign_rarity_ranks(derived_list)
    subsets_out: dict[str, dict[str, Any]] = {}
    for item in ranked:
        item.pop("card_count", None)
        subsets_out[str(item["subset_name"]).casefold()] = item

    return {
        "set_name": eff_set,
        "source": "slabsquatch_etl",
        "pack_configs": {},
        "total_packs_by_format": total_packs,
        "format_ev": format_ev,
        "subsets": subsets_out,
    }


def ingest_pack_odds_file(
    source: Union[str, Path, bytes],
    *,
    filename: str = "",
    set_name: str = "",
    source_type: str = "auto",
    checklist_subsets: Optional[Iterable[str]] = None,
    store_path: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    force: bool = False,
) -> dict[str, Any]:
    """
    Unified SlabSquatch & Pack Odds ETL dispatcher (`.xlsx`, `.csv`, `.pdf`, `.txt`, `.md`)
    with SHA-256 deduplication in `slab_squatch_ingest_log`.
    """
    from Core.valuation_store import has_slabsquatch_source_hash, record_slabsquatch_ingest

    raw_bytes, detected_name = _coerce_source_bytes(source)
    eff_filename = _clean_label(filename or detected_name)
    source_hash = hashlib.sha256(raw_bytes).hexdigest()

    ext = Path(eff_filename).suffix.lower() if eff_filename else ""
    preview_lines: list[str] = []
    if ext in (".txt", ".md", ""):
        preview_lines = raw_bytes.decode("utf-8-sig", errors="replace").splitlines()[:120]

    eff_set = _clean_label(set_name)
    if not eff_set:
        if _is_non_set_slabsquatch_admin_source(eff_filename, preview_lines):
            return {
                "success": True,
                "skipped_admin": True,
                "skipped_duplicate": False,
                "source_hash": source_hash,
                "source_name": eff_filename or "inline",
                "set_name": "",
                "subsets_updated": 0,
                "message": f"Skipped non-set SlabSquatch admin file '{eff_filename or 'inline'}'.",
            }
        eff_set = _infer_canonical_set_name_from_slabsquatch_source(
            eff_filename,
            preview_lines,
            _collect_known_local_set_names(store_path=store_path),
        )
    eff_set = eff_set or "Unknown Set"

    if not force and has_slabsquatch_source_hash(source_hash, db_path=db_path):
        return {
            "success": True,
            "skipped_duplicate": True,
            "source_hash": source_hash,
            "source_name": eff_filename or "inline",
            "set_name": eff_set,
            "subsets_updated": 0,
            "message": f"Skipped duplicate SlabSquatch source '{eff_filename or eff_set}' (SHA-256 match).",
        }

    known_subs, _ = _get_checklist_subsets_for_set(eff_set)
    eff_subs = list(checklist_subsets) if checklist_subsets is not None else known_subs

    if ext in (".xlsx", ".csv") or source_type in ("slabsquatch_xlsx", "slabsquatch_csv", "spreadsheet"):
        parsed = parse_slabsquatch_spreadsheet(
            raw_bytes,
            filename=eff_filename or f"{eff_set}{ext or '.csv'}",
            set_name=eff_set,
            checklist_subsets=eff_subs,
        )
    else:
        parsed = parse_slabsquatch_spreadsheet(
            raw_bytes,
            filename=eff_filename or f"{eff_set}.txt",
            set_name=eff_set,
            checklist_subsets=eff_subs,
        )

    store = load_pack_odds_store(store_path=store_path)
    sets_map = store.setdefault("sets", {})
    set_key = eff_set.casefold()
    now_iso = datetime.now().isoformat(timespec="seconds")

    existing_set = sets_map.get(set_key) if isinstance(sets_map.get(set_key), dict) else {}
    merged_subs: dict[str, dict[str, Any]] = dict(existing_set.get("subsets") or {})
    merged_packs: dict[str, int] = dict(existing_set.get("pack_configs") or {})
    merged_packs.update(parsed.get("pack_configs") or {})
    merged_ev: dict[str, Any] = dict(existing_set.get("format_ev") or {})
    merged_ev.update(parsed.get("format_ev") or {})

    new_subs = parsed.get("subsets") or {}
    anchors_derived = 0
    for sk, s_rec in new_subs.items():
        prev_s = merged_subs.get(sk) if isinstance(merged_subs.get(sk), dict) else {}
        combined_odds = dict(prev_s.get("odds_by_format") or {})
        combined_odds.update(s_rec.get("odds_by_format") or {})
        if s_rec.get("est_print_run") is not None:
            anchors_derived += 1
        merged_subs[sk] = {
            "subset_name": s_rec.get("subset_name") or prev_s.get("subset_name") or sk,
            "subset_family": s_rec.get("subset_family") or prev_s.get("subset_family") or infer_subset_family(sk),
            "subset_tier": int(s_rec.get("subset_tier") if s_rec.get("subset_tier") is not None else prev_s.get("subset_tier", 1)),
            "odds_by_format": combined_odds,
            "est_print_run": s_rec.get("est_print_run") if s_rec.get("est_print_run") is not None else prev_s.get("est_print_run"),
            "rarity_rank": int(s_rec.get("rarity_rank") or prev_s.get("rarity_rank") or 1),
            "serial_max": s_rec.get("serial_max") if s_rec.get("serial_max") is not None else prev_s.get("serial_max"),
            "source": s_rec.get("source") or parsed.get("source") or "slabsquatch_etl",
        }

    ranked_all = assign_rarity_ranks(list(merged_subs.values()))
    final_subs = {str(it["subset_name"]).casefold(): it for it in ranked_all}

    set_entry: dict[str, Any] = {
        "set_name": eff_set,
        "source": parsed.get("source") or "slabsquatch_etl",
        "updated_at": now_iso,
        "pack_configs": merged_packs,
        "subsets": final_subs,
    }
    if merged_ev:
        set_entry["format_ev"] = merged_ev
    if parsed.get("total_packs_by_format"):
        set_entry["total_packs_by_format"] = parsed["total_packs_by_format"]
    sets_map[set_key] = set_entry

    save_pack_odds_store(store, store_path=store_path)

    yr_m = re.search(r"\b(19\d{2}|20\d{2})\b", eff_set)
    rel_year = int(yr_m.group(1)) if yr_m else None
    record_slabsquatch_ingest(
        eff_filename or eff_set,
        source_hash,
        eff_set,
        release_year=rel_year,
        subsets_parsed=len(new_subs),
        anchors_derived=anchors_derived,
        status="completed",
        summary={"format_ev_keys": sorted(merged_ev.keys()), "total_subsets": len(final_subs)},
        db_path=db_path,
    )

    return {
        "success": True,
        "skipped_duplicate": False,
        "source_hash": source_hash,
        "source_name": eff_filename or "inline",
        "set_name": eff_set,
        "subsets_updated": len(new_subs),
        "total_subsets": len(final_subs),
        "anchors_derived": anchors_derived,
        "format_ev": merged_ev,
        "sample": ranked_all[:8],
        "message": f"Ingested {len(new_subs)} subset(s) for '{eff_set}' via SlabSquatch ETL.",
    }


def _normalize_slabsquatch_slug(text: str) -> str:
    raw = str(text or "").strip().lower()
    if raw.startswith("pending_"):
        raw = raw[len("pending_"):]
    return re.sub(r"[^a-z0-9]+", "", raw)


def _parse_pending_timestamp(raw_ts: Any, fallback_path: Optional[Path] = None) -> Optional[datetime]:
    txt = str(raw_ts or "").strip()
    if txt:
        if txt.endswith("Z"):
            txt = txt[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(txt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    return datetime.strptime(txt[:19].strip(), fmt).replace(tzinfo=timezone.utc)
                except Exception:
                    continue
    if fallback_path is not None and fallback_path.exists():
        try:
            return datetime.fromtimestamp(fallback_path.stat().st_mtime, tz=timezone.utc)
        except Exception:
            pass
    return None


def _resolve_notifications_csv_path(notifications_csv: Optional[Path | str] = None) -> Path:
    if notifications_csv is not None:
        return Path(notifications_csv)
    return _cfg.resolve_sandbox_write_path(_cfg.get_live_base_dir() / "Logs" / "Notifications_History.csv")


def _emit_slabsquatch_hub_notification(
    title: str,
    message: str,
    *,
    notification_id: str,
    severity: str = "info",
    notifications_csv: Optional[Path | str] = None,
    now: Optional[datetime] = None,
) -> bool:
    """
    Appends a deduplicated Hub inbox notification row to `Notifications_History.csv`.
    Returns True if a new row was written, False if already present.
    """
    csv_path = _resolve_notifications_csv_path(notifications_csv)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    cols = list(getattr(_cfg, "NOTIFICATIONS_CSV_COLUMNS", ["Notification_ID", "Timestamp", "Category", "Title", "Message", "Severity", "Cleared"]))
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    ts_str = ref_now.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    nid = str(notification_id).strip()

    lock_path = csv_path.with_suffix(csv_path.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        rows: list[dict[str, str]] = []
        if csv_path.is_file():
            try:
                with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
                    reader = csv.DictReader(f)
                    for r in reader:
                        if isinstance(r, dict):
                            rows.append({k: str(r.get(k) or "") for k in cols})
            except Exception:
                rows = []

        for existing in rows:
            if existing.get("Notification_ID") == nid:
                return False

        rows.append(
            {
                "Notification_ID": nid,
                "Timestamp": ts_str,
                "Category": "Valuation",
                "Title": str(title),
                "Message": str(message),
                "Severity": str(severity),
                "Cleared": "False",
            }
        )
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=cols)
        writer.writeheader()
        writer.writerows(rows)
        _cfg.atomic_write_text(csv_path, buf.getvalue(), encoding="utf-8-sig")
    return True


def _stub_matches_ingested(
    stub_path: Path,
    stub_data: Mapping[str, Any],
    ingested_slugs: set[str],
    ingested_labels: Sequence[str],
) -> Optional[str]:
    stub_slug = _normalize_slabsquatch_slug(stub_path.stem)
    set_slug = _normalize_slabsquatch_slug(str(stub_data.get("set_name") or ""))
    title_slug = _normalize_slabsquatch_slug(str(stub_data.get("post_title") or ""))

    for cand_slug in (set_slug, stub_slug, title_slug):
        if cand_slug and cand_slug in ingested_slugs:
            return cand_slug

    set_raw = str(stub_data.get("set_name") or "").strip().lower()
    if set_raw:
        for lbl in ingested_labels:
            lbl_low = str(lbl or "").strip().lower()
            if not lbl_low:
                continue
            if set_raw == lbl_low or set_raw in lbl_low or lbl_low in set_raw:
                return lbl
            if SequenceMatcher(None, set_raw, lbl_low).ratio() >= 0.88:
                return lbl
    return None


def resolve_matching_pending_stubs(
    scan_dirs: Sequence[Path],
    ingested_sets: Iterable[str],
    ingested_files: Iterable[str] = (),
    *,
    now: Optional[datetime] = None,
    readonly_dirs: Optional[Iterable[Path | str]] = None,
) -> list[dict[str, Any]]:
    """
    Marks and archives `pending_<slug>.json` stubs into `<dir>/resolved/` whenever
    a matching `.xlsx`/`.csv`/spreadsheet for that set/slug has been ingested.
    Directories listed in `readonly_dirs` are inspected read-only without moving,
    deleting, or rewriting any `pending_*.json` files.
    """
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    resolved_ts = ref_now.isoformat(timespec="seconds")

    ro_set = {os.path.normcase(str(Path(d).resolve())) for d in (readonly_dirs or ()) if d}

    ingested_labels = [str(s).strip() for s in ingested_sets if str(s or "").strip()]
    ingested_slugs = {_normalize_slabsquatch_slug(s) for s in ingested_labels}
    for fn in ingested_files:
        stem = Path(str(fn)).stem
        if stem:
            ingested_slugs.add(_normalize_slabsquatch_slug(stem))
            ingested_labels.append(stem)
    ingested_slugs.discard("")

    resolved_items: list[dict[str, Any]] = []
    if not ingested_slugs and not ingested_labels:
        return resolved_items

    for sdir in scan_dirs:
        if not sdir.is_dir():
            continue
        is_ro = os.path.normcase(str(sdir.resolve())) in ro_set
        for stub_path in sorted(sdir.glob("pending_*.json")):
            if not stub_path.is_file():
                continue
            try:
                stub_data = json.loads(stub_path.read_text(encoding="utf-8-sig"))
                if not isinstance(stub_data, dict):
                    continue
            except Exception:
                continue

            matched = _stub_matches_ingested(stub_path, stub_data, ingested_slugs, ingested_labels)
            if not matched:
                continue

            if is_ro:
                resolved_items.append(
                    {
                        "stub_file": stub_path.name,
                        "path": str(stub_path),
                        "archive_path": "",
                        "read_only": True,
                        "set_name": str(stub_data.get("set_name") or ""),
                        "matched": str(matched),
                        "resolved_at": resolved_ts,
                    }
                )
                continue

            updated = dict(stub_data)
            updated["has_spreadsheet"] = True
            updated["resolved"] = True
            updated["resolved_at"] = resolved_ts
            updated["resolved_by"] = str(matched)

            archive_dir = sdir / "resolved"
            archive_dir.mkdir(parents=True, exist_ok=True)
            archive_path = archive_dir / stub_path.name
            _cfg.atomic_write_text(archive_path, json.dumps(updated, indent=2), encoding="utf-8")
            try:
                stub_path.unlink(missing_ok=True)
            except Exception:
                pass
            resolved_items.append(
                {
                    "stub_file": stub_path.name,
                    "path": str(stub_path),
                    "archive_path": str(archive_path),
                    "read_only": False,
                    "set_name": str(updated.get("set_name") or ""),
                    "matched": str(matched),
                    "resolved_at": resolved_ts,
                }
            )
    return resolved_items


def check_pending_slabsquatch_reminders(
    scan_dirs: Sequence[Path],
    *,
    reminder_hours: float = DEFAULT_PENDING_REMINDER_HOURS,
    now: Optional[datetime] = None,
    notifications_csv: Optional[Path | str] = None,
    emit_notifications: bool = True,
    readonly_dirs: Optional[Iterable[Path | str]] = None,
    already_resolved_paths: Optional[Iterable[Path | str]] = None,
) -> dict[str, Any]:
    """
    Checks unresolved `pending_*.json` stubs across `scan_dirs` and emits at most one
    deduplicated Hub inbox reminder per stub once older than `reminder_hours` (default 48h).
    Directories listed in `readonly_dirs` are inspected read-only (never rewriting stubs).
    """
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    threshold_h = max(float(reminder_hours or DEFAULT_PENDING_REMINDER_HOURS), 0.0)

    ro_set = {os.path.normcase(str(Path(d).resolve())) for d in (readonly_dirs or ()) if d}
    skip_paths = {os.path.normcase(str(Path(p).resolve())) for p in (already_resolved_paths or ()) if p}

    pending_stubs: list[dict[str, Any]] = []
    reminders_emitted: list[dict[str, Any]] = []
    already_reminded = 0
    stale_count = 0

    for sdir in scan_dirs:
        if not sdir.is_dir():
            continue
        is_ro = os.path.normcase(str(sdir.resolve())) in ro_set
        for stub_path in sorted(sdir.glob("pending_*.json")):
            if not stub_path.is_file():
                continue
            if os.path.normcase(str(stub_path.resolve())) in skip_paths:
                continue
            try:
                stub_data = json.loads(stub_path.read_text(encoding="utf-8-sig"))
                if not isinstance(stub_data, dict):
                    continue
            except Exception:
                continue

            if bool(stub_data.get("resolved")) or bool(stub_data.get("has_spreadsheet")):
                continue

            rec_dt = _parse_pending_timestamp(stub_data.get("received_at"), fallback_path=stub_path)
            age_hours = round(max((ref_now - rec_dt).total_seconds() / 3600.0, 0.0), 2) if rec_dt else 0.0
            set_name = str(stub_data.get("set_name") or stub_path.stem.replace("pending_", "")).strip()
            post_title = str(stub_data.get("post_title") or set_name).strip()
            post_url = str(stub_data.get("post_url") or "").strip()

            entry_info = {
                "stub_file": stub_path.name,
                "path": str(stub_path),
                "set_name": set_name,
                "post_title": post_title,
                "post_url": post_url,
                "age_hours": age_hours,
                "reminder_sent_at": str(stub_data.get("reminder_sent_at") or ""),
                "read_only": is_ro,
            }
            pending_stubs.append(entry_info)

            if age_hours < threshold_h:
                continue
            stale_count += 1

            if str(stub_data.get("reminder_sent_at") or "").strip():
                already_reminded += 1
                continue

            slug_key = _normalize_slabsquatch_slug(stub_path.stem or set_name) or hashlib.sha1(stub_path.name.encode("utf-8")).hexdigest()[:12]
            nid = f"slabsquatch_pending_{slug_key}"
            url_note = f" — Post URL: {post_url}" if post_url else ""
            msg = (
                f"SlabSquatch spreadsheet pending >{int(threshold_h)}h for '{set_name}' "
                f"({post_title}, age {age_hours:.1f}h){url_note}"
            )
            emitted = True
            if emit_notifications:
                emitted = _emit_slabsquatch_hub_notification(
                    "SlabSquatch Pending Spreadsheet (>48h)",
                    msg,
                    notification_id=nid,
                    severity="warning",
                    notifications_csv=notifications_csv,
                    now=ref_now,
                )

            if not is_ro:
                rem_ts = ref_now.isoformat(timespec="seconds")
                updated_stub = dict(stub_data)
                updated_stub["reminder_sent_at"] = rem_ts
                updated_stub["reminder_notification_id"] = nid
                _cfg.atomic_write_text(stub_path, json.dumps(updated_stub, indent=2), encoding="utf-8")

            if emitted:
                reminders_emitted.append(
                    {
                        "notification_id": nid,
                        "set_name": set_name,
                        "post_url": post_url,
                        "age_hours": age_hours,
                        "message": msg,
                    }
                )
            else:
                already_reminded += 1

    return {
        "stale_count": stale_count,
        "reminders_emitted": reminders_emitted,
        "already_reminded": already_reminded,
        "pending_stubs": pending_stubs,
    }


def scan_and_ingest_slabsquatch_folder(
    *,
    imports_dir: Optional[Path | str] = None,
    gdrive_dir: Optional[Path | str] = None,
    include_gdrive: bool = True,
    store_path: Optional[Path | str] = None,
    db_path: Optional[Path | str] = None,
    force: bool = False,
    pending_reminder_hours: float = DEFAULT_PENDING_REMINDER_HOURS,
    now: Optional[datetime] = None,
    notifications_csv: Optional[Path | str] = None,
    check_pending_reminders: bool = True,
) -> dict[str, Any]:
    """
    Scans BOTH `Data/Checklists_and_Resources/SlabSquatch_Imports/` AND the optional
    Google Drive mirror (`G:\\My Drive\\Tabulas Card Hub\\SlabSquatch_Imports`) for `.xlsx`,
    `.csv`, `.pdf`, `.txt`, and `.md` files, ingests new ones (SHA-256 deduplicated),
    auto-resolves matching `pending_<slug>.json` stubs, and emits a single deduplicated
    Hub reminder for any pending stub older than `pending_reminder_hours` (default 48h).
    When `APP_MODE=sandbox`, the Google Drive folder is treated strictly read-only.
    """
    local_dir = get_slabsquatch_imports_dir(imports_dir)
    gd_dir = get_slabsquatch_gdrive_dir(gdrive_dir) if include_gdrive else None

    is_sandbox = str(os.environ.get("APP_MODE") or "").strip().lower() == "sandbox" or (
        not str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip()
        and bool(getattr(_cfg, "is_sandbox_mode", lambda: False)())
    )

    scan_dirs: list[Path] = []
    seen_dirs: set[str] = set()
    for d in (local_dir, gd_dir):
        if d is None or not d.is_dir():
            continue
        norm_d = os.path.normcase(str(d.resolve()))
        if norm_d not in seen_dirs:
            seen_dirs.add(norm_d)
            scan_dirs.append(d)

    readonly_dirs: list[Path] = []
    if is_sandbox and gd_dir is not None and gd_dir.is_dir():
        if not local_dir.is_dir() or os.path.normcase(str(gd_dir.resolve())) != os.path.normcase(str(local_dir.resolve())):
            readonly_dirs.append(gd_dir)

    if not scan_dirs:
        return {
            "success": True,
            "imports_dir": str(local_dir),
            "gdrive_dir": str(gd_dir) if gd_dir else "",
            "gdrive_scanned": False,
            "gdrive_read_only": False,
            "scanned_dirs": [],
            "files_scanned": 0,
            "files_ingested": 0,
            "files_skipped_duplicate": 0,
            "files_skipped_admin": 0,
            "skipped_admin_files": [],
            "pending_resolved": [],
            "pending_reminders": [],
            "unresolved_pending_count": 0,
            "errors": [],
            "results": [],
        }

    allowed_exts = {".xlsx", ".csv", ".pdf", ".txt", ".md"}
    files: list[Path] = []
    for sdir in scan_dirs:
        files.extend(
            sorted(
                p for p in sdir.iterdir()
                if p.is_file() and p.suffix.lower() in allowed_exts and not p.name.startswith("~$")
            )
        )

    ingested = 0
    skipped = 0
    skipped_admin = 0
    skipped_admin_files: list[str] = []
    errors: list[str] = []
    results: list[dict[str, Any]] = []
    ingested_sets: list[str] = []
    ingested_files: list[str] = []

    for fpath in files:
        try:
            res = ingest_pack_odds_file(
                fpath,
                filename=fpath.name,
                store_path=store_path,
                db_path=db_path,
                force=force,
            )
            results.append(res)
            if res.get("skipped_admin"):
                skipped_admin += 1
                skipped_admin_files.append(fpath.name)
                continue
            if res.get("set_name"):
                ingested_sets.append(str(res["set_name"]))
            ingested_files.append(fpath.name)
            if res.get("skipped_duplicate"):
                skipped += 1
            else:
                ingested += 1
        except Exception as exc:
            errors.append(f"{fpath.name}: {exc}")

    try:
        existing_store = load_pack_odds_store(store_path)
        for s_name in (existing_store.get("sets") or {}).keys():
            if str(s_name or "").strip():
                ingested_sets.append(str(s_name).strip())
    except Exception:
        pass

    pending_resolved = resolve_matching_pending_stubs(
        scan_dirs,
        ingested_sets,
        ingested_files=ingested_files,
        now=now,
        readonly_dirs=readonly_dirs,
    )
    rem_res: dict[str, Any] = {"reminders_emitted": [], "pending_stubs": []}
    if check_pending_reminders:
        rem_res = check_pending_slabsquatch_reminders(
            scan_dirs,
            reminder_hours=pending_reminder_hours,
            now=now,
            notifications_csv=notifications_csv,
            readonly_dirs=readonly_dirs,
            already_resolved_paths=[r.get("path") for r in pending_resolved if r.get("path")],
        )

    return {
        "success": len(errors) == 0,
        "imports_dir": str(local_dir),
        "gdrive_dir": str(gd_dir) if gd_dir else "",
        "gdrive_scanned": bool(gd_dir is not None and gd_dir in scan_dirs),
        "gdrive_read_only": bool(readonly_dirs),
        "scanned_dirs": [str(d) for d in scan_dirs],
        "files_scanned": len(files),
        "files_ingested": ingested,
        "files_skipped_duplicate": skipped,
        "files_skipped_admin": skipped_admin,
        "skipped_admin_files": skipped_admin_files,
        "pending_resolved": pending_resolved,
        "pending_reminders": rem_res.get("reminders_emitted") or [],
        "unresolved_pending_count": len(rem_res.get("pending_stubs") or []),
        "errors": errors,
        "results": results,
    }


def check_slabsquatch_rss_feed(
    *,
    feed_url: str = "https://slabsquatch.substack.com/feed",
    known_links: Optional[Iterable[str]] = None,
    state_path: Optional[Path | str] = None,
    transport: Optional[Callable[..., Any]] = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """
    Non-blocking SlabSquatch Substack RSS feed checker surfacing newly published set
    breakdowns. Strictly skipped in isolated test mode (`TABULAS_TEST_VAULT_DIR`)
    when no mock `transport` is supplied.
    """
    if transport is None and str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip():
        return {
            "ok": True,
            "skipped_isolated": True,
            "feed_url": feed_url,
            "entries": [],
            "new_entries": [],
            "alerts": [],
        }

    xml_text = ""
    if transport is not None:
        resp = transport({"source": "slabsquatch_rss", "method": "GET", "url": feed_url})
        if isinstance(resp, Mapping):
            xml_text = str(resp.get("xml") or resp.get("text") or resp.get("body") or "")
        elif isinstance(resp, str):
            xml_text = resp
    else:
        import requests

        r = requests.get(
            feed_url,
            timeout=float(timeout or 10.0),
            headers={"User-Agent": "Mozilla/5.0 (compatible; TabulasCardHub/0.30)"},
        )
        r.raise_for_status()
        xml_text = r.text or ""

    entries: list[dict[str, str]] = []
    if xml_text.strip():
        root = ET.fromstring(xml_text.strip())
        for item in root.findall(".//item"):
            title = _clean_label(item.findtext("title") or "")
            link = _clean_label(item.findtext("link") or "")
            pub_date = _clean_label(item.findtext("pubDate") or "")
            if title or link:
                entries.append({"title": title, "link": link, "pub_date": pub_date})

    seen_set = {_clean_label(u) for u in (known_links or ()) if _clean_label(u)}
    resolved_state: Optional[Path] = Path(state_path) if state_path is not None else None
    if resolved_state is not None and resolved_state.is_file():
        try:
            st_raw = json.loads(resolved_state.read_text(encoding="utf-8-sig"))
            if isinstance(st_raw, Mapping):
                for u in st_raw.get("seen_links") or ():
                    if _clean_label(u):
                        seen_set.add(_clean_label(u))
        except Exception:
            pass

    new_entries = [e for e in entries if e["link"] not in seen_set]
    alerts = [
        {
            "title": "New SlabSquatch Print-Run Breakdown",
            "message": f"{e['title']} ({e['pub_date'] or 'New'})",
            "link": e["link"],
            "category": "Valuation",
        }
        for e in new_entries
    ]

    if resolved_state is not None and entries:
        all_seen = sorted(seen_set | {e["link"] for e in entries if e["link"]})
        resolved_state.parent.mkdir(parents=True, exist_ok=True)
        _cfg.atomic_write_text(
            resolved_state,
            json.dumps({"seen_links": all_seen, "updated_at": datetime.now().isoformat(timespec="seconds")}, indent=2),
            encoding="utf-8",
        )

    return {
        "ok": True,
        "skipped_isolated": False,
        "feed_url": feed_url,
        "entries": entries,
        "new_entries": new_entries,
        "alerts": alerts,
    }


__all__ = [
    "DEFAULT_GDRIVE_SLABSQUATCH_DIR",
    "DEFAULT_PACK_CONFIGS",
    "DEFAULT_PENDING_REMINDER_HOURS",
    "SCHEMA_VERSION",
    "_infer_canonical_set_name_from_slabsquatch_source",
    "_is_non_set_slabsquatch_admin_source",
    "assign_rarity_ranks",
    "check_pending_slabsquatch_reminders",
    "check_slabsquatch_rss_feed",
    "clear_pack_odds_cache",
    "compute_derived_print_runs",
    "extract_pdf_lines",
    "extract_serial_max",
    "fetch_topps_odds_index",
    "get_pack_odds_csv_path",
    "get_pack_odds_json_path",
    "get_slabsquatch_gdrive_dir",
    "get_slabsquatch_imports_dir",
    "get_set_pack_odds",
    "get_subset_rarity_info",
    "infer_subset_family",
    "infer_subset_tier",
    "ingest_pack_odds_file",
    "ingest_uploaded_pdf",
    "load_pack_odds_store",
    "match_subset_to_checklist",
    "parse_odds_ratio",
    "parse_print_run_guide_pdf",
    "parse_slabsquatch_spreadsheet",
    "parse_topps_odds_pdf",
    "rank_subsets_for_set",
    "refresh_all_pack_odds",
    "resolve_matching_pending_stubs",
    "save_pack_odds_store",
    "scan_and_ingest_slabsquatch_folder",
]
