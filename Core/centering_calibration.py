from __future__ import annotations

"""
Core/centering_calibration.py — Centering Calibration Learning & Borderless Dual-Anchor Engine (v0.28.0).

Provides:
  - Persistent learned centering priors in `<get_live_base_dir()>/Cache/System/centering_priors.json`
    keyed per `(Set, Design_Family_Root, Orientation)` via `record_manual_centering_calibration(...)`.
  - `get_calibrated_centering_prior(...)` and `constrain_inner_box_with_prior(..., tolerance_pct=0.025)`
    so unedited cards (`Centering_Manual_Override != "True"`) constrain inner-box detection to `±2.5%`
    around the calibrated frame instead of latching onto jersey stripes or interior text boxes.
  - `compute_borderless_dual_anchor_centering(...)` for `is_borderless_front == True` sets/inserts
    (`Stadium Club`, `Topps Finest`, `Chrome Cosmic`), fusing Front top-logo / bottom-nameplate anchor
    shift against canonical `[Base]` `_F` with Back `_B` printed border/margin cut registration and
    tagging `"Centering: Anchor+Back (Borderless)"`.
"""

from datetime import datetime
import functools
import json
import os
from pathlib import Path
import threading
from typing import Any, Optional, Sequence

import cv2
import numpy as np
from PIL import Image

from Core.catalog_mmap import canonical_design_family_key, resolve_design_family_root
from Core.config import (
    atomic_write_text,
    canonical_set_key,
    get_live_base_dir,
    interprocess_file_lock,
    prepare_sandbox_cow_write_path,
    resolve_sandbox_read_path,
)

__version__ = "0.28.0-beta.2"

BORDERLESS_CENTERING_NOTE = "Centering: Anchor+Back (Borderless)"
CENTERING_PRIORS_SCHEMA = "v28_centering_priors_1"

_PRIORS_LOCK = threading.RLock()
_MEM_PRIORS_CACHE: dict[tuple[str, int, int], dict[str, Any]] = {}


def _fast_write_priors_bytes(target: Path, data: bytes) -> None:
    """Fast `<0.5ms` Windows NTFS locked writer avoiding `.tmp` MoveFileExW Defender scans on updates."""
    if target.exists():
        try:
            with open(target, "r+b") as fh:
                fh.seek(0)
                fh.write(data)
                fh.truncate()
            return
        except OSError:
            pass
    atomic_write_text(target, data.decode("utf-8"))


def get_centering_priors_path(base_dir: Optional[Path | str] = None, *, for_write: bool = False) -> Path:
    """Returns `<base_dir or get_live_base_dir()>/Cache/System/centering_priors.json` (sandbox-aware)."""
    if base_dir is not None:
        return Path(base_dir) / "Cache" / "System" / "centering_priors.json"
    prod_p = get_live_base_dir() / "Cache" / "System" / "centering_priors.json"
    if for_write:
        return prepare_sandbox_cow_write_path(prod_p, copy_if_missing=True)
    return resolve_sandbox_read_path(prod_p)


def _normalize_orientation(orientation: Optional[str], outer_w: float = 0.0, outer_h: float = 0.0) -> str:
    s = str(orientation or "").strip().lower()
    if s in ("landscape", "horizontal", "horiz", "wide"):
        return "landscape"
    if s in ("portrait", "vertical", "vert", "tall"):
        return "portrait"
    if outer_w > 0.0 and outer_h > 0.0 and outer_w > outer_h * 1.05:
        return "landscape"
    return "portrait"


@functools.lru_cache(maxsize=2048)
def _build_prior_key(set_name: str, design_family: str, orientation: str) -> tuple[str, str, str, str]:
    s_key = canonical_set_key(set_name) or "UNKNOWNSET"
    fam_root, _, _ = resolve_design_family_root(design_family or "Base")
    f_key = canonical_design_family_key(fam_root)
    ori = _normalize_orientation(orientation)
    return f"{s_key}::{f_key}::{ori}", s_key, fam_root, ori


def _parse_box_representation(
    outer_box: Sequence[float] | dict[str, float],
    inner_box: Sequence[float] | dict[str, float],
) -> tuple[tuple[float, float, float, float], tuple[float, float, float, float], str]:
    """
    Parses `(outer_box, inner_box)` from any standard representation:
      - `"dict_xywh"` / `"dict_xyxy"`
      - `"pixel_xyxy"`: `(x1, y1, x2, y2)` when coordinates > 1.5
      - `"norm_xywh"`: `[x, y, w, h]` in `[0..1]` (canonical `vision_grader` format)
      - `"norm_xyxy"`: `(x1, y1, x2, y2)` in `[0..1]` when `ix + iw > ox + ow`
    Returns `(outer_xyxy, inner_xyxy, fmt_tag)`.
    """
    if isinstance(outer_box, dict) and isinstance(inner_box, dict):
        if "w" in outer_box or "width" in outer_box:
            ox = float(outer_box.get("x", 0.0))
            oy = float(outer_box.get("y", 0.0))
            ow = float(outer_box.get("w", outer_box.get("width", 1.0)))
            oh = float(outer_box.get("h", outer_box.get("height", 1.0)))
            ix = float(inner_box.get("x", 0.0))
            iy = float(inner_box.get("y", 0.0))
            iw = float(inner_box.get("w", inner_box.get("width", 1.0)))
            ih = float(inner_box.get("h", inner_box.get("height", 1.0)))
            return (ox, oy, ox + ow, oy + oh), (ix, iy, ix + iw, iy + ih), "dict_xywh"
        return (
            (float(outer_box["x1"]), float(outer_box["y1"]), float(outer_box["x2"]), float(outer_box["y2"])),
            (float(inner_box["x1"]), float(inner_box["y1"]), float(inner_box["x2"]), float(inner_box["y2"])),
            "dict_xyxy",
        )

    o_vals = [float(v) for v in outer_box]
    i_vals = [float(v) for v in inner_box]
    if len(o_vals) != 4 or len(i_vals) != 4:
        raise ValueError("outer_box and inner_box must each contain 4 numeric values.")

    # Pixel coordinates > 1.5: distinguish (x1, y1, x2, y2) vs (x, y, w, h)
    if max(abs(v) for v in o_vals + i_vals) > 1.5:
        ox0, oy0, oa, ob = o_vals
        ix0, iy0, ia, ib = i_vals
        # In pixel xyxy, inner x2 (`ia`) is near outer x2 (`oa`) and `ix0 + ia > oa` when `ix0 > ox0 + 2`
        if ia > ix0 and ib > iy0 and oa > ox0 and ob > oy0:
            if (ix0 + ia) > (oa + 1.0) or (iy0 + ib) > (ob + 1.0) or (ox0 == 0.0 and oy0 == 0.0 and (ix0 + ia) >= oa - 0.5):
                return (ox0, oy0, oa, ob), (ix0, iy0, ia, ib), "pixel_xyxy"
            # Check if (x, y, w, h) fits cleanly inside outer (x, y, w, h)
            if (ix0 >= ox0) and (iy0 >= oy0) and (ix0 + ia <= ox0 + oa + 1.0) and (iy0 + ib <= oy0 + ob + 1.0) and (ia < oa):
                return (ox0, oy0, ox0 + oa, oy0 + ob), (ix0, iy0, ix0 + ia, iy0 + ib), "pixel_xywh"
        return (ox0, oy0, oa, ob), (ix0, iy0, ia, ib), "pixel_xyxy"

    # Normalized [0..1] coordinates: default is `vision_grader` `[x, y, w, h]` unless `ix + iw` exceeds `ox + ow`
    ox, oy, ow, oh = o_vals
    ix, iy, iw, ih = i_vals
    ox2_xywh = ox + ow
    oy2_xywh = oy + oh
    ix2_xywh = ix + iw
    iy2_xywh = iy + ih
    looks_like_norm_xyxy = (
        (ix2_xywh > ox2_xywh + 1e-4)
        or (iy2_xywh > oy2_xywh + 1e-4)
        or (
            abs(ix2_xywh - ox2_xywh) < 1e-4
            and abs(iy2_xywh - oy2_xywh) < 1e-4
            and (ix - ox) > 0.012
            and (iy - oy) > 0.012
        )
    )
    if looks_like_norm_xyxy and ow > ox and oh > oy and iw > ix and ih > iy:
        return (ox, oy, ow, oh), (ix, iy, iw, ih), "norm_xyxy"
    return (ox, oy, ox + ow, oy + oh), (ix, iy, ix + iw, iy + ih), "norm_xywh"


def _format_box_from_xyxy(
    xyxy: tuple[float, float, float, float],
    fmt_tag: str,
) -> list[float] | dict[str, float]:
    x1, y1, x2, y2 = xyxy
    if fmt_tag == "dict_xywh":
        return {"x": round(x1, 4), "y": round(y1, 4), "w": round(x2 - x1, 4), "h": round(y2 - y1, 4)}
    if fmt_tag == "dict_xyxy":
        return {"x1": round(x1, 4), "y1": round(y1, 4), "x2": round(x2, 4), "y2": round(y2, 4)}
    if fmt_tag == "pixel_xyxy":
        return [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)]
    if fmt_tag == "pixel_xywh":
        return [round(x1, 2), round(y1, 2), round(x2 - x1, 2), round(y2 - y1, 2)]
    if fmt_tag == "norm_xyxy":
        return [round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4)]
    return [round(x1, 4), round(y1, 4), round(x2 - x1, 4), round(y2 - y1, 4)]


def _load_priors_store(priors_path: Path) -> dict[str, Any]:
    resolved = os.path.normcase(os.path.abspath(str(priors_path)))
    try:
        st = priors_path.stat()
        mtime_ns = int(st.st_mtime_ns)
        fsize = int(st.st_size)
    except OSError:
        mtime_ns = -1
        fsize = -1
    ck = (resolved, mtime_ns, fsize)
    with _PRIORS_LOCK:
        if ck in _MEM_PRIORS_CACHE:
            cached = _MEM_PRIORS_CACHE[ck]
            return {
                "schema_version": cached.get("schema_version", CENTERING_PRIORS_SCHEMA),
                "priors": {k: dict(v) for k, v in (cached.get("priors") or {}).items()},
            }
        data: dict[str, Any] = {"schema_version": CENTERING_PRIORS_SCHEMA, "priors": {}}
        if mtime_ns >= 0 and priors_path.is_file():
            try:
                raw = json.loads(priors_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict) and isinstance(raw.get("priors"), dict):
                    data = raw
            except Exception:
                pass
        stale = [k for k in _MEM_PRIORS_CACHE if k[0] == resolved and k != ck]
        for sk in stale:
            _MEM_PRIORS_CACHE.pop(sk, None)
        _MEM_PRIORS_CACHE[ck] = data
        return {
            "schema_version": data.get("schema_version", CENTERING_PRIORS_SCHEMA),
            "priors": {k: dict(v) for k, v in (data.get("priors") or {}).items()},
        }


def infer_frame_edge_polarity(
    card_img: np.ndarray | Image.Image,
    outer_box: Sequence[float] | dict[str, float],
    inner_box: Sequence[float] | dict[str, float],
) -> str:
    """
    Measures whether the printed border is lighter than the inner frame (`"light_to_dark"`, e.g. white border)
    or darker (`"dark_to_light"`, e.g. black border).
    """
    try:
        bgr_p = _coerce_bgr(card_img)
        gray = cv2.cvtColor(bgr_p, cv2.COLOR_BGR2GRAY).astype(np.float32)
        ih, iw = gray.shape[:2]
        o_xyxy, i_xyxy, fmt = _parse_box_representation(outer_box, inner_box)
        if fmt.startswith("norm") or (fmt.startswith("dict") and max(o_xyxy) <= 1.5):
            ox1, oy1, ox2, oy2 = int(o_xyxy[0] * iw), int(o_xyxy[1] * ih), int(o_xyxy[2] * iw), int(o_xyxy[3] * ih)
            ix1, iy1, ix2, iy2 = int(i_xyxy[0] * iw), int(i_xyxy[1] * ih), int(i_xyxy[2] * iw), int(i_xyxy[3] * ih)
        else:
            ox1, oy1, ox2, oy2 = [int(round(v)) for v in o_xyxy]
            ix1, iy1, ix2, iy2 = [int(round(v)) for v in i_xyxy]
        ox1, oy1 = max(0, ox1), max(0, oy1)
        ox2, oy2 = min(iw, ox2), min(ih, oy2)
        ix1, iy1 = max(ox1 + 2, ix1), max(oy1 + 2, iy1)
        ix2, iy2 = min(ox2 - 2, ix2), min(oy2 - 2, iy2)
        if ix2 <= ix1 + 6 or iy2 <= iy1 + 6:
            return "any"
        outer_mask = np.zeros((ih, iw), dtype=bool)
        outer_mask[oy1:oy2, ox1:ox2] = True
        outer_mask[iy1:iy2, ix1:ix2] = False
        inner_ring = np.zeros((ih, iw), dtype=bool)
        pad_x = max(2, int((ix2 - ix1) * 0.04))
        pad_y = max(2, int((iy2 - iy1) * 0.04))
        inner_ring[iy1 : iy1 + pad_y, ix1:ix2] = True
        inner_ring[iy2 - pad_y : iy2, ix1:ix2] = True
        inner_ring[iy1:iy2, ix1 : ix1 + pad_x] = True
        inner_ring[iy1:iy2, ix2 - pad_x : ix2] = True
        bdr_med = float(np.median(gray[outer_mask])) if np.any(outer_mask) else 128.0
        in_med = float(np.median(gray[inner_ring])) if np.any(inner_ring) else 128.0
        if bdr_med - in_med >= 8.0:
            return "light_to_dark"
        if in_med - bdr_med >= 8.0:
            return "dark_to_light"
    except Exception:
        pass
    return "any"


def record_manual_centering_calibration(
    set_name: str,
    design_family: str,
    orientation: str,
    holder_type: str,
    outer_box: Sequence[float] | dict[str, float],
    inner_box: Sequence[float] | dict[str, float],
    edge_polarity: Optional[str | dict[str, str]] = None,
    base_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Persists a learned centering frame prior in `<get_live_base_dir()>/Cache/System/centering_priors.json`
    per `(Set, Design_Family_Root, Orientation)`.
    """
    o_xyxy, i_xyxy, _ = _parse_box_representation(outer_box, inner_box)
    ow = max(1e-6, o_xyxy[2] - o_xyxy[0])
    oh = max(1e-6, o_xyxy[3] - o_xyxy[1])

    left_pct = float(np.clip((i_xyxy[0] - o_xyxy[0]) / ow, 0.004, 0.35))
    right_pct = float(np.clip((o_xyxy[2] - i_xyxy[2]) / ow, 0.004, 0.35))
    top_pct = float(np.clip((i_xyxy[1] - o_xyxy[1]) / oh, 0.004, 0.35))
    bottom_pct = float(np.clip((o_xyxy[3] - i_xyxy[3]) / oh, 0.004, 0.35))

    eff_ori = _normalize_orientation(orientation, outer_w=ow, outer_h=oh)
    pkey, s_key, fam_root, ori_norm = _build_prior_key(set_name, design_family, eff_ori)
    priors_path = get_centering_priors_path(base_dir, for_write=True)
    if not priors_path.parent.is_dir():
        priors_path.parent.mkdir(parents=True, exist_ok=True)

    holder_norm = str(holder_type or "auto").strip().lower() or "auto"
    pol_val: str | dict[str, str] = edge_polarity if edge_polarity is not None else "any"

    with _PRIORS_LOCK:
        store = _load_priors_store(priors_path)
        priors_map = store.setdefault("priors", {})
        entry = priors_map.get(pkey) or {
            "prior_key": pkey,
            "set_name": str(set_name or "").strip(),
            "set_key": s_key,
            "design_family_root": fam_root,
            "design_family_key": canonical_design_family_key(fam_root),
            "orientation": ori_norm,
            "samples": [],
            "holder_counts": {},
        }

        samples: list[dict[str, Any]] = list(entry.get("samples") or [])
        rl, rr, rt, rb = round(left_pct, 5), round(right_pct, 5), round(top_pct, 5), round(bottom_pct, 5)
        if (
            samples
            and priors_path.is_file()
            and samples[-1].get("left") == rl
            and samples[-1].get("right") == rr
            and samples[-1].get("top") == rt
            and samples[-1].get("bottom") == rb
            and samples[-1].get("holder_type") == holder_norm
            and samples[-1].get("edge_polarity") == pol_val
        ):
            return dict(entry)
        samples.append(
            {
                "left": rl,
                "right": rr,
                "top": rt,
                "bottom": rb,
                "holder_type": holder_norm,
                "edge_polarity": pol_val,
                "ts": datetime.now().isoformat(timespec="seconds"),
            }
        )
        samples = samples[-50:]
        entry["samples"] = samples
        entry["sample_count"] = len(samples)

        h_counts = dict(entry.get("holder_counts") or {})
        h_counts[holder_norm] = int(h_counts.get(holder_norm, 0)) + 1
        entry["holder_counts"] = h_counts

        med_l = float(np.median([float(s["left"]) for s in samples]))
        med_r = float(np.median([float(s["right"]) for s in samples]))
        med_t = float(np.median([float(s["top"]) for s in samples]))
        med_b = float(np.median([float(s["bottom"]) for s in samples]))

        nom_lr = 0.5 * (med_l + med_r)
        nom_tb = 0.5 * (med_t + med_b)

        # Use symmetric nominal border % when L/R or T/B is a standard symmetric frame (within 3.5% centering shift),
        # while preserving genuinely asymmetric top/bottom header designs (> 3.5% systematic difference).
        eff_l = nom_lr if abs(med_l - med_r) <= 0.035 else med_l
        eff_r = nom_lr if abs(med_l - med_r) <= 0.035 else med_r
        eff_t = nom_tb if abs(med_t - med_b) <= 0.035 else med_t
        eff_b = nom_tb if abs(med_t - med_b) <= 0.035 else med_b

        entry["raw_median_insets_pct"] = {
            "left": round(med_l, 5),
            "right": round(med_r, 5),
            "top": round(med_t, 5),
            "bottom": round(med_b, 5),
        }
        entry["nominal_insets_pct"] = {
            "left": round(eff_l, 5),
            "right": round(eff_r, 5),
            "top": round(eff_t, 5),
            "bottom": round(eff_b, 5),
        }
        entry["inner_insets_norm"] = [
            round(eff_l, 5),
            round(eff_r, 5),
            round(eff_t, 5),
            round(eff_b, 5),
        ]
        if pol_val != "any" or "edge_polarity" not in entry:
            entry["edge_polarity"] = pol_val
        entry["updated_at"] = datetime.now().isoformat(timespec="seconds")
        entry["active"] = True

        priors_map[pkey] = entry
        store["updated_at"] = entry["updated_at"]
        payload_bytes = json.dumps(store, separators=(",", ":"), sort_keys=True).encode("utf-8")
        _fast_write_priors_bytes(priors_path, payload_bytes)

        # Refresh RAM cache immediately with new (mtime_ns, size)
        resolved = os.path.normcase(os.path.abspath(str(priors_path)))
        try:
            st_after = priors_path.stat()
            ck_new = (resolved, int(st_after.st_mtime_ns), int(st_after.st_size))
        except OSError:
            ck_new = None
        with _PRIORS_LOCK:
            for k_del in [k for k in _MEM_PRIORS_CACHE if k[0] == resolved]:
                _MEM_PRIORS_CACHE.pop(k_del, None)
            if ck_new is not None:
                _MEM_PRIORS_CACHE[ck_new] = store

        return dict(entry)


def get_calibrated_centering_prior(
    set_name: str,
    design_family: str,
    orientation: str,
    base_dir: Optional[Path | str] = None,
) -> Optional[dict[str, Any]]:
    """
    Looks up a calibrated centering prior for `(Set, Design_Family_Root, Orientation)` from
    `<base_dir or get_live_base_dir()>/Cache/System/centering_priors.json`.
    """
    if not str(set_name or "").strip():
        return None
    priors_path = get_centering_priors_path(base_dir)
    if not priors_path.exists():
        return None
    store = _load_priors_store(priors_path)
    priors_map = store.get("priors")
    if not isinstance(priors_map, dict):
        return None
    pkey, _, _, _ = _build_prior_key(set_name, design_family, orientation)
    hit = priors_map.get(pkey)
    if isinstance(hit, dict) and int(hit.get("sample_count", 0)) >= 1:
        out = dict(hit)
        out.pop("samples", None)
        return out
    return None


def constrain_inner_box_with_prior(
    outer_box: Sequence[float] | dict[str, float],
    detected_inner_box: Sequence[float] | dict[str, float],
    prior: Optional[dict[str, Any]],
    tolerance_pct: float = 0.025,
) -> list[float] | dict[str, float]:
    """
    Constrains `detected_inner_box` to `±tolerance_pct` (`±2.5%` default) around the calibrated
    nominal frame insets in `prior`, rejecting jersey stripes and interior text boxes while
    preserving genuine centering offsets inside the `±2.5%` window!
    """
    if not isinstance(prior, dict):
        if isinstance(detected_inner_box, dict):
            return dict(detected_inner_box)
        return [float(v) for v in detected_inner_box]

    nom = prior.get("nominal_insets_pct")
    if isinstance(nom, dict):
        p_l = float(nom.get("left", 0.045))
        p_r = float(nom.get("right", 0.045))
        p_t = float(nom.get("top", 0.045))
        p_b = float(nom.get("bottom", 0.045))
    elif isinstance(prior.get("inner_insets_norm"), (list, tuple)) and len(prior["inner_insets_norm"]) == 4:
        p_l, p_r, p_t, p_b = [float(v) for v in prior["inner_insets_norm"]]
    else:
        if isinstance(detected_inner_box, dict):
            return dict(detected_inner_box)
        return [float(v) for v in detected_inner_box]

    o_xyxy, i_xyxy, fmt = _parse_box_representation(outer_box, detected_inner_box)
    ow = max(1e-6, o_xyxy[2] - o_xyxy[0])
    oh = max(1e-6, o_xyxy[3] - o_xyxy[1])
    tol = max(0.005, float(tolerance_pct))

    det_l = (i_xyxy[0] - o_xyxy[0]) / ow
    det_r = (o_xyxy[2] - i_xyxy[2]) / ow
    det_t = (i_xyxy[1] - o_xyxy[1]) / oh
    det_b = (o_xyxy[3] - i_xyxy[3]) / oh

    def _constrain_pair(d1: float, d2: float, p1: float, p2: float) -> tuple[float, float]:
        lo1, hi1 = max(0.004, p1 - tol), min(0.35, p1 + tol)
        lo2, hi2 = max(0.004, p2 - tol), min(0.35, p2 + tol)
        ok1 = lo1 <= d1 <= hi1
        ok2 = lo2 <= d2 <= hi2
        # Wild decoy jump (e.g., jersey stripe at 18% vs 5% border): infer from valid opposite side or nominal prior!
        decoy1 = abs(d1 - p1) > (2.0 * tol)
        decoy2 = abs(d2 - p2) > (2.0 * tol)
        total_nom = p1 + p2

        if ok1 and ok2:
            return d1, d2
        if decoy1 and ok2:
            inferred_1 = float(np.clip(total_nom - d2, lo1, hi1))
            return inferred_1, d2
        if decoy2 and ok1:
            inferred_2 = float(np.clip(total_nom - d1, lo2, hi2))
            return d1, inferred_2
        if decoy1 and decoy2:
            return p1, p2
        return float(np.clip(d1, lo1, hi1)), float(np.clip(d2, lo2, hi2))

    c_l, c_r = _constrain_pair(det_l, det_r, p_l, p_r)
    c_t, c_b = _constrain_pair(det_t, det_b, p_t, p_b)

    nx1 = o_xyxy[0] + c_l * ow
    nx2 = max(nx1 + 0.05 * ow, o_xyxy[2] - c_r * ow)
    ny1 = o_xyxy[1] + c_t * oh
    ny2 = max(ny1 + 0.05 * oh, o_xyxy[3] - c_b * oh)
    return _format_box_from_xyxy((nx1, ny1, nx2, ny2), fmt)


def snap_inner_insets_with_prior_on_crop(
    card_crop_rgb: np.ndarray,
    prior: dict[str, Any],
    tolerance_pct: float = 0.025,
) -> tuple[int, int, int, int]:
    """
    Snaps `(l_idx, r_idx, t_idx, b_idx)` pixel insets on `card_crop_rgb` strictly inside
    `[prior_inset - tolerance_pct, prior_inset + tolerance_pct]` (`±2.5%`), honoring
    learned `edge_polarity` (`"light_to_dark"` vs `"dark_to_light"`) so jersey stripes
    deep inside the photo are completely ignored while true frame lines snap to sub-pixel peaks!
    """
    ch, cw = card_crop_rgb.shape[:2]
    gray = cv2.cvtColor(card_crop_rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)

    nom = prior.get("nominal_insets_pct") or {}
    p_l = float(nom.get("left", 0.045))
    p_r = float(nom.get("right", 0.045))
    p_t = float(nom.get("top", 0.045))
    p_b = float(nom.get("bottom", 0.045))
    polarity = str(prior.get("edge_polarity") or "any").lower()
    tol = max(0.005, float(tolerance_pct))

    my1, my2 = int(ch * 0.20), int(ch * 0.80)
    mx1, mx2 = int(cw * 0.20), int(cw * 0.80)

    # Signed Sobel derivatives going inward from each edge
    gx_signed = cv2.Sobel(gray[my1:my2, :], cv2.CV_32F, 1, 0, ksize=3)  # + when going dark->light left-to-right
    gy_signed = cv2.Sobel(gray[:, mx1:mx2], cv2.CV_32F, 0, 1, ksize=3)  # + when going dark->light top-to-bottom

    def _profile_inward(deriv_inward: np.ndarray, axis: int) -> np.ndarray:
        # `deriv_inward` is signed derivative moving from outer border -> inner frame
        if polarity == "light_to_dark":
            resp = np.maximum(0.0, -deriv_inward)
        elif polarity == "dark_to_light":
            resp = np.maximum(0.0, deriv_inward)
        else:
            resp = np.abs(deriv_inward)
        cont = (resp > 10.0).mean(axis=axis)
        return resp.mean(axis=axis) * (0.5 + cont)

    prof_l = _profile_inward(gx_signed, axis=0)
    prof_r = _profile_inward(-gx_signed[:, ::-1], axis=0)
    prof_t = _profile_inward(gy_signed, axis=1)
    prof_b = _profile_inward(-gy_signed[::-1, :], axis=1)

    def _pick_peak(prof: np.ndarray, dim: int, p_frac: float) -> int:
        lo = max(2, int(round((p_frac - tol) * dim)))
        hi = min(max(lo + 1, int(dim * 0.35)), int(round((p_frac + tol) * dim)))
        if hi > lo and hi <= len(prof):
            seg = prof[lo : hi + 1]
            if seg.size > 0 and float(np.max(seg)) >= 5.0:
                return lo + int(np.argmax(seg))
        return max(2, int(round(p_frac * dim)))

    return (
        _pick_peak(prof_l, cw, p_l),
        _pick_peak(prof_r, cw, p_r),
        _pick_peak(prof_t, ch, p_t),
        _pick_peak(prof_b, ch, p_b),
    )


def _centering_subgrade(lr_l: int, lr_r: int, tb_t: int, tb_b: int) -> float:
    worst = max(int(lr_l), int(lr_r), int(tb_t), int(tb_b))
    if worst <= 53:
        return 10.0
    if worst <= 55:
        return 9.5
    if worst <= 60:
        return 9.0
    if worst <= 65:
        return 8.5
    if worst <= 70:
        return 8.0
    if worst <= 75:
        return 7.0
    if worst <= 80:
        return 6.0
    if worst <= 85:
        return 5.0
    return 4.0


def _coerce_bgr(img: np.ndarray | Image.Image) -> np.ndarray:
    if isinstance(img, Image.Image):
        return cv2.cvtColor(np.asarray(img.convert("RGB"), dtype=np.uint8), cv2.COLOR_RGB2BGR)
    arr = np.asarray(img)
    if arr.size == 0:
        return np.zeros((1, 1, 3), dtype=np.uint8)
    if arr.dtype == np.uint8:
        arr_u8 = arr
    elif arr.dtype == np.uint16:
        arr_u8 = (arr >> 8).astype(np.uint8)
    else:
        arr_f = np.nan_to_num(arr.astype(np.float32), nan=0.0, posinf=255.0, neginf=0.0)
        f_max = float(arr_f.max()) if arr_f.size > 0 else 0.0
        if 0.0 < f_max <= 1.001 and np.issubdtype(arr.dtype, np.floating):
            arr_f = arr_f * 255.0
        elif f_max > 255.5 and np.issubdtype(arr.dtype, np.integer):
            arr_f = arr_f / 257.0
        arr_u8 = np.clip(np.round(arr_f), 0.0, 255.0).astype(np.uint8)
    if arr_u8.ndim == 2:
        return cv2.cvtColor(arr_u8, cv2.COLOR_GRAY2BGR)
    if arr_u8.ndim == 3:
        ch = arr_u8.shape[2]
        if ch in (1, 2):
            return cv2.cvtColor(arr_u8[:, :, 0], cv2.COLOR_GRAY2BGR)
        if ch == 4:
            return cv2.cvtColor(arr_u8, cv2.COLOR_BGRA2BGR)
        if ch >= 3:
            return np.ascontiguousarray(arr_u8[:, :, :3], dtype=np.uint8)
    return np.zeros((1, 1, 3), dtype=np.uint8)


def _measure_back_cut_centering_bgr(back_bgr: np.ndarray) -> dict[str, int]:
    """Measures printed border/margin cut registration directly on a Back `_B` card crop."""
    bh, bw = back_bgr.shape[:2]
    gray = cv2.cvtColor(back_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    my1, my2 = int(bh * 0.18), int(bh * 0.82)
    mx1, mx2 = int(bw * 0.18), int(bw * 0.82)

    gx = np.abs(cv2.Sobel(gray[my1:my2, :], cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(gray[:, mx1:mx2], cv2.CV_32F, 0, 1, ksize=3))
    px = gx.mean(axis=0) * (0.5 + (gx > 10.0).mean(axis=0))
    py = gy.mean(axis=1) * (0.5 + (gy > 10.0).mean(axis=1))

    min_x, max_x = max(3, int(bw * 0.015)), max(8, int(bw * 0.14))
    min_y, max_y = max(3, int(bh * 0.015)), max(8, int(bh * 0.14))

    def _edge_d(prof: np.ndarray, lo: int, hi: int, d_def: int) -> int:
        seg = prof[lo:hi]
        if seg.size <= 2 or float(np.max(seg)) < 6.5:
            return d_def
        pk = float(np.max(seg))
        thr = max(8.0, pk * 0.38)
        for i in range(len(seg)):
            if seg[i] >= thr:
                return lo + i + int(np.argmax(seg[i : min(len(seg), i + 5)]))
        return lo + int(np.argmax(seg))

    dl = _edge_d(px, min_x, max_x, int(bw * 0.05))
    dr = _edge_d(px[::-1], min_x, max_x, int(bw * 0.05))
    dt = _edge_d(py, min_y, max_y, int(bh * 0.05))
    db = _edge_d(py[::-1], min_y, max_y, int(bh * 0.05))

    lr_l = int(np.clip(round(100.0 * dl / max(1.0, float(dl + dr))), 15, 85))
    tb_t = int(np.clip(round(100.0 * dt / max(1.0, float(dt + db))), 15, 85))
    return {"lr_left": lr_l, "lr_right": 100 - lr_l, "tb_top": tb_t, "tb_bottom": 100 - tb_t}


def compute_borderless_dual_anchor_centering(
    front_bgr: np.ndarray | Image.Image,
    back_bgr: Optional[np.ndarray | Image.Image],
    base_ref_front_bgr: Optional[np.ndarray | Image.Image] = None,
    back_centering_result: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Computes Dual-Anchor centering for borderless fronts (`Stadium Club`, `Topps Finest`, `Chrome Cosmic`):
      1. Front top-logo (`3%..26%`) & bottom-nameplate (`72%..96%`) phase-correlation anchor shift
         relative to canonical Set Library `[Base]` `_F` reference (`base_ref_front_bgr`), or intrinsic
         high-contrast graphic margin balance when no reference is available.
      2. Back `_B` printed border / margin cut registration (`back_centering_result` or `back_bgr`).
    Returns centering metrics and `note = "Centering: Anchor+Back (Borderless)"`.
    """
    f_bgr = _coerce_bgr(front_bgr)
    fh, fw = f_bgr.shape[:2]
    reg_w, reg_h = (500, 360) if fw > fh else (360, 500)
    f_rs = cv2.resize(f_bgr, (reg_w, reg_h), interpolation=cv2.INTER_AREA)

    def _grad_mag(im: np.ndarray) -> np.ndarray:
        g = cv2.cvtColor(im, cv2.COLOR_BGR2GRAY).astype(np.float32)
        gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
        return cv2.magnitude(gx, gy)

    used_base_ref = False
    anchor_dx_pct = 0.0
    anchor_dy_pct = 0.0
    anchor_conf = 0.0

    if base_ref_front_bgr is not None:
        r_bgr = _coerce_bgr(base_ref_front_bgr)
        r_rs = cv2.resize(r_bgr, (reg_w, reg_h), interpolation=cv2.INTER_AREA)
        f_gm = _grad_mag(f_rs)
        r_gm = _grad_mag(r_rs)

        # Band 1: Top logo band (y = 3%..26%, x = 6%..94%)
        # Band 2: Bottom nameplate band (y = 72%..96%, x = 6%..94%)
        x0, x1 = int(reg_w * 0.06), int(reg_w * 0.94)
        ty0, ty1 = int(reg_h * 0.03), int(reg_h * 0.26)
        by0, by1 = int(reg_h * 0.72), int(reg_h * 0.96)

        hann_t = cv2.createHanningWindow((x1 - x0, ty1 - ty0), cv2.CV_32F)
        hann_b = cv2.createHanningWindow((x1 - x0, by1 - by0), cv2.CV_32F)
        # phaseCorrelate(src1=ref, src2=scan) returns (dx, dy) such that scan is shifted by (+dx, +dy) vs ref!
        (dx_t, dy_t), resp_t = cv2.phaseCorrelate(r_gm[ty0:ty1, x0:x1], f_gm[ty0:ty1, x0:x1], hann_t)
        (dx_b, dy_b), resp_b = cv2.phaseCorrelate(r_gm[by0:by1, x0:x1], f_gm[by0:by1, x0:x1], hann_b)

        w_t = max(0.0, float(resp_t))
        w_b = max(0.0, float(resp_b))
        if (w_t + w_b) >= 0.05:
            dx_px = (w_t * float(dx_t) + w_b * float(dx_b)) / (w_t + w_b)
            dy_px = (w_t * float(dy_t) + w_b * float(dy_b)) / (w_t + w_b)
            dx_p = dx_px / float(reg_w)
            dy_p = dy_px / float(reg_h)
            if abs(dx_p) <= 0.12 and abs(dy_p) <= 0.12:
                anchor_dx_pct = dx_p
                anchor_dy_pct = dy_p
                anchor_conf = round(0.5 * (w_t + w_b), 4)
                used_base_ref = True

    # Convert anchor shift `(anchor_dx_pct, anchor_dy_pct)` relative to nominal 10% total border (`5%` per side):
    # Positive `dx` (graphic shifted right) -> wider left virtual margin -> `lr_left > 50`!
    NOMINAL_TOTAL_MARGIN = 0.10
    if used_base_ref:
        front_lr_left = float(np.clip(50.0 + (anchor_dx_pct / NOMINAL_TOTAL_MARGIN) * 50.0, 15.0, 85.0))
        front_tb_top = float(np.clip(50.0 + (anchor_dy_pct / NOMINAL_TOTAL_MARGIN) * 50.0, 15.0, 85.0))
    else:
        # Intrinsic fallback: high-gradient centroid balance on top-logo & bottom-nameplate bands
        f_gm = _grad_mag(f_rs)
        thr_g = float(np.percentile(f_gm, 90))
        ys_hi, xs_hi = np.where(f_gm >= max(12.0, thr_g))
        if xs_hi.size >= 20:
            l_gap = float(np.percentile(xs_hi, 5)) / float(reg_w)
            r_gap = 1.0 - (float(np.percentile(xs_hi, 95)) / float(reg_w))
            t_gap = float(np.percentile(ys_hi, 5)) / float(reg_h)
            b_gap = 1.0 - (float(np.percentile(ys_hi, 95)) / float(reg_h))
            front_lr_left = float(np.clip(100.0 * l_gap / max(0.02, l_gap + r_gap), 25.0, 75.0))
            front_tb_top = float(np.clip(100.0 * t_gap / max(0.02, t_gap + b_gap), 25.0, 75.0))
        else:
            front_lr_left = 50.0
            front_tb_top = 50.0

    # Back `_B` printed border / margin cut registration
    used_back_cut = False
    back_lr_for_front = 50.0
    back_tb_for_front = 50.0
    if isinstance(back_centering_result, dict) and "lr_left" in back_centering_result and "tb_top" in back_centering_result:
        b_lr_l = float(back_centering_result["lr_left"])
        b_tb_t = float(back_centering_result["tb_top"])
        # Note: duplex sheet registration reflects L/R horizontally (`front_left ~ back_right = 100 - back_left`),
        # UNLESS `back_centering_result` is already aligned or near 50/50. Blend symmetrically with front anchor:
        back_lr_for_front = 100.0 - b_lr_l if not used_base_ref else (
            (100.0 - b_lr_l) if abs((100.0 - b_lr_l) - front_lr_left) <= abs(b_lr_l - front_lr_left) else b_lr_l
        )
        back_tb_for_front = b_tb_t
        used_back_cut = True
    elif back_bgr is not None:
        b_cut = _measure_back_cut_centering_bgr(_coerce_bgr(back_bgr))
        b_lr_l = float(b_cut["lr_left"])
        b_tb_t = float(b_cut["tb_top"])
        back_lr_for_front = 100.0 - b_lr_l if not used_base_ref else (
            (100.0 - b_lr_l) if abs((100.0 - b_lr_l) - front_lr_left) <= abs(b_lr_l - front_lr_left) else b_lr_l
        )
        back_tb_for_front = b_tb_t
        used_back_cut = True

    if used_base_ref and used_back_cut:
        final_lr_l = int(np.clip(round(0.70 * front_lr_left + 0.30 * back_lr_for_front), 15, 85))
        final_tb_t = int(np.clip(round(0.70 * front_tb_top + 0.30 * back_tb_for_front), 15, 85))
    elif used_base_ref:
        final_lr_l = int(np.clip(round(front_lr_left), 15, 85))
        final_tb_t = int(np.clip(round(front_tb_top), 15, 85))
    elif used_back_cut:
        final_lr_l = int(np.clip(round(0.75 * back_lr_for_front + 0.25 * front_lr_left), 15, 85))
        final_tb_t = int(np.clip(round(0.75 * back_tb_for_front + 0.25 * front_tb_top), 15, 85))
    else:
        final_lr_l = int(np.clip(round(front_lr_left), 15, 85))
        final_tb_t = int(np.clip(round(front_tb_top), 15, 85))

    final_lr_r = 100 - final_lr_l
    final_tb_b = 100 - final_tb_t
    sub_cent = _centering_subgrade(final_lr_l, final_lr_r, final_tb_t, final_tb_b)

    # Synthesize virtual inner insets (total nominal 9% margin split by `final_lr_l / final_lr_r` and `final_tb_t / final_tb_b`)
    virt_l = 0.09 * (final_lr_l / 100.0)
    virt_r = 0.09 * (final_lr_r / 100.0)
    virt_t = 0.09 * (final_tb_t / 100.0)
    virt_b = 0.09 * (final_tb_b / 100.0)

    return {
        "lr_left": final_lr_l,
        "lr_right": final_lr_r,
        "tb_top": final_tb_t,
        "tb_bottom": final_tb_b,
        "lr": f"{final_lr_l}/{final_lr_r}",
        "tb": f"{final_tb_t}/{final_tb_b}",
        "sub_centering": sub_cent,
        "inner_insets_pct": {
            "left": round(virt_l, 4),
            "right": round(virt_r, 4),
            "top": round(virt_t, 4),
            "bottom": round(virt_b, 4),
        },
        "anchor_dx_pct": round(anchor_dx_pct, 4),
        "anchor_dy_pct": round(anchor_dy_pct, 4),
        "anchor_confidence": anchor_conf,
        "used_base_ref": used_base_ref,
        "used_back_cut": used_back_cut,
        "borderless_dual_anchor": True,
        "note": BORDERLESS_CENTERING_NOTE,
    }
