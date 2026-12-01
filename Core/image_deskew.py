"""High-quality lossless/near-lossless micro-rotation helper for card scans.

Provides:
  - `micro_rotate_card_image(img, angle_deg, recrop=True)` for positive-CW rotation
    matching CSS `transform: rotate(+deg)` with perimeter-sampled background fill
    (zero black corner triangles) and non-clipping recrop.
  - `save_card_image_atomic(img, target_path, jpeg_quality=96)` preserving lossless
    `.png` and high-quality `.jpg` (`quality=96, subsampling=0`) via `atomic_write_bytes`.
  - `apply_grading_micro_rotation(...)` for `POST /api/grading/micro-rotate-image`
    supporting both batch and inventory cards.
"""

from __future__ import annotations

import json
import math
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np
from PIL import Image

import Core.config as _cfg

MAX_MICRO_ROTATE_DEG = 15.0


def _sample_perimeter_background_rgb(arr: np.ndarray) -> tuple[tuple[int, int, int], float]:
    """Robustly estimates scanner-bed background RGB and dispersion from outer border strips."""
    if arr is None or arr.ndim != 3 or arr.shape[2] < 3:
        return (240, 240, 240), 0.0
    h, w = int(arr.shape[0]), int(arr.shape[1])
    if h < 4 or w < 4:
        med = np.median(arr.reshape(-1, 3), axis=0)
        return (int(round(med[0])), int(round(med[1])), int(round(med[2]))), 0.0

    t = max(2, min(16, int(round(min(h, w) * 0.015))))
    t = min(t, max(1, min(h, w) // 4))

    strips = [
        arr[:t, :, :3].reshape(-1, 3),
        arr[h - t :, :, :3].reshape(-1, 3),
    ]
    if h > 2 * t:
        strips.append(arr[t : h - t, :t, :3].reshape(-1, 3))
        strips.append(arr[t : h - t, w - t :, :3].reshape(-1, 3))

    border_px = np.concatenate(strips, axis=0)
    if border_px.size == 0:
        return (240, 240, 240), 0.0

    med = np.median(border_px, axis=0)
    bg_rgb = (
        int(np.clip(round(float(med[0])), 0, 255)),
        int(np.clip(round(float(med[1])), 0, 255)),
        int(np.clip(round(float(med[2])), 0, 255)),
    )
    diffs = np.max(np.abs(border_px.astype(np.float32) - med.astype(np.float32)), axis=1)
    mad = float(np.median(diffs)) if diffs.size > 0 else 0.0
    return bg_rgb, mad


def _detect_foreground_bbox(
    expanded: np.ndarray,
    bg_rgb: tuple[int, int, int],
    bg_mad: float,
) -> Optional[tuple[int, int, int, int]]:
    """Finds the axis-aligned bounding box of non-background pixels inside `expanded`."""
    bg_vec = np.array(bg_rgb, dtype=np.int16).reshape(1, 1, 3)
    diff = np.max(np.abs(expanded.astype(np.int16) - bg_vec), axis=2)
    thresh = max(12.0, min(32.0, bg_mad * 3.5 + 10.0))
    mask = (diff > thresh).astype(np.uint8) * 255

    kernel = np.ones((3, 3), dtype=np.uint8)
    clean_mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)

    ys, xs = np.nonzero(clean_mask)
    if xs.size < 64:
        return None
    return (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)


def micro_rotate_card_image(
    img: Image.Image,
    angle_deg: float,
    recrop: bool = True,
) -> tuple[Image.Image, dict]:
    """Micro-rotates a card image by `angle_deg` in `[-15.0, +15.0]`.

    Convention:
      - Positive `angle_deg` rotates **clockwise**, matching CSS `transform: rotate(+deg)`
        so on-screen preview and saved disk output match 1:1.
      - Samples outer border strips to fill newly exposed corner triangles cleanly
        (zero black triangles).
      - Expands the working canvas during rotation so corners near the image edge are
        never clipped, then recrops cleanly back to a tight-with-margin frame when
        `recrop=True`.
    """
    req_deg = float(angle_deg)
    if not math.isfinite(req_deg):
        raise ValueError(f"angle_deg must be a finite number, got {angle_deg!r}")
    applied_deg = round(float(np.clip(req_deg, -MAX_MICRO_ROTATE_DEG, MAX_MICRO_ROTATE_DEG)), 4)

    rgb_img = img.convert("RGB") if img.mode != "RGB" else img.copy()
    w, h = rgb_img.size
    arr = np.asarray(rgb_img, dtype=np.uint8)
    bg_rgb, bg_mad = _sample_perimeter_background_rgb(arr)

    if abs(applied_deg) < 1e-4:
        return rgb_img, {
            "requested_angle_deg": req_deg,
            "applied_angle_deg": 0.0,
            "rotated": False,
            "recropped": bool(recrop),
            "bg_rgb": list(bg_rgb),
            "orig_size": [int(w), int(h)],
            "expanded_size": [int(w), int(h)],
            "output_size": [int(w), int(h)],
            "crop_box": [0, 0, int(w), int(h)],
        }

    rad = math.radians(abs(applied_deg))
    cos_a = abs(math.cos(rad))
    sin_a = abs(math.sin(rad))
    exp_w = max(w, int(math.ceil(w * cos_a + h * sin_a)))
    exp_h = max(h, int(math.ceil(h * cos_a + w * sin_a)))

    # OpenCV getRotationMatrix2D uses positive angles for CCW; negate for CW (CSS parity).
    mat = cv2.getRotationMatrix2D((w * 0.5, h * 0.5), -applied_deg, 1.0)
    mat[0, 2] += (exp_w - w) * 0.5
    mat[1, 2] += (exp_h - h) * 0.5

    expanded = cv2.warpAffine(
        arr,
        mat,
        (exp_w, exp_h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(float(bg_rgb[0]), float(bg_rgb[1]), float(bg_rgb[2])),
    )

    if not recrop:
        out_img = Image.fromarray(expanded, mode="RGB")
        return out_img, {
            "requested_angle_deg": req_deg,
            "applied_angle_deg": applied_deg,
            "rotated": True,
            "recropped": False,
            "bg_rgb": list(bg_rgb),
            "orig_size": [int(w), int(h)],
            "expanded_size": [int(exp_w), int(exp_h)],
            "output_size": [int(exp_w), int(exp_h)],
            "crop_box": [0, 0, int(exp_w), int(exp_h)],
        }

    # Start with exact original framing centered in the expanded canvas (1:1 with CSS center origin).
    cx1 = max(0, int(round((exp_w - w) * 0.5)))
    cy1 = max(0, int(round((exp_h - h) * 0.5)))
    cx2 = min(exp_w, cx1 + w)
    cy2 = min(exp_h, cy1 + h)

    fg_bbox = _detect_foreground_bbox(expanded, bg_rgb, bg_mad)
    if fg_bbox is not None:
        fx1, fy1, fx2, fy2 = fg_bbox
        fw = fx2 - fx1
        fh = fy2 - fy1
        if fw >= int(w * 0.35) and fh >= int(h * 0.35):
            pad_x = max(6, int(round(fw * 0.025)))
            pad_y = max(6, int(round(fh * 0.025)))
            req_x1 = max(0, fx1 - pad_x)
            req_y1 = max(0, fy1 - pad_y)
            req_x2 = min(exp_w, fx2 + pad_x)
            req_y2 = min(exp_h, fy2 + pad_y)
            req_w = req_x2 - req_x1
            req_h = req_y2 - req_y1

            # Expand/shift only if the card + margin would clip against the centered (W, H) frame.
            if req_x1 < cx1 or req_x2 > cx2 or req_y1 < cy1 or req_y2 > cy2:
                scale = max(1.0, req_w / float(max(1, w)), req_h / float(max(1, h)))
                target_w = min(exp_w, max(req_w, int(math.ceil(w * scale))))
                target_h = min(exp_h, max(req_h, int(math.ceil(h * scale))))
                fg_cx = 0.5 * (req_x1 + req_x2)
                fg_cy = 0.5 * (req_y1 + req_y2)
                nx1 = max(0, min(exp_w - target_w, int(round(fg_cx - target_w * 0.5))))
                ny1 = max(0, min(exp_h - target_h, int(round(fg_cy - target_h * 0.5))))
                nx2 = nx1 + target_w
                ny2 = ny1 + target_h
                # Guarantee full containment of req box
                cx1 = min(nx1, req_x1)
                cy1 = min(ny1, req_y1)
                cx2 = max(nx2, req_x2)
                cy2 = max(ny2, req_y2)

    cropped = np.ascontiguousarray(expanded[cy1:cy2, cx1:cx2])
    out_img = Image.fromarray(cropped, mode="RGB")
    return out_img, {
        "requested_angle_deg": req_deg,
        "applied_angle_deg": applied_deg,
        "rotated": True,
        "recropped": True,
        "bg_rgb": list(bg_rgb),
        "orig_size": [int(w), int(h)],
        "expanded_size": [int(exp_w), int(exp_h)],
        "output_size": [int(out_img.width), int(out_img.height)],
        "crop_box": [int(cx1), int(cy1), int(cx2), int(cy2)],
    }


def save_card_image_atomic(
    img: Image.Image,
    target_path: Path | str,
    jpeg_quality: int = 96,
) -> dict:
    """Atomically saves a card image preserving lossless PNG or high-quality JPEG (`subsampling=0`)."""
    p_obj = Path(target_path)
    is_png = p_obj.suffix.lower() == ".png"

    def _write(tmp_p: Path) -> None:
        if is_png:
            img.save(tmp_p, format="PNG")
        else:
            img.convert("RGB").save(
                tmp_p,
                format="JPEG",
                quality=int(jpeg_quality),
                subsampling=0,
            )

    _cfg.atomic_write_bytes(p_obj, _write)
    return {
        "path": str(p_obj),
        "format": "PNG" if is_png else "JPEG",
        "width": int(img.width),
        "height": int(img.height),
    }


def _clean_norm_rect(raw_r: Any) -> Optional[list[float]]:
    if not (isinstance(raw_r, (list, tuple)) and len(raw_r) == 4):
        return None
    try:
        rx, ry, rw, rh = [float(v) for v in raw_r]
    except Exception:
        return None
    if not all(math.isfinite(v) for v in (rx, ry, rw, rh)):
        return None
    rx = float(np.clip(rx, 0.0, 0.95))
    ry = float(np.clip(ry, 0.0, 0.95))
    rw = float(np.clip(rw, 0.05, 1.0 - rx))
    rh = float(np.clip(rh, 0.05, 1.0 - ry))
    return [round(rx, 4), round(ry, 4), round(rw, 4), round(rh, 4)]


def apply_grading_micro_rotation(
    target_type: str,
    sku: str,
    batch_name: str = "",
    side: str = "Front",
    angle_deg: float = 0.0,
    outer_card_rect: Any = None,
    inner_design_rect: Any = None,
    recrop: bool = True,
) -> dict:
    """Physically micro-rotates a card side image on disk, resets `skew_deg` to `0.0`,
    updates `manual_geometry` & `batch_geometry_manifest.json`, and re-evaluates grading.
    """
    from Core.database import save_inventory_df
    import Core.vision_grader as vg

    try:
        angle_val = float(angle_deg)
    except Exception:
        return {"success": False, "error": f"Invalid angle_deg: {angle_deg!r}"}
    if not math.isfinite(angle_val):
        return {"success": False, "error": f"Invalid non-finite angle_deg: {angle_deg!r}"}

    side_raw = str(side or "Front").strip().lower()
    side_key = "back" if side_raw == "back" else "front"
    side_label = "Back" if side_key == "back" else "Front"

    resolved = vg.resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return resolved

    df = resolved["df"]
    r_idx = resolved["r_idx"]
    row_d = resolved["row"]
    is_inv = resolved["target_type"] == "inventory"
    f_p: Optional[Path] = resolved["front_path"]
    b_p: Optional[Path] = resolved["back_path"]
    target_img_path = b_p if side_key == "back" else f_p

    if target_img_path is None or not target_img_path.exists():
        return {
            "success": False,
            "error": f"{side_label} image file not found for SKU {resolved['sku']}.",
        }

    eff_f_p = f_p or b_p
    eff_b_p = b_p or f_p
    diag_path = vg.get_grading_diagnostics_path(
        sku=resolved["sku"],
        target_type=resolved["target_type"],
        batch_name=resolved["batch_name"],
        front_file=str(row_d.get("Front_File") or (eff_f_p.name if eff_f_p else "")),
    )
    existing_diag = vg.load_grading_diagnostics(diag_path)

    existing_psa_subs = ((existing_diag or {}).get("grades") or {}).get("psa", {}).get("subgrades") or {}
    grades_before = {
        "Est_PSA": str(row_d.get("Est_PSA") or ((existing_diag or {}).get("grades") or {}).get("psa", {}).get("overall", "")),
        "Est_BGS": str(row_d.get("Est_BGS") or ((existing_diag or {}).get("grades") or {}).get("bgs", {}).get("overall", "")),
        "Sub_Centering": str(row_d.get("Sub_Centering") or existing_psa_subs.get("centering", "")),
        "Sub_Corners": str(row_d.get("Sub_Corners") or existing_psa_subs.get("corners", "")),
        "Sub_Edges": str(row_d.get("Sub_Edges") or existing_psa_subs.get("edges", "")),
        "Sub_Surface": str(row_d.get("Sub_Surface") or existing_psa_subs.get("surface", "")),
    }

    # 1. Perform high-quality micro-rotation and persist atomically
    with Image.open(target_img_path) as src_im:
        rotated_img, rot_meta = micro_rotate_card_image(src_im, angle_val, recrop=bool(recrop))
    save_card_image_atomic(rotated_img, target_img_path, jpeg_quality=96)
    image_cache_bust = int(time.time() * 1000)

    # 2. Update overrides.manual_geometry (always setting skew_deg=0.0 since image is now level)
    ov = vg._default_grading_overrides()
    if isinstance(existing_diag, dict) and isinstance(existing_diag.get("overrides"), dict):
        ov.update(existing_diag["overrides"])
    man_geom = dict(ov.get("manual_geometry") or {})
    side_geom = dict(man_geom.get(side_key) or {})
    side_geom["skew_deg"] = 0.0

    outer_r = _clean_norm_rect(outer_card_rect)
    inner_r = _clean_norm_rect(inner_design_rect)
    applied_abs = abs(float(rot_meta.get("applied_angle_deg") or 0.0))

    if outer_r is not None:
        side_geom["outer_card_rect"] = outer_r
        side_geom.pop("corners", None)
    elif applied_abs >= 0.05:
        side_geom.pop("outer_card_rect", None)
        side_geom.pop("corners", None)

    if inner_r is not None:
        side_geom["inner_frame_rect"] = inner_r
    elif applied_abs >= 0.05 and outer_r is None:
        side_geom.pop("inner_frame_rect", None)

    man_geom[side_key] = side_geom
    ov["manual_geometry"] = man_geom

    # 3. Prepare batch_geometry for pre-grade & update batch_geometry_manifest.json if batch target
    carried_batch_geom: Optional[dict] = None
    bm_path: Optional[Path] = None
    if resolved["target_type"] == "batch" and resolved["batch_name"]:
        bm_path = _cfg.BATCHES_DIR / resolved["batch_name"] / "batch_geometry_manifest.json"
        if bm_path.exists():
            try:
                raw_bm = json.loads(bm_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw_bm, dict) and isinstance(raw_bm.get(resolved["sku"]), dict):
                    carried_batch_geom = json.loads(json.dumps(raw_bm[resolved["sku"]]))
            except Exception:
                carried_batch_geom = None
    if carried_batch_geom is None and isinstance(existing_diag, dict) and isinstance(existing_diag.get("batch_geometry"), dict):
        carried_batch_geom = json.loads(json.dumps(existing_diag["batch_geometry"]))

    if isinstance(carried_batch_geom, dict):
        side_bg = dict(carried_batch_geom.get(side_key) or {})
        side_bg["skew_deg"] = 0.0
        side_bg["residual_skew_deg"] = 0.0
        side_bg["deskew_applied"] = True
        side_bg["image_size"] = [int(rotated_img.width), int(rotated_img.height)]
        side_bg["micro_rotate_deg"] = round(
            float(side_bg.get("micro_rotate_deg") or 0.0) + float(rot_meta["applied_angle_deg"]),
            2,
        )
        if outer_r is not None:
            rw, rh = int(rotated_img.width), int(rotated_img.height)
            side_bg["outer_card_rect"] = outer_r
            side_bg["outer_card_box_px"] = [
                int(round(outer_r[0] * rw)),
                int(round(outer_r[1] * rh)),
                int(round((outer_r[0] + outer_r[2]) * rw)),
                int(round((outer_r[1] + outer_r[3]) * rh)),
            ]
            side_bg.pop("corners", None)
            side_bg.pop("corners_px", None)
        elif applied_abs >= 0.05:
            side_bg.pop("outer_card_rect", None)
            side_bg.pop("outer_card_box_px", None)
            side_bg.pop("corners", None)
            side_bg.pop("corners_px", None)
        carried_batch_geom[side_key] = side_bg

    # 4. Reload images from disk and re-evaluate grading
    with Image.open(eff_f_p) as fim:
        f_img = fim.convert("RGB")
    with Image.open(eff_b_p) as bim:
        b_img = bim.convert("RGB")

    f_mtime = round(eff_f_p.stat().st_mtime, 3) if eff_f_p.exists() else 0.0
    b_mtime = round(eff_b_p.stat().st_mtime, 3) if eff_b_p.exists() else 0.0
    src_meta = {
        "front_file": eff_f_p.name,
        "front_mtime": f_mtime,
        "front_size": [int(f_img.width), int(f_img.height)],
        "back_file": eff_b_p.name,
        "back_mtime": b_mtime,
        "back_size": [int(b_img.width), int(b_img.height)],
    }
    card_meta = {
        "set_name": str(row_d.get("Set") or ""),
        "subset": str(row_d.get("Subset") or row_d.get("Subset_Parallel") or ""),
    }

    csv_grade, updated_diag = vg.estimate_card_pregrade(
        f_img,
        b_img,
        overrides=ov,
        return_diagnostics=True,
        diagnostics_path=diag_path,
        sku=resolved["sku"],
        front_file=eff_f_p.name,
        back_file=eff_b_p.name,
        source_images_meta=src_meta,
        card_meta=card_meta,
        batch_geometry=carried_batch_geom,
    )

    # 5. Persist refreshed geometry back to batch_geometry_manifest.json if present
    if bm_path is not None and bm_path.exists():
        try:
            with _cfg.interprocess_file_lock(bm_path.with_suffix(".lock")):
                raw_bm = json.loads(bm_path.read_text(encoding="utf-8-sig"))
                if not isinstance(raw_bm, dict):
                    raw_bm = {}
                sku_entry = raw_bm.get(resolved["sku"])
                if not isinstance(sku_entry, dict):
                    sku_entry = {}
                side_bg = dict(sku_entry.get(side_key) or {})
                new_cent = (updated_diag.get("centering") or {}).get(side_key) or {}
                rw, rh = int(rotated_img.width), int(rotated_img.height)
                side_bg["skew_deg"] = 0.0
                side_bg["residual_skew_deg"] = 0.0
                side_bg["deskew_applied"] = True
                side_bg["image_size"] = [rw, rh]
                side_bg["micro_rotate_deg"] = round(
                    float(side_bg.get("micro_rotate_deg") or 0.0) + float(rot_meta["applied_angle_deg"]),
                    2,
                )
                side_bg["updated_at"] = datetime.now().isoformat(timespec="seconds")
                if isinstance(new_cent.get("outer_card_rect"), list) and len(new_cent["outer_card_rect"]) == 4:
                    nr = [round(float(v), 4) for v in new_cent["outer_card_rect"]]
                    side_bg["outer_card_rect"] = nr
                    side_bg["outer_card_box_px"] = [
                        int(round(nr[0] * rw)),
                        int(round(nr[1] * rh)),
                        int(round((nr[0] + nr[2]) * rw)),
                        int(round((nr[1] + nr[3]) * rh)),
                    ]
                if isinstance(new_cent.get("corners"), dict):
                    side_bg["corners"] = new_cent["corners"]
                sku_entry[side_key] = side_bg
                raw_bm[resolved["sku"]] = sku_entry
                _cfg.atomic_write_text(bm_path, json.dumps(raw_bm, indent=2), encoding="utf-8")
        except Exception:
            pass

    # 6. Persist updated grades + cache-only ROI to Inventory CSV or Batch Manifest
    df = vg._apply_csv_grade_and_cache_roi(df, r_idx, csv_grade, is_inventory=is_inv)
    if is_inv:
        saved_df = save_inventory_df(df)
        updated_card = saved_df[saved_df["SKU"].astype(str).str.strip() == resolved["sku"]].iloc[0].to_dict()
        extra_rows = {"rows": saved_df.to_dict(orient="records")}
    else:
        man_p = resolved["manifest_path"]
        _cfg.atomic_write_text(man_p, df.to_csv(index=False), encoding="utf-8-sig")
        updated_card = df.loc[r_idx].to_dict()
        extra_rows = {"cards": df.to_dict(orient="records")}

    grades_after = {
        "Est_PSA": str(updated_card.get("Est_PSA") or ""),
        "Est_BGS": str(updated_card.get("Est_BGS") or ""),
        "Sub_Centering": str(updated_card.get("Sub_Centering") or ""),
        "Sub_Corners": str(updated_card.get("Sub_Corners") or ""),
        "Sub_Edges": str(updated_card.get("Sub_Edges") or ""),
        "Sub_Surface": str(updated_card.get("Sub_Surface") or ""),
    }

    return {
        "success": True,
        "sku": resolved["sku"],
        "side": side_label,
        "angleDeg": rot_meta["applied_angle_deg"],
        "rotationMeta": rot_meta,
        "imageCacheBust": image_cache_bust,
        "width": int(rotated_img.width),
        "height": int(rotated_img.height),
        "card": updated_card,
        "diagnostics": updated_diag,
        "gradesBefore": grades_before,
        "gradesAfter": grades_after,
        **extra_rows,
    }
