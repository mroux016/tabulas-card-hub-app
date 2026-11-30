from __future__ import annotations

"""
tools/benchmark_card_id_v2.py — Offline Read-Only Benchmark Harness for Card ID v2.

Evaluates `ZeroShotParallelInferencer` (with interior-anchored CIELAB scan calibration)
against a labeled scan directory and a reference template library:
  - Strictly READ-ONLY on `--scans-dir` and `--ref-dir` (never calls `ensure_directories()`
    and never writes caches or mutates input folders).
  - Computes:
      1. `base_top1`
      2. `exact_parallel_top1` (unmasked player refs + peer refs)
      3. `zeroshot_masked_parallel_top1` (leave-one-out: true parallel hidden from player refs)
      4. `avg_ms_per_card`
      5. `worst_misses` (top 10 misses ranked by `margin_deficit = predicted_score - true_score`)
"""

import argparse
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import cv2
import numpy as np
from PIL import Image

from Core.color_calibration import calibrate_scan_to_reference
from Core.config import (
    canonical_set_key,
    canonical_subset_key,
    norm,
    parse_unified_card_filename,
)
from Core.parallel_inference import (
    ParallelCandidateScore,
    PatchEmbeddingExtractor,
    ZeroShotParallelInferencer,
    decompose_parallel_name,
)
from Core.vision_grader import _crop_inner_card_for_id, detect_physical_card_box

_IMAGE_EXTS = {".jpg", ".jpeg", ".png"}
_CANONICAL_SIZE_WH = (560, 784)  # (width, height) portrait 2.5" x 3.5"


@dataclass(frozen=True)
class _ParsedCardFile:
    path: Path
    rel_path: str
    set_name: str
    set_key: str
    subset_name: str
    subset_key: str
    card_number: str
    player: str
    card_key: str
    sku: str


def _is_corner_sheet_file(path: Path) -> bool:
    """Returns True for corner-sheet artifacts (`*_C.jpg`, `*_C.png`, `*_C.jpeg`, case-insensitive)."""
    return path.stem.upper().endswith("_C")


def _iter_front_card_files(root_dir: Path) -> list[_ParsedCardFile]:
    """
    Recursively discovers front card image files matching unified naming
    `[Set]_[Subset]_[#Card]_[Player]_[ID]_F.(jpg|jpeg|png)` (case-insensitive)
    in deterministic sorted order while skipping `_C.*` corner sheets and `_B.*` backs.
    Strictly read-only.
    """
    root = Path(root_dir)
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"Directory does not exist or is not a directory: {root}")

    candidates: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() not in _IMAGE_EXTS:
            continue
        if _is_corner_sheet_file(path):
            continue
        candidates.append(path)

    # Deterministic sort by relative POSIX path and filename
    candidates.sort(
        key=lambda p: (
            p.relative_to(root).as_posix().lower(),
            p.name.lower(),
        )
    )

    records: list[_ParsedCardFile] = []
    for path in candidates:
        parsed = parse_unified_card_filename(path.name)
        if not parsed or parsed.get("side") != "F":
            continue

        set_name = str(parsed.get("set") or "").strip()
        subset_name = str(parsed.get("subset") or "Base").strip() or "Base"
        card_number = str(parsed.get("card_number") or "").strip()
        player = str(parsed.get("player") or "").strip()
        sku = str(parsed.get("sku") or parsed.get("id_tag") or "").strip()

        s_key = canonical_set_key(set_name)
        sub_key = canonical_subset_key(subset_name, set_name)
        c_key = norm(card_number) or norm(player)
        if not s_key or not c_key:
            continue

        records.append(
            _ParsedCardFile(
                path=path,
                rel_path=path.relative_to(root).as_posix(),
                set_name=set_name,
                set_key=s_key,
                subset_name=subset_name,
                subset_key=sub_key,
                card_number=card_number,
                player=player,
                card_key=c_key,
                sku=sku,
            )
        )
    return records


def _matches_set_filter(record: _ParsedCardFile, set_filter: str) -> bool:
    flt = str(set_filter or "").strip()
    if not flt:
        return True
    flt_low = flt.lower()
    flt_space = flt_low.replace("_", " ")
    set_low = record.set_name.lower()
    if flt_low in set_low or flt_space in set_low:
        return True
    flt_key = canonical_set_key(flt)
    if flt_key and record.set_key == flt_key:
        return True
    return False


def _parse_subset_filter_list(raw_filter: Optional[str | Sequence[str]]) -> list[str]:
    if raw_filter is None:
        return []
    parts = [raw_filter] if isinstance(raw_filter, str) else list(raw_filter)
    out: list[str] = []
    for part in parts:
        for token in str(part or "").split(","):
            cleaned = token.strip()
            if cleaned:
                out.append(cleaned)
    return out


def _normalize_subset_token(text: str) -> str:
    return " ".join(str(text or "").replace("_", " ").strip().lower().split())


def _subset_matches_filter(
    subset_name: str,
    set_name: str,
    filter_tokens: Sequence[str],
) -> bool:
    if not filter_tokens:
        return False
    sub_norm = _normalize_subset_token(subset_name)
    sub_canon = canonical_subset_key(subset_name, set_name)
    for tok in filter_tokens:
        if _normalize_subset_token(tok) == sub_norm:
            return True
        tok_canon = canonical_subset_key(tok, set_name)
        if tok_canon and sub_canon == tok_canon:
            return True
    return False


def _decode_rgb_readonly(path: Path) -> np.ndarray:
    raw_bytes = np.fromfile(str(path), dtype=np.uint8)
    bgr = cv2.imdecode(raw_bytes, cv2.IMREAD_COLOR) if raw_bytes.size > 0 else None
    if bgr is not None:
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    else:
        from PIL import Image

        with Image.open(path) as pil_im:
            rgb = np.asarray(pil_im.convert("RGB"), dtype=np.uint8)
    return np.ascontiguousarray(rgb, dtype=np.uint8)


def _resize_to_canonical(rgb: np.ndarray) -> np.ndarray:
    if (rgb.shape[1], rgb.shape[0]) != _CANONICAL_SIZE_WH:
        rgb = cv2.resize(rgb, _CANONICAL_SIZE_WH, interpolation=cv2.INTER_AREA)
    return np.ascontiguousarray(rgb, dtype=np.uint8)


def _interior_zncc(img_a: np.ndarray, img_b: np.ndarray) -> float:
    """Computes zero-mean normalized cross-correlation over the central [18%, 82%] interior."""
    h, w = img_a.shape[:2]
    if img_b.shape[:2] != (h, w) or h < 16 or w < 16:
        return 0.0
    y1, y2 = int(round(h * 0.18)), int(round(h * 0.82))
    x1, x2 = int(round(w * 0.18)), int(round(w * 0.82))
    ga = cv2.cvtColor(img_a[y1:y2, x1:x2], cv2.COLOR_RGB2GRAY).astype(np.float32)
    gb = cv2.cvtColor(img_b[y1:y2, x1:x2], cv2.COLOR_RGB2GRAY).astype(np.float32)
    ga -= float(np.mean(ga))
    gb -= float(np.mean(gb))
    denom = float(np.linalg.norm(ga) * np.linalg.norm(gb))
    if denom < 1e-6:
        return 0.0
    return float(np.sum(ga * gb) / denom)


def _load_rgb_canonical(path: Path, cache: dict[Path, np.ndarray]) -> np.ndarray:
    """
    Loads an image strictly read-only into an in-memory RGB uint8 ndarray
    resized to `(560, 784)` (`width=560, height=784`) using `cv2.INTER_AREA`.
    """
    cached = cache.get(path)
    if cached is not None:
        return cached

    rgb = _resize_to_canonical(_decode_rgb_readonly(path))
    cache[path] = rgb
    return rgb


def _load_scan_rgb_canonical(
    path: Path,
    raw_cache: dict[Path, np.ndarray],
    inner_crop: bool = True,
    ref_anchor_rgb: Optional[np.ndarray] = None,
) -> np.ndarray:
    """
    Loads a query scan strictly read-only, optionally stripping outer scanner/sleeve
    margins (both light/gray Ricoh beds and dark scanner mats) via
    `detect_physical_card_box(Image.fromarray(scan_rgb))` first, falling back to
    `_crop_inner_card_for_id(scan_rgb)` / full image before resizing to `(560, 784)`.
    Guards against over-cropping into the portrait of dark-bordered cards (`Black Sandglitter`,
    `Mini Black Border`) when an anchor reference card is available.
    """
    raw_rgb = raw_cache.get(path)
    if raw_rgb is None:
        raw_rgb = _decode_rgb_readonly(path)
        raw_cache[path] = raw_rgb

    if not inner_crop:
        return _resize_to_canonical(raw_rgb)

    cropped_rgb: Optional[np.ndarray] = None
    h, w = raw_rgb.shape[:2]
    if h >= 60 and w >= 60:
        try:
            box = detect_physical_card_box(Image.fromarray(raw_rgb))
            if isinstance(box, (tuple, list)) and len(box) == 4:
                x1, y1, x2, y2 = (int(v) for v in box)
                x1 = max(0, min(w - 1, x1))
                y1 = max(0, min(h - 1, y1))
                x2 = max(x1 + 1, min(w, x2))
                y2 = max(y1 + 1, min(h, y2))
                bw, bh = x2 - x1, y2 - y1
                area_ratio = float(bw * bh) / max(1.0, float(w * h))
                strictly_tighter = (x1 > 0 or y1 > 0 or x2 < w or y2 < h)
                if strictly_tighter and bw >= 48 and bh >= 48 and 0.25 <= area_ratio <= 0.99:
                    cropped_rgb = np.ascontiguousarray(raw_rgb[y1:y2, x1:x2], dtype=np.uint8)
        except Exception:
            cropped_rgb = None

    if cropped_rgb is None:
        cropped_rgb = _crop_inner_card_for_id(raw_rgb)

    cropped_canon = _resize_to_canonical(cropped_rgb)

    if cropped_rgb.shape[:2] != raw_rgb.shape[:2] and ref_anchor_rgb is not None:
        raw_canon = _resize_to_canonical(raw_rgb)
        zncc_raw = _interior_zncc(raw_canon, ref_anchor_rgb)
        zncc_cropped = _interior_zncc(cropped_canon, ref_anchor_rgb)
        if zncc_cropped < zncc_raw - 0.05:
            return raw_canon

    return cropped_canon


def _select_peer_card_keys(
    set_cards: dict[str, dict[str, list[Path]]],
    exclude_card_key: str,
    max_peers: int = 12,
) -> list[str]:
    """
    Selects up to `max_peers` peer cards in the same set (`other_card_key != exclude_card_key`),
    prioritizing peers that have BOTH `Base` and >= 1 non-Base parallel.
    """
    if max_peers <= 0:
        return []

    scored: list[tuple[int, int, int, str]] = []
    for other_ck, sub_map in set_cards.items():
        if other_ck == exclude_card_key:
            continue
        has_base = "BASE" in sub_map and bool(sub_map["BASE"])
        non_base_count = sum(1 for sk, paths in sub_map.items() if sk != "BASE" and paths)
        has_both = 0 if (has_base and non_base_count >= 1) else 1
        base_rank = 0 if has_base else 1
        scored.append((has_both, -non_base_count, base_rank, other_ck))

    scored.sort()
    return [item[3] for item in scored[:max_peers]]


def _build_miss_record(
    scan: _ParsedCardFile,
    eval_mode: str,
    ranked: list[ParallelCandidateScore],
    true_display_subset: str,
) -> dict[str, Any]:
    top_pred = ranked[0] if ranked else None
    true_pred: Optional[ParallelCandidateScore] = None
    for cand in ranked:
        if canonical_subset_key(cand.subset_name, scan.set_name) == scan.subset_key:
            true_pred = cand
            break

    pred_subset = top_pred.subset_name if top_pred is not None else ""
    pred_score = float(top_pred.total_score) if top_pred is not None else 0.0
    true_score = float(true_pred.total_score) if true_pred is not None else 0.0
    margin_deficit = float(pred_score - true_score)

    return {
        "scan_file": scan.rel_path,
        "set_name": scan.set_name,
        "card_number": scan.card_number,
        "player": scan.player,
        "sku": scan.sku,
        "eval_mode": eval_mode,
        "true_subset": true_display_subset,
        "predicted_subset": pred_subset,
        "predicted_score": round(pred_score, 6),
        "true_score": round(true_score, 6),
        "margin_deficit": round(margin_deficit, 6),
        "predicted_breakdown": dict(top_pred.breakdown) if top_pred is not None else {},
        "true_breakdown": dict(true_pred.breakdown) if true_pred is not None else {},
    }


def _format_summary_table(report: dict[str, Any]) -> str:
    lines = [
        "=== Card ID v2 Offline Benchmark Summary ===",
        f"Backend / Provider             : {report['backend_mode']} / {report['provider']}",
        f"Evaluated Cards                : {report['evaluated_cards']} "
        f"(Base={report['base_count']}, Parallel={report['parallel_count']})",
        f"Base Top-1                     : {report['base_top1'] * 100.0:6.2f}% "
        f"({report['base_correct']}/{report['base_count']})",
        f"Exact Parallel Top-1           : {report['exact_parallel_top1'] * 100.0:6.2f}% "
        f"({report['exact_parallel_correct']}/{report['parallel_count']})",
        f"Zero-Shot Masked Parallel Top-1: {report['zeroshot_masked_parallel_top1'] * 100.0:6.2f}% "
        f"({report['zeroshot_masked_parallel_correct']}/{report['parallel_count']})",
        f"Avg Latency (ms/card)          : {report['avg_ms_per_card']:6.2f} ms",
    ]
    misses = report.get("worst_misses") or []
    if misses:
        lines.append(f"Worst Misses (top {len(misses)} of {report.get('total_misses', len(misses))}):")
        lines.append(
            f"  {'Mode':<24} {'Card':<8} {'True':<22} {'Predicted':<22} {'Deficit':>8}  File"
        )
        for m in misses:
            lines.append(
                f"  {str(m['eval_mode']):<24} "
                f"#{str(m['card_number']):<7} "
                f"{str(m['true_subset'])[:22]:<22} "
                f"{str(m['predicted_subset'])[:22]:<22} "
                f"{float(m['margin_deficit']):+8.4f}  "
                f"{m['scan_file']}"
            )
    else:
        lines.append("Worst Misses                   : None (0 misses)")
    return "\n".join(lines)


def _is_base_scan(scan: _ParsedCardFile, taxonomy: dict[str, Any]) -> bool:
    return (
        scan.subset_key == "BASE"
        or decompose_parallel_name(scan.subset_name, taxonomy=taxonomy).is_base
    )


def _select_eval_scans(
    scans: Sequence[_ParsedCardFile],
    taxonomy: dict[str, Any],
    max_cards: int = 0,
    max_base: Optional[int] = None,
    max_parallels: Optional[int] = None,
    parallels_only: bool = False,
) -> list[_ParsedCardFile]:
    """
    Deterministically selects evaluation scans with optional stratified sampling:
      - When `parallels_only` is False and neither `max_base` nor `max_parallels` is set,
        preserves legacy sorted slicing via `max_cards`.
      - When `parallels_only` is True, excludes all Base scans.
      - When `max_base` and/or `max_parallels` are provided, caps each stratum
        deterministically; if `max_cards > 0` is smaller than the combined strata,
        balances across active strata via round-robin and restores original sorted
        order to preserve per-set reference cache locality.
    """
    cap = max(0, int(max_cards or 0))
    base_cap = None if max_base is None else max(0, int(max_base))
    parallel_cap = None if max_parallels is None else max(0, int(max_parallels))

    if not parallels_only and base_cap is None and parallel_cap is None:
        selected = list(scans)
        return selected[:cap] if cap > 0 else selected

    indexed = list(enumerate(scans))
    base_items = [(idx, s) for idx, s in indexed if _is_base_scan(s, taxonomy)]
    parallel_items = [(idx, s) for idx, s in indexed if not _is_base_scan(s, taxonomy)]

    if parallels_only:
        chosen_base: list[tuple[int, _ParsedCardFile]] = []
    elif base_cap is not None:
        chosen_base = base_items[:base_cap]
    else:
        chosen_base = base_items

    if parallel_cap is not None:
        chosen_parallels = parallel_items[:parallel_cap]
    else:
        chosen_parallels = parallel_items

    if cap > 0 and (len(chosen_base) + len(chosen_parallels) > cap):
        combined: list[tuple[int, _ParsedCardFile]] = []
        bi = 0
        pi = 0
        while len(combined) < cap and (bi < len(chosen_base) or pi < len(chosen_parallels)):
            if bi < len(chosen_base) and len(combined) < cap:
                combined.append(chosen_base[bi])
                bi += 1
            if pi < len(chosen_parallels) and len(combined) < cap:
                combined.append(chosen_parallels[pi])
                pi += 1
    else:
        combined = chosen_base + chosen_parallels

    combined.sort(key=lambda item: item[0])
    return [item[1] for item in combined]


def run_benchmark(
    scans_dir: Path | str,
    ref_dir: Path | str,
    set_filter: str = "",
    max_cards: int = 0,
    out_json: Optional[Path | str] = None,
    inferencer: Optional[ZeroShotParallelInferencer] = None,
    max_peers: int = 12,
    print_summary: bool = True,
    model_path: Optional[Path | str] = None,
    max_base: Optional[int] = None,
    max_parallels: Optional[int] = None,
    parallels_only: bool = False,
    inner_crop: bool = True,
    include_subsets: Optional[str | Sequence[str]] = None,
    exclude_subsets: Optional[str | Sequence[str]] = None,
) -> dict[str, Any]:
    """
    Runs the strictly read-only Card ID v2 benchmark over `scans_dir` against `ref_dir`.
    Returns the complete JSON-serializable report dict and optionally writes `--out-json`.
    """
    scans_root = Path(scans_dir)
    refs_root = Path(ref_dir)

    include_tokens = _parse_subset_filter_list(include_subsets)
    exclude_tokens = _parse_subset_filter_list(exclude_subsets)

    all_scans = _iter_front_card_files(scans_root)
    all_refs = _iter_front_card_files(refs_root)

    # Index reference library by [s_key][card_key][sub_key] -> list[Path]
    # and maintain readable display names per (s_key, sub_key)
    ref_index: dict[str, dict[str, dict[str, list[Path]]]] = {}
    subset_display_by_set: dict[str, dict[str, str]] = {}

    def _register_subset_display(s_key: str, sub_key: str, display_name: str) -> None:
        sub_map = subset_display_by_set.setdefault(s_key, {})
        if sub_key == "BASE":
            sub_map["BASE"] = "Base"
        elif sub_key not in sub_map:
            sub_map[sub_key] = display_name

    for ref in all_refs:
        if exclude_tokens and _subset_matches_filter(ref.subset_name, ref.set_name, exclude_tokens):
            continue
        _register_subset_display(ref.set_key, ref.subset_key, ref.subset_name)
        ref_index.setdefault(ref.set_key, {}).setdefault(ref.card_key, {}).setdefault(
            ref.subset_key, []
        ).append(ref.path)

    for scan in all_scans:
        if exclude_tokens and _subset_matches_filter(scan.subset_name, scan.set_name, exclude_tokens):
            continue
        _register_subset_display(scan.set_key, scan.subset_key, scan.subset_name)

    # Build per-set deduplicated candidate_parallels (Base first when present)
    candidates_by_set: dict[str, list[str]] = {}
    for s_key, sub_map in subset_display_by_set.items():
        cands: list[str] = []
        if "BASE" in sub_map:
            cands.append("Base")
        others = sorted(
            (name for sk, name in sub_map.items() if sk != "BASE"),
            key=lambda s: s.lower(),
        )
        cands.extend(others)
        candidates_by_set[s_key] = cands

    # Instantiate a single ZeroShotParallelInferencer per run so in-memory reference
    # embedding caching is shared across all cards in this benchmark run.
    resolved_model_path: Optional[Path] = None
    if model_path is not None and str(model_path).strip():
        resolved_model_path = Path(str(model_path).strip())

    if inferencer is not None:
        engine = inferencer
    else:
        extractor = PatchEmbeddingExtractor(model_path=resolved_model_path)
        engine = ZeroShotParallelInferencer(extractor=extractor)

    # Apply --set-filter, --include-subsets / --exclude-subsets, then stratified sampling / --max-cards cap
    filtered_scans = [
        s
        for s in all_scans
        if _matches_set_filter(s, set_filter)
        and (not include_tokens or _subset_matches_filter(s.subset_name, s.set_name, include_tokens))
        and (not exclude_tokens or not _subset_matches_filter(s.subset_name, s.set_name, exclude_tokens))
    ]
    cap = max(0, int(max_cards or 0))
    eval_scans = _select_eval_scans(
        scans=filtered_scans,
        taxonomy=engine.taxonomy,
        max_cards=cap,
        max_base=max_base,
        max_parallels=max_parallels,
        parallels_only=bool(parallels_only),
    )

    img_cache: dict[Path, np.ndarray] = {}
    raw_scan_cache: dict[Path, np.ndarray] = {}

    base_count = 0
    base_correct = 0
    parallel_count = 0
    exact_parallel_correct = 0
    zeroshot_masked_parallel_correct = 0
    all_misses: list[dict[str, Any]] = []
    sets_evaluated: list[str] = []
    seen_sets: set[str] = set()

    total_eval_sec = 0.0

    for scan in eval_scans:
        if scan.set_name not in seen_sets:
            seen_sets.add(scan.set_name)
            sets_evaluated.append(scan.set_name)

        t0 = time.perf_counter()

        s_key = scan.set_key
        set_cards = ref_index.get(s_key, {})
        sub_display = subset_display_by_set.get(s_key, {})
        candidate_parallels = list(candidates_by_set.get(s_key, []))
        true_display_subset = sub_display.get(
            scan.subset_key,
            "Base" if scan.subset_key == "BASE" else scan.subset_name,
        )
        if true_display_subset not in candidate_parallels:
            candidate_parallels.append(true_display_subset)

        # Build player_refs for (s_key, card_key)
        raw_player_sub_map = set_cards.get(scan.card_key, {})
        player_refs: dict[str, np.ndarray | list[np.ndarray]] = {}
        player_base_rgb: Optional[np.ndarray] = None

        for sk, paths in raw_player_sub_map.items():
            if not paths:
                continue
            disp = sub_display.get(sk, "Base" if sk == "BASE" else sk)
            loaded = [_load_rgb_canonical(p, img_cache) for p in paths]
            player_refs[disp] = loaded[0] if len(loaded) == 1 else loaded
            if sk == "BASE" and player_base_rgb is None:
                player_base_rgb = loaded[0]

        # Build peer_refs (up to max_peers other cards in the same set)
        peer_card_keys = _select_peer_card_keys(
            set_cards=set_cards,
            exclude_card_key=scan.card_key,
            max_peers=max_peers,
        )
        peer_refs: dict[str, dict[str, np.ndarray | list[np.ndarray]]] = {}
        for peer_ck in peer_card_keys:
            peer_sub_map = set_cards.get(peer_ck, {})
            p_entry: dict[str, np.ndarray | list[np.ndarray]] = {}
            for sk, paths in peer_sub_map.items():
                if not paths:
                    continue
                disp = sub_display.get(sk, "Base" if sk == "BASE" else sk)
                loaded = [_load_rgb_canonical(p, img_cache) for p in paths]
                p_entry[disp] = loaded[0] if len(loaded) == 1 else loaded
            if p_entry:
                peer_refs[peer_ck] = p_entry

        # Load query scan (stripping outer scanner/sleeve margins by default) and apply
        # interior-anchored CIELAB calibration when Player Base ref exists
        ref_anchor_rgb = player_base_rgb
        if ref_anchor_rgb is None and player_refs:
            first_ref_val = next(iter(player_refs.values()))
            ref_anchor_rgb = first_ref_val[0] if isinstance(first_ref_val, list) else first_ref_val

        query_rgb = _load_scan_rgb_canonical(
            scan.path,
            raw_scan_cache,
            inner_crop=bool(inner_crop),
            ref_anchor_rgb=ref_anchor_rgb,
        )
        if player_base_rgb is not None:
            calibrated_query_rgb = calibrate_scan_to_reference(
                query_rgb,
                player_base_rgb,
                interior_margin=0.15,
            )
        else:
            calibrated_query_rgb = query_rgb

        is_base = _is_base_scan(scan, engine.taxonomy)

        if is_base:
            base_count += 1
            ranked_base = engine.infer(
                query_rgb=calibrated_query_rgb,
                candidate_parallels=candidate_parallels,
                player_refs=player_refs,
                peer_refs=peer_refs,
                set_name=scan.set_name,
                card_number=scan.card_number,
            )
            if ranked_base and canonical_subset_key(ranked_base[0].subset_name, scan.set_name) == scan.subset_key:
                base_correct += 1
            else:
                all_misses.append(
                    _build_miss_record(scan, "base", ranked_base, true_display_subset)
                )
        else:
            parallel_count += 1

            # 1. Exact (unmasked) evaluation with full player_refs + peer_refs
            ranked_exact = engine.infer(
                query_rgb=calibrated_query_rgb,
                candidate_parallels=candidate_parallels,
                player_refs=player_refs,
                peer_refs=peer_refs,
                set_name=scan.set_name,
                card_number=scan.card_number,
            )
            if ranked_exact and canonical_subset_key(ranked_exact[0].subset_name, scan.set_name) == scan.subset_key:
                exact_parallel_correct += 1
            else:
                all_misses.append(
                    _build_miss_record(scan, "exact_parallel", ranked_exact, true_display_subset)
                )

            # 2. Leave-one-out masked evaluation: remove every player_ref matching true_subset
            masked_player_refs = {
                sub_name: ref_val
                for sub_name, ref_val in player_refs.items()
                if canonical_subset_key(sub_name, scan.set_name) != scan.subset_key
            }
            ranked_masked = engine.infer(
                query_rgb=calibrated_query_rgb,
                candidate_parallels=candidate_parallels,
                player_refs=masked_player_refs,
                peer_refs=peer_refs,
                set_name=scan.set_name,
                card_number=scan.card_number,
            )
            if ranked_masked and canonical_subset_key(ranked_masked[0].subset_name, scan.set_name) == scan.subset_key:
                zeroshot_masked_parallel_correct += 1
            else:
                all_misses.append(
                    _build_miss_record(
                        scan,
                        "zeroshot_masked_parallel",
                        ranked_masked,
                        true_display_subset,
                    )
                )

        total_eval_sec += time.perf_counter() - t0

    evaluated_cards = base_count + parallel_count
    base_top1 = float(base_correct / base_count) if base_count > 0 else 0.0
    exact_parallel_top1 = (
        float(exact_parallel_correct / parallel_count) if parallel_count > 0 else 0.0
    )
    zeroshot_masked_parallel_top1 = (
        float(zeroshot_masked_parallel_correct / parallel_count)
        if parallel_count > 0
        else 0.0
    )
    avg_ms_per_card = (
        float((total_eval_sec * 1000.0) / evaluated_cards)
        if evaluated_cards > 0
        else 0.0
    )

    all_misses.sort(
        key=lambda m: (-float(m["margin_deficit"]), str(m["scan_file"]), str(m["eval_mode"]))
    )
    worst_misses = all_misses[:10]

    report: dict[str, Any] = {
        "base_top1": round(base_top1, 6),
        "base_count": base_count,
        "base_correct": base_correct,
        "exact_parallel_top1": round(exact_parallel_top1, 6),
        "parallel_count": parallel_count,
        "exact_parallel_correct": exact_parallel_correct,
        "zeroshot_masked_parallel_top1": round(zeroshot_masked_parallel_top1, 6),
        "zeroshot_masked_parallel_correct": zeroshot_masked_parallel_correct,
        "evaluated_cards": evaluated_cards,
        "avg_ms_per_card": round(avg_ms_per_card, 4),
        "total_misses": len(all_misses),
        "worst_misses": worst_misses,
        "scans_dir": str(scans_root),
        "ref_dir": str(refs_root),
        "set_filter": str(set_filter or ""),
        "max_cards": cap,
        "max_base": None if max_base is None else max(0, int(max_base)),
        "max_parallels": None if max_parallels is None else max(0, int(max_parallels)),
        "parallels_only": bool(parallels_only),
        "inner_crop": bool(inner_crop),
        "include_subsets": include_tokens,
        "exclude_subsets": exclude_tokens,
        "model_path": str(
            resolved_model_path
            if resolved_model_path is not None
            else (getattr(engine.extractor, "model_path", None) or "")
        ),
        "backend_mode": str(getattr(engine.extractor, "backend_mode", "unknown")),
        "provider": str(getattr(engine.extractor, "provider", "unknown")),
        "sets_evaluated": sets_evaluated,
    }

    if print_summary:
        print(_format_summary_table(report))

    if out_json is not None:
        out_path = Path(out_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    return report


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline read-only Card ID v2 benchmark harness (Base, Exact Parallel, "
            "and Leave-One-Out Zero-Shot Masked Parallel evaluation)."
        )
    )
    parser.add_argument(
        "--scans-dir",
        type=Path,
        required=True,
        help="Labeled scan directory (flat or <Set_Folder>/ subdirectories).",
    )
    parser.add_argument(
        "--ref-dir",
        type=Path,
        required=True,
        help="Reference library directory (flat or <Set_Folder>/ subdirectories).",
    )
    parser.add_argument(
        "--set-filter",
        type=str,
        default="",
        help="Optional case-insensitive substring or canonical_set_key filter.",
    )
    parser.add_argument(
        "--max-cards",
        type=int,
        default=0,
        help="Optional deterministic cap on evaluated scans (0 = all).",
    )
    parser.add_argument(
        "--max-base",
        type=int,
        default=None,
        help="Optional deterministic cap on evaluated Base scans.",
    )
    parser.add_argument(
        "--max-parallels",
        type=int,
        default=None,
        help="Optional deterministic cap on evaluated non-Base parallel scans.",
    )
    parser.add_argument(
        "--parallels-only",
        action="store_true",
        help="Evaluate only non-Base parallel scans (skip all Base scans).",
    )
    parser.add_argument(
        "--inner-crop",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=(
            "Strip outer scanner/sleeve margins from query scans using "
            "detect_physical_card_box (with _crop_inner_card_for_id fallback) "
            "before calibration and inference "
            "(enabled by default; pass --no-inner-crop to disable)."
        ),
    )
    parser.add_argument(
        "--include-subsets",
        type=str,
        default="",
        help="Optional comma-separated list of subset names to include in evaluation.",
    )
    parser.add_argument(
        "--exclude-subsets",
        type=str,
        default="",
        help=(
            "Optional comma-separated list of subset names to exclude from evaluation "
            "and candidate pools (e.g., 'Mini, Mini A&G Back')."
        ),
    )
    parser.add_argument(
        "--model-path",
        type=Path,
        default=None,
        help=(
            "Optional path to dinov2_vits14.onnx passed directly to "
            "PatchEmbeddingExtractor(model_path=...) for read-only ONNX/DirectML "
            "inference while keeping CARDS_BASE_DIR isolated."
        ),
    )
    parser.add_argument(
        "--out-json",
        type=Path,
        default=None,
        help="Optional output path to write the JSON benchmark report.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    run_benchmark(
        scans_dir=args.scans_dir,
        ref_dir=args.ref_dir,
        set_filter=args.set_filter,
        max_cards=args.max_cards,
        out_json=args.out_json,
        print_summary=True,
        model_path=args.model_path,
        max_base=args.max_base,
        max_parallels=args.max_parallels,
        parallels_only=args.parallels_only,
        inner_crop=args.inner_crop,
        include_subsets=args.include_subsets,
        exclude_subsets=args.exclude_subsets,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
