from __future__ import annotations

import csv
import io
import json
import uuid
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pandas as pd
from PIL import Image, ImageDraw
import pytest
import requests

from Core.batch_processor import patch_stage2_manifest_for_sku
from Core.catalog_mmap import (
    close_all_catalog_readers,
    ensure_shared_catalog,
    evaluate_cmp_subset_vetoes,
    extract_cmp_code_5_to_9,
    extract_cmp_from_back_image_2p5x,
)
from Core.copy_stacker import (
    cluster_batch_copy_stacks,
    consolidate_post_stage2_copy_stacks,
)
from Core.parallel_inference import (
    ZeroShotParallelInferencer,
    apply_stage1_parallel_eligibility_vetoes,
    evaluate_base_delta_gate,
    locate_inner_card_in_toploader,
)
from Core.prototype_composites import (
    _build_set_prototypes,
    clear_prototype_memory_cache,
    extract_card_dual_vectors,
    has_uniform_outer_border_frame,
    is_macro_snippet_reference,
    load_scanner_parallel_memory,
    record_scanner_parallel_memory,
)
import Core.secret_vault as secret_vault
from Core.valuation_engine import get_quota_status, record_cardsight_call
import Core.vision_grader as vg


@pytest.fixture(autouse=True)
def isolated_sandbox_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """
    Strictly isolates every test inside pytest `tmp_path` (`%TEMP%`), blocks all live
    external HTTP requests, and closes all mmap SQLite readers cleanly on teardown.
    """
    base_dir = tmp_path / "hub_base"
    lib_dir = tmp_path / "set_library"
    arc_dir = tmp_path / "archive"
    vault_dir = tmp_path / "vault_isolated"

    for d in (base_dir, lib_dir, arc_dir, vault_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.delenv("CARDSIGHT_API_KEY", raising=False)
    monkeypatch.setitem(vg.RUNTIME_CONFIG, "cardsight_api_key", "")
    monkeypatch.setitem(vg.RUNTIME_CONFIG, "enable_cardsight_fallback", True)
    monkeypatch.setattr(vg, "CARDSIGHT_API_KEY", "")

    def _forbid_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("Live external HTTP calls are strictly forbidden in pytest!")

    monkeypatch.setattr(requests, "get", _forbid_network)
    monkeypatch.setattr(requests, "post", _forbid_network)
    monkeypatch.setattr(requests.Session, "request", _forbid_network)

    yield base_dir

    close_all_catalog_readers()
    clear_prototype_memory_cache()


# ==============================================================================
# Synthetic Card & Holder Builders (Deterministic, Offline)
# ==============================================================================
def _make_card_rgb(
    width: int = 300,
    height: int = 420,
    *,
    border_rgb: tuple[int, int, int] = (242, 242, 240),
    border_frac: float = 0.055,
    crackle_texture: bool = False,
    printed_border_text: bool = False,
    foil_crest: bool = False,
    borderless: bool = False,
    seed: int = 101,
) -> np.ndarray:
    rng = np.random.default_rng(seed)
    img = np.zeros((height, width, 3), dtype=np.uint8)

    # Rich asymmetric interior player/stadium artwork so 0/90/180/270 angles are distinct
    yy = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    xx = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]
    sky_grass_r = np.clip(55.0 + 140.0 * (1.0 - yy) + 35.0 * xx, 0, 255)
    sky_grass_g = np.clip(95.0 + 115.0 * yy + 25.0 * (1.0 - xx), 0, 255)
    sky_grass_b = np.clip(185.0 * (1.0 - yy) + 45.0 * yy + 30.0 * xx, 0, 255)
    interior = np.stack([sky_grass_r, sky_grass_g, sky_grass_b], axis=2).astype(np.uint8)

    # Asymmetric jersey + cap + nameplate blocks inside interior
    cv2.rectangle(
        interior,
        (int(width * 0.26), int(height * 0.20)),
        (int(width * 0.68), int(height * 0.72)),
        (195, 48, 52),
        -1,
    )
    cv2.circle(
        interior,
        (int(width * 0.44), int(height * 0.25)),
        max(10, int(min(width, height) * 0.09)),
        (35, 55, 145),
        -1,
    )
    cv2.rectangle(
        interior,
        (int(width * 0.16), int(height * 0.78)),
        (int(width * 0.84), int(height * 0.89)),
        (25, 32, 48),
        -1,
    )
    noise = rng.integers(-6, 7, size=interior.shape, dtype=np.int16)
    interior = np.clip(interior.astype(np.int16) + noise, 0, 255).astype(np.uint8)

    if borderless:
        img[:, :] = interior
    else:
        img[:, :] = np.array(border_rgb, dtype=np.uint8)
        bx = max(6, int(round(width * border_frac)))
        by = max(6, int(round(height * border_frac)))
        if crackle_texture:
            checker = (((np.arange(height)[:, None] // 2) + (np.arange(width)[None, :] // 2)) % 2) * 76 - 38
            textured = np.clip(img.astype(np.int16) + checker[:, :, None], 0, 255).astype(np.uint8)
            img[:, :] = textured
        if printed_border_text:
            pil_b = Image.fromarray(img)
            dr = ImageDraw.Draw(pil_b)
            for x_t in range(24, width - 32, 22):
                dr.rectangle([x_t, 3, x_t + 9, max(5, by - 4)], fill=(20, 20, 25))
                dr.rectangle([x_t, height - by + 3, x_t + 9, height - 4], fill=(20, 20, 25))
            for y_t in range(32, height - 32, 22):
                dr.rectangle([3, y_t, max(5, bx - 4), y_t + 9], fill=(20, 20, 25))
                dr.rectangle([width - bx + 3, y_t, width - 4, y_t + 9], fill=(20, 20, 25))
            img = np.asarray(pil_b, dtype=np.uint8).copy()

        # Inner frame line + artwork
        cv2.rectangle(img, (bx, by), (width - bx, height - by), (30, 30, 35), 2)
        img[by + 2 : height - by - 2, bx + 2 : width - bx - 2] = interior[
            by + 2 : height - by - 2, bx + 2 : width - bx - 2
        ]

    if foil_crest:
        cx1, cy1 = int(width * 0.66), int(height * 0.16)
        cx2, cy2 = int(width * 0.84), int(height * 0.30)
        img[cy1:cy2, cx1:cx2] = np.array([250, 212, 35], dtype=np.uint8)

    return img


def _make_back_rgb(
    width: int = 300,
    height: int = 420,
    *,
    stock_rgb: tuple[int, int, int] = (232, 228, 218),
    header_rgb: tuple[int, int, int] = (24, 52, 118),
) -> np.ndarray:
    img = np.full((height, width, 3), stock_rgb, dtype=np.uint8)
    # Asymmetric top header banner + stat table lines + bottom CMP legal strip
    cv2.rectangle(img, (14, 14), (width - 14, int(height * 0.17)), header_rgb, -1)
    for r_i, y_frac in enumerate((0.28, 0.34, 0.40, 0.46, 0.52)):
        yy = int(height * y_frac)
        cv2.line(img, (20, yy), (width - 20, yy), (55, 55, 60), 2 if r_i == 0 else 1)
    for x_tick in range(24, width - 24, 11):
        cv2.rectangle(img, (x_tick, 22), (x_tick + 5, 38), (245, 245, 245), -1)
        cv2.rectangle(img, (x_tick, int(height * 0.89)), (x_tick + 4, int(height * 0.93)), (35, 35, 35), -1)
    return img


def _wrap_in_toploader_pvc(
    inner_card_rgb: np.ndarray,
    *,
    top_frac: float = 0.13,
    bottom_frac: float = 0.13,
    left_frac: float = 0.13,
    right_frac: float = 0.13,
) -> np.ndarray:
    ih, iw = inner_card_rgb.shape[:2]
    total_w = int(round(iw / max(0.35, 1.0 - left_frac - right_frac)))
    total_h = int(round(ih / max(0.35, 1.0 - top_frac - bottom_frac)))
    x1 = int(round(total_w * left_frac))
    y1 = int(round(total_h * top_frac))
    total_w = max(total_w, x1 + iw + 8)
    total_h = max(total_h, y1 + ih + 8)

    # Characteristic cool-blue rigid PVC plastic: RGB=(185, 200, 228) -> OpenCV HSV H~110, B-R=+43
    canvas = np.full((total_h, total_w, 3), (185, 200, 228), dtype=np.uint8)
    canvas[y1 : y1 + ih, x1 : x1 + iw] = inner_card_rgb
    return canvas


def _wrap_in_penny_sleeve(inner_card_rgb: np.ndarray, rim_frac: float = 0.045) -> np.ndarray:
    ih, iw = inner_card_rgb.shape[:2]
    px = max(6, int(round(iw * rim_frac)))
    py = max(8, int(round(ih * rim_frac)))
    canvas = np.full((ih + 2 * py, iw + 2 * px, 3), (210, 212, 214), dtype=np.uint8)
    cv2.rectangle(canvas, (px - 1, py - 1), (px + iw, py + ih), (95, 95, 95), 1)
    canvas[py : py + ih, px : px + iw] = inner_card_rgb
    return canvas


# ==============================================================================
# 1. CardSightAI Vault Lookup, UUID Hyphen Strip, 1-Call Quota & Local Back Verify
# ==============================================================================
def test_cardsight_missing_key_returns_diagnostic_and_zero_quota(tmp_path: Path) -> None:
    db_p = tmp_path / "quota_missing.sqlite3"
    front_pil = Image.fromarray(_make_card_rgb())
    skip_box: dict[str, str] = {}

    res = vg.identify_card_with_cardsight_fallback(
        front_pil,
        checklist_df=pd.DataFrame(),
        skip_reason_out=skip_box,
        db_path=db_p,
    )

    assert isinstance(res, dict)
    assert res["ok"] is False
    assert res["matched"] is False
    assert res["error"] == "cardsight_key_missing"
    assert res["reason"] == "cardsight_key_missing"
    assert res["api_calls_made"] == 0
    assert skip_box["reason"] == "cardsight_key_missing"
    assert get_quota_status(db_path=db_p)["cardsight"]["used"] == 0


def test_cardsight_vault_uuid_strip_1call_quota_back_verify_and_unindexed_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_p = tmp_path / "quota_live.sqlite3"
    # Runtime-generated random UUID key stored in isolated `%TEMP%` test vault (zero hardcoded keys!)
    generated_uuid = str(uuid.uuid4())
    expected_header_val = generated_uuid.replace("-", "")
    secret_vault.set_secret("CARDSIGHT_API_KEY", generated_uuid)

    checklist_df = pd.DataFrame(
        [
            {
                "Set": "2026 Topps Chrome",
                "Subset": "Base",
                "Card Number": "101",
                "Player": "Shohei Ohtani",
                "Team": "Los Angeles Dodgers",
                "Print Run": "",
                "Attributes": "",
            },
            {
                "Set": "2026 Topps Chrome",
                "Subset": "Prism Refractor",
                "Card Number": "101",
                "Player": "Shohei Ohtani",
                "Team": "Los Angeles Dodgers",
                "Print Run": "",
                "Attributes": "",
            },
            {
                "Set": "2026 Topps Chrome",
                "Subset": "Purple Refractor",
                "Card Number": "101",
                "Player": "Shohei Ohtani",
                "Team": "Los Angeles Dodgers",
                "Print Run": "250",
                "Attributes": "",
            },
        ]
    )

    # Wrap front card inside a PVC toploader to verify inner-card crop before upload
    tl_front_pil = Image.fromarray(_wrap_in_toploader_pvc(_make_card_rgb(border_rgb=(235, 235, 238))))
    back_pil = Image.fromarray(_make_back_rgb())

    captured_calls: list[dict[str, Any]] = []

    class _MockResp:
        status_code = 200
        content = b"{}"

        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def json(self) -> dict[str, Any]:
            return self._payload

    def _mock_post(url: str, headers: dict[str, str], files: dict[str, Any], timeout: int = 15) -> _MockResp:
        up_tuple = files["image"]
        raw_bytes = up_tuple[1].read()
        up_im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        up_arr = np.asarray(up_im, dtype=np.uint8)
        # Verify PVC blue border was stripped from the uploaded JPEG
        top_edge_b_minus_r = float(np.mean(up_arr[:6, :, 2].astype(np.float32) - up_arr[:6, :, 0].astype(np.float32)))
        captured_calls.append(
            {
                "url": url,
                "x_api_key_len": len(headers.get("X-API-Key", "")),
                "x_api_key_matches_stripped": headers.get("X-API-Key") == expected_header_val,
                "has_auth_bearer": "Authorization" in headers,
                "filename": up_tuple[0],
                "top_edge_b_minus_r": top_edge_b_minus_r,
            }
        )
        return _MockResp(
            {
                "detections": [
                    {
                        "confidence": 0.94,
                        "card": {
                            "id": "cs_2026_tc_101",
                            "releaseYear": "2026",
                            "releaseName": "Topps Chrome",
                            "setName": "Base Set",
                            "number": "101",
                            "name": "Shohei Ohtani",
                            "team": "Los Angeles Dodgers",
                            "parallel": "Base",
                            "parallelSuggestions": [
                                {"name": "Prism Refractor", "confidence": 0.78},
                                {"name": "Purple Refractor", "numberedTo": 250, "confidence": 0.40},
                            ],
                        },
                    }
                ]
            }
        )

    monkeypatch.setattr(requests, "post", _mock_post)

    # Pass back_img + local back OCR containing "PRISM" & "#101": must burn ONLY 1 API call!
    res = vg.identify_card_with_cardsight_fallback(
        tl_front_pil,
        checklist_df=checklist_df,
        back_img=back_pil,
        sport_hint="Baseball",
        ocr_signals={"back_lines": ["#101", "SHOHEI OHTANI", "PRISM", "CODE#CMP09412"]},
        allow_back_api_call=False,
        holder_type="toploader",
        db_path=db_p,
    )

    assert res is not None and res["ok"] is True and res["matched"] is True
    assert res["catalog_matched"] is True
    assert res["api_calls_made"] == 1
    assert len(captured_calls) == 1
    assert captured_calls[0]["url"].endswith("/v1/identify/card/baseball")
    assert captured_calls[0]["x_api_key_len"] == 32
    assert captured_calls[0]["x_api_key_matches_stripped"] is True
    assert captured_calls[0]["has_auth_bearer"] is False
    assert captured_calls[0]["filename"] == "card.jpg"
    assert captured_calls[0]["top_edge_b_minus_r"] < 15.0  # PVC blue rim stripped!
    assert res["Set"] == "2026 Topps Chrome"
    assert res["Card_Number"] == "101"
    assert res["Player"] == "Shohei Ohtani"
    assert res["Subset_Parallel"] == "Prism Refractor"
    assert res["Print_Run"] == ""
    assert res["back_verified"] is True
    assert get_quota_status(db_path=db_p)["cardsight"]["used"] == 1

    # Unindexed set (`catalog_matched=False`): set not yet in local Master_Checklist
    def _mock_unindexed_transport(url: str, headers: dict[str, str], files: dict[str, Any], timeout: int = 15) -> dict:
        return {
            "status_code": 200,
            "json": {
                "detections": [
                    {
                        "confidence": 0.91,
                        "card": {
                            "id": "cs_2026_finest_55",
                            "year": "2026",
                            "releaseName": "Topps Finest",
                            "setName": "Uncommon",
                            "number": "55",
                            "name": "Bobby Witt Jr.",
                            "team": "Kansas City Royals",
                            "parallel": {"name": "Aqua Shimmer", "numberedTo": 150},
                        },
                    }
                ]
            },
        }

    res_unidx = vg.identify_card_with_cardsight_fallback(
        tl_front_pil,
        checklist_df=checklist_df,
        sport_hint="baseball",
        transport=_mock_unindexed_transport,
        db_path=db_p,
    )
    assert res_unidx is not None and res_unidx["ok"] is True and res_unidx["matched"] is True
    assert res_unidx["catalog_matched"] is False
    assert "2026 Topps Finest" in res_unidx["Set"]
    assert res_unidx["Card_Number"] == "55"
    assert res_unidx["Player"] == "Bobby Witt Jr."
    assert "Aqua Shimmer" in res_unidx["Subset_Parallel"]
    assert res_unidx["Print_Run"] == "150"
    assert res_unidx["Needs_Review"] is True
    assert get_quota_status(db_path=db_p)["cardsight"]["used"] == 2

    # Record remaining calls to exhaust 750/mo quota and verify `quota_exhausted` blocks HTTP
    record_cardsight_call(748, db_path=db_p)
    res_exh = vg.identify_card_with_cardsight_fallback(
        tl_front_pil,
        checklist_df=checklist_df,
        db_path=db_p,
    )
    assert res_exh is not None and res_exh["ok"] is False
    assert res_exh["reason"] == "quota_exhausted"
    assert res_exh["api_calls_made"] == 0


# ==============================================================================
# 2. Landscape, Portrait (18% Pocket), Penny-Sleeve Inner Crop & Macro Rejection
# ==============================================================================
def test_universal_inner_card_crop_portrait_18pct_landscape_and_penny_sleeve() -> None:
    # Portrait card (300 x 420, aspect 1.40) inside asymmetric 18% open-top PVC toploader pocket
    portrait_card = _make_card_rgb(300, 420, border_rgb=(244, 240, 236))
    portrait_tl = _wrap_in_toploader_pvc(
        portrait_card,
        top_frac=0.185,
        bottom_frac=0.075,
        left_frac=0.115,
        right_frac=0.115,
    )
    res_p = locate_inner_card_in_toploader(portrait_tl, holder_type="auto")
    assert res_p["is_toploader"] is True
    assert res_p["holder_stripped"] is True
    assert 1.35 <= res_p["aspect_ratio"] <= 1.45
    crop_p = res_p["inner_crop_rgb"]
    # Verify 0% cool-blue PVC rim remains inside the 0.8%..3.3% border ring
    ring_p = crop_p[res_p["border_ring_mask"]]
    pvc_leftover_p = float(np.mean((ring_p[:, 2].astype(np.float32) - ring_p[:, 0].astype(np.float32)) >= 18.0))
    assert pvc_leftover_p == 0.0

    # Landscape card (420 x 300, aspect 1.40) inside asymmetric 18% open-side PVC toploader pocket
    landscape_card = cv2.rotate(portrait_card, cv2.ROTATE_90_CLOCKWISE)
    landscape_tl = _wrap_in_toploader_pvc(
        landscape_card,
        top_frac=0.115,
        bottom_frac=0.115,
        left_frac=0.185,
        right_frac=0.080,
    )
    res_l = locate_inner_card_in_toploader(landscape_tl, holder_type="toploader")
    assert res_l["is_toploader"] is True
    assert res_l["holder_stripped"] is True
    assert 1.35 <= res_l["aspect_ratio"] <= 1.45
    crop_l = res_l["inner_crop_rgb"]
    assert crop_l.shape[1] > crop_l.shape[0]
    ring_l = crop_l[res_l["border_ring_mask"]]
    pvc_leftover_l = float(np.mean((ring_l[:, 2].astype(np.float32) - ring_l[:, 0].astype(np.float32)) >= 18.0))
    assert pvc_leftover_l == 0.0

    # Penny sleeve (`PS_*`) tight-crop
    ps_scan = _wrap_in_penny_sleeve(portrait_card, rim_frac=0.05)
    res_ps = locate_inner_card_in_toploader(ps_scan, holder_type="auto", source_hint="PS_2026_Batch/0001_F.png")
    assert res_ps["is_penny_sleeve"] is True
    assert res_ps["holder_stripped"] is True
    assert 1.35 <= res_ps["aspect_ratio"] <= 1.45
    assert res_ps["inner_crop_rgb"].shape[0] < ps_scan.shape[0]
    assert res_ps["inner_crop_rgb"].shape[1] < ps_scan.shape[1]


def test_macro_snippet_reference_rejection_in_prototypes_and_zeroshot(tmp_path: Path) -> None:
    full_base = _make_card_rgb(300, 420, border_rgb=(245, 245, 245))
    is_mac_full, _ = is_macro_snippet_reference(full_base, is_rgb=True)
    assert is_mac_full is False

    # 1. Square relic swatch zoom (320 x 310 -> aspect 1.03 < 1.18)
    swatch_zoom = full_base[120:320, 60:255].copy()
    swatch_sq = cv2.resize(swatch_zoom, (320, 310), interpolation=cv2.INTER_CUBIC)
    is_mac_sq, rsn_sq = is_macro_snippet_reference(swatch_sq, subset_name="Flagship Real One Relics", is_rgb=True)
    assert is_mac_sq is True
    assert "non_card_aspect" in rsn_sq

    # 2. 1.40-aspect corner-only zoom of `First Card 1/1` (sub-patch of full_base upscaled to 300x420)
    corner_subpatch = full_base[0:168, 0:120].copy()
    corner_macro_140 = cv2.resize(corner_subpatch, (300, 420), interpolation=cv2.INTER_CUBIC)
    is_mac_corner, _ = is_macro_snippet_reference(
        corner_macro_140,
        base_ref_img=full_base,
        subset_name="First Card",
        is_rgb=True,
    )
    assert is_mac_corner is True

    # Verify `_build_set_prototypes` and `ZeroShotParallelInferencer` exclude macro-snippet uploads
    ref_dir = tmp_path / "refs"
    ref_dir.mkdir(parents=True, exist_ok=True)
    base_p = ref_dir / "base_f.jpg"
    macro_p = ref_dir / "first_card_macro_f.jpg"
    pink_p = ref_dir / "pink_full_f.jpg"
    Image.fromarray(full_base).save(base_p, quality=94)
    Image.fromarray(corner_macro_140).save(macro_p, quality=94)
    Image.fromarray(_make_card_rgb(300, 420, border_rgb=(245, 95, 165))).save(pink_p, quality=94)

    _, proto_finishes, _ = _build_set_prototypes(
        [
            {"set_raw": "2026 Topps", "subset_raw": "Base", "card_number": "1", "player_raw": "Aaron Judge", "front_path": base_p, "back_path": None},
            {"set_raw": "2026 Topps", "subset_raw": "First Card", "card_number": "1", "player_raw": "Aaron Judge", "front_path": macro_p, "back_path": None},
            {"set_raw": "2026 Topps", "subset_raw": "Pink Foil", "card_number": "1", "player_raw": "Aaron Judge", "front_path": pink_p, "back_path": None},
        ],
        catalog_reader=None,
    )
    built_subsets = {pf["parallel_subset"] for pf in proto_finishes}
    assert "Pink Foil" in built_subsets
    assert "First Card" not in built_subsets

    zs = ZeroShotParallelInferencer()
    assert zs._extract_ref("Flagship Real One Relics", swatch_sq) is None


# ==============================================================================
# 3. 3-Stage Parallel Funnel (Stage-1 Vetoes, Stage-2 Base Elimination, Stage-3 Memory)
# ==============================================================================
def test_stage1_all_five_hard_eligibility_vetoes(tmp_path: Path) -> None:
    candidates = [
        "Base",
        "Aqua Foil",
        "Pink Foil",
        "Gold",
        "Vintage Stock",
        "First Card",
        "75 Years of Topps",
        "Canvas",
        "SuperFractor",
        "Printing Plates",
        "Independence Day",
        "Memorial Day",
        "Clear",
        "Wood",
        "Real One Autographs",
        "Flagship Real One Relics",
        "True Photo",
        "Golden Mirror",
    ]
    pr_map = {
        ("2026 Topps", "Gold", "1"): "2026",
        ("2026 Topps", "Vintage Stock", "1"): "99",
    }
    bordered_front = _make_card_rgb(300, 420, border_rgb=(244, 244, 242), borderless=False)
    borderless_front = _make_card_rgb(300, 420, borderless=True)
    assert has_uniform_outer_border_frame(bordered_front, is_rgb=True) is True
    assert has_uniform_outer_border_frame(borderless_front, is_rgb=True) is False

    # (A) Unnumbered scan without auto/relic text, Base CMP, and uniform border:
    # Must veto all Print_Run != "", all known serial-only subsets, all auto/relic subsets,
    # Golden Mirror (different CMP), and True Photo (bordered scan)!
    res_unnum = apply_stage1_parallel_eligibility_vetoes(
        candidates,
        set_name="2026 Topps",
        card_number="1",
        stamped_serial=None,
        print_run_map=pr_map,
        front_ocr_text=["AARON JUDGE", "NEW YORK YANKEES"],
        back_ocr_text=["#1", "CODE#CMP09210"],
        subset_cmp_map={"Base": "CMP09210", "Golden Mirror": "CMP09299", "First Card": "CMP09255"},
        inner_front_rgb=bordered_front,
    )
    elig = set(res_unnum["eligible_subsets"])
    assert elig == {"Base", "Aqua Foil", "Pink Foil"}
    for must_veto in (
        "Gold",
        "Vintage Stock",
        "First Card",
        "75 Years of Topps",
        "Canvas",
        "SuperFractor",
        "Printing Plates",
        "Independence Day",
        "Memorial Day",
        "Clear",
        "Wood",
        "Real One Autographs",
        "Flagship Real One Relics",
        "True Photo",
        "Golden Mirror",
    ):
        assert must_veto in res_unnum["vetoed"], f"Expected {must_veto} to be hard-vetoed!"

    # (B) Serial `/99` IS read -> strictly filters to `Print_Run == 99` (`Vintage Stock`)
    res_sn99 = apply_stage1_parallel_eligibility_vetoes(
        candidates,
        set_name="2026 Topps",
        card_number="1",
        stamped_serial="99",
        print_run_map=pr_map,
        inner_front_rgb=bordered_front,
    )
    assert res_sn99["eligible_subsets"] == ["Vintage Stock"]

    # (C) Authenticity OCR (`CERTIFIED AUTOGRAPH` / `GAME-USED MEMORABILIA`) unlocks Auto & Relic
    res_auth = apply_stage1_parallel_eligibility_vetoes(
        ["Base", "Real One Autographs", "Flagship Real One Relics"],
        set_name="2026 Topps",
        card_number="1",
        front_ocr_text=["TOPPS CERTIFIED AUTOGRAPH ISSUE"],
        back_ocr_text=["CONGRATULATIONS! YOU HAVE RECEIVED AN AUTOGRAPH"],
    )
    assert "Real One Autographs" in res_auth["eligible_subsets"]

    # (D) Variation CMP (`CODE#CMP09299`) matching Golden Mirror & differing from Base (`CMP09210`) -> vetoes Base!
    chk_csv = tmp_path / "Master_Checklist.csv"
    chk_csv.write_text(
        "Set,Subset,Card Number,Player,Team,Print Run,Attributes\n"
        "2026 Topps,Base,1,Aaron Judge,New York Yankees,,\n"
        "2026 Topps,Golden Mirror,1,Aaron Judge,New York Yankees,,\n",
        encoding="utf-8",
    )
    cmp_json = tmp_path / "hub_base" / "Cache" / "Checklists" / "cmp_code_index.json"
    cmp_json.parent.mkdir(parents=True, exist_ok=True)
    cmp_json.write_text(
        json.dumps(
            {
                "CMP09210": {"set": "2026 Topps", "subset": "Base", "confidence": 0.98},
                "CMP09299": {"set": "2026 Topps", "subset": "Golden Mirror", "confidence": 0.98},
            }
        ),
        encoding="utf-8",
    )
    data_dir = tmp_path / "hub_base" / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "Master_Checklist.csv").write_text(chk_csv.read_text(encoding="utf-8"), encoding="utf-8")
    cat_reader = ensure_shared_catalog(base_dir=tmp_path / "hub_base", force_rebuild=True)

    tcdb_back_p = tmp_path / "tcdb_relic_B.jpg"
    Image.fromarray(_make_back_rgb()).save(tcdb_back_p, quality=92)
    harvested = extract_cmp_from_back_image_2p5x(
        tcdb_back_p,
        ocr_fn=lambda _arr: ["PKG0123 CODE#CMP09277 © 2026 TOPPS"],
        base_dir=tmp_path / "hub_base",
    )
    assert harvested == "CMP09277"
    assert extract_cmp_code_5_to_9("CODE#CMP09277") == "CMP09277"

    cmp_veto_var = evaluate_cmp_subset_vetoes(
        "CODE#CMP09299",
        "2026 Topps",
        ["Base", "Golden Mirror", "Flagship Real One Relics"],
        catalog_reader=cat_reader,
        disk_back_paths={"Flagship Real One Relics": [tcdb_back_p]},
        ocr_fn=lambda _arr: ["CODE#CMP09277"],
        base_dir=tmp_path / "hub_base",
    )
    assert "Base" in cmp_veto_var["vetoed"]
    assert "Flagship Real One Relics" in cmp_veto_var["vetoed"]
    assert cmp_veto_var["allowed_subsets"] == ["Golden Mirror"]

    # (E) Back `"REFRACTOR"` / `"PRISM"` detector on Chrome / Finest cards vetoes non-refractor `[Base]`
    res_chrome = apply_stage1_parallel_eligibility_vetoes(
        ["Base", "Refractor", "Prism Refractor", "Pink Refractor"],
        set_name="2026 Topps Chrome",
        card_number="50",
        back_ocr_text=["50", "REFRACTOR"],
    )
    assert "Base" in res_chrome["vetoed"]
    assert "Refractor" in res_chrome["eligible_subsets"]


def test_stage2_inner_border_base_delta_eliminates_base_and_base_insert(tmp_path: Path) -> None:
    base_insert_ref = _make_card_rgb(300, 420, border_rgb=(243, 243, 240))
    pink_scan = _make_card_rgb(300, 420, border_rgb=(242, 72, 160))
    black_scan = _make_card_rgb(300, 420, border_rgb=(28, 28, 32))
    crackle_scan = _make_card_rgb(300, 420, border_rgb=(220, 220, 222), crackle_texture=True)
    text_bdr_scan = _make_card_rgb(300, 420, border_rgb=(242, 242, 240), printed_border_text=True)
    crest_scan = _make_card_rgb(300, 420, border_rgb=(243, 243, 240), foil_crest=True)

    # Verify all 5 Stage-2 triggers fire `eliminate_base=True`!
    g_pink = evaluate_base_delta_gate(pink_scan, base_insert_ref)
    assert g_pink["eliminate_base"] is True and g_pink["delta_med_chroma"] >= 13.5

    g_black = evaluate_base_delta_gate(black_scan, base_insert_ref)
    assert g_black["eliminate_base"] is True and g_black["delta_med_v"] >= 30.0

    g_crackle = evaluate_base_delta_gate(crackle_scan, base_insert_ref)
    assert g_crackle["eliminate_base"] is True and g_crackle["delta_laplacian"] >= 10.0

    g_text = evaluate_base_delta_gate(text_bdr_scan, base_insert_ref)
    assert g_text["eliminate_base"] is True and g_text["printed_border_text"] is True

    g_crest = evaluate_base_delta_gate(crest_scan, base_insert_ref)
    assert g_crest["eliminate_base"] is True and g_crest["asg_foil_crest"] is True

    # Verify Base-Insert (`1991 Topps 35th Anniversary All Stars`) is HARD-ELIMINATED on a Pink border scan
    # even when NO Pink TCDB reference image exists on disk, picking `1991 Topps 35th Anniversary All Stars - Pink Foil`
    # with `verified_parallel_lock == False` (so `Needs_Review == True`)!
    base_ins_path = tmp_path / "t91_as_base_F.jpg"
    Image.fromarray(base_insert_ref).save(base_ins_path, quality=94)
    s_key = vg.canonical_set_key("2026 Topps")
    tmpl_cat = {
        s_key: {
            "1991 Topps 35th Anniversary All Stars": {
                "front_vecs": [],
                "back_vecs": [],
                "cards": {"91c80": [{"front_path": str(base_ins_path), "back_path": ""}]},
            }
        }
    }
    valid_ins_subs = [
        "1991 Topps 35th Anniversary All Stars",
        "1991 Topps 35th Anniversary All Stars - Pink Foil",
        "1991 Topps 35th Anniversary All Stars - Aqua Foil",
    ]
    pink_pil = Image.fromarray(pink_scan)
    par_out = vg.verify_and_correct_parallel_match(
        front_img=pink_pil,
        front_box=(0, 0, pink_pil.width, pink_pil.height),
        back_img=None,
        back_box=None,
        set_name="2026 Topps",
        card_number="91C-80",
        current_subset="1991 Topps 35th Anniversary All Stars",
        valid_subsets=valid_ins_subs,
        ordinary_roots={"1991 Topps 35th Anniversary All Stars"},
        template_catalog=tmpl_cat,
        reviewed_by_card={},
        reviewed_parallels={},
        allow_neural=False,
    )
    assert par_out["subset"] != "1991 Topps 35th Anniversary All Stars"
    assert "Pink Foil" in par_out["subset"]
    assert par_out["verified_parallel_lock"] is False


def test_stage3_scanner_native_parallel_memory_persists_and_blends_1p5x(tmp_path: Path) -> None:
    mem_p = tmp_path / "hub_base" / "Cache" / "System" / "scanner_parallel_memory.npz"
    aqua_card = _make_card_rgb(300, 420, border_rgb=(45, 205, 215))
    aqua_tl = _wrap_in_toploader_pvc(aqua_card)
    aqua_path = tmp_path / "TL_aqua_confirmed_F.png"
    Image.fromarray(aqua_tl).save(aqua_path)

    rec = record_scanner_parallel_memory(
        aqua_path,
        set_name="2026 Topps",
        subset_parallel="Aqua Holo Foil",
        card_number="42",
        holder_type="toploader",
        memory_path=mem_p,
    )
    assert rec["ok"] is True
    assert mem_p.is_file()
    loaded = load_scanner_parallel_memory(mem_p)
    expected_key = (
        vg.canonical_set_key("2026 Topps"),
        "BASE",
        vg.canonical_subset_key("Aqua Holo Foil", "2026 Topps"),
    )
    assert expected_key in loaded
    assert loaded[expected_key]["sample_count"] == 1

    # Noisy camera TCDB upload on disk gives misleadingly low direct score for Aqua vs Blue,
    # but scanner-native memory at 1.5x weight cleanly lifts Aqua Holo Foil to win Phase 3B!
    noisy_aqua_tcdb = _make_card_rgb(300, 420, border_rgb=(135, 165, 175))
    blue_tcdb = _make_card_rgb(300, 420, border_rgb=(55, 165, 225))
    noisy_aqua_p = tmp_path / "tcdb_noisy_aqua_F.jpg"
    blue_p = tmp_path / "tcdb_blue_F.jpg"
    Image.fromarray(noisy_aqua_tcdb).save(noisy_aqua_p, quality=92)
    Image.fromarray(blue_tcdb).save(blue_p, quality=92)

    scan_dual = extract_card_dual_vectors(
        cv2.cvtColor(aqua_card, cv2.COLOR_RGB2BGR),
        clean_reference=False,
    )
    p3b = vg.run_phase3b_composite_parallel_matcher(
        scan_dual,
        set_name="2026 Topps",
        design_family_root="Base",
        card_number="99",
        valid_subsets=["Base", "Aqua Holo Foil", "Blue Foil"],
        disk_parallel_refs=[
            {"subset": "Aqua Holo Foil", "mapped_subset": "Aqua Holo Foil", "front_path": str(noisy_aqua_p)},
            {"subset": "Blue Foil", "mapped_subset": "Blue Foil", "front_path": str(blue_p)},
        ],
        proto_library=None,
        memory_path=mem_p,
        scanner_memory_weight=1.5,
    )
    assert p3b["winner_subset"] == "Aqua Holo Foil"
    assert p3b["used_proto_finish"] is True
    assert "scanner_memory" in p3b["reason"]


# ==============================================================================
# 4. Universal 2-Line Card # Stitching, Confirmation-Bias Fix & Disk Rotation Sync
# ==============================================================================
def test_universal_2line_vertical_card_number_stitching_across_sets() -> None:
    # 1. Line-based trailing-hyphen stitching (`91C-` + `80`, `T91-` + `17`, `SMLB-` + `14`, `BCP-` + `105A`)
    stitched_lines = vg.stitch_split_insert_card_numbers(
        ["NO. 91C-", "80", "PLAYER BIO", "BCP-", "105A", "1991-", "92"]
    )
    assert "91C-80" in stitched_lines
    assert "BCP-105A" in stitched_lines
    assert not any(s.startswith("1991-") for s in stitched_lines)

    # 2. 2D bounding-box stitching: BOTH hyphenated (`91C-` above `80`) AND bare uppercase prefix (`SMLB` above `14`)
    # even when another OCR box ("AARON JUDGE") sits at an intermediate Y coordinate!
    boxes = [
        {"text": "91C-", "box": [[210, 12], [258, 12], [258, 30], [210, 30]], "conf": 0.96},
        {"text": "AARON JUDGE", "box": [[20, 20], [160, 20], [160, 42], [20, 42]], "conf": 0.99},
        {"text": "80", "box": [[220, 36], [248, 36], [248, 54], [220, 54]], "conf": 0.95},
        {"text": "SMLB", "box": [[18, 60], [66, 60], [66, 78], [18, 78]], "conf": 0.94},
        {"text": "14", "box": [[26, 84], [54, 84], [54, 100], [26, 100]], "conf": 0.95},
    ]
    box_stitched = vg.stitch_vertical_card_number_boxes(boxes)
    assert "91C-80" in box_stitched
    assert "SMLB-14" in box_stitched

    # End-to-end `match_card_identity` resolves `#91C-80` cleanly over bare integer `#80`!
    chk_df = pd.DataFrame(
        [
            {"Set": "2026 Topps Chrome", "Subset": "Base", "Card Number": "80", "Player": "Aaron Judge", "Team": "New York Yankees", "Attributes": ""},
            {"Set": "2026 Topps Chrome", "Subset": "1991 Topps Chrome", "Card Number": "91C-80", "Player": "Aaron Judge", "Team": "New York Yankees", "Attributes": ""},
        ]
    )
    m_row, m_sc, m_rsn = vg.match_card_identity(
        {
            "full_lines": ["AARON JUDGE", "NEW YORK YANKEES"],
            "header_norm": ["AARON JUDGE"],
            "corner_boxes": boxes[:3],
            "corner_zoom": ["91C-", "80"],
        },
        chk_df,
    )
    assert m_row is not None
    assert str(m_row["Card Number"]) == "91C-80"
    assert m_sc >= 155
    assert "Insert#(91C-80)" in m_rsn


def test_kill_set_confirmation_bias_no_p1_without_card_number_and_4angle_tournament(tmp_path: Path) -> None:
    # Build shared mmap catalog with 2 sets sharing Aaron Judge + a CMP entry
    base_dir = tmp_path / "hub_base"
    data_dir = base_dir / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "Master_Checklist.csv").write_text(
        "Set,Subset,Card Number,Player,Team,Print Run,Attributes\n"
        "2026 Topps,Base,99,Aaron Judge,New York Yankees,,\n"
        "2026 Topps Heritage,Base,250,Aaron Judge,New York Yankees,,\n",
        encoding="utf-8",
    )
    cmp_p = base_dir / "Cache" / "Checklists" / "cmp_code_index.json"
    cmp_p.parent.mkdir(parents=True, exist_ok=True)
    cmp_p.write_text(
        json.dumps({"CMP09210": {"set": "2026 Topps", "subset": "Base", "confidence": 0.99}}),
        encoding="utf-8",
    )
    reader = ensure_shared_catalog(base_dir=base_dir, force_rebuild=True)

    # 1. Stage-1 Triage: Player + CMP read, but NO explicit Card_Number -> MUST NEVER award P1 (`priority_lane != 1`)
    #    and MUST cap `triage_score < 155`!
    triage = reader.score_stage1_triage(
        {
            "back_lines": ["AARON JUDGE", "NEW YORK YANKEES", "CODE#CMP09210"],
            "cmp_code": "CMP09210",
            "ocr_score": 195,
        }
    )
    assert triage["has_explicit_card_number"] is False
    assert triage["priority_lane"] != 1
    assert triage["triage_score"] < 155.0
    assert triage["has_cmp_anchor"] is False

    # 2. `match_card_identity` without Card_Number caps OCR score `< 145` (`< 155` T1_OCR_Lock)
    chk_df = pd.read_csv(data_dir / "Master_Checklist.csv", dtype=str, keep_default_na=False)
    m_row, m_sc, m_rsn = vg.match_card_identity(
        {"full_lines": ["AARON JUDGE", "NEW YORK YANKEES"], "header_norm": ["AARON JUDGE"]},
        chk_df,
        batch_dominant_set_key=vg.canonical_set_key("2026 Topps"),
    )
    assert m_row is not None
    assert m_sc < 155
    assert not vg._reasons_have_explicit_ocr_card_number(m_rsn)

    # 3. 4-Angle (`0°/90°/180°/270°`) Cropped Front + Back Cardstock Color/Layout Set Tournament:
    # Create distinct visual + cardstock references for `2026 Topps` (white stock) vs `2026 Topps Heritage` (warm vintage kraft stock),
    # then feed a `2026 Topps Heritage` scan rotated sideways (`270°` CW, so `90°` CW restores it upright!).
    topps_f = _make_card_rgb(300, 420, border_rgb=(245, 245, 245), seed=11)
    topps_b = _make_back_rgb(300, 420, stock_rgb=(244, 244, 246), header_rgb=(20, 50, 150))
    her_f = _make_card_rgb(300, 420, border_rgb=(225, 195, 120), seed=77)
    her_b = _make_back_rgb(300, 420, stock_rgb=(172, 148, 108), header_rgb=(140, 35, 28))

    ref_dir = tmp_path / "set_refs"
    ref_dir.mkdir(parents=True, exist_ok=True)
    tf_p, tb_p = ref_dir / "topps_99_F.jpg", ref_dir / "topps_99_B.jpg"
    hf_p, hb_p = ref_dir / "her_250_F.jpg", ref_dir / "her_250_B.jpg"
    Image.fromarray(topps_f).save(tf_p, quality=94)
    Image.fromarray(topps_b).save(tb_p, quality=94)
    Image.fromarray(her_f).save(hf_p, quality=94)
    Image.fromarray(her_b).save(hb_p, quality=94)

    tmpl_cat = {
        vg.canonical_set_key("2026 Topps"): {
            "Base": {"front_vecs": [], "back_vecs": [], "cards": {"99": [{"front_path": str(tf_p), "back_path": str(tb_p)}]}}
        },
        vg.canonical_set_key("2026 Topps Heritage"): {
            "Base": {"front_vecs": [], "back_vecs": [], "cards": {"250": [{"front_path": str(hf_p), "back_path": str(hb_p)}]}}
        },
    }

    # Rotate Heritage scan 270° CW (sideways) -> 90° CW rotation restores it to upright portrait!
    scan_her_f_sideways = cv2.rotate(her_f, cv2.ROTATE_90_COUNTERCLOCKWISE)
    scan_her_b_sideways = cv2.rotate(her_b, cv2.ROTATE_90_COUNTERCLOCKWISE)

    tourn = vg.run_player_set_4angle_cardstock_tournament(
        scan_her_f_sideways,
        scan_her_b_sideways,
        player_name="Aaron Judge",
        candidate_df=chk_df,
        template_catalog=tmpl_cat,
    )
    assert tourn["matched"] is True
    assert tourn["Set"] == "2026 Topps Heritage"
    assert tourn["Card_Number"] == "250"
    assert tourn["best_front_cw"] == 90
    assert tourn["best_back_cw"] == 90


def test_atomic_full_res_and_webp_preview_disk_rotation_sync(tmp_path: Path) -> None:
    b_dir = tmp_path / "Batch_RotSync"
    prev_dir = b_dir / "_previews"
    prev_dir.mkdir(parents=True, exist_ok=True)

    # Create asymmetric portrait image (300 x 420) with bright red top strip
    card_arr = np.full((420, 300, 3), 220, dtype=np.uint8)
    card_arr[:40, :, :] = np.array([240, 20, 20], dtype=np.uint8)

    full_f = b_dir / "0000001_2026_Topps_Base_#1_Aaron_Judge_F.png"
    stem_prev_f = b_dir / f"{full_f.stem}_preview.webp"
    sku_prev_f = prev_dir / "0000001_F.webp"

    Image.fromarray(card_arr).save(full_f, format="PNG")
    Image.fromarray(card_arr).save(stem_prev_f, format="WEBP", quality=85)
    Image.fromarray(card_arr).save(sku_prev_f, format="WEBP", quality=85)

    # 1. Rotate full-res file +90° CW -> must atomically rotate full-res AND both `.webp` previews!
    rot_res = vg.rotate_card_image_file(full_f, 90)
    assert rot_res["success"] is True
    assert rot_res["rotatedDegrees"] == 90
    assert rot_res["width"] == 420 and rot_res["height"] == 300
    assert rot_res["mtimeNs"] > 0
    assert rot_res["previewMtimeNs"] > 0

    for p_chk in (full_f, stem_prev_f, sku_prev_f):
        with Image.open(p_chk) as im_c:
            assert im_c.width > im_c.height  # Now landscape (90° CW)
            arr_c = np.asarray(im_c.convert("RGB"))
            # Top strip rotated +90° CW is now on the RIGHT edge!
            assert float(np.mean(arr_c[:, -25:, 0])) > 180.0

    # 2. Rotate via `_previews/0000001_F.webp` by +90° CW -> must ALSO rotate the paired full-res `.png`!
    rot_res_2 = vg.rotate_card_image_file(sku_prev_f, 90)
    assert rot_res_2["success"] is True
    with Image.open(full_f) as im_full_after, Image.open(sku_prev_f) as im_prev_after:
        assert im_full_after.height > im_full_after.width  # Now 180° portrait (300 x 420)
        assert im_prev_after.height > im_prev_after.width
        arr_f180 = np.asarray(im_full_after.convert("RGB"))
        # Original top red strip after 90 + 90 = 180° CW is now on the BOTTOM edge!
        assert float(np.mean(arr_f180[-25:, :, 0])) > 180.0


# ==============================================================================
# 5. Two-Pass Copy-Stacker (Stage-0 Crop+Orient & Post-Stage-2 Consolidation)
# ==============================================================================
def test_two_pass_copy_stacker_stage0_orientation_and_post_stage2_consolidation(tmp_path: Path) -> None:
    base_f = _make_card_rgb(300, 420, border_rgb=(244, 244, 242), seed=55)
    base_b = _make_back_rgb(300, 420)
    pink_f = _make_card_rgb(300, 420, border_rgb=(242, 70, 160), seed=55)

    # Copy 1: Portrait 0° inside a PVC toploader
    c1_f = _wrap_in_toploader_pvc(base_f, top_frac=0.17, bottom_frac=0.09)
    c1_b = _wrap_in_toploader_pvc(base_b, top_frac=0.17, bottom_frac=0.09)
    # Copy 2: Landscape 90° CW inside a PVC toploader (same physical card!)
    c2_f = _wrap_in_toploader_pvc(cv2.rotate(base_f, cv2.ROTATE_90_CLOCKWISE), left_frac=0.17, right_frac=0.09)
    c2_b = _wrap_in_toploader_pvc(cv2.rotate(base_b, cv2.ROTATE_90_CLOCKWISE), left_frac=0.17, right_frac=0.09)
    # Copy 3: Pink Foil parallel of same player/card (different Finish_Vec -> MUST NOT stack with Base!)
    c3_f = _wrap_in_toploader_pvc(pink_f)
    c3_b = _wrap_in_toploader_pvc(base_b)

    # Pass 1 (Stage-0): tight-crops PVC + normalizes orientation so Copy 1 & Copy 2 stack together, Copy 3 stays separate
    assignments = cluster_batch_copy_stacks(
        [
            {"sku": "0000001", "scan_index": 0, "front": c1_f, "back": c1_b, "holder_type": "toploader", "ocr_signals": {"card_number": "91C-80", "cmp_code": "CMP09210"}},
            {"sku": "0000002", "scan_index": 1, "front": c2_f, "back": c2_b, "holder_type": "toploader", "ocr_signals": {"card_number": "91C-80", "cmp_code": "CMP09210"}},
            {"sku": "0000003", "scan_index": 2, "front": c3_f, "back": c3_b, "holder_type": "toploader", "ocr_signals": {"card_number": "91C-80", "cmp_code": "CMP09210"}},
        ],
        batch_name="TestTwoPass",
    )
    assert assignments[0]["stack_id"] == assignments[1]["stack_id"]
    assert assignments[0]["stack_role"] == "leader" and assignments[0]["stack_count"] == 2
    assert assignments[1]["stack_role"] == "member" and assignments[1]["stack_seq"] == 2
    assert assignments[2]["stack_id"] != assignments[0]["stack_id"]
    assert assignments[2]["stack_count"] == 1

    # Pass 2 (Post-Stage-2 Stack Consolidation):
    # Suppose 4 cards initially had separate singleton stacks in `Batch_Inventory_Manifest.csv`:
    # - SKU 0000010: unedited Base #91C-80 Aaron Judge (white border, PSA 9.5)
    # - SKU 0000011: unedited Base #91C-80 Aaron Judge (white border, PSA 8.5) -> MUST consolidate with 0000010!
    # - SKU 0000012: Pink border #91C-80 Aaron Judge -> MUST NOT merge with white-border 0000010!
    # - SKU 0000013: User-edited (`Manual_Override=True`) white border #91C-80 Aaron Judge -> MUST NOT be touched!
    b_dir = tmp_path / "Batch_Pass2"
    (b_dir / "_previews").mkdir(parents=True, exist_ok=True)
    Image.fromarray(base_f).save(b_dir / "_previews" / "0000010_F.webp", format="WEBP")
    Image.fromarray(base_f).save(b_dir / "_previews" / "0000011_F.webp", format="WEBP")
    Image.fromarray(pink_f).save(b_dir / "_previews" / "0000012_F.webp", format="WEBP")
    Image.fromarray(base_f).save(b_dir / "_previews" / "0000013_F.webp", format="WEBP")

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    headers = [
        "SKU", "Scan_Order", "Set", "Subset_Parallel", "Card_Number", "Player", "Print_Run",
        "Front_File", "Back_File", "Est_PSA", "Manual_Override", "Excluded_Identities",
        "Unknown_Card", "Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq", "Stage2_Status",
    ]
    init_rows = [
        {
            "SKU": "0000010", "Scan_Order": "1", "Set": "2026 Topps Chrome", "Subset_Parallel": "1991 Topps Chrome",
            "Card_Number": "#91C-80", "Player": "Aaron Judge", "Print_Run": "",
            "Front_File": "_previews/0000010_F.webp", "Back_File": "", "Est_PSA": "9.5",
            "Manual_Override": "False", "Excluded_Identities": "", "Unknown_Card": "False",
            "Stack_ID": "stk_p2_0000010", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1", "Stage2_Status": "done",
        },
        {
            "SKU": "0000011", "Scan_Order": "2", "Set": "2026 Topps Chrome", "Subset_Parallel": "1991 Topps Chrome",
            "Card_Number": "91C-80", "Player": "Aaron Judge", "Print_Run": "",
            "Front_File": "_previews/0000011_F.webp", "Back_File": "", "Est_PSA": "8.5",
            "Manual_Override": "False", "Excluded_Identities": "", "Unknown_Card": "False",
            "Stack_ID": "stk_p2_0000011", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1", "Stage2_Status": "pending",
        },
        {
            "SKU": "0000012", "Scan_Order": "3", "Set": "2026 Topps Chrome", "Subset_Parallel": "1991 Topps Chrome",
            "Card_Number": "91C-80", "Player": "Aaron Judge", "Print_Run": "",
            "Front_File": "_previews/0000012_F.webp", "Back_File": "", "Est_PSA": "9.0",
            "Manual_Override": "False", "Excluded_Identities": "", "Unknown_Card": "False",
            "Stack_ID": "stk_p2_0000012", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1", "Stage2_Status": "done",
        },
        {
            "SKU": "0000013", "Scan_Order": "4", "Set": "2026 Topps Chrome", "Subset_Parallel": "1991 Topps Chrome",
            "Card_Number": "91C-80", "Player": "Aaron Judge", "Print_Run": "",
            "Front_File": "_previews/0000013_F.webp", "Back_File": "", "Est_PSA": "10.0",
            "Manual_Override": "True", "Excluded_Identities": "", "Unknown_Card": "False",
            "Stack_ID": "stk_p2_0000013", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1", "Stage2_Status": "done",
        },
    ]
    with man_p.open("w", encoding="utf-8-sig", newline="") as fh:
        wr = csv.DictWriter(fh, fieldnames=headers, lineterminator="\n")
        wr.writeheader()
        wr.writerows(init_rows)
    (b_dir / "batch_items_metadata.json").write_text(
        json.dumps({r["SKU"]: {"sku": r["SKU"], "preview_f_path": r["Front_File"]} for r in init_rows}, indent=2),
        encoding="utf-8",
    )

    # Trigger completion of the final Stage-2 SKU (`stage2_completed == stage2_total == 4`) via `patch_stage2_manifest_for_sku`
    patch_out = patch_stage2_manifest_for_sku(
        b_dir,
        "0000011",
        status="done",
        grade_fields={"Est_PSA": "8.5"},
        stage2_progress={"stage2_completed": 4, "stage2_total": 4},
    )
    assert patch_out["ok"] is True
    assert "stack_consolidation" in patch_out
    assert patch_out["stack_consolidation"]["consolidated_stacks"] == 1
    assert patch_out["stack_consolidation"]["merged_member_skus"] == ["0000011"]

    # Verify manifest rows: 0000010 + 0000011 consolidated, 0000012 (Pink) & 0000013 (Manual_Override) untouched,
    # and individual SKU / Front_File / Est_PSA 100% preserved!
    final_rows = {
        r["SKU"]: r
        for r in csv.DictReader(io.StringIO(man_p.read_text(encoding="utf-8-sig")))
    }
    assert final_rows["0000010"]["Stack_ID"] == "stk_p2_0000010"
    assert final_rows["0000010"]["Stack_Role"] == "leader"
    assert final_rows["0000010"]["Stack_Count"] == "2"
    assert final_rows["0000010"]["Est_PSA"] == "9.5"

    assert final_rows["0000011"]["Stack_ID"] == "stk_p2_0000010"
    assert final_rows["0000011"]["Stack_Role"] == "member"
    assert final_rows["0000011"]["Stack_Seq"] == "2"
    assert final_rows["0000011"]["Stack_Count"] == "2"
    assert final_rows["0000011"]["Front_File"] == "_previews/0000011_F.webp"
    assert final_rows["0000011"]["Est_PSA"] == "8.5"

    assert final_rows["0000012"]["Stack_ID"] == "stk_p2_0000012"
    assert final_rows["0000012"]["Stack_Count"] == "1"

    assert final_rows["0000013"]["Stack_ID"] == "stk_p2_0000013"
    assert final_rows["0000013"]["Stack_Count"] == "1"

    # Re-running consolidation is idempotent (`consolidated_stacks == 0`)
    idem = consolidate_post_stage2_copy_stacks(b_dir)
    assert idem["ok"] is True and idem["consolidated_stacks"] == 0


# ==============================================================================
# 10. Dual CardSight Call Shapes (Legacy Positional vs Omitted Args + catalog_mmap)
#     & Non-Masking `_call_with_supported_kwargs`
# ==============================================================================
def test_cardsight_legacy_positional_and_omitted_args_catalog_mmap_and_kwarg_helper(
    tmp_path: Path,
    isolated_sandbox_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from Core.batch_processor import _call_with_supported_kwargs

    db_p = tmp_path / "quota_compat.sqlite3"
    secret_vault.set_secret("CARDSIGHT_API_KEY", str(uuid.uuid4()))

    # Seed `%TEMP%` Master_Checklist.csv so `catalog_mmap` resolves checklist + parallels when omitted
    data_dir = isolated_sandbox_env / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    chk_csv = data_dir / "Master_Checklist.csv"
    with chk_csv.open("w", encoding="utf-8", newline="") as f_csv:
        w = csv.DictWriter(
            f_csv,
            fieldnames=["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes"],
        )
        w.writeheader()
        w.writerow({
            "Set": "2026 Topps Chrome",
            "Subset": "Base",
            "Card Number": "101",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "",
            "Attributes": "",
        })
        w.writerow({
            "Set": "2026 Topps Chrome",
            "Subset": "Prism Refractor",
            "Card Number": "101",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "",
            "Attributes": "",
        })
        w.writerow({
            "Set": "2026 Topps Chrome",
            "Subset": "Purple Refractor",
            "Card Number": "101",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "250",
            "Attributes": "",
        })
    ensure_shared_catalog(checklist_path=chk_csv, force_rebuild=True)

    root_df = pd.DataFrame(
        [
            {
                "Set": "2026 Topps Chrome",
                "Subset": "Base",
                "Card Number": "101",
                "Player": "Shohei Ohtani",
                "Team": "Los Angeles Dodgers",
                "Print Run": "",
                "Attributes": "",
            }
        ]
    )
    parallels_map = {
        ("2026 Topps Chrome", "101", vg.norm("Shohei Ohtani")): ["Base", "Prism Refractor"],
    }

    tl_front_pil = Image.fromarray(_wrap_in_toploader_pvc(_make_card_rgb(border_rgb=(235, 235, 238))))
    raw_front_pil = Image.fromarray(_make_card_rgb(border_rgb=(235, 235, 238)))
    back_pil = Image.fromarray(_make_back_rgb())

    cs_payload = {
        "detections": [
            {
                "confidence": 0.95,
                "card": {
                    "id": "cs_2026_tc_101",
                    "releaseYear": "2026",
                    "releaseName": "Topps Chrome",
                    "setName": "Base Set",
                    "number": "101",
                    "name": "Shohei Ohtani",
                    "team": "Los Angeles Dodgers",
                    "parallel": "Base",
                    "parallelSuggestions": [
                        {"name": "Prism Refractor", "confidence": 0.80},
                    ],
                },
            }
        ]
    }

    class _MockResp:
        status_code = 200
        content = b"{}"

        def json(self) -> dict[str, Any]:
            return cs_payload

    posted_edges: list[float] = []

    def _mock_post(url: str, headers: dict[str, str], files: dict[str, Any], timeout: int = 15) -> _MockResp:
        raw_bytes = files["image"][1].read()
        up_arr = np.asarray(Image.open(io.BytesIO(raw_bytes)).convert("RGB"), dtype=np.uint8)
        posted_edges.append(float(np.mean(up_arr[:6, :, 2].astype(np.float32) - up_arr[:6, :, 0].astype(np.float32))))
        return _MockResp()

    monkeypatch.setattr(requests, "post", _mock_post)
    monkeypatch.setattr(
        vg,
        "extract_back_ocr_and_orient",
        lambda *_a, **_kw: (back_pil, {"full_lines": ["#101", "SHOHEI OHTANI", "PRISM"]}),
    )

    # Pattern A: Full 7-positional-arg legacy pipeline call `(front_img, front_box, root_df, parallels_map, locked_set, skip_reason_out, excluded_identities)`
    skip_box_legacy: dict[str, str] = {}
    res_legacy = vg.identify_card_with_cardsight_fallback(
        raw_front_pil,
        (8, 8, 292, 412),
        root_df,
        parallels_map,
        "2026 Topps Chrome",
        skip_box_legacy,
        [],
        db_path=db_p,
    )
    assert res_legacy is not None and res_legacy["ok"] is True and res_legacy["matched"] is True
    assert res_legacy["catalog_matched"] is True
    assert res_legacy["Set"] == "2026 Topps Chrome"
    assert res_legacy["Card_Number"] == "101"
    assert res_legacy["Player"] == "Shohei Ohtani"
    assert "Prism Refractor" in res_legacy["valid_subsets"]

    # Pattern B: On-demand API call omitting `front_box`, `checklist_df`, `root_df`, and `parallels_map`
    # -> must auto-crop PVC toploader via `locate_inner_card_in_toploader` AND snap via `catalog_mmap`!
    res_omitted = vg.identify_card_with_cardsight_fallback(
        tl_front_pil,
        back_img=back_pil,
        db_path=db_p,
    )
    assert res_omitted is not None and res_omitted["ok"] is True and res_omitted["matched"] is True
    assert res_omitted["catalog_matched"] is True
    assert res_omitted["Set"] == "2026 Topps Chrome"
    assert res_omitted["Card_Number"] == "101"
    assert res_omitted["Player"] == "Shohei Ohtani"
    assert res_omitted["Subset_Parallel"] == "Prism Refractor"
    assert "Prism Refractor" in res_omitted["valid_subsets"]
    assert posted_edges[-1] < 15.0  # PVC blue rim auto-cropped when `front_box` omitted!

    # Pattern C: Positional `(front_img, back_pil)` call shape
    res_pos_back = vg.identify_card_with_cardsight_fallback(tl_front_pil, back_pil, db_path=db_p)
    assert res_pos_back is not None and res_pos_back["ok"] is True and res_pos_back["catalog_matched"] is True
    assert res_pos_back["Subset_Parallel"] == "Prism Refractor"

    # Pattern D: `_call_with_supported_kwargs` filters extra kwargs AND never masks missing positional args!
    def _sample_fn(a: int, b: int, *, flag: bool = False) -> tuple[int, int, bool]:
        return (a, b, flag)

    assert _call_with_supported_kwargs(_sample_fn, 1, 2, flag=True, unsupported_kw="ignored") == (1, 2, True)

    with pytest.raises(TypeError, match=r"missing 1 required positional argument: 'b'"):
        _call_with_supported_kwargs(_sample_fn, 1, unsupported_kw="must_not_mask_error")

    invocations = {"count": 0}

    def _raises_internal_type_error(x: int) -> None:
        invocations["count"] += 1
        raise TypeError("internal_type_error_inside_body")

    with pytest.raises(TypeError, match="internal_type_error_inside_body"):
        _call_with_supported_kwargs(_raises_internal_type_error, 42, unsupported_kw="ignored")
    assert invocations["count"] == 1
