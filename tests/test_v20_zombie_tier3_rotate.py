import csv
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
from PIL import Image


def _make_sample_df():
    return pd.DataFrame(
        [
            {
                "Set": "2025 Topps Baseball",
                "Subset": "Base",
                "Card Number": "196",
                "Player": "Pete Crow-Armstrong",
                "Team": "Chicago Cubs",
                "Attributes": "",
                "norm_cnum": "196",
                "norm_player": "pete crow armstrong",
            }
        ]
    )


def test_tier2_180_auto_flip_locks_without_tier3(tmp_path):
    import Core.vision_grader as vg

    front_im = Image.new("RGB", (200, 280), color=(20, 40, 60))
    back_im = Image.new("RGB", (200, 280), color=(60, 40, 20))
    # Paint a marker in the top-left of front_im so 180° flip is observable
    front_im.putpixel((10, 10), (255, 0, 0))

    df = _make_sample_df()
    ocr_bundle = {
        "full_lines": ["196", "Pete Crow-Armstrong", "Chicago Cubs", "2025 Topps"],
        "header_norm": ["196", "Pete Crow-Armstrong"],
        "header_inv": [],
        "corner_zoom": ["196"],
        "ricoh_0deg": [],
        "back_rotation_angle": 0,
    }

    call_log = {"t3": 0, "verify_calls": 0}

    def fake_verify(scan_front_crop, scan_back_crop, s_n, sub_chk, cn_s, *args, **kwargs):
        call_log["verify_calls"] += 1
        # First call is 0° (low sim 0.55); second call is 180° (high sim 0.87)
        if call_log["verify_calls"] == 1:
            return {"has_ref": True, "sim": 0.55, "front_sim": 0.55, "back_sim": 0.80, "source": "Ref"}
        return {"has_ref": True, "sim": 0.87, "front_sim": 0.87, "back_sim": 0.82, "source": "Ref"}

    def fake_t3(*args, **kwargs):
        call_log["t3"] += 1
        return ocr_bundle

    with patch.object(vg, "is_neural_embeddings_enabled", return_value=False), \
         patch.object(vg, "match_card_identity", return_value=(df.iloc[0], 140, "Num+Player")), \
         patch.object(vg, "_verify_candidate_whole_image", side_effect=fake_verify), \
         patch.object(vg, "_extract_enhanced_back_and_front_ocr", side_effect=fake_t3):
        res = vg.identify_and_verify_card_pipeline(
            front_img=front_im,
            back_oriented=back_im,
            front_box=(0, 0, 200, 280),
            back_box=(0, 0, 200, 280),
            ocr_bundle=ocr_bundle,
            active_root_df=df,
            parallels_map={},
            ordinary_roots={"Base"},
            template_catalog={},
            reviewed_by_card={},
            reviewed_parallels={},
            batch_visual_memory={},
        )

    assert res["auto_flip_front_180"] is True
    assert call_log["t3"] == 0
    assert str(res["Tier_Tag"]).startswith("T2_VisualConfirmed")
    assert res["id_vis_sim"] >= 0.85


def test_single_pass_tier3_under_explicit_scope(tmp_path):
    import Core.vision_grader as vg

    front_im = Image.new("RGB", (200, 280), color=(20, 40, 60))
    back_im = Image.new("RGB", (200, 280), color=(60, 40, 20))
    df = _make_sample_df()
    ocr_bundle = {
        "full_lines": ["196", "Pete Crow-Armstrong", "2025 Topps"],
        "header_norm": ["196"],
        "header_inv": [],
        "corner_zoom": [],
        "ricoh_0deg": [],
        "back_rotation_angle": 0,
    }

    t3_calls = {"count": 0}
    logs = []

    def fake_t3(*args, **kwargs):
        t3_calls["count"] += 1
        return ocr_bundle

    with patch.object(vg, "is_neural_embeddings_enabled", return_value=False), \
         patch.object(vg, "match_card_identity", return_value=(df.iloc[0], 110, "WeakOCR")), \
         patch.object(vg, "_verify_candidate_whole_image", return_value={"has_ref": False, "sim": 0.0}), \
         patch.object(vg, "_extract_enhanced_back_and_front_ocr", side_effect=fake_t3), \
         patch.object(vg, "_search_set_visually", return_value=None):
        vg.identify_and_verify_card_pipeline(
            front_img=front_im,
            back_oriented=back_im,
            front_box=(0, 0, 200, 280),
            back_box=(0, 0, 200, 280),
            ocr_bundle=ocr_bundle,
            active_root_df=df,
            full_root_df=df,
            parallels_map={},
            ordinary_roots={"Base"},
            template_catalog={},
            reviewed_by_card={},
            reviewed_parallels={},
            scope_filters=[{"set": "2025 Topps Baseball", "subsets": ["Base"]}],
            allow_scope_escape_hatch=True,
            log_cb=logs.append,
        )

    assert t3_calls["count"] == 1
    t3_log_lines = [ln for ln in logs if "[Tier 3 Re-Read + Front OCR]" in ln]
    assert len(t3_log_lines) == 1


def test_tombstone_prevents_zombie_resurrection_on_flush(tmp_path):
    import Core.global_scan_queue as gsq
    import Core.batch_processor as bp
    from Core.database import remove_cards_from_batch

    db_path = tmp_path / "queue.sqlite"
    batch_name = "Test_Batch_V20"
    out_dir = tmp_path / "Batches" / batch_name
    out_dir.mkdir(parents=True, exist_ok=True)

    gsq.init_queue_db(db_path=db_path)
    conn = gsq._open_queue_db(db_path, ensure_schema=True)
    with conn:
        conn.execute(
            """
            INSERT INTO scan_batches (batch_name, folder_path, out_dir, status, total_cards, created_at)
            VALUES (?, ?, ?, 'INGESTING', 2, 1000.0)
            """,
            (batch_name, str(tmp_path), str(out_dir)),
        )
        for idx, sku in enumerate(["0000001", "0000002"]):
            row_json = json.dumps(
                {
                    "SKU": sku,
                    "Set": "2025 Topps Baseball",
                    "Subset_Parallel": "Base",
                    "Card_Number": str(100 + idx),
                    "Player": f"Player {idx}",
                    "Source_Batch": batch_name,
                    "Source_PDF": f"card_{idx}.png",
                }
            )
            conn.execute(
                """
                INSERT INTO scan_card_items (
                    batch_name, scan_index, preassigned_sku, source_key,
                    status, manifest_row_json, item_metadata_json, card_geometry_json
                ) VALUES (?, ?, ?, ?, 'done', ?, '{}', '{}')
                """,
                (batch_name, idx, sku, f"card_{idx}.png", row_json),
            )
    conn.close()

    # Initial flush writes both SKUs to Batch_Inventory_Manifest.csv
    res1 = gsq.flush_batch_outputs_from_queue(batch_name, db_path=db_path, finalize_if_complete=False)
    assert res1["ok"] is True
    man_path = out_dir / "Batch_Inventory_Manifest.csv"
    assert man_path.is_file()

    # User deletes SKU 0000001 mid-run and tombstones it
    rm_res = remove_cards_from_batch(out_dir, ["0000001"], delete_files=False)
    assert rm_res["success"] is True
    ts_res = gsq.tombstone_deleted_skus(batch_name, ["0000001"], db_path=db_path, out_dir=out_dir)
    assert ts_res["tombstoned"] == 1

    # Subsequent flush must NOT resurrect 0000001
    res2 = gsq.flush_batch_outputs_from_queue(batch_name, db_path=db_path, finalize_if_complete=True)
    assert res2["ok"] is True
    with man_path.open("r", encoding="utf-8-sig", newline="") as f:
        skus_after = [r["SKU"] for r in csv.DictReader(f)]
    assert skus_after == ["0000002"]

    # Stage-2 polish must also skip tombstoned SKU
    s2_res = bp.run_stage2_polish_for_sku(out_dir, "0000001")
    assert s2_res["skipped"] is True
    assert s2_res["reason"] == "deleted_by_user"


def test_bulk_rotate_and_stage2_requeue(tmp_path):
    import Core.global_scan_queue as gsq
    from Core.review_api_helpers import bulk_rotate_batch_cards
    from Core.vision_grader import rotate_card_image_file

    batches_dir = tmp_path / "Batches"
    b_name = "Bulk_Rotate_Test"
    b_dir = batches_dir / b_name
    prev_dir = b_dir / "_previews"
    prev_dir.mkdir(parents=True, exist_ok=True)

    # Create non-square image so 90° rotation swaps width/height, and marker for 180°
    f_path = b_dir / "0000001_F.jpg"
    b_path = b_dir / "0000001_B.jpg"
    c_path = b_dir / "0000001_C.jpg"
    prev_f = prev_dir / "0000001_F.webp"
    Image.new("RGB", (100, 140), color=(10, 20, 30)).save(f_path, format="JPEG")
    Image.new("RGB", (100, 140), color=(30, 20, 10)).save(b_path, format="JPEG")
    Image.new("RGB", (200, 200), color=(50, 50, 50)).save(c_path, format="JPEG")
    Image.new("RGB", (100, 140), color=(10, 20, 30)).save(prev_f, format="WEBP")

    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    with man_p.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["SKU", "Set", "Subset_Parallel", "Card_Number", "Front_File", "Back_File", "Corners_File", "Stage2_Status"],
        )
        w.writeheader()
        w.writerow(
            {
                "SKU": "0000001",
                "Set": "2025 Topps Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "196",
                "Front_File": "0000001_F.jpg",
                "Back_File": "0000001_B.jpg",
                "Corners_File": "0000001_C.jpg",
                "Stage2_Status": "done",
            }
        )

    db_path = tmp_path / "queue.sqlite"
    gsq.init_queue_db(db_path=db_path)

    with patch.object(gsq, "resolve_queue_db_path", return_value=db_path), \
         patch.object(gsq, "ensure_stage2_polish_workers", return_value={"workers_started": 0}):
        status, res = bulk_rotate_batch_cards(
            batches_dir,
            b_name,
            ["0000001"],
            target="both",
            degrees=90,
            rotate_fn=rotate_card_image_file,
        )

    assert status == 200
    assert res["ok"] is True
    assert res["rotatedCount"] == 1
    assert res["requeuedStage2Count"] == 1
    assert isinstance(res["cacheBust"], int) and res["cacheBust"] > 0

    with Image.open(f_path) as im_f, Image.open(b_path) as im_b, Image.open(prev_f) as im_pf:
        assert im_f.size == (140, 100)
        assert im_b.size == (140, 100)
        assert im_pf.size == (140, 100)

    assert (b_dir / "batch_learned_orientation.json").is_file()
