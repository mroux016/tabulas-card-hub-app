from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from Core.card_geometry import detect_card_quad_hybrid, load_card_geometry_config

_VALID_EXTS = {".jpg", ".jpeg", ".png"}


def export_obb_prelabels(
    scan_dir: Path | str,
    out_dir: Path | str,
    max_images: int = 250,
    class_id: int = 0,
    class_name: str = "card",
    copy_images: bool = True,
) -> dict[str, Any]:
    """
    Scan up to `max_images` card scan images in `scan_dir`, run `detect_card_quad_hybrid`,
    write Ultralytics YOLO-OBB label files (`<class_id> x1 y1 x2 y2 x3 y3 x4 y4`)
    normalized to [0.0, 1.0] under `out_dir/labels/`, optionally copy source images to
    `out_dir/images/`, and write `out_dir/dataset.yaml`.
    """
    src_root = Path(scan_dir)
    dst_root = Path(out_dir)
    labels_dir = dst_root / "labels"
    images_dir = dst_root / "images"
    labels_dir.mkdir(parents=True, exist_ok=True)
    if copy_images:
        images_dir.mkdir(parents=True, exist_ok=True)

    cfg = load_card_geometry_config()
    limit = max(0, int(max_images))
    if src_root.exists() and src_root.is_dir():
        candidates = sorted(
            p for p in src_root.iterdir() if p.is_file() and p.suffix.lower() in _VALID_EXTS
        )[:limit]
    else:
        candidates = []

    method_counts: dict[str, int] = {}
    label_files: list[str] = []
    copied_count = 0
    errors: list[str] = []
    seen_stems: set[str] = set()

    for img_path in candidates:
        try:
            with Image.open(img_path) as im:
                rgb = np.ascontiguousarray(im.convert("RGB"), dtype=np.uint8)
        except Exception as exc:
            errors.append(f"{img_path.name}: {exc}")
            continue

        h, w = rgb.shape[:2]
        if h < 4 or w < 4:
            errors.append(f"{img_path.name}: invalid dimensions {w}x{h}")
            continue

        res = detect_card_quad_hybrid(rgb, cfg=cfg, allow_obb=False)
        corners = np.asarray(res.corners, dtype=np.float32).reshape(4, 2)
        xs = np.clip(corners[:, 0] / float(w), 0.0, 1.0)
        ys = np.clip(corners[:, 1] / float(h), 0.0, 1.0)

        stem = img_path.stem
        if stem in seen_stems:
            stem = f"{img_path.stem}_{img_path.suffix.lstrip('.').lower()}"
        seen_stems.add(stem)

        coords_str = " ".join(f"{float(xs[i]):.6f} {float(ys[i]):.6f}" for i in range(4))
        line = f"{int(class_id)} {coords_str}\n"

        lbl_path = labels_dir / f"{stem}.txt"
        lbl_path.write_text(line, encoding="utf-8")
        label_files.append(str(lbl_path))

        method_counts[res.method] = method_counts.get(res.method, 0) + 1

        if copy_images:
            dst_img = images_dir / (f"{stem}{img_path.suffix.lower()}" if stem != img_path.stem else img_path.name)
            shutil.copy2(img_path, dst_img)
            copied_count += 1

    yaml_path = dst_root / "dataset.yaml"
    yaml_lines = [
        f"path: {dst_root.as_posix()}",
        "train: images",
        "val: images",
        "names:",
        f"  {int(class_id)}: {class_name}",
        "",
    ]
    yaml_path.write_text("\n".join(yaml_lines), encoding="utf-8")

    return {
        "scan_dir": str(src_root),
        "out_dir": str(dst_root),
        "dataset_yaml": str(yaml_path),
        "total_scanned": len(candidates),
        "labeled_count": len(label_files),
        "copied_images_count": copied_count,
        "method_counts": method_counts,
        "label_files": label_files,
        "errors": errors,
    }
