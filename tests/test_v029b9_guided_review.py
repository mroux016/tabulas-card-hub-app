from __future__ import annotations

import csv
import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image


def _save_solid_img(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (96, 134), fmt: str = "PNG") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format=fmt)


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)


@pytest.fixture()
def isolated_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    vault = tmp_path / "vault"
    data_dir = vault / "Data"
    set_checklists_dir = data_dir / "Set_Checklists"
    set_lib_root = vault / "Set_Library"
    ref_lib_dir = set_lib_root / "Reference_Library"
    batches_dir = set_lib_root / "Unprocessed_Cards" / "Batches"
    archive_dir = vault / "Archive"
    for d in (data_dir, set_checklists_dir, ref_lib_dir, batches_dir, archive_dir):
        d.mkdir(parents=True, exist_ok=True)

    master_chk = data_dir / "Master_Checklist.csv"
    _write_csv(
        master_chk,
        ["Set", "Subset", "Card Number", "Player", "TCDB_ID"],
        [],
    )

    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault))
    monkeypatch.setenv("CARDS_BASE_DIR", str(vault))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib_root))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    import Core.config as cfg
    import Core.review_api_helpers as rah
    import Core.vision_grader as vg

    monkeypatch.setattr(cfg, "BASE_DIR", vault, raising=False)
    monkeypatch.setattr(cfg, "LOGS_ROOT_DIR", vault / "Logs", raising=False)
    monkeypatch.setattr(cfg, "DAILY_LOGS_ROOT", vault / "Logs", raising=False)
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", master_chk, raising=False)
    monkeypatch.setattr(cfg, "SET_CHECKLISTS_DIR", set_checklists_dir, raising=False)
    monkeypatch.setattr(cfg, "REFERENCE_TEMPLATES_DIR", ref_lib_dir, raising=False)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", ref_lib_dir, raising=False)

    rah.clear_checklist_ram_index_cache()
    vg.clear_reference_tolerant_index()

    yield {
        "vault": vault,
        "data_dir": data_dir,
        "master_chk": master_chk,
        "set_checklists_dir": set_checklists_dir,
        "ref_lib_dir": ref_lib_dir,
        "batches_dir": batches_dir,
    }

    rah.clear_checklist_ram_index_cache()
    vg.clear_reference_tolerant_index()


def _seed_topps_checklist_and_refs(vault: dict[str, Path]) -> None:
    _write_csv(
        vault["set_checklists_dir"] / "2026_Topps.csv",
        ["Set", "Subset", "Card Number", "Player", "TCDB_ID"],
        [
            {"Set": "2026 Topps", "Subset": "Base", "Card Number": "123", "Player": "Aaron Judge", "TCDB_ID": "900101"},
            {"Set": "2026 Topps", "Subset": "Gold", "Card Number": "123", "Player": "Aaron Judge", "TCDB_ID": "900102"},
            {"Set": "2026 Topps", "Subset": "Rainbow Foil", "Card Number": "123", "Player": "Aaron Judge", "TCDB_ID": "900103"},
            {"Set": "2026 Topps", "Subset": "Blue Foil", "Card Number": "123", "Player": "Aaron Judge", "TCDB_ID": "900104"},
            {"Set": "2026 Topps", "Subset": "Independence Day", "Card Number": "123", "Player": "Aaron Judge", "TCDB_ID": "900105"},
        ],
    )
    set_ref = vault["ref_lib_dir"] / "2026_Topps"
    _save_solid_img(set_ref / "2026_Topps_[Base]_#123_Aaron_Judge_[TCDB900101]_F.png", (30, 80, 200))
    _save_solid_img(set_ref / "2026_Topps_[Gold]_#123_Aaron_Judge_[TCDB900102]_F.png", (215, 175, 45))
    _save_solid_img(set_ref / "2026_Topps_[Rainbow_Foil]_#123_Aaron_Judge_[TCDB900103]_F.png", (160, 160, 210))


def _create_batch(
    batches_dir: Path,
    batch_name: str,
    rows: list[dict[str, str]],
    meta: dict[str, dict],
) -> Path:
    import Core.review_api_helpers as rah

    b_dir = batches_dir / batch_name
    b_dir.mkdir(parents=True, exist_ok=True)
    fields = [
        "SKU", "Scan_Order", "Set", "Subset_Parallel", "Card_Number", "Player",
        "Team", "Attributes", "Print_Run", "Front_File", "Back_File", "Corners_File",
        "Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq", "Stack_Detached",
        "Manual_Override", "Unknown_Card", "Top_3_Template_Candidates",
        "Valid_Checklist_Subsets", "Matched_Template_Front", "Template_Similarity",
    ]
    _write_csv(b_dir / "Batch_Inventory_Manifest.csv", fields, rows)
    rah.save_batch_items_metadata(b_dir, meta)
    return b_dir


def test_top_matches_persistence_and_hydration(isolated_vault: dict[str, Path]):
    import Core.review_api_helpers as rah

    _seed_topps_checklist_and_refs(isolated_vault)
    matches = rah.build_structured_top_matches(
        set_name="2026 Topps",
        card_number="123",
        player="Aaron Judge",
        chosen_subset="Base",
        top3_str="Base(0.912) | Gold(0.873) | Rainbow Foil(0.841)",
        extra_candidates=[{"subset": "Blue Foil"}],
        valid_subsets=["Base", "Gold", "Rainbow Foil", "Blue Foil", "Independence Day"],
        rank1_confidence=0.912,
        reference_templates_dir=isolated_vault["ref_lib_dir"],
    )

    assert len(matches) == 5
    assert [m["rank"] for m in matches] == [1, 2, 3, 4, 5]
    assert matches[0]["subset_parallel"] == "Base"
    assert matches[0]["tcdb_id"] == "900101"
    assert matches[0]["confidence_score"] == pytest.approx(0.912, abs=1e-4)
    assert matches[0]["front_image_url"] and "TCDB900101" in matches[0]["front_image_url"]
    assert matches[1]["subset_parallel"] == "Gold"
    assert matches[1]["tcdb_id"] == "900102"
    assert matches[1]["confidence_score"] == pytest.approx(0.873, abs=1e-4)
    assert matches[4]["subset_parallel"] == "Independence Day"
    assert matches[4]["tcdb_id"] == "900105"

    for key in ("top_matches", "pre_cluster_id", "stack_discrepancy", "stack_discrepancy_score"):
        assert key in rah.HYDRATE_META_KEYS

    b_dir = isolated_vault["batches_dir"] / "Test_Batch"
    b_dir.mkdir(parents=True, exist_ok=True)
    rah.save_batch_items_metadata(
        b_dir,
        {
            "0000101": {
                "sku": "0000101",
                "top_matches": matches,
                "pre_cluster_id": "pc001",
                "stack_discrepancy": True,
                "stack_discrepancy_score": 0.612,
            }
        },
    )
    loaded = rah.load_batch_items_metadata(b_dir)
    card = rah.hydrate_card_dict({"SKU": "0000101", "Set": "2026 Topps"}, "Test_Batch", loaded["0000101"])
    assert len(card["top_matches"]) == 5
    assert card["pre_cluster_id"] == "pc001"
    assert card["stack_discrepancy"] is True
    assert card["stack_discrepancy_score"] == pytest.approx(0.612)


def test_guided_potential_matches_and_precluster_sibling_hint(isolated_vault: dict[str, Path]):
    import Core.undo_memory_routes as umr

    _seed_topps_checklist_and_refs(isolated_vault)
    batches_dir = isolated_vault["batches_dir"]
    rows = [
        {
            "SKU": "0000201", "Scan_Order": "1", "Set": "2026 Topps", "Subset_Parallel": "Gold",
            "Card_Number": "#123", "Player": "Aaron Judge", "Stack_ID": "STK_A", "Stack_Role": "leader",
            "Stack_Count": "1", "Stack_Seq": "1", "Manual_Override": "True",
            "Top_3_Template_Candidates": "Gold(0.95) | Base(0.80)",
            "Valid_Checklist_Subsets": "Base | Gold | Rainbow Foil | Blue Foil | Independence Day",
        },
        {
            "SKU": "0000202", "Scan_Order": "2", "Set": "2026 Topps", "Subset_Parallel": "Base",
            "Card_Number": "#123", "Player": "Aaron Judge", "Stack_ID": "STK_B", "Stack_Role": "leader",
            "Stack_Count": "1", "Stack_Seq": "1", "Manual_Override": "False",
            "Top_3_Template_Candidates": "Base(0.88) | Rainbow Foil(0.84) | Gold(0.81)",
            "Valid_Checklist_Subsets": "Base | Gold | Rainbow Foil | Blue Foil | Independence Day",
        },
    ]
    meta = {
        "0000201": {"sku": "0000201", "pre_cluster_id": "pc001", "manual_override": True},
        "0000202": {"sku": "0000202", "pre_cluster_id": "pc001", "manual_override": False},
    }
    _create_batch(batches_dir, "B_Hint", rows, meta)

    st, payload = umr.handle_undo_memory_http_request(
        "GET",
        "/api/review/guided/potential-matches",
        query_params={"batch": ["B_Hint"], "sku": ["0000202"]},
        server_context={"batches_dir": str(batches_dir)},
    )
    assert st == 200
    assert payload["ok"] is True
    assert payload["active"]["subset_parallel"] == "Base"
    assert payload["pre_cluster_id"] == "pc001"
    assert len(payload["candidates"]) == 4
    # Sibling 0000201 was confirmed as Gold -> promoted to rank 2 with pre_cluster_hint
    assert payload["candidates"][0]["subset_parallel"] == "Gold"
    assert payload["candidates"][0]["rank"] == 2
    assert payload["candidates"][0].get("pre_cluster_hint") is True


def test_guided_apply_match_single_bump_merge_split_and_undo(isolated_vault: dict[str, Path]):
    import Core.review_api_helpers as rah
    import Core.undo_memory_routes as umr

    _seed_topps_checklist_and_refs(isolated_vault)
    batches_dir = isolated_vault["batches_dir"]
    rows = [
        {
            "SKU": "0000301", "Scan_Order": "1", "Set": "2026 Topps", "Subset_Parallel": "Base",
            "Card_Number": "#123", "Player": "Aaron Judge", "Stack_ID": "STK_BASE", "Stack_Role": "leader",
            "Stack_Count": "2", "Stack_Seq": "1", "Manual_Override": "False",
            "Top_3_Template_Candidates": "Base(0.90) | Gold(0.82) | Rainbow Foil(0.75)",
            "Valid_Checklist_Subsets": "Base | Gold | Rainbow Foil | Blue Foil | Independence Day",
        },
        {
            "SKU": "0000302", "Scan_Order": "2", "Set": "2026 Topps", "Subset_Parallel": "Base",
            "Card_Number": "#123", "Player": "Aaron Judge", "Stack_ID": "STK_BASE", "Stack_Role": "member",
            "Stack_Count": "2", "Stack_Seq": "2", "Manual_Override": "False",
            "Top_3_Template_Candidates": "Base(0.90) | Gold(0.85) | Rainbow Foil(0.76)",
            "Valid_Checklist_Subsets": "Base | Gold | Rainbow Foil | Blue Foil | Independence Day",
        },
        {
            "SKU": "0000303", "Scan_Order": "3", "Set": "2026 Topps", "Subset_Parallel": "Gold",
            "Card_Number": "#123", "Player": "Aaron Judge", "Stack_ID": "STK_GOLD", "Stack_Role": "leader",
            "Stack_Count": "1", "Stack_Seq": "1", "Manual_Override": "True",
            "Top_3_Template_Candidates": "Gold(0.94) | Base(0.80)",
            "Valid_Checklist_Subsets": "Base | Gold | Rainbow Foil | Blue Foil | Independence Day",
        },
    ]
    meta = {
        "0000301": {"sku": "0000301", "stack_id": "STK_BASE"},
        "0000302": {"sku": "0000302", "stack_id": "STK_BASE"},
        "0000303": {"sku": "0000303", "stack_id": "STK_GOLD"},
    }
    b_dir = _create_batch(batches_dir, "B_Bump", rows, meta)
    ctx = {"batches_dir": str(batches_dir)}

    # 1) Single apply Gold (rank 2) onto 0000302 -> auto-bumps from STK_BASE and merges into STK_GOLD
    st, res1 = umr.handle_undo_memory_http_request(
        "POST",
        "/api/review/guided/apply-match",
        payload={"batch": "B_Bump", "sku": "0000302", "rank": 2, "scope": "single"},
        server_context=ctx,
    )
    assert st == 200
    assert res1["ok"] is True
    assert res1["bumped"] == [
        {"sku": "0000302", "scan_order_index": 2, "new_stack_id": None, "merged_into_stack_id": "STK_GOLD"}
    ]
    assert res1["card"]["Subset_Parallel"] == "Gold"
    assert res1["card"]["Stack_ID"] == "STK_GOLD"
    assert res1["card"]["Scan_Order"] == "2"

    _, cur_rows = rah.read_manifest_csv_rows(b_dir / "Batch_Inventory_Manifest.csv")
    by_sku = {r["SKU"]: r for r in cur_rows}
    assert by_sku["0000301"]["Stack_Count"] == "1"
    assert by_sku["0000302"]["Stack_Count"] == "2"
    assert by_sku["0000302"]["Stack_Seq"] == "1"  # Scan_Order 2 precedes Scan_Order 3
    assert by_sku["0000303"]["Stack_Seq"] == "2"
    assert [r["Scan_Order"] for r in cur_rows] == ["1", "2", "3"]

    # 2) Split 0000303 out of STK_GOLD without changing identity
    st_sp, res_sp = umr.handle_undo_memory_http_request(
        "POST",
        "/api/review/guided/split",
        payload={"batch": "B_Bump", "sku": "0000303"},
        server_context=ctx,
    )
    assert st_sp == 200
    assert res_sp["bumped"][0]["new_stack_id"]
    assert res_sp["bumped"][0]["scan_order_index"] == 3

    # Splitting a singleton returns 409
    st_sp2, res_sp2 = umr.handle_undo_memory_http_request(
        "POST",
        "/api/review/guided/split",
        payload={"batch": "B_Bump", "sku": "0000303"},
        server_context=ctx,
    )
    assert st_sp2 == 409
    assert res_sp2["error"] == "not_in_stack"

    # 3) Undo-stack listing shows both actions (split, apply_match_single)
    st_us, res_us = umr.handle_undo_memory_http_request(
        "GET",
        "/api/review/guided/undo-stack",
        query_params={"batch": ["B_Bump"]},
        server_context=ctx,
    )
    assert st_us == 200
    assert res_us["depth"] == 2
    assert [e["action"] for e in res_us["entries"]] == ["split", "apply_match_single"]

    # 4) Undo twice -> restores original stacks and identities
    st_u1, res_u1 = umr.handle_undo_memory_http_request(
        "POST", "/api/review/guided/undo", payload={"batch": "B_Bump"}, server_context=ctx
    )
    assert st_u1 == 200
    assert res_u1["undone"]["action"] == "split"
    assert res_u1["remaining"] == 1

    st_u2, res_u2 = umr.handle_undo_memory_http_request(
        "POST", "/api/review/guided/undo", payload={"batch": "B_Bump"}, server_context=ctx
    )
    assert st_u2 == 200
    assert res_u2["undone"]["action"] == "apply_match_single"
    assert res_u2["remaining"] == 0

    _, restored_rows = rah.read_manifest_csv_rows(b_dir / "Batch_Inventory_Manifest.csv")
    rest_by = {r["SKU"]: r for r in restored_rows}
    assert rest_by["0000302"]["Subset_Parallel"] == "Base"
    assert rest_by["0000302"]["Stack_ID"] == "STK_BASE"
    assert rest_by["0000301"]["Stack_Count"] == "2"

    # Empty stack -> 404 undo_stack_empty
    st_u3, res_u3 = umr.handle_undo_memory_http_request(
        "POST", "/api/review/guided/undo", payload={"batch": "B_Bump"}, server_context=ctx
    )
    assert st_u3 == 404
    assert res_u3["error"] == "undo_stack_empty"


def test_guided_apply_match_stack_visual_discrepancy_and_undo(isolated_vault: dict[str, Path]):
    import Core.review_api_helpers as rah

    _seed_topps_checklist_and_refs(isolated_vault)
    batches_dir = isolated_vault["batches_dir"]
    b_dir = batches_dir / "B_StackVerify"
    prev_dir = b_dir / "_previews"
    # Gold reference image is (215, 175, 45); SKU-A & SKU-B are gold, SKU-C is bright blue (mismatched foil/border)
    _save_solid_img(prev_dir / "0000401_F.webp", (215, 175, 45), fmt="WEBP")
    _save_solid_img(prev_dir / "0000402_F.webp", (212, 172, 48), fmt="WEBP")
    _save_solid_img(prev_dir / "0000403_F.webp", (20, 40, 230), fmt="WEBP")

    rows = [
        {
            "SKU": "0000401", "Scan_Order": "1", "Set": "2026 Topps", "Subset_Parallel": "Base",
            "Card_Number": "#123", "Player": "Aaron Judge", "Stack_ID": "STK_MIX", "Stack_Role": "leader",
            "Stack_Count": "3", "Stack_Seq": "1",
            "Top_3_Template_Candidates": "Base(0.85) | Gold(0.83)",
            "Valid_Checklist_Subsets": "Base | Gold",
        },
        {
            "SKU": "0000402", "Scan_Order": "2", "Set": "2026 Topps", "Subset_Parallel": "Base",
            "Card_Number": "#123", "Player": "Aaron Judge", "Stack_ID": "STK_MIX", "Stack_Role": "member",
            "Stack_Count": "3", "Stack_Seq": "2",
            "Top_3_Template_Candidates": "Base(0.85) | Gold(0.83)",
            "Valid_Checklist_Subsets": "Base | Gold",
        },
        {
            "SKU": "0000403", "Scan_Order": "3", "Set": "2026 Topps", "Subset_Parallel": "Base",
            "Card_Number": "#123", "Player": "Aaron Judge", "Stack_ID": "STK_MIX", "Stack_Role": "member",
            "Stack_Count": "3", "Stack_Seq": "3",
            "Top_3_Template_Candidates": "Base(0.85) | Gold(0.83)",
            "Valid_Checklist_Subsets": "Base | Gold",
        },
    ]
    meta = {
        "0000401": {"sku": "0000401", "preview_f_path": "_previews/0000401_F.webp", "stack_id": "STK_MIX"},
        "0000402": {"sku": "0000402", "preview_f_path": "_previews/0000402_F.webp", "stack_id": "STK_MIX"},
        "0000403": {"sku": "0000403", "preview_f_path": "_previews/0000403_F.webp", "stack_id": "STK_MIX"},
    }
    _create_batch(batches_dir, "B_StackVerify", rows, meta)

    def _fake_embed(paths):
        vecs = []
        for p in paths:
            s = str(p)
            if "0000403" in s:
                vecs.append(np.array([0.0, 1.0, 0.0], dtype=np.float32))
            else:
                vecs.append(np.array([1.0, 0.0, 0.0], dtype=np.float32))
        return vecs, "test_mock"

    st, res = rah.guided_apply_match(
        batches_dir,
        "B_StackVerify",
        "0000401",
        rank=2,
        scope="stack",
        embed_fn=_fake_embed,
    )
    assert st == 200
    assert res["scope"] == "stack"
    disc_skus = [d["sku"] for d in res["discrepancies"]]
    assert disc_skus == ["0000403"]

    meta_after = rah.load_batch_items_metadata(b_dir)
    assert meta_after["0000402"]["stack_discrepancy"] is False
    assert meta_after["0000403"]["stack_discrepancy"] is True

    # Undo reverts the stack identity AND clears the discrepancy flag
    st_u, _ = rah.guided_undo(batches_dir, "B_StackVerify")
    assert st_u == 200
    meta_undone = rah.load_batch_items_metadata(b_dir)
    assert meta_undone["0000403"].get("stack_discrepancy") is not True


def test_undo_routes_iso_daily_log_dir_and_safe_image_io_wiring(
    isolated_vault: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    import re
    import Core.undo_memory_routes as umr
    import Core.parallel_inference as pi
    import Core.neural_vision as nv

    day_dir = umr._resolve_daily_log_dir()
    assert day_dir.parent.name == "Logs"
    assert day_dir.parent.parent == isolated_vault["vault"]
    assert re.match(r"^\d{4}-\d{2}-\d{2}$", day_dir.name)

    unicode_img = isolated_vault["vault"] / "unicode_ćard_tést.png"
    _save_solid_img(unicode_img, (40, 120, 220), size=(32, 32), fmt="PNG")
    bgr = pi._imread_bgr_safe(unicode_img)
    assert bgr is not None and bgr.shape[:2] == (32, 32)
    rgb = nv.load_rgb_image_safe(unicode_img, max_edge=16)
    assert rgb is not None and max(rgb.shape[:2]) == 16
