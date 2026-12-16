from __future__ import annotations
# ==============================================================================
# Core/graded_cards.py - GRADED SLAB NORMALIZATION, QR/OCR EXTRACTION, CERT LOOKUP
# ==============================================================================
import html
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import parse_qs, urlparse

import cv2
import numpy as np
from PIL import Image

import Core.config as _cfg

__version__ = "0.25.0-beta.1"

GRADED_INVENTORY_COLUMNS: tuple[str, ...] = (
    "Is_Graded",
    "Grading_Company",
    "Graded_Grade",
    "Cert_Number",
    "Graded_Subgrades",
    "Cert_Lookup_URL",
    "Slab_Verified",
    "Skip_Label",
)

SUPPORTED_GRADING_COMPANIES: tuple[str, ...] = ("PSA", "BGS", "CGC", "SGC", "Other")

_TRUTHY_STRINGS = {"true", "1", "yes", "y", "on"}
_FALSY_STRINGS = {"false", "0", "no", "n", "off"}

_COMPANY_ALIASES: dict[str, str] = {
    "PSA": "PSA",
    "PROFESSIONAL SPORTS AUTHENTICATOR": "PSA",
    "BGS": "BGS",
    "BECKETT": "BGS",
    "BECKETT GRADING": "BGS",
    "BECKETT GRADING SERVICES": "BGS",
    "BVG": "BGS",
    "BCCG": "BGS",
    "CGC": "CGC",
    "CGC CARDS": "CGC",
    "CSG": "CGC",
    "SGC": "SGC",
    "SPORTCARD GUARANTY": "SGC",
    "OTHER": "Other",
}


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and np.isnan(val):
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "<na>"):
        return ""
    return s


def _parse_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, np.integer)):
        return bool(val)
    s = _clean_str(val).lower()
    if s in _TRUTHY_STRINGS:
        return True
    if s in _FALSY_STRINGS:
        return False
    return default


def canonicalize_grading_company(company: Any) -> str:
    raw = _clean_str(company)
    if not raw:
        return ""
    up = re.sub(r"\s+", " ", raw).upper()
    if up in _COMPANY_ALIASES:
        return _COMPANY_ALIASES[up]
    for alias, canon in _COMPANY_ALIASES.items():
        if alias in ("PSA", "BGS", "CGC", "SGC") and up.startswith(alias + " "):
            return canon
    return raw


def clean_grade_string(grade: Any, company: str = "") -> str:
    raw = _clean_str(grade)
    if not raw:
        return ""
    s = re.sub(r"\s+", " ", raw).strip()
    if company:
        comp_up = company.upper()
        if s.upper().startswith(comp_up + " "):
            s = s[len(comp_up):].strip()

    # Extract numeric grade from common PSA/BGS/CGC/SGC label descriptors
    m_desc = re.match(
        r"^(?:GEM\s*MT|GEM\s*MINT|PRISTINE|MINT|NM-MT\+?|NM\+?|EX-MT\+?|EX\+?|VG-EX\+?|VG\+?|GOOD\+?|FAIR|POOR)\s+(\d{1,2}(?:\.\d)?)$",
        s,
        re.IGNORECASE,
    )
    if m_desc:
        s = m_desc.group(1)

    # Normalize trailing .0 (e.g. "10.0" -> "10", "9.0" -> "9") while preserving "9.5"
    if re.fullmatch(r"\d{1,2}\.0+", s):
        s = str(int(float(s)))
    elif re.fullmatch(r"\d{1,2}\.\d", s):
        val = float(s)
        s = str(int(val)) if val.is_integer() else f"{val:.1f}"

    return s


def clean_cert_number(cert: Any) -> str:
    s = _clean_str(cert)
    if not s:
        return ""
    s = re.sub(r"^(?:cert(?:ification)?\s*#?|#)\s*", "", s, flags=re.IGNORECASE).strip()
    return s


def build_cert_lookup_url(company: str, cert_number: str) -> str:
    comp = canonicalize_grading_company(company).upper()
    cert = clean_cert_number(cert_number)
    if not cert:
        return ""
    if comp == "PSA":
        return f"https://www.psacard.com/cert/{cert}"
    if comp == "BGS":
        return f"https://www.beckett.com/grading/card-lookup?item_type=BGS&item_id={cert}"
    if comp == "CGC":
        return f"https://www.cgccards.com/certlookup/{cert}"
    if comp == "SGC":
        return f"https://www.gosgc.com/cert-code-lookup?code={cert}"
    return ""


def normalize_subgrades(subgrades: Any) -> str:
    if subgrades is None:
        return ""
    if isinstance(subgrades, Mapping):
        cleaned: dict[str, str] = {}
        for k, v in subgrades.items():
            ks = _clean_str(k)
            vs = clean_grade_string(v)
            if ks and vs:
                cleaned[ks.capitalize() if ks.lower() in ("centering", "corners", "edges", "surface") else ks] = vs
        return json.dumps(cleaned, ensure_ascii=False) if cleaned else ""

    raw = _clean_str(subgrades)
    if not raw:
        return ""
    if raw.startswith("{") and raw.endswith("}"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return normalize_subgrades(parsed)
        except Exception:
            pass
    return raw


def _get_field(record: Any, key: str, default: Any = "") -> Any:
    if record is None:
        return default
    if isinstance(record, Mapping):
        return record.get(key, default)
    try:
        if key in record:
            return record[key]
    except Exception:
        pass
    return getattr(record, key, default)


def is_card_graded(record: Any) -> bool:
    """
    Returns True if `Is_Graded` is truthy ("true", "1", "yes", True)
    OR both `Grading_Company` and `Graded_Grade` are non-empty.
    """
    if record is None:
        return False
    is_g_raw = _get_field(record, "Is_Graded", "")
    if _parse_bool(is_g_raw, default=False):
        return True
    company = _clean_str(_get_field(record, "Grading_Company", ""))
    grade = _clean_str(_get_field(record, "Graded_Grade", ""))
    return bool(company and grade)


def normalize_graded_fields(record: Mapping[str, Any] | Any) -> dict[str, str]:
    """
    Normalizes all 8 graded inventory columns cleanly:
      - Is_Graded: "True" / "False"
      - Grading_Company: canonical uppercase for PSA/BGS/CGC/SGC
      - Graded_Grade: clean grade string
      - Cert_Number: trimmed cert number
      - Graded_Subgrades: normalized JSON or display string
      - Cert_Lookup_URL: auto-built for PSA/BGS/CGC when cert present and URL blank
      - Slab_Verified: "True" / "False"
      - Skip_Label: defaults "True" when graded and "False" when raw unless explicitly specified
    """
    graded = is_card_graded(record)
    company = canonicalize_grading_company(_get_field(record, "Grading_Company", ""))
    grade = clean_grade_string(_get_field(record, "Graded_Grade", ""), company=company)
    cert = clean_cert_number(_get_field(record, "Cert_Number", ""))
    subgrades = normalize_subgrades(_get_field(record, "Graded_Subgrades", ""))
    url = _clean_str(_get_field(record, "Cert_Lookup_URL", ""))
    if not url and cert and company:
        url = build_cert_lookup_url(company, cert)

    verified = _parse_bool(_get_field(record, "Slab_Verified", ""), default=False)

    skip_raw = _get_field(record, "Skip_Label", None)
    if isinstance(skip_raw, bool):
        skip_label = skip_raw
    elif _clean_str(skip_raw).lower() in (_TRUTHY_STRINGS | _FALSY_STRINGS):
        skip_label = _parse_bool(skip_raw, default=graded)
    else:
        skip_label = graded

    return {
        "Is_Graded": "True" if graded else "False",
        "Grading_Company": company,
        "Graded_Grade": grade,
        "Cert_Number": cert,
        "Graded_Subgrades": subgrades,
        "Cert_Lookup_URL": url,
        "Slab_Verified": "True" if verified else "False",
        "Skip_Label": "True" if skip_label else "False",
    }


def graded_group_key(record: Any) -> tuple[str, str, str]:
    """
    Returns ("RAW", "", "") for raw cards and ("GRADED", company_upper, grade_norm)
    for graded cards so Raw never merges with Graded and graded copies split strictly
    by (Grading_Company, Graded_Grade) (e.g., PSA 10 vs PSA 9 vs BGS 9.5).
    """
    if not is_card_graded(record):
        return ("RAW", "", "")
    company = canonicalize_grading_company(_get_field(record, "Grading_Company", "")).upper()
    grade = clean_grade_string(_get_field(record, "Graded_Grade", ""), company=company).upper()
    return ("GRADED", company, grade)


def format_graded_badge(record: Any) -> str:
    """Formats a compact badge like 'PSA 10', 'BGS 9.5', or '' for raw cards."""
    if not is_card_graded(record):
        return ""
    company = canonicalize_grading_company(_get_field(record, "Grading_Company", ""))
    grade = clean_grade_string(_get_field(record, "Graded_Grade", ""), company=company)
    if company and grade:
        return f"{company} {grade}"
    if company:
        return company
    if grade:
        return grade
    return "GRADED"


def parse_cert_from_qr_text(qr_text: str) -> dict[str, Any]:
    """
    Parses PSA, BGS/Beckett, CGC, and SGC cert URLs from QR code payloads.
    """
    raw = _clean_str(qr_text)
    empty = {
        "detected": False,
        "company": "",
        "cert_number": "",
        "cert_url": "",
        "raw_text": raw,
    }
    if not raw:
        return empty

    # Ensure urlparse works even if scheme omitted
    candidate = raw if re.match(r"^https?://", raw, re.IGNORECASE) else (
        f"https://{raw}" if "." in raw and "/" in raw else raw
    )
    parsed = urlparse(candidate)
    host = (parsed.netloc or "").lower()
    path = parsed.path or ""
    qs = parse_qs(parsed.query or "")

    # PSA: https://www.psacard.com/cert/<num>
    if "psacard.com" in host:
        m = re.search(r"/cert/(\d{5,12})", path, re.IGNORECASE)
        if not m:
            for key in ("cert", "certnumber", "cert_number"):
                vals = qs.get(key) or qs.get(key.upper())
                if vals and re.fullmatch(r"\d{5,12}", vals[0].strip()):
                    m = re.match(r"(\d{5,12})", vals[0].strip())
                    break
        if m:
            cert = m.group(1)
            return {
                "detected": True,
                "company": "PSA",
                "cert_number": cert,
                "cert_url": build_cert_lookup_url("PSA", cert),
                "raw_text": raw,
            }

    # BGS / Beckett: beckett.com/...item_id=<num> or cert=<num>
    if "beckett.com" in host:
        cert = ""
        for key in ("item_id", "cert", "cert_id", "id"):
            vals = qs.get(key) or qs.get(key.upper())
            if vals:
                m_q = re.search(r"(\d{5,12})", vals[0])
                if m_q:
                    cert = m_q.group(1)
                    break
        if not cert:
            m_p = re.search(r"/(?:cert|item|card-lookup)/(\d{5,12})", path, re.IGNORECASE)
            if m_p:
                cert = m_p.group(1)
        if cert:
            return {
                "detected": True,
                "company": "BGS",
                "cert_number": cert,
                "cert_url": build_cert_lookup_url("BGS", cert),
                "raw_text": raw,
            }

    # CGC: cgccards.com/certlookup/<num>
    if "cgccards.com" in host or "csgcards.com" in host:
        m = re.search(r"/certlookup/(\d{5,14})", path, re.IGNORECASE)
        if not m:
            m = re.search(r"/(\d{7,14})(?:/|$)", path)
        if m:
            cert = m.group(1)
            return {
                "detected": True,
                "company": "CGC",
                "cert_number": cert,
                "cert_url": build_cert_lookup_url("CGC", cert),
                "raw_text": raw,
            }

    # SGC: gosgc.com or sgccard.com
    if "gosgc.com" in host or "sgccard.com" in host:
        cert = ""
        for key in ("cert", "code", "cert_code", "id"):
            vals = qs.get(key) or qs.get(key.upper())
            if vals:
                m_q = re.search(r"(\d{5,12})", vals[0])
                if m_q:
                    cert = m_q.group(1)
                    break
        if not cert:
            m_p = re.search(r"/(?:cert(?:-code-lookup)?|verify)/(\d{5,12})", path, re.IGNORECASE)
            if not m_p:
                m_p = re.search(r"/(\d{6,12})(?:/|$)", path)
            if m_p:
                cert = m_p.group(1)
        if cert:
            return {
                "detected": True,
                "company": "SGC",
                "cert_number": cert,
                "cert_url": raw if re.match(r"^https?://", raw, re.IGNORECASE) else candidate,
                "raw_text": raw,
            }

    return empty


def _decode_qr_from_bgr(bgr_img: np.ndarray) -> str:
    if bgr_img is None or bgr_img.size == 0:
        return ""
    detector = cv2.QRCodeDetector()

    def _try_decode(arr: np.ndarray) -> str:
        try:
            data, _, _ = detector.detectAndDecode(arr)
            if data and str(data).strip():
                return str(data).strip()
        except Exception:
            pass
        try:
            ok, decoded_info, _, _ = detector.detectAndDecodeMulti(arr)
            if ok and decoded_info:
                for item in decoded_info:
                    if item and str(item).strip():
                        return str(item).strip()
        except Exception:
            pass
        return ""

    h, w = bgr_img.shape[:2]
    header = bgr_img[: max(1, int(h * 0.35)), :]

    # 1. Full image
    res = _try_decode(bgr_img)
    if res:
        return res

    # 2. Top 35% slab header crop
    res = _try_decode(header)
    if res:
        return res

    # 3. Grayscale + thresholded upscale on header then full image
    for region in (header, bgr_img):
        try:
            gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY) if region.ndim == 3 else region
            rh, rw = gray.shape[:2]
            scale = 2.0 if max(rh, rw) < 1600 else 1.5
            up = cv2.resize(gray, (max(1, int(rw * scale)), max(1, int(rh * scale))), interpolation=cv2.INTER_CUBIC)
            res = _try_decode(up)
            if res:
                return res
            _, otsu = cv2.threshold(up, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            res = _try_decode(otsu)
            if res:
                return res
        except Exception:
            continue

    return ""


def _parse_slab_header_text(text: str) -> dict[str, Any]:
    raw = _clean_str(text)
    out: dict[str, Any] = {
        "company": "",
        "cert_number": "",
        "grade": "",
        "subgrades": {},
    }
    if not raw:
        return out

    upper = raw.upper()

    # Company detection
    if re.search(r"\bPSA\b|PSACARD", upper):
        out["company"] = "PSA"
    elif re.search(r"\bBGS\b|\bBECKETT\b|\bBVG\b", upper):
        out["company"] = "BGS"
    elif re.search(r"\bCGC\b|\bCSG\b", upper):
        out["company"] = "CGC"
    elif re.search(r"\bSGC\b|GOSGC", upper):
        out["company"] = "SGC"

    # BGS subgrades (Centering / Corners / Edges / Surface)
    subgrades: dict[str, str] = {}
    for label, pat in (
        ("Centering", r"CENTERING\s*[:\-]?\s*(\d{1,2}(?:\.\d)?)"),
        ("Corners", r"CORNERS?\s*[:\-]?\s*(\d{1,2}(?:\.\d)?)"),
        ("Edges", r"EDGES?\s*[:\-]?\s*(\d{1,2}(?:\.\d)?)"),
        ("Surface", r"SURFACE\s*[:\-]?\s*(\d{1,2}(?:\.\d)?)"),
    ):
        m_sub = re.search(pat, upper)
        if m_sub:
            subgrades[label] = clean_grade_string(m_sub.group(1))
    out["subgrades"] = subgrades
    if subgrades and not out["company"]:
        out["company"] = "BGS"

    # Cert number (7-10 digits)
    m_cert = re.search(r"(?:CERT(?:IFICATION)?\s*#?|#)\s*(\d{7,10})\b", upper)
    if not m_cert:
        m_cert = re.search(r"\b(\d{7,10})\b", upper)
    if m_cert:
        out["cert_number"] = m_cert.group(1)

    # Grade parsing
    grade_patterns = [
        r"\b(?:GEM\s*MT|GEM\s*MINT|PRISTINE|MINT|NM-MT|NM|EX-MT|EX|VG-EX|VG)\s+(\d{1,2}(?:\.\d)?)\b",
        r"\b(?:PSA|BGS|CGC|SGC)\s+(\d{1,2}(?:\.\d)?)\b",
        r"\bGRADE\s*[:\-]?\s*(\d{1,2}(?:\.\d)?)\b",
    ]
    for gp in grade_patterns:
        m_g = re.search(gp, upper)
        if m_g:
            out["grade"] = clean_grade_string(m_g.group(1))
            break

    return out


def _optional_header_ocr(pil_img: Image.Image) -> str:
    """Best-effort offline OCR on top 35% slab header; never raises."""
    try:
        w, h = pil_img.size
        header = pil_img.crop((0, 0, w, max(1, int(h * 0.35)))).convert("RGB")
        arr = np.asarray(header)
        try:
            from Core.compute_backend import get_accelerated_rapidocr
            ocr_engine = get_accelerated_rapidocr()
        except Exception:
            ocr_engine = None
        if ocr_engine is None:
            return ""
        res = ocr_engine(arr)
        items = res[0] if isinstance(res, tuple) and len(res) > 0 else res
        if not items:
            return ""
        lines = []
        for entry in items:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                txt = str(entry[1] or "").strip()
                if txt:
                    lines.append(txt)
        return "\n".join(lines)
    except Exception:
        return ""


def extract_slab_cert_from_image(
    img: Image.Image,
    ocr_text_override: Optional[str] = None,
) -> dict[str, Any]:
    """
    Extracts graded slab metadata from a slab image via QR decoding (`cv2.QRCodeDetector`)
    and slab header text parsing (`ocr_text_override` or optional OCR fallback).
    """
    qr_parsed = {
        "detected": False,
        "company": "",
        "cert_number": "",
        "cert_url": "",
        "raw_text": "",
    }
    try:
        if img is not None:
            rgb = img.convert("RGB")
            bgr = cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2BGR)
            qr_text = _decode_qr_from_bgr(bgr)
            if qr_text:
                qr_parsed = parse_cert_from_qr_text(qr_text)
    except Exception:
        pass

    header_text = ocr_text_override if ocr_text_override is not None else (
        _optional_header_ocr(img) if img is not None else ""
    )
    ocr_parsed = _parse_slab_header_text(header_text)

    company = qr_parsed["company"] or ocr_parsed["company"]
    cert_number = qr_parsed["cert_number"] or ocr_parsed["cert_number"]
    grade = ocr_parsed["grade"]
    subgrades = ocr_parsed["subgrades"]
    cert_url = qr_parsed["cert_url"] or (build_cert_lookup_url(company, cert_number) if company and cert_number else "")

    qr_hit = bool(qr_parsed["detected"])
    ocr_hit = bool(ocr_parsed["company"] or ocr_parsed["cert_number"] or ocr_parsed["grade"] or ocr_parsed["subgrades"])
    detected = bool(qr_hit or (company and (cert_number or grade)))

    if qr_hit and ocr_hit:
        source = "qr+ocr"
        confidence = 0.96
    elif qr_hit:
        source = "qr"
        confidence = 0.95
    elif ocr_hit and detected:
        source = "ocr"
        confidence = 0.85 if (company and cert_number and grade) else 0.72
    else:
        source = "none"
        confidence = 0.0

    return {
        "detected": detected,
        "company": company,
        "cert_number": cert_number,
        "grade": grade,
        "subgrades": subgrades,
        "cert_url": cert_url,
        "confidence": confidence,
        "source": source,
    }


def _empty_lookup_result(company: str, cert_number: str, cert_url: str = "", source: str = "", error: str = "") -> dict[str, Any]:
    return {
        "success": False,
        "company": company,
        "cert_number": cert_number,
        "year": "",
        "set_name": "",
        "card_number": "",
        "player": "",
        "variety": "",
        "grade": "",
        "subgrades": {},
        "estimated_value": "",
        "cert_url": cert_url,
        "verified": False,
        "source": source,
        "error": error,
    }


def _strip_html_tags(val: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", str(val or ""))
    txt = html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def _parse_psa_html_metadata(html_text: str, cert_number: str, cert_url: str) -> dict[str, Any]:
    res = _empty_lookup_result("PSA", cert_number, cert_url=cert_url, source="psa_web")
    if not html_text:
        res["error"] = "Empty HTML response from PSA"
        return res

    # 1. JSON-LD blocks
    for m in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html_text,
        re.IGNORECASE | re.DOTALL,
    ):
        try:
            blob = json.loads(m.group(1).strip())
        except Exception:
            continue
        items = blob if isinstance(blob, list) else [blob]
        for obj in items:
            if not isinstance(obj, dict):
                continue
            name = _clean_str(obj.get("name") or obj.get("headline"))
            desc = _clean_str(obj.get("description"))
            if name and not res["player"]:
                m_yr = re.match(r"^(19\d{2}|20\d{2})\s+(.*)$", name)
                if m_yr:
                    res["year"] = m_yr.group(1)
                    rest = m_yr.group(2)
                    m_cn = re.search(r"#([A-Za-z0-9\-]+)\s+(.+)$", rest)
                    if m_cn:
                        res["set_name"] = rest[: m_cn.start()].strip()
                        res["card_number"] = m_cn.group(1).strip()
                        res["player"] = m_cn.group(2).strip()
                    else:
                        res["set_name"] = rest.strip()
            if desc and not res["grade"]:
                m_g = re.search(r"(?:GEM\s*MT|MINT|NM-MT|PSA)\s+(\d{1,2}(?:\.\d)?)", desc, re.IGNORECASE)
                if m_g:
                    res["grade"] = clean_grade_string(m_g.group(1))

    # 2. Key-value table / definition list / dt-dd / th-td patterns
    field_patterns = {
        "year": r"(?:Year)\s*</(?:th|dt|td|span|div|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "set_name": r"(?:Brand(?:/Title)?|Set(?:\s*Name)?)\s*</(?:th|dt|td|span|div|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "card_number": r"(?:Card\s*Number|Card\s*#)\s*</(?:th|dt|td|span|div|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "player": r"(?:Subject|Player)\s*</(?:th|dt|td|span|div|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "variety": r"(?:Variety(?:/Pedigree)?|Parallel)\s*</(?:th|dt|td|span|div|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "grade": r"(?:Grade|Card\s*Grade)\s*</(?:th|dt|td|span|div|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "estimated_value": r"(?:PSA\s*Estimate|Estimated\s*Value|Price)\s*</(?:th|dt|td|span|div|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
    }
    for key, pat in field_patterns.items():
        if not res[key]:
            m_f = re.search(pat, html_text, re.IGNORECASE | re.DOTALL)
            if m_f:
                val = _strip_html_tags(m_f.group(1))
                if key == "grade":
                    val = clean_grade_string(val, company="PSA")
                elif key == "card_number":
                    val = val.lstrip("#").strip()
                res[key] = val

    # 3. Fallback meta description / title
    if not res["grade"] or not res["player"]:
        m_title = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
        if m_title:
            title_txt = _strip_html_tags(m_title.group(1))
            if not res["grade"]:
                m_tg = re.search(r"(?:PSA|GEM\s*MT|MINT)\s+(\d{1,2}(?:\.\d)?)", title_txt, re.IGNORECASE)
                if m_tg:
                    res["grade"] = clean_grade_string(m_tg.group(1))

    if any(res[k] for k in ("grade", "player", "set_name", "year")):
        res["success"] = True
        res["verified"] = True
        res["error"] = ""
    else:
        res["error"] = "Could not parse PSA cert details from page"
    return res


def _parse_bgs_html(html_text: str, cert_number: str, cert_url: str) -> dict[str, Any]:
    res = _empty_lookup_result("BGS", cert_number, cert_url=cert_url, source="bgs_web")
    if not html_text:
        res["error"] = "Empty HTML response from Beckett"
        return res

    field_patterns = {
        "year": r"(?:Year)\s*:?\s*</(?:th|dt|td|span|div|strong|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "set_name": r"(?:Set\s*Name|Set)\s*:?\s*</(?:th|dt|td|span|div|strong|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "card_number": r"(?:Card\s*Number|Card\s*#)\s*:?\s*</(?:th|dt|td|span|div|strong|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "player": r"(?:Player|Card\s*Name|Subject)\s*:?\s*</(?:th|dt|td|span|div|strong|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "variety": r"(?:Variety|Parallel|Attributes?)\s*:?\s*</(?:th|dt|td|span|div|strong|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "grade": r"(?:Final\s*Grade|Overall\s*Grade|Grade)\s*:?\s*</(?:th|dt|td|span|div|strong|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
        "estimated_value": r"(?:Estimated\s*Value|Beckett\s*Value|Book\s*Value)\s*:?\s*</(?:th|dt|td|span|div|strong|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
    }
    for key, pat in field_patterns.items():
        m_f = re.search(pat, html_text, re.IGNORECASE | re.DOTALL)
        if m_f:
            val = _strip_html_tags(m_f.group(1))
            if key == "grade":
                val = clean_grade_string(val, company="BGS")
            elif key == "card_number":
                val = val.lstrip("#").strip()
            res[key] = val

    subgrades: dict[str, str] = {}
    for sub_name in ("Centering", "Corners", "Edges", "Surface"):
        m_sub = re.search(
            rf"{sub_name}\s*:?\s*</(?:th|dt|td|span|div|strong|label)>\s*<(?:td|dd|span|div)[^>]*>(.*?)</(?:td|dd|span|div)>",
            html_text,
            re.IGNORECASE | re.DOTALL,
        )
        if not m_sub:
            m_sub = re.search(rf"{sub_name}\s*[:\-]\s*(\d{{1,2}}(?:\.\d)?)", _strip_html_tags(html_text), re.IGNORECASE)
        if m_sub:
            val = clean_grade_string(_strip_html_tags(m_sub.group(1)))
            if val:
                subgrades[sub_name] = val
    res["subgrades"] = subgrades

    if any(res[k] for k in ("grade", "player", "set_name")) or subgrades:
        res["success"] = True
        res["verified"] = True
        res["error"] = ""
    else:
        res["error"] = "Could not parse BGS cert details from page"
    return res


def lookup_graded_cert(
    company: str,
    cert_number: str,
    api_token: str = "",
    http_get: Optional[Callable[..., Any]] = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """
    Looks up a graded card cert number via PSA Public API (if `api_token` supplied),
    PSA public cert page, or Beckett BGS cert lookup page.
    Injectable `http_get` supports 100% offline unit tests. Never raises.
    """
    comp = canonicalize_grading_company(company).upper()
    cert = clean_cert_number(cert_number)
    cert_url = build_cert_lookup_url(comp, cert)

    if not comp or not cert:
        return _empty_lookup_result(
            comp,
            cert,
            cert_url=cert_url,
            source="validation",
            error="Both grading company and cert number are required.",
        )

    if http_get is None:
        import requests
        http_get = requests.get

    token = _clean_str(api_token)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    }

    if comp == "PSA":
        if token:
            api_url = f"https://api.psacard.com/publicapi/cert/GetByCertNumber/{cert}"
            api_headers = {
                "Authorization": f"bearer {token}",
                "Accept": "application/json",
            }
            try:
                resp = http_get(api_url, headers=api_headers, timeout=timeout)
                status_code = int(getattr(resp, "status_code", 0) or 0)
                if status_code != 200:
                    return _empty_lookup_result(
                        "PSA",
                        cert,
                        cert_url=cert_url,
                        source="psa_api",
                        error=f"PSA API returned HTTP {status_code}",
                    )
                payload = resp.json() if callable(getattr(resp, "json", None)) else json.loads(getattr(resp, "text", "") or "{}")
                cert_obj = payload.get("PSACert") if isinstance(payload, dict) else None
                if not isinstance(cert_obj, dict):
                    return _empty_lookup_result(
                        "PSA",
                        cert,
                        cert_url=cert_url,
                        source="psa_api",
                        error="PSA API response missing PSACert object",
                    )
                grade_str = clean_grade_string(cert_obj.get("CardGrade") or cert_obj.get("Grade") or "", company="PSA")
                return {
                    "success": True,
                    "company": "PSA",
                    "cert_number": _clean_str(cert_obj.get("CertNumber")) or cert,
                    "year": _clean_str(cert_obj.get("Year")),
                    "set_name": _clean_str(cert_obj.get("Brand") or cert_obj.get("Category")),
                    "card_number": _clean_str(cert_obj.get("CardNumber")).lstrip("#"),
                    "player": _clean_str(cert_obj.get("Subject")),
                    "variety": _clean_str(cert_obj.get("Variety") or cert_obj.get("SpecNumber")),
                    "grade": grade_str,
                    "subgrades": {},
                    "estimated_value": _clean_str(cert_obj.get("PSAEstimate") or cert_obj.get("EstimatedValue")),
                    "cert_url": cert_url,
                    "verified": True,
                    "source": "psa_api",
                    "error": "",
                }
            except Exception as exc:
                return _empty_lookup_result(
                    "PSA",
                    cert,
                    cert_url=cert_url,
                    source="psa_api",
                    error=f"PSA API lookup failed: {exc}",
                )

        # Public PSA HTML cert page
        try:
            resp = http_get(cert_url, headers=headers, timeout=timeout)
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code != 200:
                return _empty_lookup_result(
                    "PSA",
                    cert,
                    cert_url=cert_url,
                    source="psa_web",
                    error=f"PSA web lookup returned HTTP {status_code}",
                )
            return _parse_psa_html_metadata(getattr(resp, "text", "") or "", cert, cert_url)
        except Exception as exc:
            return _empty_lookup_result(
                "PSA",
                cert,
                cert_url=cert_url,
                source="psa_web",
                error=f"PSA web lookup failed: {exc}",
            )

    if comp == "BGS":
        try:
            resp = http_get(cert_url, headers=headers, timeout=timeout)
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code != 200:
                return _empty_lookup_result(
                    "BGS",
                    cert,
                    cert_url=cert_url,
                    source="bgs_web",
                    error=f"Beckett lookup returned HTTP {status_code}",
                )
            return _parse_bgs_html(getattr(resp, "text", "") or "", cert, cert_url)
        except Exception as exc:
            return _empty_lookup_result(
                "BGS",
                cert,
                cert_url=cert_url,
                source="bgs_web",
                error=f"Beckett lookup failed: {exc}",
            )

    if comp in ("SGC", "CGC"):
        src_tag = f"{comp.lower()}_web"
        try:
            resp = http_get(cert_url, headers=headers, timeout=timeout)
            status_code = int(getattr(resp, "status_code", 0) or 0)
            if status_code != 200:
                return _empty_lookup_result(
                    comp,
                    cert,
                    cert_url=cert_url,
                    source=src_tag,
                    error=f"{comp} lookup returned HTTP {status_code}",
                )
            html_txt = getattr(resp, "text", "") or ""
            parsed_generic = _parse_psa_html_metadata(html_txt, cert, cert_url)
            parsed_generic["company"] = comp
            parsed_generic["source"] = src_tag
            if parsed_generic.get("grade"):
                parsed_generic["grade"] = clean_grade_string(parsed_generic["grade"], company=comp)
            if not parsed_generic.get("verified"):
                parsed_generic["error"] = f"Could not parse {comp} cert details from page"
            return parsed_generic
        except Exception as exc:
            return _empty_lookup_result(
                comp,
                cert,
                cert_url=cert_url,
                source=src_tag,
                error=f"{comp} lookup failed: {exc}",
            )

    return _empty_lookup_result(
        comp,
        cert,
        cert_url=cert_url,
        source="unsupported",
        error=f"Automated cert lookup is not supported for '{comp}'.",
    )


def _resolve_graded_settings_path() -> Path:
    init_base = getattr(_cfg, "_INITIAL_BASE_DIR", None)
    init_data = (Path(init_base) / "Data") if init_base is not None else None
    cfg_data = getattr(_cfg, "DATA_DIR", None)
    if cfg_data is not None and init_data is not None and Path(cfg_data) != init_data:
        return Path(cfg_data) / "graded_cards_settings.json"
    if hasattr(_cfg, "get_live_base_dir"):
        p_gc = _cfg.get_live_base_dir() / "Data" / "graded_cards_settings.json"
        return _cfg.resolve_sandbox_write_path(p_gc) if hasattr(_cfg, "resolve_sandbox_write_path") else p_gc
    base = cfg_data or getattr(_cfg, "LOGS_DIR", None)
    return Path(base) / "graded_cards_settings.json"


def _mask_secret(token: str) -> str:
    t = _clean_str(token)
    if not t:
        return ""
    if len(t) <= 4:
        return "*" * len(t)
    return ("*" * max(4, len(t) - 4)) + t[-4:]


def load_graded_settings(mask_token: bool = False) -> dict[str, Any]:
    """Loads local graded-card settings (such as `psa_api_token`) from DATA_DIR."""
    path = _resolve_graded_settings_path()
    data: dict[str, Any] = {"psa_api_token": ""}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data.update(raw)
        except Exception:
            pass

    token = _clean_str(data.get("psa_api_token", ""))
    data["psa_api_token"] = _mask_secret(token) if mask_token else token
    data["has_psa_api_token"] = bool(token)
    return data


def save_graded_settings(updates: Mapping[str, Any]) -> dict[str, Any]:
    """Atomically updates local graded-card settings in DATA_DIR."""
    path = _resolve_graded_settings_path()
    current = load_graded_settings(mask_token=False)
    current.pop("has_psa_api_token", None)

    if isinstance(updates, Mapping):
        for k, v in updates.items():
            if k == "has_psa_api_token":
                continue
            if k == "psa_api_token":
                current[k] = _clean_str(v)
            else:
                current[k] = v

    path.parent.mkdir(parents=True, exist_ok=True)
    _cfg.atomic_write_text(path, json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")

    out = dict(current)
    out["has_psa_api_token"] = bool(_clean_str(out.get("psa_api_token", "")))
    return out
