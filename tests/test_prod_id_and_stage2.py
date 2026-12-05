from __future__ import annotations

"""
tests/test_prod_id_and_stage2.py — compact %TEMP%-isolated tests for:
  - truncated `[Subset]` / `TCDB<cid>` Set Library reference resolution (sim > 0)
  - split 2-line insert card number stitching (`T91-` + `17`)
  - hard-locked explicit scope escape gate
  - v2 CPU-only OCR/OpenCV compute settings migration
  - Stage-1 -> Stage-2 auto-enqueue (definitive + newly confirmed SKUs)
Never touches live Data/, D:\\, F:\\, port 5000, or the web.
"""

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time

_ISO_ROOT = Path(tempfile.mkdtemp(prefix="tabulas_prod_id_s2_"))
for _k, _sub in (("CARDS_BASE_DIR", "hub"), ("TABULAS_SET_LIBRARY_DIR", "lib"), ("TABULAS_ARCHIVE_DIR", "arc")):
    os.environ.setdefault(_k, str(_ISO_ROOT / _sub))

import numpy as np
import pandas as pd
from PIL import Image, ImageDraw
import pytest

SET_NAME = "2026 Topps Baseball"
FULL_SUBSET = "1991 Topps Baseball 35th Anniversary (Series One)"
TRUNC_STEM = "[2026_Topps_Baseball]_[1991_Topps_Baseball_35th_Anniversary_(Seri]_[#T91-17]_[Jeff_Bagwell]_[TCDB33550909]"


def _card_img(seed: int) -> Image.Image:
    rng = np.random.default_rng(seed)
    arr = (rng.random((280, 200, 3)) * 255).astype(np.uint8)
    im = Image.fromarray(arr)
    ImageDraw.Draw(im).rectangle([20, 20, 180, 260], outline=(255, 0, 0), width=6)
    return im


@pytest.fixture()
def ref_root(tmp_path: Path) -> Path:
    root = tmp_path / "Reference_Library"
    set_dir = root / "2026_Topps_Baseball"
    set_dir.mkdir(parents=True)
    _card_img(1).save(set_dir / f"{TRUNC_STEM}_F.jpg", quality=92)
    _card_img(2).save(set_dir / f"{TRUNC_STEM}_B.jpg", quality=92)
    return root


# ------------------------------------------------------------------------------------------------
# 1. Truncated [Subset] + TCDB<cid> reference resolution
# ------------------------------------------------------------------------------------------------
def test_truncated_subset_prefix_matching_helpers():
    from Core.scope_filters import is_set_subset_allowed_by_scope, subset_matches_truncated_prefix

    trunc = "1991 Topps Baseball 35th Anniversary (Seri"
    assert subset_matches_truncated_prefix(trunc, FULL_SUBSET, SET_NAME)
    assert not subset_matches_truncated_prefix("Base", FULL_SUBSET, SET_NAME)
    rules = [{"set": SET_NAME, "include_subsets": [FULL_SUBSET]}]
    assert is_set_subset_allowed_by_scope(SET_NAME, trunc, rules)
    assert not is_set_subset_allowed_by_scope(SET_NAME, "Gold Rainbow Foil Parallel Insert", rules)


def test_truncated_ref_lookup_by_subset_and_tcdb(ref_root: Path, monkeypatch):
    import Core.vision_grader as vg

    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", ref_root, raising=False)
    vg.clear_reference_tolerant_index()
    hit = vg.resolve_reference_card_tolerant(SET_NAME, FULL_SUBSET, "#T91-17", templates_dir=ref_root)
    assert hit and hit["front_path"].endswith("_F.jpg") and hit["back_path"].endswith("_B.jpg")
    assert hit["match"] in ("SubsetPrefix", "TCDB")

    vg.clear_reference_tolerant_index()
    hit_c = vg.resolve_reference_card_tolerant(SET_NAME, "Totally Different", "", tcdb_id="TCDB33550909", templates_dir=ref_root)
    assert hit_c and hit_c["match"] == "TCDB" and "TCDB33550909" in hit_c["front_path"]


def test_truncated_ref_tier2_similarity_nonzero(ref_root: Path, tmp_path: Path, monkeypatch):
    import Core.vision_grader as vg

    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", ref_root, raising=False)
    monkeypatch.setattr(vg, "is_neural_embeddings_enabled", lambda: False)
    monkeypatch.setattr(
        vg, "_compute_hybrid_neural_sim", lambda scan, cls_sim, **kw: (cls_sim, kw.get("scan_emb"))
    )
    vg.clear_reference_tolerant_index()
    rev_dir = tmp_path / "_My_Collection"
    rev_dir.mkdir()
    tmpl_cat, rev_by_card, _ = vg.index_set_templates_and_reviewed_cards(
        templates_dir=ref_root,
        reviewed_dir=rev_dir,
        force_rebuild=True,
        locked_set=SET_NAME,
        scope_filters=[{"set": SET_NAME, "include_subsets": [FULL_SUBSET]}],
    )
    assert tmpl_cat, "truncated [Subset] reference must survive scoped indexing"
    scan_f = np.array(_card_img(1))
    scan_b = np.array(_card_img(2))
    res = vg._verify_candidate_whole_image(scan_f, scan_b, SET_NAME, FULL_SUBSET, "T91-17", tmpl_cat, rev_by_card)
    assert res["has_ref"] is True
    assert float(res["sim"]) > 0.0


# ------------------------------------------------------------------------------------------------
# 2. Split 2-line insert number stitching
# ------------------------------------------------------------------------------------------------
def test_stitch_split_insert_card_numbers():
    import Core.vision_grader as vg

    assert vg.stitch_split_insert_card_numbers(["JEFF BAGWELL", "T91-", "17", "1991 ASTROS 156 .294"]) == ["T91-17"]
    assert "91B2-15" in vg.stitch_split_insert_card_numbers(["91B2-", "15 SERIES TWO"])
    assert vg.stitch_split_insert_card_numbers(["1991-", "17"]) == []  # years never stitch

    cands: set = {"17", "T91"}
    badges: set = {"17"}
    hdr: set = {"17"}
    vg._apply_stitched_insert_cnums(["T91-", "17"], cands, badges, hdr)
    assert "T9117" in cands and "T9117" in badges and "T9117" in hdr
    assert "17" not in hdr and "17" not in badges  # stat-table integer demoted


# ------------------------------------------------------------------------------------------------
# 3. Hard-locked explicit scope
# ------------------------------------------------------------------------------------------------
def test_hard_locked_scope_escape_gate():
    from Core.scope_filters import should_allow_outside_scope_escape as gate

    assert gate(False) is True  # unscoped_auto
    assert gate(True, ocr_score=180, id_vis_sim=0.95) is False
    assert gate(True, ocr_score=260, id_vis_sim=0.55) is False  # low sim -> no escape
    assert gate(True, ocr_score=225, id_vis_sim=0.90) is True
    assert gate(True, foreign_cmp_exact=True, ocr_score=0, id_vis_sim=0.0) is True


# ------------------------------------------------------------------------------------------------
# 4. v2 CPU OCR / OpenCV migration
# ------------------------------------------------------------------------------------------------
def test_v2_cpu_ocr_migration(tmp_path: Path, monkeypatch):
    import Core.compute_backend as cb

    settings_p = tmp_path / "compute_settings.json"
    monkeypatch.setattr(cb, "COMPUTE_SETTINGS_FILE", settings_p, raising=False)
    monkeypatch.setattr(cb, "ensure_directories", lambda *a, **k: None, raising=False)

    settings_p.write_text(json.dumps({"compute_mode": "auto", "ocr_gpu": True, "opencl": True, "enable_ocr_gpu": True}), encoding="utf-8")
    s = cb.load_compute_settings()
    assert s["settings_schema_version"] == "v2"
    assert s["enable_ocr_gpu"] is False and s["ocr_gpu"] is False
    assert s["enable_opencl_cv"] is False and s["opencl"] is False

    settings_p.write_text(
        json.dumps({"settings_schema_version": "v2", "compute_mode": "auto", "ocr_compute_mode": "manual_gpu",
                    "enable_ocr_gpu": True, "enable_opencl_cv": True}),
        encoding="utf-8",
    )
    s2 = cb.load_compute_settings()
    assert s2["enable_ocr_gpu"] is True and s2["enable_opencl_cv"] is True and s2["ocr_compute_mode"] == "manual_gpu"


# ------------------------------------------------------------------------------------------------
# 5. Stage-1 -> Stage-2 auto-enqueue (definitive + newly confirmed)
# ------------------------------------------------------------------------------------------------
def test_stage1_to_stage2_auto_enqueue(tmp_path: Path):
    import Core.global_scan_queue as gsq

    assert gsq.MAX_CONCURRENT_ID_WORKERS == 1
    db = tmp_path / "Cache" / "System" / "global_scan_queue.sqlite3"
    gsq.init_queue_db(db)
    out_dir = tmp_path / "Batches" / "Batch_A"
    out_dir.mkdir(parents=True)
    pd.DataFrame(
        [
            {"SKU": "1000001", "Player": "Jeff Bagwell", "Needs_Review": "False", "Est_PSA": ""},
            {"SKU": "1000002", "Player": "User Edited Name", "Needs_Review": "True", "Est_PSA": ""},
        ]
    ).to_csv(out_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    now = time.time()
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO scan_batches (batch_name, folder_path, out_dir, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        ("Batch_A", "", str(out_dir), "running", now, now),
    )
    for idx, sku in enumerate(("1000001", "1000002")):
        conn.execute(
            "INSERT INTO scan_card_items (batch_name, scan_index, preassigned_sku, status) VALUES (?,?,?, 'claimed')",
            ("Batch_A", idx, sku),
        )
    conn.commit()
    ids = [r[0] for r in conn.execute("SELECT item_id FROM scan_card_items ORDER BY scan_index").fetchall()]
    conn.close()

    calls: list[str] = []

    def _fake_polish(o_dir, sku, **_kw):
        calls.append(str(sku))
        return {"ok": True, "grade_fields": {"Est_PSA": "9", "Centering_LR": "55/45", "Player": "HACKED"}, "corners_file": f"{sku}_C.jpg"}

    gsq.set_stage2_polish_fn(_fake_polish)
    try:
        gsq.record_card_item_result(
            ids[0], status="done", manifest_row={"SKU": "1000001", "Needs_Review": "False", "Est_PSA": ""},
            item_metadata={}, db_path=db, start_stage2_workers=False,
        )
        gsq.record_card_item_result(
            ids[1], status="done", manifest_row={"SKU": "1000002", "Needs_Review": "True", "Est_PSA": ""},
            item_metadata={}, db_path=db, start_stage2_workers=False,
        )
        prog = gsq.get_stage2_progress("Batch_A", db_path=db)["Batch_A"]
        assert prog["stage2_total"] == 1 and prog["stage2_pending"] == 1  # only the definitive card

        res = gsq.enqueue_confirmed_skus_for_stage2("Batch_A", ["1000002"], db_path=db)
        assert res["enqueued"] == 1
        assert gsq.wait_for_stage2_polish_idle(db_path=db, timeout=20.0)
    finally:
        gsq.set_stage2_polish_fn(None)

    assert sorted(calls) == ["1000001", "1000002"]
    summ = gsq.get_active_queue_summary(db_path=db)
    assert summ["stage2_completed"] == 2 and summ["stage2_total"] == 2
    b_ent = next(b for b in summ["per_batch_progress"] if b["batch_name"] == "Batch_A")
    assert b_ent["stage2_completed"] == 2 and b_ent["stage2_total"] == 2

    man = pd.read_csv(out_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    r2 = man[man["SKU"] == "1000002"].iloc[0]
    assert r2["Est_PSA"] == "9" and r2["Stage2_Status"] == "done"
    assert r2["Player"] == "User Edited Name"  # user edits never overwritten
    meta = json.loads((out_dir / "batch_stage2_progress.json").read_text(encoding="utf-8"))
    assert meta["stage2_completed"] == 2 and meta["stage2_total"] == 2
