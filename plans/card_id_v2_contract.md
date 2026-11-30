# Card ID v2 — Phase 0 Interface Contract (`@coordinator`)

> **Isolation Rules:** Work strictly inside `C:\Tabulas Card Hub\App_Sandbox`. Never read/write/modify `C:\Tabulas Card Hub\App`, `C:\Tabulas Card Hub\Data`, `C:\Tabulas Card Hub\Cache`, `D:\Tabulas Set Library`, or `F:\Tabulas Archive`. Never touch port `5000`, never kill existing Python/driver processes, never launch browser automation, and never make live web calls.
> Every Python/pytest command must set isolated `%TEMP%` env vars (`CARDS_BASE_DIR`, `TABULAS_SET_LIBRARY_DIR`, `TABULAS_ARCHIVE_DIR`) and use `tmp_path` / `tempfile` for file output.
> All ONNX Runtime inference must prefer `DmlExecutionProvider` -> `CPUExecutionProvider` (never assuming CUDA is installed).

---

## 1. Worker 1 — `@edge-obb-worker`

- **Exclusive files:**
  - `Core/card_geometry_config.json`
  - `Core/card_geometry.py`
  - `Core/obb_dataset_tools.py`
  - `tests/test_card_geometry.py`

### `Core/card_geometry_config.json`
External JSON configuration containing:
- `"aspect_ratio_wh": 0.7142857` (`5 / 7`)
- `"aspect_ratio_hw": 1.4` (`7 / 5`)
- `"canonical_size_wh": [560, 784]`
- `"clahe_clip_limit": 2.5`
- `"clahe_tile_grid_size": [8, 8]`
- `"l_edge_weight": 0.55`
- `"sat_edge_weight": 0.45`
- `"chroma_edge_weight": 0.25`
- `"canny_low": 35`
- `"canny_high": 110`
- `"snap_band_ratio": 0.065`
- `"min_quad_area_ratio": 0.12`
- `"max_quad_area_ratio": 0.995`
- `"obb_default_model_filename": "yolo26n_card_obb.onnx"`
- `"obb_input_size": [640, 640]`
- `"obb_conf_threshold": 0.35`

### `Core/card_geometry.py`
- **`@dataclass class CardQuadResult`**:
  - `corners: np.ndarray` — `float32`, shape `(4, 2)` ordered `[TL, TR, BR, BL]` in `(x, y)` pixel coordinates.
  - `confidence: float` — in `[0.0, 1.0]`.
  - `method: str` — one of `"obb_onnx"`, `"hybrid_4edge"`, `"hybrid_3edge_snap"`, `"min_area_rect"`, `"full_image_fallback"`.
  - `edge_strengths: tuple[float, float, float, float]` — `(top, right, bottom, left)` each in `[0.0, 1.0]`.
  - `snapped_edge: Optional[str] = None` — `None | "top" | "right" | "bottom" | "left"`.
  - `is_landscape: bool = False`.
- **`load_card_geometry_config(config_path: Optional[Path | str] = None) -> dict[str, Any]`**
- **`order_quad_corners(pts: np.ndarray) -> np.ndarray`**:
  - Returns `float32` shape `(4, 2)` ordered `[TL, TR, BR, BL]`.
- **`compute_hybrid_edge_map(rgb: np.ndarray, cfg: Optional[dict] = None) -> np.ndarray`**:
  - Combines `CLAHE(L*)` Sobel gradient magnitude + HSV `Saturation` Sobel gradient magnitude (+ optional `Lab` chroma gradient) so shadowed/faint edges against dark/black backgrounds survive even when grayscale luminance drops out.
- **`detect_card_quad_hybrid(img: Image.Image | np.ndarray, model_path: Optional[Path | str] = None, cfg: Optional[dict] = None, allow_obb: bool = False) -> CardQuadResult`**:
  - Purely in-memory RGB `uint8` processing.
  - If `allow_obb=True` and valid `.onnx` exists, attempts `_run_obb_onnx_only(rgb, model_path, cfg)`.
  - Otherwise runs hybrid `CLAHE(L*) + HSV Saturation` boundary detection:
    - When 4 strong edges are detected cleanly, intersects the 4 boundary lines into `[TL, TR, BR, BL]` (`method="hybrid_4edge"`).
    - **3-Edge + Rigid 5:7 Aspect-Ratio Snapper (`method="hybrid_3edge_snap"`)**: when 3 strong edges are found and 1 edge is shadowed/weak, derives expected dimension from the two opposite strong edges (`H = W * 7/5` for portrait, `W = H * 5/7` for portrait, or `7:5` if horizontal/landscape), projects the expected 4th line parallel to its opposite edge, searches `±snap_band_ratio * expected_dim` along the perpendicular hybrid edge profile for the strongest faint peak, snaps to that peak (or exact `5:7` projection if flat), and populates `snapped_edge`.
- **`predict_card_quad_obb(img: Image.Image | np.ndarray, model_path: Optional[Path | str] = None, cfg: Optional[dict] = None) -> CardQuadResult`**:
  - Resolves `model_path` (default `Core.config.NEURAL_MODELS_DIR / cfg["obb_default_model_filename"]`).
  - Uses `DmlExecutionProvider` -> `CPUExecutionProvider` (never assuming CUDA). Supports `[1, N, 6+]` / `[1, 6+, N]` (`[cx, cy, w, h, conf, angle_rad]` or 8-coord OBB).
  - Gracefully falls back to `detect_card_quad_hybrid(img, allow_obb=False, cfg=cfg)` whenever weights are missing or ONNX fails.
- **`warp_card_to_canonical(img: Image.Image | np.ndarray, quad: CardQuadResult | np.ndarray, out_size: Optional[tuple[int, int]] = (560, 784)) -> np.ndarray`**:
  - Purely in-memory `cv2.getPerspectiveTransform` + `cv2.warpPerspective(..., flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)`. Never modifies disk files.
  - `out_size` is `(width, height)`. Default `(560, 784)` produces shape `(784, 560, 3)` RGB `uint8`.
  - When `out_size is None`, computes natural `(nat_w, nat_h)` (`>= 32px`) from quad opposite edge lengths so `_crop_inner_card_for_id` preserves original scale.

### `Core/obb_dataset_tools.py`
- **`export_obb_prelabels(scan_dir: Path | str, out_dir: Path | str, max_images: int = 250, class_id: int = 0, class_name: str = "card", copy_images: bool = True) -> dict[str, Any]`**:
  - Scans up to `max_images` `.jpg`/`.jpeg`/`.png` images in `scan_dir`, runs `detect_card_quad_hybrid`, writes Ultralytics YOLO-OBB `.txt` files (`<class_id> x1 y1 x2 y2 x3 y3 x4 y4`, normalized `[0.0, 1.0]`) to `out_dir/labels/<stem>.txt`, optionally copies images to `out_dir/images/`, writes `out_dir/dataset.yaml`, and returns summary dict.

---

## 2. Worker 2 — `@color-cal-worker`

- **Exclusive files:**
  - `Core/color_calibration.py`
  - `tests/test_color_calibration.py`

### `Core/color_calibration.py`
- **`@dataclass class CalibrationStats`**:
  - `lab_gain: tuple[float, float, float]`
  - `lab_offset: tuple[float, float, float]`
  - `interior_margin: float`
  - `interior_delta_e_before: float`
  - `interior_delta_e_after: float`
- **`@dataclass class PrototypeMatch`**:
  - `set_name: str`
  - `subset_name: str`
  - `scanner_source: str`
  - `similarity: float`
  - `border_cos_sim: float`
  - `lab_delta_e: float`
  - `sample_count: int`
- **`calibrate_scan_to_reference(warped_scan: np.ndarray, base_ref: np.ndarray, interior_margin: float = 0.15, return_stats: bool = False) -> np.ndarray | tuple[np.ndarray, CalibrationStats]`**:
  - Resizes `base_ref` in memory to `(W, H)` of `warped_scan` if shapes differ.
  - Converts both RGB `uint8` arrays to `CIELAB` `float32` (`L*`, centered `a* = a - 128.0`, centered `b* = b - 128.0`).
  - Computes per-channel mean/std **strictly inside the shared interior region** `[iy1:iy2, ix1:ix2]` (`ix1 = round(W * interior_margin)`, `ix2 = W - ix1`, `iy1 = round(H * interior_margin)`, `iy2 = H - iy1`), excluding the outer `15%` border ring.
  - Computes clamped gain `g_c = np.clip(std_ref_c / max(std_scan_c, 1.0), 0.4, 3.0)` (if `std_scan_c < 1.0`, `g_c = 1.0`) and offset `o_c = mu_ref_c - g_c * mu_scan_c`, applies `cal_c = g_c * full_scan_c + o_c` to the **entire** warped scan, converts back to RGB `uint8`, and returns `calibrated_rgb` (or `(calibrated_rgb, CalibrationStats)`).
- **`extract_lab_border_stats(card_rgb: np.ndarray, border_ratio: float = 0.15) -> np.ndarray`**:
  - Returns `float32` `(12,)` `Lab` border ring statistics (`mean, std, p25, p75` for `L*, a*, b*`).
- **`class LocalScannerPrototypeBank`**:
  - `__init__(self, storage_dir: Optional[Path | str] = None)`: defaults to `Path(os.environ.get("CARDS_BASE_DIR", tempfile.gettempdir())) / "Cache" / "Scanner_Prototypes"`. Persists `prototypes_vectors.npz` + `prototypes_meta.json`.
  - `add_prototype(self, set_name: str, subset_name: str, scanner_source: str, border_embedding: np.ndarray, card_rgb: Optional[np.ndarray] = None, lab_stats: Optional[np.ndarray] = None) -> None`
  - `save(self) -> tuple[Path, Path]`
  - `load(self) -> bool`
  - `query(self, set_name: str, border_embedding: np.ndarray, card_rgb: Optional[np.ndarray] = None, lab_stats: Optional[np.ndarray] = None, subset_candidates: Optional[list[str]] = None, scanner_source: Optional[str] = None, top_k: int = 5) -> list[PrototypeMatch]`
  - `score_subset(self, set_name: str, subset_name: str, border_embedding: np.ndarray, card_rgb: Optional[np.ndarray] = None, lab_stats: Optional[np.ndarray] = None, scanner_source: Optional[str] = None) -> Optional[float]` -> `[0.0, 1.0]` similarity or `None`.
- **`build_synthetic_parallel_preview(player_base_warped: np.ndarray, peer_parallel_warped_list: list[np.ndarray], border_ratio: float = 0.15) -> np.ndarray`**:
  - Resizes peer images to `(W, H)` of `player_base_warped`, computes pixel-wise `np.median` border frame (`border_ratio`), and composites it around `player_base_warped`'s exact unmodified interior pixels.

---

## 3. Worker 3 — `@parallel-infer-worker`

- **Exclusive files:**
  - `Core/parallel_taxonomy.json`
  - `Core/parallel_inference.py`
  - `tests/test_parallel_inference.py`

### `Core/parallel_taxonomy.json`
External JSON mapping trading-card parallel names across two axes:
- `"colors"`: `base_white`, `orange`, `black`, `gold`, `blue`, `red`, `green`, `purple`, `pink`, `yellow`, `aqua`, `silver`, `sepia` (with synonyms).
- `"finishes"`: `paper_base`, `rainbow_foil`, `sandglitter`, `refractor`, `crackle`, `holofoil`, `shimmer`, `wave`, `mojo`, `pulsar`, `diamante` (with longest-phrase-first matching rules).

### `Core/parallel_inference.py`
- **`@dataclass(frozen=True) class ParallelTaxonomyMatch`**: `raw_name: str`, `color: str`, `finish: str`, `is_base: bool`
- **`decompose_parallel_name(subset_name: str, taxonomy: Optional[dict] = None) -> ParallelTaxonomyMatch`**
- **`class PatchEmbeddingExtractor`**:
  - `__init__(self, model_path: Optional[Path | str] = None, backend_fn: Optional[Callable[[np.ndarray], tuple[np.ndarray, np.ndarray, np.ndarray]]] = None, prefer_gpu: bool = True, border_rings: int = 2, grid_hw: tuple[int, int] = (21, 15))`
  - Supports frozen DINOv2 ONNX (`DmlExecutionProvider` -> `CPUExecutionProvider`), optional injected backend, and deterministic offline lightweight patch extractor (<5 ms, zero weight downloads required).
  - `extract(self, card_rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]` returning `(interior_vec, border_patch_grid, full_vec)`:
    - `interior_vec`: `float32` `(D,)` L2-normalized.
    - `border_patch_grid`: `float32` `(N_border, D)` structured into `[color_subspace | finish_texture_subspace | backbone_spatial_subspace]`.
    - `full_vec`: `float32` `(D,)` L2-normalized.
  - `extract_color_finish_vectors(self, border_patch_grid: np.ndarray) -> tuple[np.ndarray, np.ndarray]` returning L2-normalized `(color_vec, finish_vec)`.
- **`@dataclass class ParallelCandidateScore`**:
  - `subset_name: str`, `total_score: float`, `interior_sim: float`, `direct_sim: Optional[float]`, `style_delta_sim: Optional[float]`, `factorized_score: Optional[float]`, `color_sim: Optional[float]`, `finish_sim: Optional[float]`, `prototype_sim: Optional[float]`, `taxonomy: ParallelTaxonomyMatch`, `breakdown: dict[str, Any]`
- **`class ZeroShotParallelInferencer`**:
  - `__init__(self, extractor: Optional[PatchEmbeddingExtractor] = None, taxonomy_path: Optional[Path | str] = None, prototype_bank: Optional[Any] = None)`
  - `infer(self, query_rgb: np.ndarray, candidate_parallels: list[str], player_refs: dict[str, np.ndarray | list[np.ndarray]], peer_refs: Optional[dict[str, dict[str, np.ndarray]]] = None, set_name: str = "", card_number: str = "", scanner_source: Optional[str] = None) -> list[ParallelCandidateScore]`:
    - Computes:
      1. `interior_sim` against Player A references.
      2. `direct_sim` when Player A has candidate `P`.
      3. `style_delta_sim`: $\Delta_P = \text{mean}_i(\vec{v}_{i,P} - \vec{v}_{i,\text{Base}})$ over peer players, synthesizing $\hat{v}_{A,P} = \vec{v}_{A,\text{Base}} + \Delta_P$ on `border_patch_grid`.
      4. `factorized_score`: conjunction-aware blend (`0.35 * mean + 0.65 * sqrt(max(0, color_sim) * max(0, finish_sim))`) over `color_sim` (all Player A + Peer refs sharing `cand.color`) and `finish_sim` (all Player A + Peer refs sharing `cand.finish`), so dual-axis matches decisively beat single-axis partial matches.
      5. Optional `prototype_sim` from `LocalScannerPrototypeBank.score_subset(...)`.
      6. Weighted renormalized fusion over available signals (never penalizing unseen candidates for missing `direct_sim`).
    - Returns `list[ParallelCandidateScore]` sorted descending by `total_score`.
