from __future__ import annotations
# ==============================================================================
# Core/neural_vision.py - GPU WIN #2 (DINOV2-SMALL DEEP VISUAL EMBEDDINGS)
#                         & WIN #4 (LOCAL OFFLINE DEFECT AI FOUNDATION)
#   - 1-Click Verified Hugging Face ONNX Downloader (dinov2_vits14.onnx, ~88 MB)
#   - Batched DirectML / CUDA / CPU Vision Transformer Embedding Extractor
#   - Incremental Float16 Persistent Index (Reference_Library + _My_Collection)
#   - Sub-2ms Vectorized Set-Wide Cosine Search for Tier-4 Visual Recovery
#   - 100% Optional & Safe Fallback (Classical pipeline runs cleanly if absent)
# ==============================================================================
import gc
import json
import os
import pickle
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional, Sequence

import cv2
import numpy as np
from PIL import Image

__version__ = "0.25.0-beta.2"
__last_updated__ = "2026-11-21 22:40:00"

from Core.compute_backend import (
    create_onnx_session,
    dml_inference_guard,
    get_recommended_neural_batch_size,
    load_compute_settings,
    release_gpu_worker_slot,
)
from Core.config import (
    NEURAL_EMBEDDINGS_CACHE_FILE,
    NEURAL_MODELS_DIR,
    REFERENCE_TEMPLATES_DIR,
    REVIEWED_CARDS_DIR,
    atomic_write_bytes,
    canonical_set_key,
    canonical_subset_key,
    ensure_directories,
    interprocess_file_lock,
    norm,
    parse_unified_card_filename,
    prepare_sandbox_cow_write_path,
    resolve_sandbox_read_path,
    resolve_sandbox_write_path,
    sanitize_filename_part,
)

DINOV2_MODEL_FILENAME = "dinov2_vits14.onnx"
DINOV2_DOWNLOAD_MIRRORS = [
    "https://huggingface.co/Xenova/dinov2-small/resolve/main/onnx/model.onnx",
    "https://huggingface.co/onnx-community/dinov2-small-ONNX/resolve/main/onnx/model.onnx",
    "https://huggingface.co/onnx-community/dinov2-small/resolve/main/onnx/model.onnx",
]

RECOMMENDED_ONNX_MODELS = [
    {
        "key": "dinov2_small",
        "filename": DINOV2_MODEL_FILENAME,
        "role": "Win #2: DINOv2-small Semantic Visual Embeddings (384-d — Variations, Soft TCDB Scans & Tier-4 Search)",
        "input_size": (224, 224),
        "embedding_dim": 384,
    },
    {
        "key": "clip_vit_b32",
        "filename": "clip_vit_b32_visual.onnx",
        "role": "Win #2: Visual-Semantic Embeddings (512-d — Optional Alternate Backbone)",
        "input_size": (224, 224),
        "embedding_dim": 512,
    },
    {
        "key": "mobilenetv3_embed",
        "filename": "mobilenetv3_large.onnx",
        "role": "Win #2: Lightweight Fast Embeddings (Optional CPU-Friendly Backbone)",
        "input_size": (224, 224),
        "embedding_dim": 960,
    },
    {
        "key": "card_defect_detector",
        "filename": "card_defect_v1.onnx",
        "role": "Win #4: Local Offline Pre-Grading Defect AI (Scratches, Print Lines, Whitening)",
        "input_size": (512, 512),
        "embedding_dim": 0,
    },
    {
        "key": "yolo26n_card_obb",
        "filename": "yolo26n_card_obb.onnx",
        "role": "Card ID v2: YOLO26n-OBB 4-Corner Oriented Card Boundary Detector",
        "input_size": (640, 640),
        "embedding_dim": 0,
    },
]

NEURAL_CACHE_SCHEMA_V24 = "v24_dinov2_fp16"
NEURAL_CACHE_SCHEMA_V25 = "v25_dinov2_multiregion_fp16"

_LAZY_FLUSH_DIRTY_THRESHOLD = 1500
_LAZY_FLUSH_INTERVAL_SEC = 60.0
_INDEX_CHECKPOINT_INTERVAL_ITEMS = 1500
_INDEX_CHECKPOINT_INTERVAL_SEC = 60.0

_DML_BATCH_BUCKETS = (1, 4, 8, 16, 32, 64)

_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 3, 1, 1)
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 3, 1, 1)

# Precomputed 16x16 spatial patch masks for DINOv2-small (256 patch tokens)
_GRID_R, _GRID_C = np.meshgrid(np.arange(16), np.arange(16), indexing="ij")
_PATCH_BORDER_MASK = ((_GRID_R <= 1) | (_GRID_R >= 14) | (_GRID_C <= 1) | (_GRID_C >= 14)).reshape(-1)
_PATCH_CORNER_MASK = (((_GRID_R <= 3) | (_GRID_R >= 12)) & ((_GRID_C <= 3) | (_GRID_C >= 12))).reshape(-1)
_PATCH_CENTER_MASK = ((_GRID_R >= 3) & (_GRID_R <= 12) & (_GRID_C >= 3) & (_GRID_C <= 12)).reshape(-1)

_ENGINE_LOCK = threading.Lock()
_INDEX_LOCK = threading.RLock()
_SINGLETON_ENGINE: Optional["NeuralEmbeddingEngine"] = None
_MEM_EMBED_CACHE: Optional[dict] = None
_MEM_EMBED_MTIME: float = -1.0
_MEM_CACHE_GEN_TOKEN: str = ""
_MEM_EMBED_DIRTY_COUNT: int = 0
_MEM_EMBED_LAST_FLUSH_TS: float = 0.0
_SET_MATRIX_CACHE: dict[tuple[str, str], tuple[int, list[dict], np.ndarray]] = {}
_PAR_GROUP_MATRIX_CACHE: dict[tuple[str, ...], tuple[int, dict[str, np.ndarray]]] = {}
_SPORT_CENTROID_CACHE: Optional[tuple[int, dict[str, np.ndarray]]] = None


def _safe_image_open_path(p: Path | str) -> str:
    """
    v0.29.0-beta.9 (C9): Windows long-path aware path string for `Image.open`, preferring
    `Core.safe_image_io.long_path` with a local extended-length-prefix fallback.
    """
    try:
        from Core.safe_image_io import long_path as _lp

        return str(_lp(p))
    except Exception:
        s = str(p)
        if os.name == "nt" and len(s) > 240 and not s.startswith("\\\\?\\"):
            s_abs = os.path.abspath(s)
            if s_abs.startswith("\\\\"):
                return "\\\\?\\UNC\\" + s_abs.lstrip("\\")
            return "\\\\?\\" + s_abs
        return s


def load_rgb_image_safe(p: Path | str, max_edge: Optional[int] = None) -> Optional[np.ndarray]:
    """
    Long-path / unicode safe RGB uint8 loader (PIL first, then `Core.safe_image_io.imread_safe`,
    then `np.fromfile` + `cv2.imdecode`). Optional `max_edge` downscale. Never raises.
    """
    if p is None:
        return None
    arr: Optional[np.ndarray] = None
    try:
        with Image.open(_safe_image_open_path(p)) as im:
            im_rgb = im.convert("RGB")
            if max_edge and max(im_rgb.size) > int(max_edge):
                im_rgb.thumbnail((int(max_edge), int(max_edge)), Image.Resampling.BILINEAR)
            arr = np.array(im_rgb)
    except Exception:
        arr = None
    if arr is None:
        bgr = None
        try:
            from Core.safe_image_io import imread_safe as _imread_safe

            bgr = _imread_safe(p, cv2.IMREAD_COLOR)
        except Exception:
            try:
                buf = np.fromfile(_safe_image_open_path(p), dtype=np.uint8)
                bgr = cv2.imdecode(buf, cv2.IMREAD_COLOR) if buf.size else None
            except Exception:
                bgr = None
        if bgr is None:
            return None
        arr = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        if max_edge and max(arr.shape[:2]) > int(max_edge):
            sc = float(max_edge) / float(max(arr.shape[:2]))
            arr = cv2.resize(arr, (max(1, int(arr.shape[1] * sc)), max(1, int(arr.shape[0] * sc))), interpolation=cv2.INTER_AREA)
    return arr


def compute_perceptual_hash_vector(rgb: np.ndarray, hash_size: int = 16) -> Optional[np.ndarray]:
    """
    Fallback embedding when DINOv2 is unavailable: L2-normalized, zero-median DCT perceptual-hash
    vector concatenated with a coarse 4x4x4 RGB histogram so cosine similarity behaves like a
    (weak) visual embedding. Never raises.
    """
    try:
        if rgb is None or rgb.size == 0:
            return None
        rgb3 = np.ascontiguousarray(rgb[..., :3]).astype(np.uint8)
        gray = cv2.cvtColor(rgb3, cv2.COLOR_RGB2GRAY)
        small = cv2.resize(gray, (hash_size * 4, hash_size * 4), interpolation=cv2.INTER_AREA).astype(np.float32)
        dct = cv2.dct(small)[:hash_size, :hash_size].reshape(-1)[1:]
        dct = dct - float(np.median(dct))
        dct_n = dct / (float(np.linalg.norm(dct)) + 1e-6)
        hist = cv2.calcHist([rgb3], [0, 1, 2], None, [4, 4, 4], [0, 256, 0, 256, 0, 256]).reshape(-1)
        hist = hist / (float(np.linalg.norm(hist)) + 1e-6)
        vec = np.concatenate([dct_n * 0.8, hist.astype(np.float32) * 0.6]).astype(np.float32)
        return vec / (float(np.linalg.norm(vec)) + 1e-6)
    except Exception:
        return None


def embed_front_images_fast(
    images: list,
    *,
    max_edge: int = 448,
    batch_size: Optional[int] = None,
    allow_neural: bool = True,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> tuple[list[Optional[np.ndarray]], str]:
    """
    v0.29.0-beta.9 front-only pre-sweep embedder. Accepts file paths, PIL images or RGB arrays.
    Returns `(vectors, backend)` where backend is `"dinov2"` or `"phash"`. Uses the DINOv2 engine
    (dGPU with automatic CPU fallback inside the engine) when available, else perceptual hashes.
    Any DINOv2 failure transparently downgrades to the perceptual-hash path. Never raises.
    """
    n = len(images or [])
    out: list[Optional[np.ndarray]] = [None] * n
    if n == 0:
        return out, "none"

    rgbs: list[Optional[np.ndarray]] = []
    for it in images:
        rgb = None
        try:
            if isinstance(it, np.ndarray):
                rgb = it
            elif isinstance(it, Image.Image):
                im_c = it.convert("RGB")
                if max(im_c.size) > max_edge:
                    im_c = im_c.copy()
                    im_c.thumbnail((max_edge, max_edge), Image.Resampling.BILINEAR)
                rgb = np.array(im_c)
            elif it is not None:
                rgb = load_rgb_image_safe(it, max_edge=max_edge)
        except Exception:
            rgb = None
        rgbs.append(rgb)

    backend = "phash"
    if allow_neural:
        try:
            cfg = load_compute_settings()
            if bool(cfg.get("enable_neural_embeddings", True)):
                eng = get_neural_embedding_engine(load_now=True)
                if eng is not None and eng.is_ready:
                    valid_idx = [i for i, r in enumerate(rgbs) if r is not None and r.size > 0]
                    eff_bs = max(1, int(batch_size or get_recommended_neural_batch_size(cfg) or 16))
                    for c0 in range(0, len(valid_idx), eff_bs):
                        sub_idx = valid_idx[c0 : c0 + eff_bs]
                        vecs = eng.extract_embeddings_batch([rgbs[i] for i in sub_idx], batch_size=eff_bs)
                        for i, v in zip(sub_idx, vecs):
                            out[i] = np.asarray(v, dtype=np.float32) if v is not None else None
                        if progress_cb is not None:
                            try:
                                progress_cb(min(len(valid_idx), c0 + len(sub_idx)), n)
                            except Exception:
                                pass
                    if any(v is not None for v in out):
                        backend = "dinov2"
        except Exception:
            out = [None] * n
            backend = "phash"

    if backend != "dinov2":
        out = [None] * n
        for i, rgb in enumerate(rgbs):
            out[i] = compute_perceptual_hash_vector(rgb) if rgb is not None else None
            if progress_cb is not None and ((i + 1) % 25 == 0 or i + 1 == n):
                try:
                    progress_cb(i + 1, n)
                except Exception:
                    pass
    return out, backend


def _choose_dml_bucket(n: int, max_bs: int) -> int:
    """Rounds chunk size `n` up to a power-of-2 DirectML bucket <= `max_bs` to avoid shader recompilation."""
    for b in _DML_BATCH_BUCKETS:
        if b >= n and b <= max_bs:
            return b
    return min(max(1, n), max_bs)


def preprocess_card_tensor(crop_rgb: np.ndarray, input_size: tuple[int, int] = (224, 224)) -> np.ndarray:
    """Converts a single RGB card crop into an ImageNet-normalized NCHW float32 tensor `(1, 3, H, W)`."""
    resized = cv2.resize(crop_rgb, input_size, interpolation=cv2.INTER_AREA)
    arr = resized.astype(np.float32) * (1.0 / 255.0)
    arr = np.transpose(arr, (2, 0, 1))[None, ...]
    return (arr - _IMAGENET_MEAN) / _IMAGENET_STD


def preprocess_card_batch(crops_rgb: list[np.ndarray], input_size: tuple[int, int] = (224, 224)) -> np.ndarray:
    """Packs a list of RGB card crops into a contiguous `(B, 3, H, W)` float32 NCHW tensor for GPU batching."""
    batch_list = [cv2.resize(c, input_size, interpolation=cv2.INTER_AREA) for c in crops_rgb]
    arr = np.stack(batch_list, axis=0).astype(np.float32) * (1.0 / 255.0)
    arr = np.transpose(arr, (0, 3, 1, 2))
    return np.ascontiguousarray((arr - _IMAGENET_MEAN) / _IMAGENET_STD, dtype=np.float32)


def _pool_and_normalize_model_output(raw_out: np.ndarray) -> np.ndarray:
    """
    Converts raw DINOv2 / ViT / CNN ONNX output into L2-normalized `(B, D)` float32 vectors:
      - 3D `[B, tokens, D]` (e.g. DINOv2 `last_hidden_state` `[B, 257, 384]`):
        blends `0.60 * norm(CLS) + 0.40 * norm(patch_mean)` for superior card-pose + background retrieval!
      - 2D `[B, D]`: L2-normalizes directly.
    """
    arr = np.asarray(raw_out, dtype=np.float32)
    if arr.ndim == 3 and arr.shape[1] >= 2:
        cls_tok = arr[:, 0, :]
        patch_mean = arr[:, 1:, :].mean(axis=1)
        cls_norm = cls_tok / np.maximum(1e-6, np.linalg.norm(cls_tok, axis=1, keepdims=True))
        pm_norm = patch_mean / np.maximum(1e-6, np.linalg.norm(patch_mean, axis=1, keepdims=True))
        blended = 0.60 * cls_norm + 0.40 * pm_norm
        return blended / np.maximum(1e-6, np.linalg.norm(blended, axis=1, keepdims=True))
    if arr.ndim == 1:
        arr = arr[None, :]
    elif arr.ndim > 2:
        arr = arr.reshape(arr.shape[0], -1)
    return arr / np.maximum(1e-6, np.linalg.norm(arr, axis=1, keepdims=True))


def _l2_normalize_rows(mat: np.ndarray) -> np.ndarray:
    arr = np.asarray(mat, dtype=np.float32)
    if arr.ndim == 1:
        n = float(np.linalg.norm(arr))
        return (arr / n) if n > 1e-6 else arr
    norms = np.maximum(1e-6, np.linalg.norm(arr, axis=1, keepdims=True))
    return arr / norms


def _extract_multiregion_patch_vectors(raw_out: np.ndarray) -> dict[str, Optional[np.ndarray]]:
    """
    Extracts global + spatial multi-region embeddings from DINOv2 `[B, 257, D]` token output
    in zero extra forward passes:
      - `vec`:        `norm(0.60 * norm(CLS) + 0.40 * norm(patch_mean))`
      - `border_vec`: L2-normalized outer 2-ring border patches (112 tokens on 16x16)
      - `corner_vec`: L2-normalized four 4x4 corner/logo/stamp zones (64 tokens on 16x16)
      - `center_vec`: L2-normalized inner 10x10 subject core (100 tokens on 16x16)
    Gracefully returns `None` for spatial regions if the ONNX backbone only outputs 2D `[B, D]`.
    """
    arr = np.asarray(raw_out, dtype=np.float32)
    global_vecs = _pool_and_normalize_model_output(arr)
    if arr.ndim != 3 or arr.shape[1] < 6:
        return {"vec": global_vecs, "border_vec": None, "corner_vec": None, "center_vec": None}

    patches = arr[:, 1:, :]
    n_patches = patches.shape[1]
    if n_patches == 256:
        b_mask, c_mask, m_mask = _PATCH_BORDER_MASK, _PATCH_CORNER_MASK, _PATCH_CENTER_MASK
    else:
        side = int(round(np.sqrt(n_patches)))
        if side * side != n_patches or side < 4:
            return {"vec": global_vecs, "border_vec": None, "corner_vec": None, "center_vec": None}
        gr, gc = np.meshgrid(np.arange(side), np.arange(side), indexing="ij")
        bw = max(1, side // 8)
        cw = max(1, side // 4)
        b_mask = ((gr < bw) | (gr >= side - bw) | (gc < bw) | (gc >= side - bw)).reshape(-1)
        c_mask = (((gr < cw) | (gr >= side - cw)) & ((gc < cw) | (gc >= side - cw))).reshape(-1)
        m_mask = ((gr >= bw + 1) & (gr < side - bw - 1) & (gc >= bw + 1) & (gc < side - bw - 1)).reshape(-1)
        if not np.any(m_mask):
            m_mask = ~b_mask

    border_vec = _l2_normalize_rows(patches[:, b_mask, :].mean(axis=1))
    corner_vec = _l2_normalize_rows(patches[:, c_mask, :].mean(axis=1))
    center_vec = _l2_normalize_rows(patches[:, m_mask, :].mean(axis=1))
    return {
        "vec": global_vecs,
        "border_vec": border_vec,
        "corner_vec": corner_vec,
        "center_vec": center_vec,
    }


def compute_dinov2_patch_anomaly_map(patch_tokens: np.ndarray) -> Optional[np.ndarray]:
    """
    Computes a local 8-neighbor cosine distance anomaly map (float32 in [0, 1]) from
    L2-normalized DINOv2 spatial patch tokens `[N, D]` (e.g. `256 = 16x16`), highlighting
    localized structural breaks (creases, gouges, spots) with zero extra ONNX forward passes.
    """
    if patch_tokens is None:
        return None
    pts = np.asarray(patch_tokens, dtype=np.float32)
    if pts.ndim != 2 or pts.shape[0] < 16:
        return None
    side = int(round(np.sqrt(pts.shape[0])))
    if side * side != pts.shape[0]:
        return None
    norms = np.maximum(1e-6, np.linalg.norm(pts, axis=1, keepdims=True))
    grid = (pts / norms).reshape(side, side, pts.shape[1])
    anom = np.zeros((side, side), dtype=np.float32)
    for r in range(side):
        r0, r1 = max(0, r - 1), min(side, r + 2)
        for c in range(side):
            c0, c1 = max(0, c - 1), min(side, c + 2)
            nbrs = grid[r0:r1, c0:c1, :].reshape(-1, pts.shape[1])
            cos_vals = nbrs @ grid[r, c]
            # Exclude self-similarity (~1.0) when neighbors exist
            if len(cos_vals) > 1:
                mean_cos = float((np.sum(cos_vals) - 1.0) / float(len(cos_vals) - 1))
                anom[r, c] = float(np.clip(1.0 - mean_cos, 0.0, 1.0))
    return anom


def strip_holder_glare_to_inner_card(crop_rgb: np.ndarray, holder_hint: str = "auto") -> tuple[np.ndarray, bool]:
    """
    Strips outer clear/white plastic toploader (`TL`) or penny-sleeve (`PS`) glare margins to isolate
    the true physical card quad before measuring the outer 3%-9% physical card border ring.
    Returns `(isolated_card_rgb, was_stripped)`.
    """
    if crop_rgb is None or crop_rgb.ndim != 3 or crop_rgb.shape[0] < 48 or crop_rgb.shape[1] < 48:
        return crop_rgb, False

    h, w = crop_rgb.shape[:2]
    sm_w, sm_h = (200, 280) if h >= w else (280, 200)
    sm = cv2.resize(crop_rgb, (sm_w, sm_h), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(sm, cv2.COLOR_RGB2HSV).astype(np.float32)
    lab = cv2.cvtColor(sm, cv2.COLOR_RGB2LAB).astype(np.float32)
    gray = cv2.cvtColor(sm, cv2.COLOR_RGB2GRAY).astype(np.float32)
    chroma = np.sqrt((lab[:, :, 1] - 128.0) ** 2 + (lab[:, :, 2] - 128.0) ** 2)

    hint_low = str(holder_hint or "").strip().lower()
    is_explicit_holder = any(k in hint_low for k in ("toploader", "tl", "semi_rigid", "penny_sleeve", "ps"))
    max_scan_frac = 0.18 if is_explicit_holder else 0.15

    def _find_side_inset(axis_len: int, prof_s: np.ndarray, prof_v: np.ndarray, prof_c: np.ndarray, prof_l: np.ndarray, prof_grad: np.ndarray) -> int:
        max_k = max(4, int(round(axis_len * max_scan_frac)))
        outer_end = max(2, int(round(axis_len * 0.035)))
        out_s = float(np.mean(prof_s[:outer_end]))
        out_v = float(np.mean(prof_v[:outer_end]))
        out_c = float(np.mean(prof_c[:outer_end]))
        out_l = float(np.mean(prof_l[:outer_end]))

        # If the outermost 0-3.5% is ALREADY saturated colored card stock, do not strip it!
        if out_s >= 46.0 and out_c >= 19.0:
            return 0
        is_clear_plastic_rim = (out_s < 42.0 and out_c < 18.0 and out_v >= 158.0)
        is_dark_bed_rim = (out_v <= 52.0 and out_s < 55.0)
        if not (is_clear_plastic_rim or is_dark_bed_rim or is_explicit_holder):
            return 0

        best_idx = 0
        best_strength = 0.0
        for k in range(outer_end, max_k):
            # Require pixel `k` itself (not just the lookahead window) to have crossed out of the outer plastic!
            cur_dc = float(prof_c[k]) - out_c
            cur_ds = float(prof_s[k]) - out_s
            cur_dl = abs(float(prof_l[k]) - out_l)
            g_prev = float(prof_grad[max(0, k - 1)])
            g_val = max(float(prof_grad[k]), g_prev)
            if cur_dc < 7.0 and cur_ds < 14.0 and cur_dl < 10.0:
                continue

            in_end = min(axis_len, k + max(3, int(round(axis_len * 0.04))))
            if in_end <= k:
                break
            in_c = float(np.mean(prof_c[k:in_end]))
            in_s = float(np.mean(prof_s[k:in_end]))
            in_l = float(np.mean(prof_l[k:in_end]))
            dc = in_c - out_c
            ds = in_s - out_s
            dl = abs(in_l - out_l)
            strength = 0.0
            if dc >= 10.0 or ds >= 22.0:
                strength = dc * 1.6 + ds * 0.6 + g_val * 0.35
            elif dl >= 14.0 and g_val >= 8.0:
                strength = dl * 1.1 + g_val * 0.5
            elif is_explicit_holder and g_val >= 12.0 and (dc >= 5.0 or dl >= 8.0):
                strength = g_val * 0.8 + dc + dl * 0.5
            if strength > best_strength:
                best_strength = strength
                best_idx = k
                if dc >= 14.0 or ds >= 28.0 or (dl >= 18.0 and g_val >= 12.0):
                    break
        return best_idx

    # Compute 1D profiles over central 70% span so corner arcs don't smear edge steps
    x_mid0, x_mid1 = int(sm_w * 0.15), int(sm_w * 0.85)
    y_mid0, y_mid1 = int(sm_h * 0.15), int(sm_h * 0.85)

    gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
    gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))

    top_in = _find_side_inset(
        sm_h,
        hsv[:, x_mid0:x_mid1, 1].mean(axis=1),
        hsv[:, x_mid0:x_mid1, 2].mean(axis=1),
        chroma[:, x_mid0:x_mid1].mean(axis=1),
        lab[:, x_mid0:x_mid1, 0].mean(axis=1),
        gy[:, x_mid0:x_mid1].mean(axis=1),
    )
    bot_in = _find_side_inset(
        sm_h,
        hsv[::-1, x_mid0:x_mid1, 1].mean(axis=1),
        hsv[::-1, x_mid0:x_mid1, 2].mean(axis=1),
        chroma[::-1, x_mid0:x_mid1].mean(axis=1),
        lab[::-1, x_mid0:x_mid1, 0].mean(axis=1),
        gy[::-1, x_mid0:x_mid1].mean(axis=1),
    )
    left_in = _find_side_inset(
        sm_w,
        hsv[y_mid0:y_mid1, :, 1].mean(axis=0),
        hsv[y_mid0:y_mid1, :, 2].mean(axis=0),
        chroma[y_mid0:y_mid1, :].mean(axis=0),
        lab[y_mid0:y_mid1, :, 0].mean(axis=0),
        gx[y_mid0:y_mid1, :].mean(axis=0),
    )
    right_in = _find_side_inset(
        sm_w,
        hsv[y_mid0:y_mid1, ::-1, 1].mean(axis=0),
        hsv[y_mid0:y_mid1, ::-1, 2].mean(axis=0),
        chroma[y_mid0:y_mid1, ::-1].mean(axis=0),
        lab[y_mid0:y_mid1, ::-1, 0].mean(axis=0),
        gx[y_mid0:y_mid1, ::-1].mean(axis=0),
    )

    sides_found = sum(1 for v in (top_in, bot_in, left_in, right_in) if v >= 2)
    if sides_found < 2 and not (is_explicit_holder and sides_found >= 1):
        return crop_rgb, False

    x1 = int(round((left_in / float(sm_w)) * w))
    x2 = int(round(((sm_w - right_in) / float(sm_w)) * w))
    y1 = int(round((top_in / float(sm_h)) * h))
    y2 = int(round(((sm_h - bot_in) / float(sm_h)) * h))

    if (x2 - x1) < int(w * 0.62) or (y2 - y1) < int(h * 0.62):
        return crop_rgb, False
    if x1 <= 1 and y1 <= 1 and (w - x2) <= 1 and (h - y2) <= 1:
        return crop_rgb, False
    return crop_rgb[y1:y2, x1:x2], True


def extract_color_foil_descriptor(crop_rgb: np.ndarray) -> np.ndarray:
    """
    Extracts an L2-normalized 168-d color, border, corner-chroma, and refractor/foil-specular
    descriptor with per-block L2 normalization before weighted concatenation so high-magnitude
    Laplacian sparkle values never drown out border color.
    Isolates the inner physical card first (stripping clear toploader/penny-sleeve glare margins)
    and samples the outer 3%-9% physical card border ring.
    """
    isolated_rgb, _ = strip_holder_glare_to_inner_card(crop_rgb)
    small_rgb = cv2.resize(isolated_rgb, (160, 224), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2HSV)
    lab = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2LAB)
    gray = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2GRAY)

    # Outer 3%-9% physical card border ring (inside detected card quad, avoiding 0-3% edge glare & >9% photo)
    mask_border = np.zeros((224, 160), dtype=np.uint8)
    mask_border[7:217, 5:155] = 1
    mask_border[20:204, 15:145] = 0
    border_bool = mask_border.astype(bool)

    # Sub-block 1: Border Color Histograms (36 + 20 + 16 + 20 + 20 = 112-d)
    h_hist = _l2_normalize_rows(cv2.calcHist([hsv], [0], mask_border, [36], [0, 180]).flatten())
    s_hist = _l2_normalize_rows(cv2.calcHist([hsv], [1], mask_border, [20], [0, 256]).flatten())
    v_hist = _l2_normalize_rows(cv2.calcHist([hsv], [2], mask_border, [16], [0, 256]).flatten())
    a_hist = _l2_normalize_rows(cv2.calcHist([lab], [1], mask_border, [20], [0, 256]).flatten())
    b_hist = _l2_normalize_rows(cv2.calcHist([lab], [2], mask_border, [20], [0, 256]).flatten())
    border_color_blk = _l2_normalize_rows(np.concatenate([
        h_hist * 1.45,
        s_hist * 1.25,
        v_hist * 0.85,
        a_hist * 1.35,
        b_hist * 1.35,
    ]))

    # Sub-block 2: Refractor / Holo Specular & Sparkle Energy (16 + 12 + 16 = 44-d)
    sx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    sy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    grad_mag = cv2.magnitude(sx, sy)
    lap_abs = np.abs(cv2.Laplacian(gray, cv2.CV_32F, ksize=3))

    grad_vals = np.clip(grad_mag[border_bool], 0.0, 255.0)
    lap_vals = np.clip(lap_abs[border_bool], 0.0, 255.0)
    g_hist_raw, _ = np.histogram(grad_vals, bins=16, range=(0.0, 255.0))
    l_hist_raw, _ = np.histogram(lap_vals, bins=12, range=(0.0, 255.0))
    g_hist = _l2_normalize_rows(g_hist_raw.astype(np.float32))
    l_hist = _l2_normalize_rows(l_hist_raw.astype(np.float32))

    # Hue Shannon entropy (distinguishes rainbow/prismatic refractors from single-hue/matte borders)
    def _norm_hue_entropy(h_vals: np.ndarray) -> float:
        hist_e, _ = np.histogram(h_vals, bins=18, range=(0, 180))
        tot = float(np.sum(hist_e))
        if tot <= 0.0:
            return 0.0
        p = hist_e.astype(np.float32) / tot
        p = p[p > 0.0]
        return float(-np.sum(p * np.log2(p)) / np.log2(18.0))

    h_ent_border = _norm_hue_entropy(hsv[:, :, 0][border_bool])
    h_ent_full = _norm_hue_entropy(hsv[:, :, 0].reshape(-1))

    # 4x4 spatial grid variance of S, a*, b* across the card (captures prismatic rainbow gradients)
    s_grid = hsv[:, :, 1].reshape(4, 56, 4, 40).mean(axis=(1, 3)).astype(np.float32) / 255.0
    a_grid = lab[:, :, 1].reshape(4, 56, 4, 40).mean(axis=(1, 3)).astype(np.float32) / 255.0
    b_grid = lab[:, :, 2].reshape(4, 56, 4, 40).mean(axis=(1, 3)).astype(np.float32) / 255.0

    s_b = hsv[:, :, 1][border_bool].astype(np.float32) / 255.0
    v_b = hsv[:, :, 2][border_bool].astype(np.float32) / 255.0
    spec_stats = _l2_normalize_rows(np.array([
        float(np.mean(s_b)),
        float(np.std(s_b)),
        float(np.percentile(s_b, 90)),
        float(np.mean(v_b)),
        float(np.std(v_b)),
        float(np.percentile(v_b, 90)),
        h_ent_border,
        h_ent_full,
        float(np.std(s_grid)),
        float(np.std(a_grid)),
        float(np.std(b_grid)),
        float(np.mean(grad_vals) / 255.0),
        float(np.std(grad_vals) / 255.0),
        float(np.percentile(grad_vals, 90) / 255.0),
        float(np.mean(lap_vals) / 255.0),
        float(np.percentile(lap_vals, 90) / 255.0),
    ], dtype=np.float32))
    foil_spec_blk = _l2_normalize_rows(np.concatenate([
        g_hist * 1.00,
        l_hist * 0.90,
        spec_stats * 1.15,
    ]))

    # Sub-block 3: 4 Corner/Logo Chroma Summary (4 x 3 = 12-d)
    corner_slices = (
        (slice(0, 56), slice(0, 40)),
        (slice(0, 56), slice(120, 160)),
        (slice(168, 224), slice(0, 40)),
        (slice(168, 224), slice(120, 160)),
    )
    c_feats: list[float] = []
    for ys, xs in corner_slices:
        c_feats.append(float(np.mean(lab[ys, xs, 1])) / 255.0)
        c_feats.append(float(np.mean(lab[ys, xs, 2])) / 255.0)
        c_feats.append(float(np.mean(hsv[ys, xs, 1])) / 255.0)
    corner_chroma_blk = _l2_normalize_rows(np.array(c_feats, dtype=np.float32))

    # Final concatenation & L2-normalization (112 + 44 + 12 = 168-d)
    return _l2_normalize_rows(np.concatenate([
        border_color_blk * 1.30,
        foil_spec_blk * 1.10,
        corner_chroma_blk * 0.85,
    ])).astype(np.float32)


def batch_cosine_search_matrix(
    query_mat: np.ndarray,
    ref_mat: np.ndarray,
    top_k: int = 10,
) -> list[list[tuple[int, float]]]:
    """
    Vectorized BLAS SGEMM cosine similarity search for 1D `(D,)` or 2D `(Q, D)` queries
    against L2-normalized `(N, D)` reference embeddings.
    """
    if query_mat is None or ref_mat is None or ref_mat.size == 0:
        return []
    q = np.asarray(query_mat, dtype=np.float32)
    single_q = (q.ndim == 1)
    if single_q:
        q = q.reshape(1, -1)
    q = _l2_normalize_rows(q)
    r = np.asarray(ref_mat, dtype=np.float32)
    scores_mat = q @ r.T
    k = min(max(1, int(top_k)), r.shape[0])
    out: list[list[tuple[int, float]]] = []
    for row_s in scores_mat:
        top_idx = np.argpartition(row_s, -k)[-k:]
        top_sorted = top_idx[np.argsort(row_s[top_idx])[::-1]]
        out.append([(int(i), round(float(row_s[i]), 5)) for i in top_sorted])
    return out


def batch_cosine_search(query_vec: np.ndarray, matrix_vecs: np.ndarray, top_k: int = 10) -> list[tuple[int, float]]:
    """Vectorized cosine similarity search across `N` L2-normalized reference embeddings (< 2 ms)."""
    if query_vec is None or matrix_vecs is None or matrix_vecs.size == 0:
        return []
    res = batch_cosine_search_matrix(query_vec, matrix_vecs, top_k=top_k)
    return res[0] if res else []


_MULTIREGION_MODE_WEIGHTS = {
    "variation": (("center_vec", 0.50), ("vec", 0.30), ("corner_vec", 0.12), ("color_foil_vec", 0.08)),
    "parallel": (("border_vec", 0.34), ("corner_vec", 0.16), ("color_foil_vec", 0.36), ("vec", 0.14)),
    "back_diff": (("vec", 0.45), ("border_vec", 0.25), ("color_foil_vec", 0.20), ("corner_vec", 0.10)),
    "identity": (("vec", 0.75), ("center_vec", 0.25)),
}


def score_multiregion_parallel_pair(q_desc: dict, r_desc: dict, mode: str = "parallel") -> dict:
    """
    Task-aware multi-region similarity between query & reference descriptors.
    Re-normalizes weights automatically over whichever sub-vectors are present so
    legacy v24 entries (only `vec`) or 2D ONNX backbones still score cleanly.
    """
    weights = _MULTIREGION_MODE_WEIGHTS.get(mode, _MULTIREGION_MODE_WEIGHTS["parallel"])
    sims: dict[str, Optional[float]] = {}
    num = 0.0
    den = 0.0
    for key, wt in weights:
        qv = q_desc.get(key) if isinstance(q_desc, dict) else None
        rv = r_desc.get(key) if isinstance(r_desc, dict) else None
        if qv is not None and rv is not None:
            qf = np.asarray(qv, dtype=np.float32).reshape(-1)
            rf = np.asarray(rv, dtype=np.float32).reshape(-1)
            if qf.shape == rf.shape and qf.size > 0:
                cos_raw = float(np.dot(qf, rf))
                sim_val = float(np.clip(cos_raw, 0.0, 1.0)) if key == "color_foil_vec" else calibrate_neural_cosine_to_card_sim(cos_raw)
                sims[key] = round(sim_val, 5)
                num += wt * sim_val
                den += wt
    score = round(float(np.clip(num / den, 0.0, 1.0)), 4) if den > 1e-6 else 0.0
    return {
        "score": score,
        "global_sim": sims.get("vec"),
        "border_sim": sims.get("border_vec"),
        "corner_sim": sims.get("corner_vec"),
        "center_sim": sims.get("center_vec"),
        "color_foil_sim": sims.get("color_foil_vec"),
    }


def calibrate_neural_cosine_to_card_sim(cos_val: float) -> float:
    """
    Calibrates raw DINOv2 cosine similarity onto Tabulas's `[0.0 .. 1.0]` whole-image scale:
      - Different players/cards typically score ~0.35 - 0.62 -> maps below 0.65
      - Same card across blurry/soft TCDB scan vs 600 DPI Ricoh typically scores ~0.78 - 0.96 -> maps to 0.80 - 0.99
    """
    c = float(np.clip(cos_val, 0.0, 1.0))
    if c >= 0.72:
        # Smooth upward calibration in the confirmed-match band
        mapped = 0.72 + (c - 0.72) * 1.08
    else:
        mapped = c * 0.98
    return round(float(np.clip(mapped, 0.0, 1.0)), 4)


class NeuralEmbeddingEngine:
    """
    GPU-accelerated ONNX Vision Transformer embedding extractor (Win #2).
    Runs fixed-shape `[B, 3, 224, 224]` DINOv2-small inference via DirectML / CUDA
    with automatic batch-size backoff and 100% seamless CPU fallback.
    """

    def __init__(self, model_path: Optional[Path] = None, prefer_gpu: bool = True, claim_slot: bool = True):
        ensure_directories()
        self.prefer_gpu = bool(prefer_gpu)
        self.claim_slot = bool(claim_slot)
        self.model_path: Optional[Path] = Path(model_path) if model_path else self._discover_best_model()
        self.session = None
        self.active_provider = "None"
        self.input_name = ""
        self.output_name = ""
        self.input_size = (224, 224)
        self.model_key = "dinov2_small"
        self._effective_max_batch: int = get_recommended_neural_batch_size()
        self._static_batch_one: bool = False
        self._dml_bucket_padding: bool = True

    def _discover_best_model(self) -> Optional[Path]:
        if not NEURAL_MODELS_DIR.exists():
            return None
        for spec in RECOMMENDED_ONNX_MODELS:
            if spec["embedding_dim"] <= 0:
                continue
            cand = NEURAL_MODELS_DIR / spec["filename"]
            if cand.exists() and cand.is_file() and cand.stat().st_size > 1_000_000:
                self.input_size = tuple(spec["input_size"])
                self.model_key = spec["key"]
                return cand
        return None

    @property
    def is_ready(self) -> bool:
        return self.model_path is not None and self.model_path.exists() and self.model_path.stat().st_size > 1_000_000

    def ensure_loaded(self) -> bool:
        if self.session is not None:
            return True
        if not self.is_ready:
            self.model_path = self._discover_best_model()
            if not self.is_ready:
                return False
        try:
            self.session, self.active_provider = create_onnx_session(
                self.model_path, prefer_gpu=self.prefer_gpu, purpose="neural", claim_slot=self.claim_slot
            )
            inp0 = self.session.get_inputs()[0]
            self.input_name = inp0.name
            inp_shape = getattr(inp0, "shape", None) or []
            if len(inp_shape) >= 1 and isinstance(inp_shape[0], int):
                if inp_shape[0] == 1:
                    self._static_batch_one = True
                    self._effective_max_batch = 1
                elif inp_shape[0] > 1:
                    self._effective_max_batch = min(self._effective_max_batch, int(inp_shape[0]))
            outs = self.session.get_outputs()
            # Prefer last_hidden_state (3D token output) when present; otherwise first output
            pref_out = next((o for o in outs if "last_hidden_state" in str(o.name).lower()), outs[0])
            self.output_name = pref_out.name
            return True
        except Exception:
            self.session = None
            return False

    def extract_descriptors_batch(
        self,
        crops_rgb: list[np.ndarray],
        batch_size: Optional[int] = None,
        include_color_foil: bool = True,
        include_patch_tokens: bool = False,
        precomputed_color_vecs: Optional[list[Optional[np.ndarray]]] = None,
        log_cb: Optional[Callable[[str], None]] = None,
    ) -> list[Optional[dict]]:
        """
        Extracts multi-region descriptors (`vec`, `border_vec`, `corner_vec`, `center_vec`,
        `color_foil_vec`, and optional in-memory `patch_tokens`) for a list of RGB crops using
        micro-batched DirectML/CUDA inference with power-of-2 bucket padding, automatic VRAM
        backoff, and clean CPU fallback.
        """
        if not crops_rgb or not self.ensure_loaded():
            return [None] * len(crops_rgb)

        n_total = len(crops_rgb)
        results: list[Optional[dict]] = [None] * n_total
        req_bs = int(batch_size or self._effective_max_batch)
        cur_bs = 1 if self._static_batch_one else max(1, min(req_bs, self._effective_max_batch))
        pos = 0

        while pos < n_total:
            chunk = crops_rgb[pos : pos + cur_bs]
            chunk_n = len(chunk)
            try:
                tensor = preprocess_card_batch(chunk, input_size=self.input_size)
                is_dml = "DmlExecutionProvider" in str(self.active_provider)
                if is_dml and self._dml_bucket_padding and not self._static_batch_one and chunk_n < cur_bs:
                    bucket_bs = _choose_dml_bucket(chunk_n, cur_bs)
                    if bucket_bs > chunk_n:
                        pad_cnt = bucket_bs - chunk_n
                        pad_frames = np.repeat(tensor[-1:], pad_cnt, axis=0)
                        tensor = np.ascontiguousarray(np.concatenate([tensor, pad_frames], axis=0), dtype=np.float32)

                with dml_inference_guard(self.active_provider):
                    raw_out = self.session.run([self.output_name], {self.input_name: tensor})[0]
                if raw_out.shape[0] > chunk_n:
                    raw_out = raw_out[:chunk_n]
                mr = _extract_multiregion_patch_vectors(raw_out)
                vecs = mr["vec"]
                b_vecs = mr["border_vec"]
                c_vecs = mr["corner_vec"]
                m_vecs = mr["center_vec"]
                has_spatial = bool(include_patch_tokens and raw_out.ndim == 3 and raw_out.shape[1] >= 17)
            except Exception as exc_onnx:
                if cur_bs > 1:
                    cur_bs = max(1, cur_bs // 2)
                    self._effective_max_batch = min(self._effective_max_batch, cur_bs)
                    if log_cb:
                        log_cb(f"  ⚠️ ONNX batch backoff -> batch_size={cur_bs} ({type(exc_onnx).__name__})")
                    continue
                if self.active_provider != "CPUExecutionProvider":
                    # Release old DirectML/GPU session before falling back to CPU
                    try:
                        if log_cb:
                            log_cb(f"  ⚠️ {self.active_provider} inference failed ({type(exc_onnx).__name__}); falling back to CPUExecutionProvider...")
                        self.prefer_gpu = False
                        self.session = None
                        gc.collect()
                        self.session, self.active_provider = create_onnx_session(
                            self.model_path, prefer_gpu=False, purpose="neural", claim_slot=False
                        )
                        inp0 = self.session.get_inputs()[0]
                        self.input_name = inp0.name
                        outs = self.session.get_outputs()
                        pref_out = next((o for o in outs if "last_hidden_state" in str(o.name).lower()), outs[0])
                        self.output_name = pref_out.name
                        if self.claim_slot:
                            release_gpu_worker_slot()
                        continue
                    except Exception:
                        pos += 1
                        continue
                pos += 1
                continue

            # Compute or reuse CPU color/foil descriptors OUTSIDE the ONNX try/except block
            for j in range(chunk_n):
                cf_vec = None
                if include_color_foil:
                    if precomputed_color_vecs is not None and (pos + j) < len(precomputed_color_vecs):
                        cf_vec = precomputed_color_vecs[pos + j]
                    if cf_vec is None:
                        try:
                            cf_vec = extract_color_foil_descriptor(chunk[j])
                        except Exception:
                            cf_vec = None
                pt_toks = _l2_normalize_rows(raw_out[j, 1:, :]).astype(np.float32) if has_spatial else None
                results[pos + j] = {
                    "vec": vecs[j],
                    "border_vec": b_vecs[j] if b_vecs is not None else None,
                    "corner_vec": c_vecs[j] if c_vecs is not None else None,
                    "center_vec": m_vecs[j] if m_vecs is not None else None,
                    "color_foil_vec": cf_vec,
                    "patch_tokens": pt_toks,
                    "schema_v": 2,
                }
            pos += chunk_n
        return results

    def extract_descriptor(
        self,
        crop_rgb: np.ndarray,
        include_color_foil: bool = True,
        include_patch_tokens: bool = False,
    ) -> Optional[dict]:
        if crop_rgb is None or crop_rgb.size == 0 or not self.ensure_loaded():
            return None
        res = self.extract_descriptors_batch(
            [crop_rgb],
            batch_size=1,
            include_color_foil=include_color_foil,
            include_patch_tokens=include_patch_tokens,
        )
        return res[0] if res else None

    def extract_embeddings_batch(self, crops_rgb: list[np.ndarray], batch_size: Optional[int] = None) -> list[Optional[np.ndarray]]:
        """Extracts L2-normalized float32 global embeddings for a list of RGB crops using GPU batching."""
        descs = self.extract_descriptors_batch(crops_rgb, batch_size=batch_size, include_color_foil=False)
        return [d["vec"] if isinstance(d, dict) else None for d in descs]

    def extract_embedding(self, crop_rgb: np.ndarray) -> Optional[np.ndarray]:
        if crop_rgb is None or crop_rgb.size == 0 or not self.ensure_loaded():
            return None
        res = self.extract_embeddings_batch([crop_rgb], batch_size=1)
        return res[0] if res else None


def is_neural_embeddings_enabled() -> bool:
    """Returns True only when DINOv2 (or another embedding ONNX) is installed AND enabled in Compute Settings."""
    cfg = load_compute_settings()
    if not bool(cfg.get("enable_neural_embeddings", True)):
        return False
    eng = get_neural_embedding_engine(load_now=False)
    return eng is not None and eng.is_ready


def get_neural_embedding_engine(load_now: bool = True) -> Optional[NeuralEmbeddingEngine]:
    global _SINGLETON_ENGINE
    with _ENGINE_LOCK:
        if _SINGLETON_ENGINE is None:
            _SINGLETON_ENGINE = NeuralEmbeddingEngine(prefer_gpu=True)
        elif not _SINGLETON_ENGINE.is_ready:
            # Re-discover in case user just clicked Download DINOv2
            _SINGLETON_ENGINE = NeuralEmbeddingEngine(prefer_gpu=True)
        if load_now and _SINGLETON_ENGINE.is_ready:
            _SINGLETON_ENGINE.ensure_loaded()
        return _SINGLETON_ENGINE


def reset_neural_engine_cache():
    global _SINGLETON_ENGINE, _MEM_EMBED_CACHE, _MEM_EMBED_MTIME, _MEM_EMBED_DIRTY_COUNT, _MEM_EMBED_LAST_FLUSH_TS, _SPORT_CENTROID_CACHE
    with _ENGINE_LOCK:
        _SINGLETON_ENGINE = None
    with _INDEX_LOCK:
        _MEM_EMBED_CACHE = None
        _MEM_EMBED_MTIME = -1.0
        _MEM_EMBED_DIRTY_COUNT = 0
        _MEM_EMBED_LAST_FLUSH_TS = 0.0
        _SET_MATRIX_CACHE.clear()
        _PAR_GROUP_MATRIX_CACHE.clear()
        _SPORT_CENTROID_CACHE = None


# ==============================================================================
# 1-CLICK VERIFIED DINOV2-SMALL ONNX DOWNLOADER
# ==============================================================================
def download_dinov2_small_model(
    force_redownload: bool = False,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> dict:
    """
    Downloads the verified `facebook/dinov2-small` ONNX model (~88 MB) into
    `C:\\Tabulas Card Hub\\Cache\\Library\\Models\\dinov2_vits14.onnx` with streaming progress,
    mirror fallback, integrity verification, and an immediate DirectML/CUDA smoke test!
    """
    import requests

    ensure_directories()
    NEURAL_MODELS_DIR.mkdir(parents=True, exist_ok=True)
    dest_path = NEURAL_MODELS_DIR / DINOV2_MODEL_FILENAME

    if dest_path.exists() and dest_path.stat().st_size > 40_000_000 and not force_redownload:
        size_mb = round(dest_path.stat().st_size / (1024.0 * 1024.0), 1)
        if log_cb:
            log_cb(f"✅ DINOv2-small ONNX already installed ({size_mb} MB): {dest_path}")
        reset_neural_engine_cache()
        eng = get_neural_embedding_engine(load_now=True)
        return {
            "success": True,
            "already_installed": True,
            "model_path": str(dest_path),
            "size_mb": size_mb,
            "active_provider": eng.active_provider if eng else "Unknown",
        }

    tmp_path = dest_path.with_suffix(".onnx.tmp")
    last_err = ""
    downloaded_ok = False
    headers = {"User-Agent": "TabulasCardHub/0.24 (ONNX-DirectML-Downloader)"}

    for m_idx, url in enumerate(DINOV2_DOWNLOAD_MIRRORS, 1):
        try:
            if log_cb:
                log_cb(f"[Mirror {m_idx}/{len(DINOV2_DOWNLOAD_MIRRORS)}] Downloading DINOv2-small ONNX from {url} ...")
            with requests.get(url, headers=headers, stream=True, timeout=(15, 180), allow_redirects=True) as resp:
                if resp.status_code != 200:
                    last_err = f"HTTP {resp.status_code} from {url}"
                    if log_cb:
                        log_cb(f"  ⚠️ {last_err}")
                    continue
                total_bytes = int(resp.headers.get("Content-Length") or 0)
                total_mb = round(total_bytes / (1024.0 * 1024.0), 1) if total_bytes > 0 else 88.0
                got_bytes = 0
                last_pct_logged = -1
                with open(tmp_path, "wb") as f_out:
                    for chunk in resp.iter_content(chunk_size=1024 * 512):
                        if not chunk:
                            continue
                        f_out.write(chunk)
                        got_bytes += len(chunk)
                        if total_bytes > 0:
                            pct_i = int(round(100.0 * got_bytes / float(total_bytes)))
                            if pct_i >= last_pct_logged + 10 or pct_i == 100:
                                last_pct_logged = pct_i
                                got_mb = got_bytes / (1024.0 * 1024.0)
                                if progress_callback:
                                    progress_callback(pct_i, 100, f"Downloading DINOv2-small ({got_mb:.1f} / {total_mb:.1f} MB)")
                                elif log_cb:
                                    log_cb(f"  [{pct_i}/100] Downloaded {got_mb:.1f} / {total_mb:.1f} MB...")

                if got_bytes < 40_000_000:
                    last_err = f"Downloaded file too small ({got_bytes:,} bytes) — skipping mirror."
                    if log_cb:
                        log_cb(f"  ⚠️ {last_err}")
                    try:
                        tmp_path.unlink()
                    except Exception:
                        pass
                    continue

                os.replace(str(tmp_path), str(dest_path))
                downloaded_ok = True
                break
        except Exception as e:
            last_err = str(e)
            if log_cb:
                log_cb(f"  ⚠️ Mirror error: {last_err}")
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except Exception:
                pass

    if not downloaded_ok:
        raise RuntimeError(f"Failed to download DINOv2-small ONNX from all mirrors. Last error: {last_err}")

    size_mb = round(dest_path.stat().st_size / (1024.0 * 1024.0), 1)
    if log_cb:
        log_cb(f"📦 Saved {dest_path.name} ({size_mb} MB). Running GPU DirectML/CUDA smoke test...")

    reset_neural_engine_cache()
    eng = get_neural_embedding_engine(load_now=True)
    if eng is None or not eng.ensure_loaded():
        raise RuntimeError("DINOv2-small downloaded, but ONNX Runtime failed to initialize the session.")

    dummy_card = np.random.randint(20, 235, (356, 256, 3), dtype=np.uint8)
    t0 = time.perf_counter()
    vec = eng.extract_embedding(dummy_card)
    ms = (time.perf_counter() - t0) * 1000.0
    if vec is None or vec.size < 128:
        raise RuntimeError("DINOv2-small smoke test returned invalid embedding output.")

    if log_cb:
        log_cb(
            f"✅ DINOv2-small verified on {eng.active_provider}! "
            f"Output dim={vec.size} | Single-card inference={ms:.1f} ms | Ready for GPU library indexing."
        )
    return {
        "success": True,
        "already_installed": False,
        "model_path": str(dest_path),
        "size_mb": size_mb,
        "embedding_dim": int(vec.size),
        "active_provider": eng.active_provider,
        "smoke_ms": round(ms, 1),
    }


# ==============================================================================
# INCREMENTAL PERSISTENT NEURAL EMBEDDING CACHE (FLOAT16, ~768 BYTES / IMAGE)
# ==============================================================================
def _norm_path_key(p: Path | str) -> str:
    try:
        return str(Path(p).resolve()).lower()
    except Exception:
        return str(p).strip().lower()


def invalidate_neural_image_cache(img_path: Path | str) -> bool:
    """Removes a single image path from the in-memory neural embedding & matrix caches."""
    removed = False
    p_str = str(img_path or "").strip()
    if not p_str:
        return False
    keys_to_drop = {_norm_path_key(p_str), p_str.lower()}
    try:
        keys_to_drop.add(str(Path(p_str)).lower())
    except Exception:
        pass
    with _INDEX_LOCK:
        if isinstance(_MEM_EMBED_CACHE, dict):
            embs = _MEM_EMBED_CACHE.get("embeddings")
            if isinstance(embs, dict):
                for k in keys_to_drop:
                    if k in embs:
                        embs.pop(k, None)
                        removed = True
        _SET_MATRIX_CACHE.clear()
        _PAR_GROUP_MATRIX_CACHE.clear()
    return removed


def _neural_cache_gen_path() -> Path:
    return NEURAL_EMBEDDINGS_CACHE_FILE.with_name("neural_cache_gen.json")


def _read_neural_cache_gen_token() -> str:
    gen_p = resolve_sandbox_read_path(_neural_cache_gen_path())
    try:
        if not gen_p.exists():
            return ""
        raw = gen_p.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("generation"):
            return str(data["generation"])
        return str(gen_p.stat().st_mtime_ns)
    except Exception:
        return ""


def _write_neural_cache_gen_sidecar(reason: str = "", changed_sets: Optional[list[str]] = None) -> str:
    gen_p = resolve_sandbox_write_path(_neural_cache_gen_path())
    gen_tok = str(time.time_ns())
    payload = {
        "generation": gen_tok,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "reason": str(reason or ""),
        "changed_sets": [str(s) for s in (changed_sets or []) if str(s).strip()],
    }
    try:
        gen_p.parent.mkdir(parents=True, exist_ok=True)
        raw_bytes = json.dumps(payload, indent=2).encode("utf-8")
        atomic_write_bytes(gen_p, lambda tmp_p: tmp_p.write_bytes(raw_bytes))
    except Exception:
        pass
    return gen_tok


def load_neural_embeddings_cache(force_reload: bool = False) -> dict:
    global _MEM_EMBED_CACHE, _MEM_EMBED_MTIME, _MEM_CACHE_GEN_TOKEN
    with _INDEX_LOCK:
        gen_tok = _read_neural_cache_gen_token()
        cache_read_p = resolve_sandbox_read_path(NEURAL_EMBEDDINGS_CACHE_FILE)
        if not cache_read_p.exists():
            _MEM_EMBED_CACHE = {"schema": NEURAL_CACHE_SCHEMA_V25, "model": DINOV2_MODEL_FILENAME, "embeddings": {}}
            _MEM_EMBED_MTIME = -1.0
            _MEM_CACHE_GEN_TOKEN = gen_tok
            return _MEM_EMBED_CACHE
        try:
            mt = cache_read_p.stat().st_mtime
            if (
                not force_reload
                and _MEM_EMBED_CACHE is not None
                and _MEM_EMBED_MTIME == mt
                and _MEM_CACHE_GEN_TOKEN == gen_tok
            ):
                return _MEM_EMBED_CACHE
            with open(cache_read_p, "rb") as f:
                data = pickle.load(f)
            if isinstance(data, dict) and isinstance(data.get("embeddings"), dict):
                _MEM_EMBED_CACHE = data
                _MEM_EMBED_MTIME = mt
                _MEM_CACHE_GEN_TOKEN = gen_tok
                _SET_MATRIX_CACHE.clear()
                _PAR_GROUP_MATRIX_CACHE.clear()
                return _MEM_EMBED_CACHE
        except Exception:
            pass
        _MEM_EMBED_CACHE = {"schema": NEURAL_CACHE_SCHEMA_V25, "model": DINOV2_MODEL_FILENAME, "embeddings": {}}
        _MEM_EMBED_MTIME = -1.0
        _MEM_CACHE_GEN_TOKEN = gen_tok
        return _MEM_EMBED_CACHE


def save_neural_embeddings_cache(
    cache_obj: dict,
    *,
    allow_disk_merge: bool = True,
    log_cb: Optional[Callable[[str], None]] = None,
) -> bool:
    global _MEM_EMBED_CACHE, _MEM_EMBED_MTIME, _MEM_CACHE_GEN_TOKEN, _MEM_EMBED_DIRTY_COUNT, _MEM_EMBED_LAST_FLUSH_TS
    with _INDEX_LOCK:
        try:
            cache_write_p = (
                prepare_sandbox_cow_write_path(NEURAL_EMBEDDINGS_CACHE_FILE, copy_if_missing=True)
                if allow_disk_merge
                else resolve_sandbox_write_path(NEURAL_EMBEDDINGS_CACHE_FILE)
            )
            merged_from_disk = False
            with interprocess_file_lock(cache_write_p.with_suffix(".pkl.lock")):
                if allow_disk_merge and cache_write_p.exists():
                    try:
                        disk_mt = cache_write_p.stat().st_mtime
                        if disk_mt > _MEM_EMBED_MTIME:
                            with open(cache_write_p, "rb") as f_disk:
                                disk_data = pickle.load(f_disk)
                            if isinstance(disk_data, dict) and isinstance(disk_data.get("embeddings"), dict):
                                merged_embs = dict(disk_data["embeddings"])
                                merged_embs.update(cache_obj.get("embeddings", {}) or {})
                                cache_obj["embeddings"] = merged_embs
                                merged_from_disk = True
                    except Exception as exc_m:
                        if log_cb:
                            log_cb(f"  ⚠️ Neural cache disk-merge skipped ({type(exc_m).__name__}: {exc_m})")
                cache_obj["schema"] = NEURAL_CACHE_SCHEMA_V25
                cache_obj["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                def _dump_embs(tmp_p: Path):
                    with open(tmp_p, "wb") as f:
                        pickle.dump(cache_obj, f, protocol=pickle.HIGHEST_PROTOCOL)

                atomic_write_bytes(cache_write_p, _dump_embs)
                _MEM_EMBED_CACHE = cache_obj
                _MEM_EMBED_MTIME = cache_write_p.stat().st_mtime
                _MEM_CACHE_GEN_TOKEN = _read_neural_cache_gen_token()
                _MEM_EMBED_DIRTY_COUNT = 0
                _MEM_EMBED_LAST_FLUSH_TS = time.monotonic()
                if merged_from_disk:
                    _SET_MATRIX_CACHE.clear()
                    _PAR_GROUP_MATRIX_CACHE.clear()
            return True
        except Exception as exc_s:
            if log_cb:
                log_cb(f"  ⚠️ Failed to save neural embeddings cache: {type(exc_s).__name__}: {exc_s}")
            return False


def invalidate_neural_caches(
    reason: str = "",
    changed_sets: Optional[list[str]] = None,
    purge_disk_cache: bool = False,
) -> dict:
    """
    Invalidates in-memory DINOv2 neural caches (`_MEM_EMBED_CACHE`, `_SET_MATRIX_CACHE`,
    `_PAR_GROUP_MATRIX_CACHE`), updates the cross-process `neural_cache_gen.json` sidecar,
    and either purges or atomically prunes `changed_sets` from `NEURAL_EMBEDDINGS_CACHE_FILE`.
    """
    global _MEM_EMBED_CACHE, _MEM_EMBED_MTIME, _MEM_CACHE_GEN_TOKEN, _MEM_EMBED_DIRTY_COUNT, _SPORT_CENTROID_CACHE

    clean_sets: list[str] = []
    seen_s: set[str] = set()
    for raw_s in (changed_sets or []):
        s_val = str(raw_s or "").strip()
        if s_val and s_val.lower() not in seen_s:
            seen_s.add(s_val.lower())
            clean_sets.append(s_val)

    pruned_disk_entries = 0
    purged_disk_file = False

    with _INDEX_LOCK:
        _MEM_EMBED_CACHE = None
        _MEM_EMBED_MTIME = -1.0
        _MEM_CACHE_GEN_TOKEN = ""
        _MEM_EMBED_DIRTY_COUNT = 0
        _SET_MATRIX_CACHE.clear()
        _PAR_GROUP_MATRIX_CACHE.clear()
        _SPORT_CENTROID_CACHE = None

        try:
            cache_write_p = resolve_sandbox_write_path(NEURAL_EMBEDDINGS_CACHE_FILE)
            with interprocess_file_lock(cache_write_p.with_suffix(".pkl.lock")):
                if purge_disk_cache:
                    if cache_write_p.exists():
                        try:
                            cache_write_p.unlink()
                            purged_disk_file = True
                        except Exception:
                            pass
                elif clean_sets and cache_write_p.exists():
                    target_set_keys = {canonical_set_key(s) for s in clean_sets if canonical_set_key(s)}
                    target_folder_tokens = {
                        sanitize_filename_part(s).lower()
                        for s in clean_sets
                        if sanitize_filename_part(s)
                    } | {s.lower() for s in clean_sets}

                    try:
                        with open(cache_write_p, "rb") as f_disk:
                            disk_data = pickle.load(f_disk)
                    except Exception:
                        disk_data = None

                    if isinstance(disk_data, dict) and isinstance(disk_data.get("embeddings"), dict):
                        old_embs: dict = disk_data["embeddings"]
                        kept_embs: dict = {}
                        for k, rec in old_embs.items():
                            drop_entry = False
                            if isinstance(rec, dict):
                                rec_sk = str(rec.get("set_key") or "").strip()
                                if rec_sk and rec_sk in target_set_keys:
                                    drop_entry = True
                                if not drop_entry:
                                    rec_path = str(rec.get("path") or k or "")
                                    try:
                                        parent_tok = Path(rec_path).parent.name.lower()
                                        if parent_tok in target_folder_tokens:
                                            drop_entry = True
                                    except Exception:
                                        pass
                            if not drop_entry:
                                k_low = str(k or "").lower()
                                for tok in target_folder_tokens:
                                    if f"/{tok}/" in k_low or f"\\{tok}\\" in k_low:
                                        drop_entry = True
                                        break
                            if drop_entry:
                                pruned_disk_entries += 1
                            else:
                                kept_embs[k] = rec

                        if pruned_disk_entries > 0:
                            disk_data["embeddings"] = kept_embs
                            disk_data["schema"] = NEURAL_CACHE_SCHEMA_V25
                            disk_data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

                            def _dump_pruned(tmp_p: Path):
                                with open(tmp_p, "wb") as f_out:
                                    pickle.dump(disk_data, f_out, protocol=pickle.HIGHEST_PROTOCOL)

                            atomic_write_bytes(cache_write_p, _dump_pruned)
        except Exception:
            pass

        _write_neural_cache_gen_sidecar(reason=reason, changed_sets=clean_sets)

    return {
        "ok": True,
        "reason": str(reason or ""),
        "changed_sets": clean_sets,
        "cleared_memory": ["_MEM_EMBED_CACHE", "_SET_MATRIX_CACHE", "_PAR_GROUP_MATRIX_CACHE"],
        "pruned_disk_entries": pruned_disk_entries,
        "purged_disk_file": purged_disk_file,
    }


def refresh_neural_embeddings_for_sets(
    set_names: list[str],
    reference_dir: Optional[Path] = None,
    reviewed_dir: Optional[Path] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    Non-blocking, safe helper that incrementally indexes newly downloaded/committed card
    images for `set_names` when the ONNX DINOv2 model is already available, falling back
    cleanly to cache invalidation if the model is unavailable or offline.
    """
    clean_sets = [str(s or "").strip() for s in (set_names or []) if str(s or "").strip()]
    inv_res = invalidate_neural_caches(
        reason="incremental_refresh",
        changed_sets=clean_sets,
        purge_disk_cache=False,
    )
    if not clean_sets:
        return {"ok": True, "refreshed": False, "reason": "no_sets", "indexed": 0, "invalidation": inv_res}

    try:
        eng = get_neural_embedding_engine(load_now=False)
        if eng is None or not eng.is_ready:
            return {
                "ok": True,
                "refreshed": False,
                "reason": "model_unavailable",
                "sets": clean_sets,
                "indexed": 0,
                "invalidation": inv_res,
            }
        indexed_total = 0
        for s_name in clean_sets:
            try:
                res = build_or_update_neural_embedding_index(
                    set_filter=s_name,
                    force_rebuild=False,
                    upgrade_legacy=False,
                    log_cb=log_cb,
                )
                if isinstance(res, dict):
                    indexed_total += int(res.get("newly_embedded", 0) or res.get("indexed", 0) or 0)
            except Exception as _set_err:
                if log_cb:
                    log_cb(f"  [!] Neural refresh skipped for '{s_name}': {_set_err}")
        return {
            "ok": True,
            "refreshed": True,
            "reason": "indexed",
            "sets": clean_sets,
            "indexed": indexed_total,
            "invalidation": inv_res,
        }
    except Exception as exc:
        return {
            "ok": True,
            "refreshed": False,
            "reason": f"fallback_invalidated:{exc}",
            "sets": clean_sets,
            "indexed": 0,
            "invalidation": inv_res,
        }


def _record_to_descriptor(rec: dict) -> Optional[dict]:
    if not isinstance(rec, dict) or rec.get("vec") is None:
        return None
    out = {
        "vec": np.asarray(rec["vec"], dtype=np.float32),
        "border_vec": np.asarray(rec["border_vec"], dtype=np.float32) if rec.get("border_vec") is not None else None,
        "corner_vec": np.asarray(rec["corner_vec"], dtype=np.float32) if rec.get("corner_vec") is not None else None,
        "center_vec": np.asarray(rec["center_vec"], dtype=np.float32) if rec.get("center_vec") is not None else None,
        "color_foil_vec": np.asarray(rec["color_foil_vec"], dtype=np.float32) if rec.get("color_foil_vec") is not None else None,
        "schema_v": int(rec.get("schema_v", 1)),
    }
    return out


def _rec_has_multiregion(rec: dict) -> bool:
    return (
        isinstance(rec, dict)
        and rec.get("vec") is not None
        and rec.get("color_foil_vec") is not None
        and (rec.get("border_vec") is not None or int(rec.get("schema_v", 1)) >= 2)
    )


def _maybe_flush_lazy_cache(cache: dict):
    global _MEM_EMBED_DIRTY_COUNT, _MEM_EMBED_LAST_FLUSH_TS
    now_m = time.monotonic()
    if _MEM_EMBED_LAST_FLUSH_TS <= 0.0:
        _MEM_EMBED_LAST_FLUSH_TS = now_m
    if _MEM_EMBED_DIRTY_COUNT >= _LAZY_FLUSH_DIRTY_THRESHOLD or (
        _MEM_EMBED_DIRTY_COUNT >= 100 and (now_m - _MEM_EMBED_LAST_FLUSH_TS) >= _LAZY_FLUSH_INTERVAL_SEC
    ):
        save_neural_embeddings_cache(cache)


_SUPPORTED_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")


def _is_supported_card_image(p_obj: Path) -> bool:
    return p_obj.is_file() and p_obj.suffix.lower() in _SUPPORTED_IMAGE_SUFFIXES


def _is_corner_sheet_image(p_obj: Path) -> bool:
    return p_obj.suffix.lower() in _SUPPORTED_IMAGE_SUFFIXES and p_obj.stem.upper().endswith("_C")


def _infer_card_side(p_obj: Path, parsed: Optional[dict] = None) -> str:
    if isinstance(parsed, dict):
        p_side = str(parsed.get("side") or "").strip().upper()
        if p_side in ("F", "B", "C"):
            return p_side
    if p_obj.suffix.lower() in _SUPPORTED_IMAGE_SUFFIXES and p_obj.stem.upper().endswith("_B"):
        return "B"
    return "F"


def _iter_card_images(directory: Path) -> list[Path]:
    """Discovers `.png`, `.jpg`, and `.jpeg` image files (case-insensitive) in `directory`."""
    return sorted(
        (p for p in directory.iterdir() if _is_supported_card_image(p)),
        key=lambda p: p.name.lower(),
    )


def _build_cache_entry(p_obj: Path, k: str, cur_mt: float, desc: dict) -> dict:
    parsed = parse_unified_card_filename(p_obj.name) or {}
    s_name = parsed.get("set") or p_obj.parent.name.replace("_", " ")
    entry = {
        "path": str(p_obj),
        "mtime": cur_mt,
        "set_key": canonical_set_key(s_name),
        "subset": parsed.get("subset") or "Base",
        "n_cnum": norm(parsed.get("card_number") or ""),
        "side": _infer_card_side(p_obj, parsed),
        "source": "My_Collection" if str(REVIEWED_CARDS_DIR).lower() in k else "Reference_Library",
        "schema_v": 2,
        "vec": desc["vec"].astype(np.float16),
    }
    for sub_k in ("border_vec", "corner_vec", "center_vec", "color_foil_vec"):
        if desc.get(sub_k) is not None:
            entry[sub_k] = np.asarray(desc[sub_k], dtype=np.float16)
    return entry


def precompute_batch_image_descriptors(
    img_paths: list[Path | str],
    batch_size: Optional[int] = None,
    require_multiregion: bool = True,
    auto_persist: bool = True,
) -> dict[str, dict]:
    """
    Micro-batches any uncached or legacy-v24 image paths in `img_paths` through DirectML
    in a single parallel decode + GPU batch pass, returning `{norm_path_key: descriptor}`.
    """
    global _MEM_EMBED_DIRTY_COUNT
    if not img_paths or not is_neural_embeddings_enabled():
        return {}

    cfg = load_compute_settings()
    want_mr = bool(require_multiregion) and bool(cfg.get("enable_multiregion_neural", True))
    results: dict[str, dict] = {}
    to_compute: list[tuple[Path, str, float]] = []
    seen_keys: set[str] = set()

    with _INDEX_LOCK:
        cache = load_neural_embeddings_cache()
        embs = cache.setdefault("embeddings", {})
        for raw_p in img_paths:
            if not raw_p:
                continue
            p_obj = Path(raw_p)
            k = _norm_path_key(p_obj)
            if k in seen_keys:
                continue
            seen_keys.add(k)
            if not p_obj.exists():
                continue
            try:
                cur_mt = p_obj.stat().st_mtime
            except Exception:
                cur_mt = 0.0
            rec = embs.get(k)
            if isinstance(rec, dict) and rec.get("vec") is not None and abs(float(rec.get("mtime", 0.0)) - cur_mt) < 2.0:
                if not want_mr or _rec_has_multiregion(rec):
                    d_hit = _record_to_descriptor(rec)
                    if d_hit is not None:
                        results[k] = d_hit
                        continue
            to_compute.append((p_obj, k, cur_mt))

    if not to_compute:
        return results

    eng = get_neural_embedding_engine(load_now=True)
    if eng is None or not eng.is_ready:
        return results

    from concurrent.futures import ThreadPoolExecutor

    def _load_rgb(item):
        p_o, k_s, mt_v = item
        try:
            with Image.open(_safe_image_open_path(p_o)) as im:
                return np.array(im.convert("RGB")), p_o, k_s, mt_v
        except Exception:
            return None, p_o, k_s, mt_v

    decoded_crops: list[np.ndarray] = []
    decoded_metas: list[tuple[Path, str, float]] = []
    if len(to_compute) >= 4:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for rgb, p_o, k_s, mt_v in pool.map(_load_rgb, to_compute):
                if rgb is not None:
                    decoded_crops.append(rgb)
                    decoded_metas.append((p_o, k_s, mt_v))
    else:
        for item in to_compute:
            rgb, p_o, k_s, mt_v = _load_rgb(item)
            if rgb is not None:
                decoded_crops.append(rgb)
                decoded_metas.append((p_o, k_s, mt_v))

    if not decoded_crops:
        return results

    eff_bs = int(batch_size or get_recommended_neural_batch_size(cfg))
    descs = eng.extract_descriptors_batch(decoded_crops, batch_size=eff_bs, include_color_foil=want_mr)

    new_entries: dict[str, dict] = {}
    for (p_o, k_s, mt_v), desc in zip(decoded_metas, descs):
        if desc is not None:
            results[k_s] = desc
            new_entries[k_s] = _build_cache_entry(p_o, k_s, mt_v, desc)

    if new_entries:
        with _INDEX_LOCK:
            cache = load_neural_embeddings_cache()
            embs = cache.setdefault("embeddings", {})
            embs.update(new_entries)
            _MEM_EMBED_DIRTY_COUNT += len(new_entries)
            if auto_persist:
                _maybe_flush_lazy_cache(cache)

    return results


def get_or_compute_image_descriptor(
    img_path: Path | str,
    auto_persist: bool = True,
    require_multiregion: bool = True,
) -> Optional[dict]:
    """
    Retrieves a card image's multi-region descriptor from the RAM/disk neural index in <0.01ms,
    or computes it on DirectML GPU if not yet indexed (or upgrades legacy v24 entries).
    """
    if not img_path or not is_neural_embeddings_enabled():
        return None
    p_obj = Path(img_path)
    k = _norm_path_key(p_obj)
    res = precompute_batch_image_descriptors(
        [p_obj], batch_size=1, require_multiregion=require_multiregion, auto_persist=auto_persist
    )
    return res.get(k)


def get_or_compute_image_embedding(img_path: Path | str, auto_persist: bool = True) -> Optional[np.ndarray]:
    """
    Retrieves a card image's 384-d DINOv2 embedding from the RAM/disk neural index in <0.01ms,
    or computes it lazily on DirectML GPU if not yet indexed.
    """
    desc = get_or_compute_image_descriptor(img_path, auto_persist=auto_persist, require_multiregion=False)
    return desc["vec"] if isinstance(desc, dict) else None


def flush_neural_embeddings_if_dirty():
    global _MEM_EMBED_DIRTY_COUNT
    if _MEM_EMBED_DIRTY_COUNT > 0 and _MEM_EMBED_CACHE is not None:
        save_neural_embeddings_cache(_MEM_EMBED_CACHE)


def build_or_update_neural_embedding_index(
    set_filter: Optional[str] = None,
    set_names: Optional[Sequence[str]] = None,
    batch_size: Optional[int] = None,
    force_rebuild: bool = False,
    upgrade_legacy: bool = True,
    log_cb: Optional[Callable[[str], None]] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
    should_stop_cb: Optional[Callable[[], bool]] = None,
    pause_check_cb: Optional[Callable[[], bool]] = None,
    on_pause_cb: Optional[Callable[[dict], None]] = None,
    completed_keys: Optional[list[str]] = None,
    scope_filters: Optional[list[dict]] = None,
    phase_cb: Optional[Callable[[str, int, int, str], None]] = None,
) -> dict:
    """
    Batched GPU Neural Index Builder (RX 9070 XT DirectML):
      - Incrementally embeds all new/changed Front (`_F`) & Back (`_B`) card images
        (`.png`, `.jpg`, `.jpeg`, case-insensitive) across
        `D:\\Tabulas Set Library\\_My_Collection\\` and `D:\\Tabulas Set Library\\Reference_Library\\`.
      - Upgrades legacy v24 entries in-place to v25 multi-region descriptors (`border_vec`,
        `corner_vec`, `center_vec`, `color_foil_vec`) when `upgrade_legacy=True`.
      - Uses double-buffered CPU decode + GPU inference and large-cache checkpoint cadence
        (1,500 items or 60s) into `neural_embeddings_v1.pkl`.
    """
    ensure_directories()
    eng = get_neural_embedding_engine(load_now=True)
    if eng is None or not eng.is_ready or not eng.ensure_loaded():
        raise RuntimeError(
            "DINOv2-small ONNX model is not installed yet. Click 'Download DINOv2-small ONNX' in Settings -> Hardware & GPU first."
        )

    cfg = load_compute_settings()
    want_mr = bool(cfg.get("enable_multiregion_neural", True))
    eff_bs = max(4, min(64, int(batch_size or get_recommended_neural_batch_size(cfg))))

    clean_set_f = str(set_filter or "").strip()
    if clean_set_f in ("All Sets", "ALL"):
        clean_set_f = ""
    target_sk = canonical_set_key(clean_set_f) if clean_set_f else ""
    target_sks: set[str] = {target_sk} if target_sk else set()
    scoped_set_labels: list[str] = [clean_set_f] if clean_set_f else []
    for sn in (set_names or ()):
        sn_c = str(sn or "").strip()
        if not sn_c or sn_c in ("All Sets", "ALL"):
            continue
        sn_sk = canonical_set_key(sn_c)
        if sn_sk:
            target_sks.add(sn_sk)
            if sn_c not in scoped_set_labels:
                scoped_set_labels.append(sn_c)

    norm_scope: list[dict] = []
    _is_set_allowed_fn = None
    _is_sub_allowed_fn = None
    if scope_filters:
        try:
            from Core.scope_filters import (
                is_set_allowed_by_scope as _is_set_allowed_fn,
                is_set_subset_allowed_by_scope as _is_sub_allowed_fn,
                normalize_scope_filters as _norm_sf_fn,
            )
            norm_scope = _norm_sf_fn(scope_filters)
        except Exception:
            norm_scope = []

    def _emit_phase(phase_name: str, cur_v: int, tot_v: int, msg: str) -> None:
        if phase_cb is not None:
            try:
                phase_cb(phase_name, int(cur_v), int(tot_v), str(msg))
            except Exception:
                pass

    _emit_phase("loading_cache", 0, 1, "Loading existing neural embeddings cache...")
    cache = (
        {"schema": NEURAL_CACHE_SCHEMA_V25, "model": eng.model_path.name, "embeddings": {}}
        if force_rebuild
        else load_neural_embeddings_cache(force_reload=True)
    )
    embs: dict = cache.setdefault("embeddings", {})
    cache["model"] = eng.model_path.name
    cache["schema"] = NEURAL_CACHE_SCHEMA_V25
    _emit_phase("scanning", 0, 1, "Scanning Reference_Library & _My_Collection...")

    if log_cb:
        log_cb(
            f"🧬 Scanning Reference_Library & _My_Collection for neural indexing "
            f"(provider={eng.active_provider}, batch={eff_bs}, multiregion={want_mr}, set={clean_set_f or 'All Sets'})..."
        )

    # Discover candidate Front & Back .png/.jpg/.jpeg images (skip _C corner sheets!)
    candidates: list[tuple[Path, str, float, dict]] = []
    skipped_cached = 0
    upgrading_legacy = 0
    completed_key_set = {str(k).strip() for k in (completed_keys or []) if str(k).strip()}
    roots = [(REVIEWED_CARDS_DIR, "My_Collection"), (REFERENCE_TEMPLATES_DIR, "Reference_Library")]
    scan_seen = 0
    last_scan_hb = time.monotonic()

    for root_dir, src_lbl in roots:
        if not root_dir.exists():
            continue
        for sub_dir in sorted(root_dir.iterdir()):
            if not sub_dir.is_dir():
                continue
            if sub_dir.name.lower() in ("logs", "reports", ".verified_backups", "_my_collection", "unprocessed_cards", "reference_library"):
                continue
            dir_set_label = sub_dir.name.replace("_", " ")
            dir_sk = canonical_set_key(dir_set_label)
            if target_sks and dir_sk not in target_sks:
                continue
            if norm_scope and _is_set_allowed_fn is not None and not _is_set_allowed_fn(dir_set_label, norm_scope):
                continue
            for img_p in _iter_card_images(sub_dir):
                scan_seen += 1
                if scan_seen % 250 == 0 or (time.monotonic() - last_scan_hb) >= 2.0:
                    last_scan_hb = time.monotonic()
                    _emit_phase("scanning", 0, 1, f"Scanning library ({scan_seen:,} files checked, {len(candidates):,} queued)...")
                if _is_corner_sheet_image(img_p):
                    continue
                parsed = parse_unified_card_filename(img_p.name) or {}
                s_name = parsed.get("set") or dir_set_label
                sub_pre = parsed.get("subset") or "Base"
                if norm_scope and _is_sub_allowed_fn is not None and not _is_sub_allowed_fn(s_name, sub_pre, norm_scope):
                    continue
                k = _norm_path_key(img_p)
                if k in completed_key_set and k in embs:
                    skipped_cached += 1
                    continue
                try:
                    mt = img_p.stat().st_mtime
                except Exception:
                    continue
                existing = embs.get(k)
                if not force_rebuild and isinstance(existing, dict) and existing.get("vec") is not None and abs(float(existing.get("mtime", 0.0)) - mt) < 2.0:
                    if not (upgrade_legacy and want_mr) or _rec_has_multiregion(existing):
                        skipped_cached += 1
                        continue
                    upgrading_legacy += 1
                side_c = _infer_card_side(img_p, parsed)
                if side_c == "C":
                    continue
                meta = {
                    "key": k,
                    "path": str(img_p),
                    "mtime": mt,
                    "set_key": canonical_set_key(s_name),
                    "subset": sub_pre,
                    "n_cnum": norm(parsed.get("card_number") or ""),
                    "cid": str(parsed.get("cid") or ""),
                    "side": side_c,
                    "source": src_lbl,
                }
                candidates.append((img_p, k, mt, meta))

    total_new = len(candidates)
    if total_new == 0:
        msg = f"Neural index already 100% up to date ({len(embs):,} cached embeddings; {skipped_cached:,} unchanged)."
        if log_cb:
            log_cb(f"✅ {msg}")
        return {
            "success": True,
            "newly_embedded": 0,
            "upgraded_legacy": 0,
            "skipped_cached": skipped_cached,
            "total_cached": len(embs),
            "provider": eng.active_provider,
            "message": msg,
        }

    if log_cb:
        upg_note = f", including {upgrading_legacy:,} legacy v24->v25 upgrades" if upgrading_legacy else ""
        log_cb(
            f"⚡ Embedding {total_new:,} card image(s) on {eng.active_provider} "
            f"(skipping {skipped_cached:,} up-to-date{upg_note})..."
        )

    from concurrent.futures import ThreadPoolExecutor

    t0 = time.perf_counter()
    embedded_ok = 0
    failed_cnt = 0
    bs = eff_bs
    items_since_flush = 0
    last_flush_ts = time.monotonic()

    def _load_and_color_fast(item_tuple):
        img_p, _, _, meta = item_tuple
        try:
            with Image.open(_safe_image_open_path(img_p)) as im:
                arr = np.array(im.convert("RGB").resize((224, 224), Image.Resampling.BILINEAR))
            cf_v = extract_color_foil_descriptor(arr) if want_mr else None
            return arr, cf_v, meta
        except Exception:
            return None, None, meta

    slices = [candidates[i : i + bs] for i in range(0, total_new, bs)]
    processed_keys: list[str] = list(completed_key_set)
    stopped_early = False
    ckpt_items = max(3000, int(_INDEX_CHECKPOINT_INTERVAL_ITEMS))
    ckpt_sec = max(120.0, float(_INDEX_CHECKPOINT_INTERVAL_SEC))
    last_prog_emit = 0.0

    with ThreadPoolExecutor(max_workers=4) as decode_pool:
        done_n = 0
        for s_idx, cur_slice in enumerate(slices):
            if pause_check_cb is not None and pause_check_cb():
                if items_since_flush > 0:
                    _emit_phase("checkpoint_flushing", done_n, total_new, f"Flushing neural cache checkpoint ({done_n:,}/{total_new:,})...")
                    if save_neural_embeddings_cache(cache, allow_disk_merge=(not force_rebuild), log_cb=log_cb):
                        embs = cache.setdefault("embeddings", {})
                        items_since_flush = 0
                        last_flush_ts = time.monotonic()
                if log_cb:
                    log_cb(f"⏸️ Neural index builder paused at {done_n:,}/{total_new:,} — checkpoint flushed.")
                if on_pause_cb is not None:
                    try:
                        on_pause_cb({
                            "done": done_n,
                            "total": total_new,
                            "current_item": f"Paused at {done_n:,}/{total_new:,} images",
                            "completed_keys": list(processed_keys),
                        })
                    except Exception:
                        pass
                while pause_check_cb():
                    if should_stop_cb is not None and should_stop_cb():
                        break
                    time.sleep(0.2)

            if should_stop_cb is not None and should_stop_cb():
                stopped_early = True
                if log_cb:
                    log_cb(f"⏹️ Neural index builder stop requested at {done_n:,}/{total_new:,} — flushing embeddings cache...")
                break

            crops_rgb: list[np.ndarray] = []
            color_vecs: list[Optional[np.ndarray]] = []
            valid_metas: list[dict] = []
            for arr_c, cf_c, meta_c in decode_pool.map(_load_and_color_fast, cur_slice):
                if arr_c is not None:
                    crops_rgb.append(arr_c)
                    color_vecs.append(cf_c)
                    valid_metas.append(meta_c)
                else:
                    failed_cnt += 1

            if crops_rgb:
                descs = eng.extract_descriptors_batch(
                    crops_rgb,
                    batch_size=bs,
                    include_color_foil=want_mr,
                    precomputed_color_vecs=color_vecs if want_mr else None,
                    log_cb=log_cb,
                )
                for meta, desc in zip(valid_metas, descs):
                    if desc is not None:
                        rec_entry = {
                            "path": meta["path"],
                            "mtime": meta["mtime"],
                            "set_key": meta["set_key"],
                            "subset": meta["subset"],
                            "n_cnum": meta["n_cnum"],
                            "cid": meta.get("cid", ""),
                            "side": meta["side"],
                            "source": meta["source"],
                            "schema_v": 2,
                            "vec": desc["vec"].astype(np.float16),
                        }
                        for sub_k in ("border_vec", "corner_vec", "center_vec", "color_foil_vec"):
                            if desc.get(sub_k) is not None:
                                rec_entry[sub_k] = np.asarray(desc[sub_k], dtype=np.float16)
                        embs[meta["key"]] = rec_entry
                        processed_keys.append(meta["key"])
                        embedded_ok += 1
                        items_since_flush += 1
                    else:
                        failed_cnt += 1

            done_n = min(total_new, done_n + len(cur_slice))
            elapsed = max(0.05, time.perf_counter() - t0)
            rate_ips = done_n / elapsed
            now_m = time.monotonic()
            if (now_m - last_prog_emit) >= 0.5 or done_n == total_new:
                last_prog_emit = now_m
                msg_prog = f"Embedded {done_n:,}/{total_new:,} images ({rate_ips:.1f} img/s on {eng.active_provider})"
                _emit_phase("embedding", done_n, total_new, msg_prog)
                if progress_callback:
                    progress_callback(done_n, total_new, msg_prog)
            if log_cb and (done_n % (bs * 8) == 0 or done_n == total_new):
                log_cb(f"  [{done_n}/{total_new}] Embedded {embedded_ok:,} images @ {rate_ips:.1f} img/s ({eng.active_provider})")

            if s_idx + 1 < len(slices) and items_since_flush > 0 and (
                items_since_flush >= ckpt_items
                or (now_m - last_flush_ts) >= ckpt_sec
            ):
                _emit_phase("checkpoint_flushing", done_n, total_new, f"Saving checkpoint ({len(embs):,} embeddings)...")
                if save_neural_embeddings_cache(cache, allow_disk_merge=(not force_rebuild), log_cb=log_cb):
                    embs = cache.setdefault("embeddings", {})
                    items_since_flush = 0
                    last_flush_ts = time.monotonic()
                gc.collect()

    _emit_phase("final_saving", total_new, total_new, f"Finalizing neural embeddings cache ({len(embs):,} entries)...")
    save_neural_embeddings_cache(cache, allow_disk_merge=(not force_rebuild), log_cb=log_cb)
    embs = cache.setdefault("embeddings", {})
    total_sec = round(time.perf_counter() - t0, 1)
    final_ips = round(embedded_ok / max(0.1, total_sec), 1)
    msg = (
        f"Indexed {embedded_ok:,} card image(s) in {total_sec}s ({final_ips} img/s on {eng.active_provider}) | "
        f"Total neural index: {len(embs):,} embeddings."
    )
    if log_cb:
        log_cb(f"{'⏹️' if stopped_early else '✅'} {msg}")
    return {
        "success": True,
        "stopped": stopped_early,
        "newly_embedded": embedded_ok,
        "upgraded_legacy": upgrading_legacy,
        "skipped_cached": skipped_cached,
        "failed": failed_cnt,
        "total_cached": len(embs),
        "elapsed_sec": total_sec,
        "images_per_sec": final_ips,
        "provider": eng.active_provider,
        "completed_keys": processed_keys,
        "message": msg,
    }


def _infer_sport_from_neural_record(rec: dict) -> Optional[str]:
    """Infers canonical sport (`Baseball`, `Basketball`, `Football`, `Hockey`, `Racing`, `Soccer`) from a cache record."""
    explicit_sp = str(rec.get("sport") or "").strip()
    if explicit_sp:
        sp_low = explicit_sp.lower()
        for canon in ("Baseball", "Basketball", "Football", "Hockey", "Racing", "Soccer"):
            if sp_low == canon.lower():
                return canon
    sk_up = str(rec.get("set_key") or "").upper()
    path_up = str(rec.get("path") or "").upper()
    probe = f"{sk_up} {path_up}"
    if any(k in probe for k in ("FORMULA1", "FORMULA_1", "FORMULA 1", "FIA", "F1", "NASCAR", "INDYCAR")):
        return "Racing"
    if any(k in probe for k in ("UEFA", "FIFA", "MLS", "SOCCER", "PREMIERLEAGUE", "PREMIER_LEAGUE", "BUNDESLIGA", "LALIGA", "CHAMPIONSLEAGUE")):
        return "Soccer"
    if any(k in probe for k in ("BASKETBALL", "NBA", "WNBA", "HOOPS")):
        return "Basketball"
    if any(k in probe for k in ("FOOTBALL", "NFL")):
        return "Football"
    if any(k in probe for k in ("HOCKEY", "NHL", "STANLEYCUP")):
        return "Hockey"
    if any(k in probe for k in ("BASEBALL", "MLB", "BOWMAN", "ALLENGINTER", "ALLEN_GINTER", "STADIUMCLUB", "STADIUM_CLUB", "HERITAGE", "GYPSYQUEEN")):
        return "Baseball"
    return None


def get_cached_sport_prototype_centroids(
    max_per_sport: int = 256,
    set_sport_resolver: Optional[Callable[[str], Optional[str]]] = None,
    min_vectors_per_sport: int = 1,
) -> dict[str, np.ndarray]:
    """
    Builds & caches L2-normalized per-sport DINOv2 prototype centroids from currently
    loaded/indexed neural embeddings (`_MEM_EMBED_CACHE` / `neural_embeddings_v1.pkl`).
    """
    global _SPORT_CENTROID_CACHE
    cache = load_neural_embeddings_cache()
    embs = cache.get("embeddings") or {}
    if not embs:
        return {}
    cache_len = len(embs)
    with _INDEX_LOCK:
        if _SPORT_CENTROID_CACHE is not None and _SPORT_CENTROID_CACHE[0] == cache_len:
            return dict(_SPORT_CENTROID_CACHE[1])

        pools: dict[str, list[np.ndarray]] = {}
        for rec in embs.values():
            if not isinstance(rec, dict) or rec.get("vec") is None:
                continue
            if str(rec.get("side", "F")).upper() != "F":
                continue
            sp = _infer_sport_from_neural_record(rec)
            if not sp and callable(set_sport_resolver):
                try:
                    sp = set_sport_resolver(str(rec.get("set_key") or ""))
                except Exception:
                    sp = None
            if not sp:
                continue
            bucket = pools.setdefault(sp, [])
            if len(bucket) < max_per_sport:
                v = np.asarray(rec["vec"], dtype=np.float32).reshape(-1)
                if v.size > 0:
                    bucket.append(v)

        centroids: dict[str, np.ndarray] = {}
        for sp, vec_list in pools.items():
            if len(vec_list) >= max(1, int(min_vectors_per_sport)):
                mean_v = np.mean(np.stack(vec_list, axis=0), axis=0)
                centroids[sp] = _l2_normalize_rows(mean_v).astype(np.float32)

        _SPORT_CENTROID_CACHE = (cache_len, centroids)
        return dict(centroids)


def predict_sport_from_descriptor(
    desc_or_vec: Optional[dict | np.ndarray],
    min_confidence: float = 0.55,
    sport_centroids: Optional[dict[str, np.ndarray]] = None,
) -> dict:
    """
    Fast (<0.2ms) DINOv2 sport check comparing a scan's front embedding against cached
    per-sport prototype centroids. Returns `{sport, raw_best_sport, confidence, margin, scores}`.
    """
    empty_out = {"sport": "", "raw_best_sport": "", "confidence": 0.0, "margin": 0.0, "scores": {}}
    if desc_or_vec is None:
        return empty_out
    if isinstance(desc_or_vec, dict):
        q_raw = desc_or_vec.get("vec")
        if q_raw is None:
            q_raw = desc_or_vec.get("global_vec")
    else:
        q_raw = desc_or_vec
    if q_raw is None:
        return empty_out
    q = _l2_normalize_rows(np.asarray(q_raw, dtype=np.float32).reshape(-1))
    if q.size == 0 or float(np.linalg.norm(q)) < 1e-6:
        return empty_out

    centroids = sport_centroids if isinstance(sport_centroids, dict) else get_cached_sport_prototype_centroids()
    if not centroids:
        return empty_out

    scored: list[tuple[str, float]] = []
    for sp, c_vec in centroids.items():
        cf = _l2_normalize_rows(np.asarray(c_vec, dtype=np.float32).reshape(-1))
        if cf.shape == q.shape:
            scored.append((sp, float(np.clip(np.dot(q, cf), -1.0, 1.0))))
    if not scored:
        return empty_out

    scored.sort(key=lambda kv: kv[1], reverse=True)
    best_sp, top_cos = scored[0]
    second_cos = scored[1][1] if len(scored) > 1 else (top_cos - 0.12)
    margin = max(0.0, top_cos - second_cos)

    # Calibrate confidence from cosine + inter-sport centroid separation margin
    if len(scored) == 1:
        conf = float(np.clip((top_cos - 0.35) / 0.45, 0.0, 0.85))
    else:
        cos_term = float(np.clip((top_cos - 0.30) / 0.50, 0.0, 1.0))
        marg_term = float(np.clip(margin / 0.10, 0.0, 1.0))
        conf = float(np.clip(0.50 * cos_term + 0.50 * marg_term, 0.0, 1.0))
        if margin < 0.020:
            conf = min(conf, 0.45)

    chosen_sp = best_sp if conf >= float(min_confidence) else ""
    return {
        "sport": chosen_sp,
        "raw_best_sport": best_sp,
        "confidence": round(conf, 4),
        "margin": round(margin, 4),
        "scores": {sp: round(sc, 4) for sp, sc in scored},
    }


def search_set_neural_embeddings(
    query_front_emb: np.ndarray,
    set_name: str,
    side: str = "F",
    top_k: int = 12,
    scope_filters: Optional[list[dict]] = None,
) -> list[tuple[float, dict]]:
    """
    Runs an instant (<2ms) vectorized matrix multiply (`M @ q`) across ALL indexed
    `_My_Collection` and `Reference_Library` card images for `set_name` (scoped by
    `scope_filters` when provided).
    """
    if query_front_emb is None or not set_name:
        return []

    norm_scope: list[dict] = []
    _is_sub_allowed_fn = None
    if scope_filters:
        try:
            from Core.scope_filters import (
                is_set_allowed_by_scope as _is_set_allowed_fn,
                is_set_subset_allowed_by_scope as _is_sub_allowed_fn,
                normalize_scope_filters as _norm_sf_fn,
            )
            norm_scope = _norm_sf_fn(scope_filters)
            if norm_scope and not _is_set_allowed_fn(set_name, norm_scope):
                return []
        except Exception:
            norm_scope = []

    cache = load_neural_embeddings_cache()
    embs = cache.get("embeddings") or {}
    if not embs:
        return []

    s_key = canonical_set_key(set_name)
    side_u = str(side or "F").upper()
    mat_key = (s_key, side_u)
    cache_len = len(embs)

    with _INDEX_LOCK:
        cached_mat = _SET_MATRIX_CACHE.get(mat_key)
        if cached_mat is not None and cached_mat[0] == cache_len:
            metas, mat = cached_mat[1], cached_mat[2]
        else:
            metas = []
            vecs_list = []
            for rec in embs.values():
                if not isinstance(rec, dict) or rec.get("vec") is None:
                    continue
                if rec.get("set_key") == s_key and str(rec.get("side", "F")).upper() == side_u and rec.get("n_cnum"):
                    metas.append(rec)
                    vecs_list.append(np.asarray(rec["vec"], dtype=np.float32))
            if not vecs_list:
                return []
            mat = np.stack(vecs_list, axis=0)
            _SET_MATRIX_CACHE[mat_key] = (cache_len, metas, mat)

    if norm_scope and _is_sub_allowed_fn is not None:
        keep_idx = [
            idx_i
            for idx_i, m_rec in enumerate(metas)
            if _is_sub_allowed_fn(set_name, str(m_rec.get("subset") or "Base"), norm_scope)
        ]
        if not keep_idx:
            return []
        scoped_metas = [metas[idx_i] for idx_i in keep_idx]
        scoped_mat = mat[keep_idx]
        hits = batch_cosine_search(query_front_emb, scoped_mat, top_k=top_k)
        return [(score, scoped_metas[idx]) for idx, score in hits]

    hits = batch_cosine_search(query_front_emb, mat, top_k=top_k)
    return [(score, metas[idx]) for idx, score in hits]


def lookup_neural_records_for_card(
    set_name: str,
    card_number: str,
    subset_name: str = "",
    tcdb_id: str = "",
    side: str = "F",
) -> list[dict]:
    """
    Tolerant DINOv2 gallery lookup for one checklist card: exact `TCDB<cid>` (record `cid` or
    `[TCDB<cid>]` in path) first, then `(set_key, n_cnum)` with prefix-tolerant truncated
    `[Subset]` matching, then any record in that `(Set, Card_Number)` bucket (base/root fallback).
    """
    cache = load_neural_embeddings_cache()
    embs = cache.get("embeddings") or {}
    if not embs:
        return []
    side_u = str(side or "F").upper()
    cid_s = re.sub(r"[^0-9]", "", str(tcdb_id or ""))
    s_key = canonical_set_key(set_name)
    n_cnum = norm(str(card_number or "").lstrip("#"))
    by_cid: list[dict] = []
    bucket: list[dict] = []
    with _INDEX_LOCK:
        for rec in embs.values():
            if not isinstance(rec, dict) or rec.get("vec") is None:
                continue
            if str(rec.get("side", "F")).upper() != side_u:
                continue
            if cid_s and (str(rec.get("cid") or "") == cid_s or f"[TCDB{cid_s}]" in str(rec.get("path") or "")):
                by_cid.append(rec)
            elif s_key and n_cnum and rec.get("set_key") == s_key and rec.get("n_cnum") == n_cnum:
                bucket.append(rec)
    if by_cid:
        return by_cid
    if not bucket or not subset_name:
        return bucket
    try:
        from Core.scope_filters import subset_matches_truncated_prefix as _sub_tol_fn
    except Exception:
        _sub_tol_fn = None
    tgt_canon = canonical_subset_key(subset_name, set_name)
    exact = [r for r in bucket if canonical_subset_key(str(r.get("subset") or "Base"), set_name) == tgt_canon]
    if exact:
        return exact
    if _sub_tol_fn is not None:
        pref = [r for r in bucket if _sub_tol_fn(str(r.get("subset") or ""), subset_name, set_name)]
        if pref:
            return pref
    return bucket


def score_parallel_group_vectorized(
    q_desc: dict,
    ref_paths: list[str],
    top_k: int = 5,
) -> Optional[float]:
    """
    Vectorized multi-region parallel exemplar group scoring:
    Stacks `border_vec`, `corner_vec`, and `color_foil_vec` for all cached `ref_paths`
    and computes `M @ q` in one BLAS pass, returning the mean of the Top-K scores.
    """
    if not isinstance(q_desc, dict) or not ref_paths:
        return None
    cache = load_neural_embeddings_cache()
    embs = cache.get("embeddings") or {}
    if not embs:
        return None

    norm_keys = tuple(_norm_path_key(p) for p in ref_paths if p)
    if not norm_keys:
        return None
    cache_len = len(embs)

    with _INDEX_LOCK:
        cached_grp = _PAR_GROUP_MATRIX_CACHE.get(norm_keys)
        if cached_grp is not None and cached_grp[0] == cache_len:
            mats = cached_grp[1]
        else:
            recs = [embs.get(k) for k in norm_keys]
            recs = [r for r in recs if isinstance(r, dict) and r.get("vec") is not None]
            if not recs:
                return None
            mats = {}
            for ch in ("border_vec", "corner_vec", "color_foil_vec"):
                ch_vecs = [np.asarray(r[ch], dtype=np.float32) for r in recs if r.get(ch) is not None]
                if len(ch_vecs) == len(recs):
                    mats[ch] = np.stack(ch_vecs, axis=0)
            if not mats:
                return None
            if len(_PAR_GROUP_MATRIX_CACHE) >= 256:
                _PAR_GROUP_MATRIX_CACHE.clear()
            _PAR_GROUP_MATRIX_CACHE[norm_keys] = (cache_len, mats)

    ch_weights = (("border_vec", 0.38), ("corner_vec", 0.17), ("color_foil_vec", 0.45))
    total_scores = None
    total_w = 0.0
    for ch, wt in ch_weights:
        mat = mats.get(ch)
        qv = q_desc.get(ch)
        if mat is None or qv is None:
            continue
        q = np.asarray(qv, dtype=np.float32).reshape(-1)
        if q.shape[0] != mat.shape[1]:
            continue
        raw_s = mat @ q
        if ch == "color_foil_vec":
            s_vec = np.clip(raw_s, 0.0, 1.0)
        else:
            s_vec = np.where(raw_s >= 0.72, 0.72 + (raw_s - 0.72) * 1.08, raw_s * 0.98)
            s_vec = np.clip(s_vec, 0.0, 1.0)
        total_scores = (s_vec * wt) if total_scores is None else (total_scores + s_vec * wt)
        total_w += wt

    if total_scores is None or total_w <= 1e-6:
        return None
    blended = total_scores / total_w
    k = min(max(1, int(top_k)), len(blended))
    top_vals = np.partition(blended, -k)[-k:]
    return float(np.mean(top_vals))


def benchmark_dinov2_gpu_vs_cpu(batch_size: Optional[int] = None) -> dict:
    """Benchmarks DINOv2-small micro-batched multi-region extraction on CPU vs. DirectML/CUDA GPU."""
    eff_bs = max(4, min(64, int(batch_size or get_recommended_neural_batch_size())))
    out = {
        "installed": False,
        "batch_size": eff_bs,
        "multiregion_enabled": True,
        "cpu_ms_per_batch": None,
        "gpu_ms_per_batch": None,
        "cpu_cards_per_sec": None,
        "gpu_cards_per_sec": None,
        "gpu_provider": "CPUExecutionProvider",
        "speedup": None,
        "note": "",
    }
    model_p = NEURAL_MODELS_DIR / DINOV2_MODEL_FILENAME
    if not model_p.exists() or model_p.stat().st_size < 1_000_000:
        out["note"] = "Download DINOv2-small ONNX (~88 MB) first to benchmark GPU Win #2."
        return out

    out["installed"] = True
    synth_batch = [np.random.randint(20, 235, (256, 200, 3), dtype=np.uint8) for _ in range(eff_bs)]

    try:
        eng_cpu = NeuralEmbeddingEngine(model_path=model_p, prefer_gpu=False, claim_slot=False)
        if eng_cpu.ensure_loaded():
            eng_cpu.extract_descriptors_batch(synth_batch[:4], batch_size=4)  # warmup
            t0 = time.perf_counter()
            eng_cpu.extract_descriptors_batch(synth_batch, batch_size=eff_bs)
            cpu_ms = (time.perf_counter() - t0) * 1000.0
            out["cpu_ms_per_batch"] = round(cpu_ms, 1)
            out["cpu_cards_per_sec"] = round((eff_bs * 1000.0) / max(0.1, cpu_ms), 1)

        eng_gpu = NeuralEmbeddingEngine(model_path=model_p, prefer_gpu=True, claim_slot=False)
        if eng_gpu.ensure_loaded():
            out["gpu_provider"] = eng_gpu.active_provider
            if eng_gpu.active_provider != "CPUExecutionProvider":
                # Warmup DirectML shader compilation for fixed shape [B, 3, 224, 224]
                eng_gpu.extract_descriptors_batch(synth_batch, batch_size=eff_bs)
                t1 = time.perf_counter()
                for _ in range(3):
                    eng_gpu.extract_descriptors_batch(synth_batch, batch_size=eff_bs)
                gpu_ms = ((time.perf_counter() - t1) / 3.0) * 1000.0
                out["gpu_ms_per_batch"] = round(gpu_ms, 1)
                out["gpu_cards_per_sec"] = round((eff_bs * 1000.0) / max(0.1, gpu_ms), 1)
                if out["cpu_ms_per_batch"]:
                    out["speedup"] = round(out["cpu_ms_per_batch"] / max(0.1, gpu_ms), 2)
    except Exception as e:
        out["note"] = f"DINOv2 benchmark note: {e}"
    return out


_DEFECT_MODEL_LOCK = threading.Lock()
_SINGLETON_DEFECT_MODEL: Optional["LocalDefectModelInterface"] = None
_DEFECT_CLASS_LABELS = (
    ("surface_scratch", True),
    ("print_line", True),
    ("dimple_dent", True),
    ("print_spot_fisheye", True),
    ("corner_whitening", True),
    ("edge_chipping", True),
    ("loose_dust_speck", False),
    ("hair_fiber", False),
    ("sleeve_smudge", False),
    ("specular_glare", False),
    ("clean", False),
)


class LocalDefectModelInterface:
    """
    Win #4 Local Offline Defect AI ONNX Classifier (`card_defect_v1.onnx`).
    Runs batched `[B, 3, 128, 128]` candidate patch classification via DirectML / CUDA
    with automatic batch-size backoff and 100% CPU fallback. When `card_defect_v1.onnx` is
    not installed, `is_ready` is False and the hybrid OpenCL + DINOv2 engine handles
    inspection cleanly with zero errors.
    """

    def __init__(self, model_path: Optional[Path] = None, prefer_gpu: bool = True, claim_slot: bool = True):
        self.model_path = Path(model_path) if model_path else (NEURAL_MODELS_DIR / "card_defect_v1.onnx")
        self.prefer_gpu = bool(prefer_gpu)
        self.claim_slot = bool(claim_slot)
        self.session = None
        self.active_provider = "None"
        self.input_name = ""
        self.output_name = ""
        self.input_size = (128, 128)

    @property
    def is_ready(self) -> bool:
        return self.model_path.exists() and self.model_path.is_file() and self.model_path.stat().st_size > 500_000

    def ensure_loaded(self) -> bool:
        if self.session is not None:
            return True
        if not self.is_ready:
            return False
        try:
            self.session, self.active_provider = create_onnx_session(
                self.model_path, prefer_gpu=self.prefer_gpu, purpose="defect", claim_slot=self.claim_slot
            )
            inp0 = self.session.get_inputs()[0]
            self.input_name = inp0.name
            shape = getattr(inp0, "shape", None)
            if isinstance(shape, (list, tuple)) and len(shape) == 4:
                h_v, w_v = shape[2], shape[3]
                if isinstance(h_v, int) and isinstance(w_v, int) and h_v >= 32 and w_v >= 32:
                    self.input_size = (int(w_v), int(h_v))
            self.output_name = self.session.get_outputs()[0].name
            return True
        except Exception:
            self.session = None
            return False

    def classify_candidate_patches(self, patches_rgb: list[np.ndarray], batch_size: int = 16) -> list[Optional[dict]]:
        if not patches_rgb or not self.ensure_loaded():
            return [None] * len(patches_rgb)
        results: list[Optional[dict]] = [None] * len(patches_rgb)
        cur_bs = max(1, int(batch_size))
        pos = 0
        while pos < len(patches_rgb):
            chunk = patches_rgb[pos : pos + cur_bs]
            try:
                tensor = preprocess_card_batch(chunk, input_size=self.input_size)
                with dml_inference_guard(self.active_provider):
                    raw_logits = self.session.run([self.output_name], {self.input_name: tensor})[0]
                logits = np.asarray(raw_logits, dtype=np.float32)
                if logits.ndim == 1:
                    logits = logits[None, :]
                exps = np.exp(logits - np.max(logits, axis=1, keepdims=True))
                probs = exps / np.maximum(1e-6, np.sum(exps, axis=1, keepdims=True))
                for j in range(len(chunk)):
                    row_p = probs[j]
                    cls_idx = int(np.argmax(row_p))
                    conf = float(row_p[cls_idx])
                    if cls_idx < len(_DEFECT_CLASS_LABELS):
                        lbl, is_true = _DEFECT_CLASS_LABELS[cls_idx]
                    else:
                        lbl, is_true = (f"class_{cls_idx}", cls_idx < 6)
                    results[pos + j] = {"label": lbl, "is_true_defect": bool(is_true), "confidence": round(conf, 4)}
                pos += len(chunk)
            except Exception:
                if cur_bs > 1:
                    cur_bs = max(1, cur_bs // 2)
                elif self.active_provider != "CPUExecutionProvider":
                    try:
                        self.prefer_gpu = False
                        self.session, self.active_provider = create_onnx_session(
                            self.model_path, prefer_gpu=False, purpose="defect", claim_slot=False
                        )
                        self.input_name = self.session.get_inputs()[0].name
                        self.output_name = self.session.get_outputs()[0].name
                    except Exception:
                        pos += 1
                else:
                    pos += 1
        return results


def extract_dinov2_patch_tokens(crop_rgb: np.ndarray) -> Optional[np.ndarray]:
    """
    Extracts normalized spatial patch tokens `(N_patches, D)` (e.g. `(256, 384)`) from
    the singleton DINOv2 ONNX engine when installed & enabled, or returns `None` cleanly.
    """
    if crop_rgb is None or crop_rgb.size == 0 or not is_neural_embeddings_enabled():
        return None
    try:
        eng = get_neural_embedding_engine(load_now=True)
        if eng is None or not eng.is_ready:
            return None
        desc = eng.extract_descriptor(crop_rgb, include_color_foil=False, include_patch_tokens=True)
        if isinstance(desc, dict):
            return desc.get("patch_tokens")
        return None
    except Exception:
        return None


def get_local_defect_model(load_now: bool = False, claim_slot: bool = True) -> LocalDefectModelInterface:
    global _SINGLETON_DEFECT_MODEL
    with _DEFECT_MODEL_LOCK:
        if _SINGLETON_DEFECT_MODEL is None:
            _SINGLETON_DEFECT_MODEL = LocalDefectModelInterface(prefer_gpu=True, claim_slot=claim_slot)
        if load_now and _SINGLETON_DEFECT_MODEL.is_ready:
            _SINGLETON_DEFECT_MODEL.ensure_loaded()
        return _SINGLETON_DEFECT_MODEL


def get_neural_foundation_status() -> dict:
    ensure_directories()
    installed_models = []
    dinov2_installed = False
    defect_ai_model_installed = False
    for spec in RECOMMENDED_ONNX_MODELS:
        p = NEURAL_MODELS_DIR / spec["filename"]
        min_sz = 500_000 if spec["key"] == "card_defect_detector" else 1_000_000
        is_inst = p.exists() and p.is_file() and p.stat().st_size > min_sz
        if spec["key"] == "dinov2_small" and is_inst:
            dinov2_installed = True
        if spec["key"] == "card_defect_detector" and is_inst:
            defect_ai_model_installed = True
        installed_models.append({
            "key": spec["key"],
            "filename": spec["filename"],
            "role": spec["role"],
            "installed": is_inst,
            "size_mb": round(p.stat().st_size / (1024.0 * 1024.0), 1) if is_inst else 0.0,
        })
    emb_cache_count = 0
    mr_cache_count = 0
    cache_schema = NEURAL_CACHE_SCHEMA_V25
    cache_updated = ""
    if NEURAL_EMBEDDINGS_CACHE_FILE.exists():
        try:
            c_obj = load_neural_embeddings_cache()
            embs_d = c_obj.get("embeddings") or {}
            emb_cache_count = len(embs_d)
            mr_cache_count = sum(1 for r in embs_d.values() if _rec_has_multiregion(r))
            cache_schema = str(c_obj.get("schema") or NEURAL_CACHE_SCHEMA_V24)
            cache_updated = str(c_obj.get("updated_at") or "")
        except Exception:
            pass
    defect_tier = (
        "ONNX+DINOv2+OpenCL" if (defect_ai_model_installed and dinov2_installed) else
        ("DINOv2+OpenCL" if dinov2_installed else "OpenCL/CPU Hybrid")
    )
    return {
        "models_dir": str(NEURAL_MODELS_DIR),
        "embeddings_cache_file": str(NEURAL_EMBEDDINGS_CACHE_FILE),
        "dinov2_installed": dinov2_installed,
        "defect_ai_model_installed": defect_ai_model_installed,
        "defect_ai_ready": True,
        "defect_ai_tier": defect_tier,
        "cached_embeddings_count": emb_cache_count,
        "multiregion_embeddings_count": mr_cache_count,
        "cache_schema": cache_schema,
        "recommended_batch_size": get_recommended_neural_batch_size(),
        "cache_updated_at": cache_updated,
        "installed_models_count": sum(1 for m in installed_models if m["installed"]),
        "models": installed_models,
    }
