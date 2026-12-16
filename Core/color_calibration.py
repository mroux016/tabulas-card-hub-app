"""Interior-anchored CIELAB color calibration, scanner prototype bank, and synthetic parallel preview.

Provides:
- `CalibrationStats`, `PrototypeMatch`
- `calibrate_scan_to_reference`
- `extract_lab_border_stats`
- `LocalScannerPrototypeBank`
- `build_synthetic_parallel_preview`
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np

from Core.config import atomic_write_bytes, atomic_write_text, resolve_sandbox_read_path, resolve_sandbox_write_path


@dataclass
class CalibrationStats:
    """Summary statistics from interior-anchored CIELAB color calibration."""

    lab_gain: tuple[float, float, float]
    lab_offset: tuple[float, float, float]
    interior_margin: float
    interior_delta_e_before: float
    interior_delta_e_after: float


@dataclass
class PrototypeMatch:
    """Single match result from `LocalScannerPrototypeBank.query`."""

    set_name: str
    subset_name: str
    scanner_source: str
    similarity: float
    border_cos_sim: float
    lab_delta_e: float
    sample_count: int


def _ensure_rgb_uint8(img: np.ndarray) -> np.ndarray:
    """Validate and coerce an image array to contiguous RGB uint8 `(H, W, 3)`."""
    arr = np.asarray(img)
    if arr.ndim != 3 or arr.shape[2] < 3:
        raise ValueError(f"Expected 3-channel RGB image, got shape {arr.shape}")
    if arr.shape[2] > 3:
        arr = arr[:, :, :3]
    if arr.dtype != np.uint8:
        if np.issubdtype(arr.dtype, np.floating) and arr.max() <= 1.0:
            arr = np.clip(np.round(arr * 255.0), 0, 255).astype(np.uint8)
        else:
            arr = np.clip(np.round(arr), 0, 255).astype(np.uint8)
    return np.ascontiguousarray(arr)


def _rgb_to_cielab(rgb_u8: np.ndarray) -> np.ndarray:
    """Convert RGB uint8 `(H, W, 3)` to CIELAB float32 `(L* in [0,100], a*, b* centered at 0)`."""
    rgb_f32 = rgb_u8.astype(np.float32) / 255.0
    return cv2.cvtColor(rgb_f32, cv2.COLOR_RGB2LAB)


def _cielab_to_rgb(lab_f32: np.ndarray) -> np.ndarray:
    """Convert CIELAB float32 `(L*, a*, b*)` back to RGB uint8."""
    clamped = lab_f32.astype(np.float32, copy=True)
    clamped[:, :, 0] = np.clip(clamped[:, :, 0], 0.0, 100.0)
    clamped[:, :, 1] = np.clip(clamped[:, :, 1], -127.0, 127.0)
    clamped[:, :, 2] = np.clip(clamped[:, :, 2], -127.0, 127.0)
    rgb_f32 = cv2.cvtColor(clamped, cv2.COLOR_LAB2RGB)
    return np.clip(np.round(rgb_f32 * 255.0), 0.0, 255.0).astype(np.uint8)


def _interior_bounds(width: int, height: int, margin: float) -> tuple[int, int, int, int]:
    """Compute interior slice `(ix1, ix2, iy1, iy2)` excluding outer `margin` border."""
    m = float(np.clip(margin, 0.0, 0.49))
    ix1 = int(round(width * m))
    ix2 = width - ix1
    iy1 = int(round(height * m))
    iy2 = height - iy1
    if ix2 <= ix1:
        ix1, ix2 = 0, width
    if iy2 <= iy1:
        iy1, iy2 = 0, height
    return ix1, ix2, iy1, iy2


def calibrate_scan_to_reference(
    warped_scan: np.ndarray,
    base_ref: np.ndarray,
    interior_margin: float = 0.15,
    return_stats: bool = False,
) -> np.ndarray | tuple[np.ndarray, CalibrationStats]:
    """Calibrate a warped scan to a reference image using interior-anchored CIELAB gain/offset.

    Computes per-channel mean/std strictly inside `[iy1:iy2, ix1:ix2]` (excluding the outer
    `interior_margin` border ring) so parallel border colors (e.g. Orange/Black/Gold) do not
    skew white-balance or contrast normalization, then applies the affine Lab transform to
    the entire warped scan.
    """
    scan_rgb = _ensure_rgb_uint8(warped_scan)
    ref_rgb = _ensure_rgb_uint8(base_ref)

    h, w = scan_rgb.shape[:2]
    if ref_rgb.shape[:2] != (h, w):
        ref_rgb = cv2.resize(ref_rgb, (w, h), interpolation=cv2.INTER_AREA)

    scan_lab = _rgb_to_cielab(scan_rgb)
    ref_lab = _rgb_to_cielab(ref_rgb)

    ix1, ix2, iy1, iy2 = _interior_bounds(w, h, interior_margin)
    scan_int = scan_lab[iy1:iy2, ix1:ix2]
    ref_int = ref_lab[iy1:iy2, ix1:ix2]

    delta_e_before = float(np.mean(np.linalg.norm(scan_int - ref_int, axis=-1)))

    gains: list[float] = []
    offsets: list[float] = []
    cal_lab = np.empty_like(scan_lab)

    for c in range(3):
        mu_scan = float(np.mean(scan_int[:, :, c]))
        std_scan = float(np.std(scan_int[:, :, c]))
        mu_ref = float(np.mean(ref_int[:, :, c]))
        std_ref = float(np.std(ref_int[:, :, c]))

        if std_scan < 1.0:
            g_c = 1.0
        else:
            g_c = float(np.clip(std_ref / max(std_scan, 1.0), 0.4, 3.0))
        o_c = float(mu_ref - g_c * mu_scan)

        cal_lab[:, :, c] = g_c * scan_lab[:, :, c] + o_c
        gains.append(g_c)
        offsets.append(o_c)

    calibrated_rgb = _cielab_to_rgb(cal_lab)

    if not return_stats:
        return calibrated_rgb

    cal_rgb_lab = _rgb_to_cielab(calibrated_rgb)
    cal_int = cal_rgb_lab[iy1:iy2, ix1:ix2]
    delta_e_after = float(np.mean(np.linalg.norm(cal_int - ref_int, axis=-1)))

    stats = CalibrationStats(
        lab_gain=(gains[0], gains[1], gains[2]),
        lab_offset=(offsets[0], offsets[1], offsets[2]),
        interior_margin=float(interior_margin),
        interior_delta_e_before=delta_e_before,
        interior_delta_e_after=delta_e_after,
    )
    return calibrated_rgb, stats


def extract_lab_border_stats(card_rgb: np.ndarray, border_ratio: float = 0.15) -> np.ndarray:
    """Extract float32 `(12,)` CIELAB border ring stats `(mean, std, p25, p75)` for `L*, a*, b*`."""
    rgb_u8 = _ensure_rgb_uint8(card_rgb)
    h, w = rgb_u8.shape[:2]
    lab = _rgb_to_cielab(rgb_u8)

    ix1, ix2, iy1, iy2 = _interior_bounds(w, h, border_ratio)
    border_mask = np.ones((h, w), dtype=bool)
    if ix1 > 0 or iy1 > 0:
        border_mask[iy1:iy2, ix1:ix2] = False
    if not np.any(border_mask):
        border_mask[:, :] = True

    pixels = lab[border_mask]  # (N, 3)
    stats: list[float] = []
    for c in range(3):
        ch = pixels[:, c]
        stats.extend([
            float(np.mean(ch)),
            float(np.std(ch)),
            float(np.percentile(ch, 25.0)),
            float(np.percentile(ch, 75.0)),
        ])
    return np.asarray(stats, dtype=np.float32)


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    """Flatten to 1D float32 and L2-normalize."""
    v = np.asarray(vec, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(v))
    if norm > 1e-8:
        v = v / norm
    return v


class LocalScannerPrototypeBank:
    """Local persistent bank of scanner-calibrated parallel border prototypes."""

    def __init__(self, storage_dir: Optional[Path | str] = None) -> None:
        if storage_dir is None:
            base = Path(os.environ.get("CARDS_BASE_DIR", tempfile.gettempdir()))
            self.storage_dir = base / "Cache" / "Scanner_Prototypes"
        else:
            self.storage_dir = Path(storage_dir)

        self._meta: list[dict[str, Any]] = []
        self._embeddings: list[np.ndarray] = []
        self._lab_stats: list[np.ndarray] = []
        self._key_to_idx: dict[tuple[str, str, str], int] = {}

        if (self.storage_dir / "prototypes_vectors.npz").exists() and (
            self.storage_dir / "prototypes_meta.json"
        ).exists():
            self.load()

    def __len__(self) -> int:
        return len(self._meta)

    def _resolve_lab_stats(
        self,
        card_rgb: Optional[np.ndarray],
        lab_stats: Optional[np.ndarray],
    ) -> Optional[np.ndarray]:
        if lab_stats is not None:
            arr = np.asarray(lab_stats, dtype=np.float32).reshape(-1)
            if arr.shape != (12,):
                raise ValueError(f"Expected lab_stats shape (12,), got {arr.shape}")
            return arr
        if card_rgb is not None:
            return extract_lab_border_stats(card_rgb)
        return None

    def add_prototype(
        self,
        set_name: str,
        subset_name: str,
        scanner_source: str,
        border_embedding: np.ndarray,
        card_rgb: Optional[np.ndarray] = None,
        lab_stats: Optional[np.ndarray] = None,
    ) -> None:
        """Add or update a prototype entry for `(set_name, subset_name, scanner_source)`."""
        emb = _l2_normalize(border_embedding)
        resolved_lab = self._resolve_lab_stats(card_rgb, lab_stats)
        key = (str(set_name), str(subset_name), str(scanner_source))

        if key in self._key_to_idx:
            idx = self._key_to_idx[key]
            if self._embeddings[idx].shape != emb.shape:
                raise ValueError(
                    f"Embedding dimension mismatch for {key}: "
                    f"expected {self._embeddings[idx].shape}, got {emb.shape}"
                )
            n = int(self._meta[idx]["sample_count"])
            updated_emb = _l2_normalize((self._embeddings[idx] * n + emb) / float(n + 1))
            self._embeddings[idx] = updated_emb

            if resolved_lab is not None:
                if bool(self._meta[idx]["has_lab_stats"]):
                    self._lab_stats[idx] = (
                        (self._lab_stats[idx] * n + resolved_lab) / float(n + 1)
                    ).astype(np.float32)
                else:
                    self._lab_stats[idx] = resolved_lab
                    self._meta[idx]["has_lab_stats"] = True

            self._meta[idx]["sample_count"] = n + 1
            return

        if self._embeddings and self._embeddings[0].shape != emb.shape:
            raise ValueError(
                f"Embedding dimension mismatch: bank has {self._embeddings[0].shape}, got {emb.shape}"
            )

        idx = len(self._meta)
        self._key_to_idx[key] = idx
        self._embeddings.append(emb)
        if resolved_lab is not None:
            self._lab_stats.append(resolved_lab)
            has_lab = True
        else:
            self._lab_stats.append(np.full((12,), np.nan, dtype=np.float32))
            has_lab = False

        self._meta.append(
            {
                "set_name": str(set_name),
                "subset_name": str(subset_name),
                "scanner_source": str(scanner_source),
                "sample_count": 1,
                "has_lab_stats": has_lab,
            }
        )

    def record_confirmed_card(
        self,
        set_name: str,
        subset_name: str,
        scanner_source: str,
        border_embedding: np.ndarray,
        card_rgb: Optional[np.ndarray] = None,
        auto_save: bool = True,
    ) -> Optional[tuple[Path, Path]]:
        """Record a user-confirmed card prototype and optionally persist atomically."""
        self.add_prototype(
            set_name=set_name,
            subset_name=subset_name,
            scanner_source=scanner_source,
            border_embedding=border_embedding,
            card_rgb=card_rgb,
        )
        if auto_save:
            return self.save()
        return None

    def _entry_matches_spec(self, meta: dict[str, Any], spec: Any) -> bool:
        """Return True when stored `meta` matches a `(set, subset[, scanner_source])` spec."""
        if isinstance(spec, dict):
            s_name = str(spec.get("set_name") or spec.get("Set") or spec.get("set") or "").strip()
            sub_name = str(spec.get("subset_name") or spec.get("Subset") or spec.get("subset") or "").strip()
            src_raw = spec.get("scanner_source")
        elif isinstance(spec, (tuple, list)) and len(spec) >= 2:
            s_name = str(spec[0] or "").strip()
            sub_name = str(spec[1] or "").strip()
            src_raw = spec[2] if len(spec) >= 3 else None
        else:
            return False

        if not s_name:
            return False

        meta_set = str(meta.get("set_name") or "").strip()
        meta_sub = str(meta.get("subset_name") or "").strip()
        meta_src = str(meta.get("scanner_source") or "").strip()

        if meta_set.lower() != s_name.lower():
            return False
        if sub_name and sub_name != "*" and meta_sub.lower() != sub_name.lower():
            return False
        if src_raw is not None:
            src_str = str(src_raw).strip()
            if src_str and src_str != "*" and meta_src.lower() != src_str.lower():
                return False
        return True

    def count_matching_prototypes(self, specs: list[Any]) -> int:
        """Count stored prototype entries matching any item in `specs` without mutating state."""
        if not self._meta or not specs:
            return 0
        matched = 0
        for meta in self._meta:
            if any(self._entry_matches_spec(meta, sp) for sp in specs):
                matched += 1
        return matched

    def remove_prototypes(
        self,
        specs: list[Any],
        *,
        auto_save: bool = True,
    ) -> int:
        """Atomically purge prototype entries matching any `(set_name, subset_name[, scanner_source])` in `specs`.

        Removes matching entries completely from `_meta`, `_embeddings`, and `_lab_stats`
        so mis-identified commits cannot leave blended embeddings behind, rebuilds
        `_key_to_idx`, and optionally persists atomically to disk.
        Returns the number of prototype entries purged.
        """
        if not self._meta or not specs:
            return 0

        kept_meta: list[dict[str, Any]] = []
        kept_embs: list[np.ndarray] = []
        kept_labs: list[np.ndarray] = []
        kept_keys: dict[tuple[str, str, str], int] = {}
        removed = 0

        for idx, meta in enumerate(self._meta):
            if any(self._entry_matches_spec(meta, sp) for sp in specs):
                removed += 1
                continue
            new_idx = len(kept_meta)
            key = (
                str(meta["set_name"]),
                str(meta["subset_name"]),
                str(meta["scanner_source"]),
            )
            kept_keys[key] = new_idx
            kept_meta.append(meta)
            kept_embs.append(self._embeddings[idx])
            kept_labs.append(self._lab_stats[idx])

        if removed > 0:
            self._meta = kept_meta
            self._embeddings = kept_embs
            self._lab_stats = kept_labs
            self._key_to_idx = kept_keys
            if auto_save:
                self.save()
        return removed

    def save(self) -> tuple[Path, Path]:
        """Persist prototype vectors (`prototypes_vectors.npz`) and metadata (`prototypes_meta.json`)."""
        write_dir = resolve_sandbox_write_path(self.storage_dir)
        write_dir.mkdir(parents=True, exist_ok=True)
        vectors_path = write_dir / "prototypes_vectors.npz"
        meta_path = write_dir / "prototypes_meta.json"

        if self._embeddings:
            emb_mat = np.stack(self._embeddings, axis=0).astype(np.float32)
            lab_mat = np.stack(self._lab_stats, axis=0).astype(np.float32)
        else:
            emb_mat = np.zeros((0, 0), dtype=np.float32)
            lab_mat = np.zeros((0, 12), dtype=np.float32)

        payload = {
            "version": 1,
            "count": len(self._meta),
            "prototypes": self._meta,
        }

        def _write_vectors(tmp_p: Path) -> None:
            with open(tmp_p, "wb") as fh:
                np.savez(fh, embeddings=emb_mat, lab_stats=lab_mat)

        atomic_write_bytes(vectors_path, _write_vectors)
        atomic_write_text(meta_path, json.dumps(payload, indent=2), encoding="utf-8")

        return vectors_path, meta_path

    def load(self) -> bool:
        """Load prototype vectors and metadata from `self.storage_dir`."""
        vectors_path = resolve_sandbox_read_path(self.storage_dir / "prototypes_vectors.npz")
        meta_path = resolve_sandbox_read_path(self.storage_dir / "prototypes_meta.json")
        if not vectors_path.exists() or not meta_path.exists():
            return False

        with open(meta_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)

        prototypes = payload.get("prototypes", [])
        with np.load(vectors_path) as data:
            emb_mat = np.asarray(data["embeddings"], dtype=np.float32)
            lab_mat = np.asarray(data["lab_stats"], dtype=np.float32)

        self._meta = []
        self._embeddings = []
        self._lab_stats = []
        self._key_to_idx = {}

        for i, entry in enumerate(prototypes):
            meta_entry = {
                "set_name": str(entry["set_name"]),
                "subset_name": str(entry["subset_name"]),
                "scanner_source": str(entry["scanner_source"]),
                "sample_count": int(entry.get("sample_count", 1)),
                "has_lab_stats": bool(entry.get("has_lab_stats", False)),
            }
            key = (
                meta_entry["set_name"],
                meta_entry["subset_name"],
                meta_entry["scanner_source"],
            )
            self._key_to_idx[key] = i
            self._meta.append(meta_entry)
            self._embeddings.append(_l2_normalize(emb_mat[i]))
            self._lab_stats.append(np.asarray(lab_mat[i], dtype=np.float32))

        return True

    def query(
        self,
        set_name: str,
        border_embedding: np.ndarray,
        card_rgb: Optional[np.ndarray] = None,
        lab_stats: Optional[np.ndarray] = None,
        subset_candidates: Optional[list[str]] = None,
        scanner_source: Optional[str] = None,
        top_k: int = 5,
    ) -> list[PrototypeMatch]:
        """Query stored prototypes for `set_name` and return top-k `PrototypeMatch` sorted descending."""
        if not self._meta or top_k <= 0:
            return []

        q_emb = _l2_normalize(border_embedding)
        q_lab = self._resolve_lab_stats(card_rgb, lab_stats)
        cand_set = set(subset_candidates) if subset_candidates is not None else None

        matches: list[PrototypeMatch] = []
        for idx, meta in enumerate(self._meta):
            if meta["set_name"] != set_name:
                continue
            if cand_set is not None and meta["subset_name"] not in cand_set:
                continue
            if scanner_source is not None and meta["scanner_source"] != scanner_source:
                continue

            p_emb = self._embeddings[idx]
            if p_emb.shape != q_emb.shape:
                continue

            cos_sim = float(np.clip(np.dot(q_emb, p_emb), -1.0, 1.0))
            cos_score = float(np.clip(cos_sim, 0.0, 1.0))

            if q_lab is not None and bool(meta["has_lab_stats"]):
                p_lab = self._lab_stats[idx]
                q_means = q_lab[[0, 4, 8]]
                p_means = p_lab[[0, 4, 8]]
                lab_delta_e = float(np.linalg.norm(q_means - p_means))
                lab_score = float(np.exp(-lab_delta_e / 25.0))
                similarity = float(np.clip(0.70 * cos_score + 0.30 * lab_score, 0.0, 1.0))
            else:
                lab_delta_e = 0.0
                similarity = cos_score

            matches.append(
                PrototypeMatch(
                    set_name=meta["set_name"],
                    subset_name=meta["subset_name"],
                    scanner_source=meta["scanner_source"],
                    similarity=similarity,
                    border_cos_sim=cos_sim,
                    lab_delta_e=lab_delta_e,
                    sample_count=int(meta["sample_count"]),
                )
            )

        matches.sort(key=lambda m: m.similarity, reverse=True)
        return matches[:top_k]

    def score_subset(
        self,
        set_name: str,
        subset_name: str,
        border_embedding: np.ndarray,
        card_rgb: Optional[np.ndarray] = None,
        lab_stats: Optional[np.ndarray] = None,
        scanner_source: Optional[str] = None,
    ) -> Optional[float]:
        """Return best similarity in `[0.0, 1.0]` for `(set_name, subset_name)` or `None` if absent."""
        matches = self.query(
            set_name=set_name,
            border_embedding=border_embedding,
            card_rgb=card_rgb,
            lab_stats=lab_stats,
            subset_candidates=[subset_name],
            scanner_source=scanner_source,
            top_k=1,
        )
        if not matches:
            return None
        return matches[0].similarity


def build_synthetic_parallel_preview(
    player_base_warped: np.ndarray,
    peer_parallel_warped_list: list[np.ndarray],
    border_ratio: float = 0.15,
) -> np.ndarray:
    """Composite the pixel-wise median peer border frame around Player A's unmodified interior."""
    if not peer_parallel_warped_list:
        raise ValueError("peer_parallel_warped_list must contain at least one peer image")

    base_rgb = _ensure_rgb_uint8(player_base_warped)
    h, w = base_rgb.shape[:2]

    resized_peers: list[np.ndarray] = []
    for peer in peer_parallel_warped_list:
        p_rgb = _ensure_rgb_uint8(peer)
        if p_rgb.shape[:2] != (h, w):
            p_rgb = cv2.resize(p_rgb, (w, h), interpolation=cv2.INTER_AREA)
        resized_peers.append(p_rgb)

    peer_stack = np.stack(resized_peers, axis=0)
    median_frame = np.clip(np.round(np.median(peer_stack, axis=0)), 0, 255).astype(np.uint8)

    ix1, ix2, iy1, iy2 = _interior_bounds(w, h, border_ratio)
    out = median_frame.copy()
    out[iy1:iy2, ix1:ix2] = base_rgb[iy1:iy2, ix1:ix2]
    return out
