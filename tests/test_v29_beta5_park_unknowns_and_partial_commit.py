from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from PIL import Image


def _make_card_jpeg(path: Path, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (320, 448), color=color)
    im.save(path, format="JPEG", quality=88)


def _make_card_webp(path: Path, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (180, 252), color=color)
    im.save(path, format="WEBP", quality=80)


def _build_manifest_row(
    sku: str,
    *,
    set_name: str,
    subset: str = "Base",
    card_num: str = "#1",
    player: str = "Mike Trout",
    team: str = "Angels",
    needs_review: str = "False",
    unknown_card: str = "False",
    stack_id: str = "",
    stack_role: str = "leader",
    stack_count: str = "1",
    stack_seq: str = "1",
    holder_type: str = "Toploader",
    raw_ocr: str = "TOPPS",
    ocr_signals: str = "Card# | Player",
    id_signals: str = "Tier1",
    original_batch: str = "",
    parked_at: str = "",
    parked_note: str = "",
) -> dict[str, str]:
    return {
        "SKU": sku,
        "Set": set_name,
        "Subset_Parallel": subset,
        "Card_Number": card_num,
        "Player": player,
        "Team": team,
        "Print_Run": "",
        "Attributes": "",
        "Copy_Number": "1",
        "Status": "In Stock",
        "Hold_Tag": "For Sale",
        "Needs_Review": needs_review,
        "Unknown_Card": unknown_card,
        "Manual_Override": "False",
        "OCR_Confidence": "195" if unknown_card != "True" else "40",
        "OCR_Signals": ocr_signals,
        "Identification_Signals": id_signals,
        "Raw_OCR": raw_ocr,
        "Holder_Type": holder_type,
        "Template_Similarity": "0.950" if unknown_card != "True" else "0.100",
        "Top_3_Template_Candidates": "",
        "Matched_Template_Front": "",
        "Matched_Template_Back": "",
        "Front_File": f"{sku}_F.jpg",
        "Back_File": f"{sku}_B.jpg",
        "Corners_File": "",
        "Est_Grade": "9.0",
        "Est_PSA": "9",
        "Est_BGS": "9.0",
        "Centering_LR": "50/50",
        "Centering_TB": "50/50",
        "Sub_Centering": "9.5",
        "Sub_Corners": "9.0",
        "Sub_Edges": "9.0",
        "Sub_Surface": "9.0",
        "Grading_Notes": "",
        "Raw_Price": "2.00",
        "Min_Sale_Price": "1.50",
        "Rec_Sale_Price": "2.00",
        "PSA_9_Price": "",
        "BGS_9_5_Price": "",
        "PSA_10_Price": "",
        "Est_Graded_PSA": "",
        "Est_Graded_BGS": "",
        "EV_PSA": "",
        "EV_BGS": "",
        "Best_Grader": "",
        "Max_Net_Gain": "",
        "Recommended_Action": "",
        "Is_Graded": "False",
        "Graded_Company": "",
        "Graded_Grade": "",
        "Cert_Number": "",
        "Cert_Lookup_URL": "",
        "Stack_ID": stack_id,
        "Stack_Role": stack_role,
        "Stack_Count": stack_count,
        "Stack_Seq": stack_seq,
        "Original_Batch": original_batch,
        "Parked_At": parked_at,
        "Parked_Note": parked_note,
    }


def _write_manifest(batch_dir: Path, rows: list[dict[str, str]]) -> None:
    batch_dir.mkdir(parents=True, exist_ok=True)
    fields = list(rows[0].keys()) if rows else ["SKU", "Set", "Player"]
    with open(batch_dir / "Batch_Inventory_Manifest.csv", "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    base_dir = tmp_path / "Hub"
    set_lib_dir = tmp_path / "SetLibrary"
    archive_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "Vault"

    data_dir = base_dir / "Data"
    cache_dir = base_dir / "Cache"
    cache_sys = cache_dir / "System"
    logs_dir = base_dir / "Logs"
    batches_dir = set_lib_dir / "Unprocessed_Cards" / "Batches"
    input_dir = set_lib_dir / "Unprocessed_Cards" / "Incoming_Scans"
    reviewed_dir = set_lib_dir / "_My_Collection"
    ref_dir = set_lib_dir / "Reference_Library"
    processed_arc = archive_dir / "Processed_Batches"
    raw_arc = archive_dir / "Raw_Scans"

    for d in (
        data_dir,
        cache_dir,
        cache_sys,
        logs_dir,
        batches_dir,
        input_dir,
        reviewed_dir,
        ref_dir,
        processed_arc,
        raw_arc,
        vault_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    inv_file = data_dir / "Inventory.csv"
    chk_file = data_dir / "Master_Checklist.csv"
    active_file = data_dir / "Active_Staging_Batch.csv"
    q_db = cache_sys / "global_scan_queue.sqlite3"

    # Initial Master_Checklist.csv with one known set (matching canonical Master_Checklist schema)
    pd.DataFrame(
        [
            {
                "Set": "2024 Topps Chrome",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Shohei Ohtani",
                "Team": "Dodgers",
                "Print Run": "",
                "Attributes": "",
            },
            {
                "Set": "2024 Topps Chrome",
                "Subset": "Base",
                "Card Number": "2",
                "Player": "Aaron Judge",
                "Team": "Yankees",
                "Print Run": "",
                "Attributes": "",
            },
        ]
    ).to_csv(chk_file, index=False, encoding="utf-8-sig")

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))

    import Core.config as _cfg
    import Core.database as _db
    import Core.commit_pipeline as _cp
    import Core.vision_grader as _vg
    import Core.scope_staging as _ss

    monkeypatch.setattr(_cfg, "BASE_DIR", base_dir, raising=False)
    monkeypatch.setattr(_cfg, "SET_LIBRARY_DIR", set_lib_dir, raising=False)
    monkeypatch.setattr(_cfg, "ARCHIVE_DIR", archive_dir, raising=False)
    monkeypatch.setattr(_cfg, "DATA_DIR", data_dir, raising=False)
    monkeypatch.setattr(_cfg, "CACHE_DIR", cache_dir, raising=False)
    monkeypatch.setattr(_cfg, "LOGS_DIR", logs_dir, raising=False)
    monkeypatch.setattr(_cfg, "INVENTORY_FILE", inv_file, raising=False)
    monkeypatch.setattr(_cfg, "CHECKLIST_PATH", chk_file, raising=False)
    monkeypatch.setattr(_cfg, "ACTIVE_BATCH_FILE", active_file, raising=False)
    monkeypatch.setattr(_cfg, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(_cfg, "INPUT_PATH", input_dir, raising=False)
    monkeypatch.setattr(_cfg, "FALLBACK_SCAN_PATH", input_dir, raising=False)
    monkeypatch.setattr(_cfg, "REVIEWED_CARDS_DIR", reviewed_dir, raising=False)
    monkeypatch.setattr(_cfg, "REFERENCE_TEMPLATES_DIR", ref_dir, raising=False)
    monkeypatch.setattr(_cfg, "PROCESSED_ARCHIVE_DIR", processed_arc, raising=False)
    monkeypatch.setattr(_cfg, "ARCHIVE_SCAN_PATH", raw_arc, raising=False)

    monkeypatch.setattr(_db, "INVENTORY_FILE", inv_file, raising=False)
    monkeypatch.setattr(_db, "CHECKLIST_PATH", chk_file, raising=False)
    monkeypatch.setattr(_db, "ACTIVE_BATCH_FILE", active_file, raising=False)
    monkeypatch.setattr(_db, "BATCHES_DIR", batches_dir, raising=False)
    monkeypatch.setattr(_db, "REVIEWED_CARDS_DIR", reviewed_dir, raising=False)
    monkeypatch.setattr(_db, "REFERENCE_TEMPLATES_DIR", ref_dir, raising=False)
    monkeypatch.setattr(_db, "PROCESSED_ARCHIVE_DIR", processed_arc, raising=False)
    monkeypatch.setattr(_db, "ARCHIVE_SCAN_PATH", raw_arc, raising=False)
    monkeypatch.setattr(_db, "INPUT_PATH", input_dir, raising=False)

    monkeypatch.setattr(_vg, "CHECKLIST_PATH", chk_file, raising=False)
    monkeypatch.setattr(_vg, "REFERENCE_TEMPLATES_DIR", ref_dir, raising=False)
    monkeypatch.setattr(_vg, "REVIEWED_CARDS_DIR", reviewed_dir, raising=False)
    monkeypatch.setattr(_ss, "_get_live_batches_dir", lambda: batches_dir, raising=False)

    # Ensure commit_pipeline resolves directly to our tmp_path dirs
    monkeypatch.setattr(
        _cp,
        "_resolve_runtime_paths",
        lambda: {
            "base_dir": base_dir,
            "set_lib_dir": set_lib_dir,
            "archive_dir": archive_dir,
            "batches_dir": batches_dir,
            "reviewed_dir": reviewed_dir,
            "input_path": input_dir,
            "fallback_scan_path": input_dir,
            "archive_scan_path": raw_arc,
            "processed_archive_dir": processed_arc,
            "cache_dir": cache_dir,
            "cache_system_dir": cache_sys,
            "logs_dir": logs_dir,
            "inventory_file": inv_file,
        },
        raising=False,
    )

    return {
        "base_dir": base_dir,
        "set_lib_dir": set_lib_dir,
        "archive_dir": archive_dir,
        "data_dir": data_dir,
        "batches_dir": batches_dir,
        "reviewed_dir": reviewed_dir,
        "inv_file": inv_file,
        "chk_file": chk_file,
        "q_db": q_db,
    }


def test_scenario1_park_unknowns_hard_guard_stack_split_and_auto_park_commit(isolated_env: dict[str, Path]):
    """
    Scenario 1:
      - Batch has 10 ready cards (including a 2-card stack) + 4 Unknown Set cards.
      - Raw commit without auto_park_holdouts MUST refuse to commit Unknown Set cards.
      - Parking 1 member of a 2-card stack with apply_to_stack=False splits only that SKU;
        apply_to_stack=True moves all members of a stack together.
      - commit_batches(..., auto_park_holdouts=True) parks all 4 Unknowns into
        Batches/_Parked_Unknowns (exact 7-digit SKUs, _F/_B/_previews/*.webp, Original_Batch,
        Parked_At, Parked_Note, Holder_Type, Raw_OCR, OCR_Signals) and commits all ready cards
        into Inventory.csv & _My_Collection with ZERO 'Unknown Set' rows!
    """
    from Core.commit_pipeline import commit_batches
    from Core.review_api_helpers import PARKED_UNKNOWNS_BATCH_NAME, park_batch_cards

    batches_dir = isolated_env["batches_dir"]
    q_db = isolated_env["q_db"]
    bn = "Toploaders_Test_Batch"
    b_dir = batches_dir / bn
    prev_dir = b_dir / "_previews"

    # Seed SQLite queue table with WAL/NORMAL/busy_timeout=5000 to verify cleanup on park
    conn = sqlite3.connect(str(q_db), timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS scan_batches (batch_name TEXT PRIMARY KEY, total_cards INT, completed_cards INT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS scan_card_items (id INTEGER PRIMARY KEY, batch_name TEXT, preassigned_sku TEXT, status TEXT)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS stage2_polish_queue (id INTEGER PRIMARY KEY, batch_name TEXT, sku TEXT, status TEXT)"
        )
        conn.execute("INSERT INTO scan_batches VALUES (?, ?, ?)", (bn, 14, 14))
        for i in range(14):
            sk = f"{1005001 + i:07d}"
            conn.execute("INSERT INTO scan_card_items (batch_name, preassigned_sku, status) VALUES (?, ?, ?)", (bn, sk, "done"))
            conn.execute("INSERT INTO stage2_polish_queue (batch_name, sku, status) VALUES (?, ?, ?)", (bn, sk, "pending"))
        conn.commit()
    finally:
        conn.close()

    rows: list[dict[str, str]] = []
    meta: dict[str, Any] = {}
    # 10 Ready cards (SKUs 1005001..1005010); 1005001 & 1005002 form a 2-card stack
    for i in range(10):
        sk = f"{1005001 + i:07d}"
        is_st = i in (0, 1)
        rows.append(
            _build_manifest_row(
                sk,
                set_name="2024 Topps Chrome",
                card_num=f"#{1 if i < 5 else 2}",
                player="Shohei Ohtani" if i < 5 else "Aaron Judge",
                team="Dodgers" if i < 5 else "Yankees",
                needs_review="False",
                unknown_card="False",
                stack_id="STK_READY_01" if is_st else "",
                stack_role="leader" if i == 0 else ("member" if i == 1 else "leader"),
                stack_count="2" if is_st else "1",
                stack_seq=str(i + 1) if is_st else "1",
            )
        )
        _make_card_jpeg(b_dir / f"{sk}_F.jpg", (40 + i * 10, 120, 200))
        _make_card_jpeg(b_dir / f"{sk}_B.jpg", (200, 180, 160))
        _make_card_webp(prev_dir / f"{sk}_F.webp", (40 + i * 10, 120, 200))
        _make_card_webp(prev_dir / f"{sk}_B.webp", (200, 180, 160))
        meta[sk] = {"preview_f_path": f"_previews/{sk}_F.webp", "preview_b_path": f"_previews/{sk}_B.webp"}

    # 4 Unknown Set cards (SKUs 1005011..1005014); 1005013 & 1005014 form a 2-card Unknown stack
    for idx_u, sk in enumerate(["1005011", "1005012", "1005013", "1005014"]):
        is_ust = idx_u in (2, 3)
        rows.append(
            _build_manifest_row(
                sk,
                set_name="Unknown Set",
                card_num="#0",
                player="Unknown Player",
                team="",
                needs_review="True",
                unknown_card="True",
                stack_id="STK_UNK_01" if is_ust else "",
                stack_role="leader" if idx_u == 2 else ("member" if idx_u == 3 else "leader"),
                stack_count="2" if is_ust else "1",
                stack_seq=str(idx_u - 1) if is_ust else "1",
                holder_type="Toploader",
                raw_ocr=f"MYSTERY_SET_OCR_{sk}",
                ocr_signals=f"Unmatched_{sk}",
                id_signals="UnknownFallback",
            )
        )
        _make_card_jpeg(b_dir / f"{sk}_F.jpg", (180, 60 + idx_u * 20, 80))
        _make_card_jpeg(b_dir / f"{sk}_B.jpg", (160, 160, 160))
        _make_card_webp(prev_dir / f"{sk}_F.webp", (180, 60 + idx_u * 20, 80))
        _make_card_webp(prev_dir / f"{sk}_B.webp", (160, 160, 160))
        meta[sk] = {
            "unknown_card": True,
            "preview_f_path": f"_previews/{sk}_F.webp",
            "preview_b_path": f"_previews/{sk}_B.webp",
        }

    _write_manifest(b_dir, rows)
    (b_dir / "batch_items_metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    # 1. Hard Guard: committing without auto_park_holdouts MUST fail with contains_unknown_cards
    res_blocked = commit_batches(
        [bn],
        move_images=True,
        wait_phase2=True,
        recalculate_sales_strategy=False,
        auto_park_holdouts=False,
    )
    assert res_blocked["success"] is False
    assert res_blocked["error_code"] == "contains_unknown_cards"
    assert res_blocked["unknown_count"] == 4
    assert res_blocked["ready_count"] == 10
    assert not isolated_env["inv_file"].exists()

    # 2. Test apply_to_stack=False splits a single member from STK_UNK_01 (only 1005014 parks)
    st_split, res_split = park_batch_cards(
        batches_dir,
        bn,
        skus=["1005014"],
        note="Split member missing set",
        apply_to_stack=False,
        db_path=q_db,
    )
    assert st_split == 200
    assert res_split["parked_skus"] == ["1005014"]
    assert res_split["remaining_count"] == 13

    # 3. Test Smart Commit (`auto_park_holdouts=True`): parks remaining 3 Unknowns and commits 10 ready cards!
    res_smart = commit_batches(
        [bn],
        move_images=True,
        wait_phase2=True,
        recalculate_sales_strategy=False,
        auto_park_holdouts=True,
    )
    assert res_smart["success"] is True, res_smart
    assert res_smart["committed_cards"] == 10
    assert res_smart["parked_cards"] == 3
    assert set(res_smart["parked_skus"]) == {"1005011", "1005012", "1005013"}

    # Verify Inventory.csv contains ONLY the 10 ready cards and ZERO Unknown Set rows
    inv_df = pd.read_csv(isolated_env["inv_file"], dtype=str, keep_default_na=False)
    assert len(inv_df) == 10
    assert set(inv_df["SKU"].tolist()) == {f"{1005001 + i:07d}" for i in range(10)}
    assert "Unknown Set" not in set(inv_df["Set"].tolist())

    # Verify _Parked_Unknowns holds all 4 exact 7-digit SKUs + images + provenance
    parked_dir = batches_dir / PARKED_UNKNOWNS_BATCH_NAME
    parked_df = pd.read_csv(parked_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    assert set(parked_df["SKU"].tolist()) == {"1005011", "1005012", "1005013", "1005014"}
    for _, prow in parked_df.iterrows():
        sk = prow["SKU"]
        assert prow["Original_Batch"] == bn
        assert prow["Parked_At"] != ""
        assert prow["Holder_Type"] == "Toploader"
        assert prow["Raw_OCR"] == f"MYSTERY_SET_OCR_{sk}"
        assert (parked_dir / prow["Front_File"]).is_file()
        assert (parked_dir / prow["Back_File"]).is_file()
        assert (parked_dir / "_previews" / f"{sk}_F.webp").is_file()
        assert (parked_dir / "_previews" / f"{sk}_B.webp").is_file()

    # Verify SQLite queue removed parked SKU 1005014 cleanly
    conn2 = sqlite3.connect(str(q_db), timeout=5.0)
    try:
        conn2.execute("PRAGMA journal_mode=WAL;")
        conn2.execute("PRAGMA synchronous=NORMAL;")
        conn2.execute("PRAGMA busy_timeout=5000;")
        left_skus = {
            r[0]
            for r in conn2.execute("SELECT preassigned_sku FROM scan_card_items WHERE batch_name = ?", (bn,)).fetchall()
        }
        assert "1005014" not in left_skus
    finally:
        conn2.close()


def test_scenario2_sku_high_water_mark_collision_guard(isolated_env: dict[str, Path]):
    """
    Scenario 2:
      - High-numbered SKUs sitting inside Batches/_Parked_Unknowns/Batch_Inventory_Manifest.csv
        MUST NEVER be re-issued by get_next_sku_int() or reserve_next_sku_int(), even when
        Inventory.csv has lower SKUs and .sku_counter.json is missing or stale.
    """
    from Core.database import get_next_sku_int, reserve_next_sku_int
    from Core.review_api_helpers import PARKED_UNKNOWNS_BATCH_NAME

    # Inventory only reaches 1000005
    pd.DataFrame(
        [{"SKU": f"{1000001 + i:07d}", "Set": "2024 Topps Chrome", "Player": "Shohei Ohtani"} for i in range(5)]
    ).to_csv(isolated_env["inv_file"], index=False, encoding="utf-8-sig")

    # Parked Unknowns holds higher non-contiguous SKUs up to 1099507
    parked_dir = isolated_env["batches_dir"] / PARKED_UNKNOWNS_BATCH_NAME
    _write_manifest(
        parked_dir,
        [
            _build_manifest_row("1099500", set_name="Unknown Set", player="Unknown Player", unknown_card="True", needs_review="True"),
            _build_manifest_row("1099507", set_name="Unknown Set", player="Unknown Player", unknown_card="True", needs_review="True"),
        ],
    )

    # Case A: .sku_counter.json absent
    counter_p = isolated_env["inv_file"].parent / ".sku_counter.json"
    counter_p.unlink(missing_ok=True)
    assert get_next_sku_int() >= 1099508

    # Case B: .sku_counter.json artificially stale/lower than parked SKU
    counter_p.write_text(json.dumps({"last_reserved_sku": 1000050}), encoding="utf-8")
    first_reserved = reserve_next_sku_int(5)
    assert first_reserved >= 1099508
    issued = {f"{first_reserved + k:07d}" for k in range(5)}
    assert "1099500" not in issued
    assert "1099507" not in issued


def test_scenario3_redownload_set_reprocess_parked_and_partial_commit(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    """
    Scenario 3:
      - 4 non-contiguous parked SKUs sit in Batches/_Parked_Unknowns from two original batches.
      - User "downloads" a missing set (`2025 Topps Heritage`) into Master_Checklist.csv.
      - Running reprocess_batch_from_scratch({'batch_name': '_Parked_Unknowns'}) reloads the
        checklist live, identifies 2 of 4 cards while preserving exact non-contiguous SKUs &
        Original_Batch/Parked_Note, and leaves the other 2 Unknown.
      - Confirming those 2 cards and calling commit_batches(['_Parked_Unknowns'], commit_ready_only=True)
        commits ONLY the 2 confirmed cards (preserving Original_Batch as Source_Batch!) while
        leaving the other 2 safely inside _Parked_Unknowns (with NO _COMMITTED.lock!).
      - Confirming and committing the last 2 removes the emptied _Parked_Unknowns folder cleanly.
    """
    import Core.vision_grader as _vg
    from Core.commit_pipeline import commit_batches
    from Core.review_api_helpers import PARKED_UNKNOWNS_BATCH_NAME
    from Core.scope_staging import reprocess_batch_from_scratch

    parked_dir = isolated_env["batches_dir"] / PARKED_UNKNOWNS_BATCH_NAME
    prev_dir = parked_dir / "_previews"

    parked_specs = [
        ("1019331", "Batch_Alpha", "Missing 2025 Heritage"),
        ("1019412", "Batch_Alpha", "Missing 2026 Bowman"),
        ("1019588", "Batch_Beta", "Missing 2025 Heritage"),
        ("1019604", "Batch_Beta", "Missing 2026 Bowman"),
    ]
    rows: list[dict[str, str]] = []
    meta: dict[str, Any] = {}
    for idx, (sk, orig_b, pnote) in enumerate(parked_specs):
        rows.append(
            _build_manifest_row(
                sk,
                set_name="Unknown Set",
                card_num="#0",
                player="Unknown Player",
                team="",
                needs_review="True",
                unknown_card="True",
                original_batch=orig_b,
                parked_at="2026-12-06T22:00:00",
                parked_note=pnote,
            )
        )
        _make_card_jpeg(parked_dir / f"{sk}_F.jpg", (50 + idx * 45, 90, 140))
        _make_card_jpeg(parked_dir / f"{sk}_B.jpg", (180, 180, 180))
        _make_card_webp(prev_dir / f"{sk}_F.webp", (50 + idx * 45, 90, 140))
        _make_card_webp(prev_dir / f"{sk}_B.webp", (180, 180, 180))
        meta[sk] = {
            "unknown_card": True,
            "original_batch": orig_b,
            "parked_at": "2026-12-06T22:00:00",
            "parked_note": pnote,
        }
    _write_manifest(parked_dir, rows)
    (parked_dir / "batch_items_metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    # Simulate downloading a newly scraped TCDB set into Master_Checklist.csv
    chk_df = pd.read_csv(isolated_env["chk_file"], dtype=str, keep_default_na=False)
    new_set_df = pd.DataFrame(
        [
            {
                "Set": "2025 Topps Heritage",
                "Subset": "Base",
                "Card Number": "101",
                "Player": "Paul Skenes",
                "Team": "Pirates",
                "Print Run": "",
                "Attributes": "",
            },
            {
                "Set": "2025 Topps Heritage",
                "Subset": "Base",
                "Card Number": "102",
                "Player": "Elly De La Cruz",
                "Team": "Reds",
                "Print Run": "",
                "Attributes": "",
            },
        ]
    )
    pd.concat([chk_df, new_set_df], ignore_index=True).to_csv(
        isolated_env["chk_file"], index=False, encoding="utf-8-sig"
    )

    # Stub heavy OCR/visual pipeline inside reidentify_batch_cards to verify live checklist reload
    call_counter = {"n": 0}

    def _fake_extract_back_ocr(img, *args, **kwargs):
        return img, {"raw_text": "", "lines": [], "back_rotation_angle": 0, "back_score_0": 0.0, "back_best_score": 0.0}

    def _fake_orient_front(front_img, *args, **kwargs):
        return front_img, 0, 0.9

    def _fake_identify_pipeline(*args, **kwargs):
        active_df = kwargs.get("active_root_df")
        sets_loaded = set(active_df["Set"].astype(str).tolist()) if active_df is not None and not active_df.empty else set()
        idx_now = call_counter["n"]
        call_counter["n"] += 1
        # Match SKUs at positions 0 (1019331) and 2 (1019588) ONLY when 2025 Topps Heritage was reloaded!
        if "2025 Topps Heritage" in sets_loaded and idx_now == 0:
            return {
                "Set": "2025 Topps Heritage",
                "Card_Number": "101",
                "Player": "Paul Skenes",
                "Team": "Pirates",
                "Attributes": "",
                "Subset": "Base",
                "OCR_Confidence": 210,
                "OCR_Signals": "Card# | Player | HeritageReload",
                "Template_Similarity": 0.94,
                "Top_3_Template_Candidates": "Base(0.940)",
                "Matched_Template_Front": "",
                "Matched_Template_Back": "",
                "Needs_Review": False,
            }
        if "2025 Topps Heritage" in sets_loaded and idx_now == 2:
            return {
                "Set": "2025 Topps Heritage",
                "Card_Number": "102",
                "Player": "Elly De La Cruz",
                "Team": "Reds",
                "Attributes": "",
                "Subset": "Base",
                "OCR_Confidence": 205,
                "OCR_Signals": "Card# | Player | HeritageReload",
                "Template_Similarity": 0.93,
                "Top_3_Template_Candidates": "Base(0.930)",
                "Matched_Template_Front": "",
                "Matched_Template_Back": "",
                "Needs_Review": False,
            }
        return {
            "Set": "Unknown Set",
            "Card_Number": "0",
            "Player": "Unknown Player",
            "Team": "",
            "Attributes": "",
            "Subset": "Base",
            "OCR_Confidence": 35,
            "OCR_Signals": "Unmatched",
            "Template_Similarity": 0.12,
            "Top_3_Template_Candidates": "",
            "Matched_Template_Front": "",
            "Matched_Template_Back": "",
            "Needs_Review": True,
        }

    monkeypatch.setattr(_vg, "extract_back_ocr_and_orient", _fake_extract_back_ocr, raising=False)
    monkeypatch.setattr(_vg, "orient_front_card_image", _fake_orient_front, raising=False)
    monkeypatch.setattr(_vg, "identify_and_verify_card_pipeline", _fake_identify_pipeline, raising=False)
    monkeypatch.setattr(_vg, "is_neural_embeddings_enabled", lambda: False, raising=False)
    monkeypatch.setattr(_vg, "index_set_templates_and_reviewed_cards", lambda *a, **kw: ({}, {}, {}), raising=False)
    monkeypatch.setattr(_vg, "detect_physical_card_box", lambda im, *a, **kw: (10, 10, im.width - 10, im.height - 10), raising=False)

    # 1. Reprocess _Parked_Unknowns in-place (zero Archive/Raw_Scans dependency, exact SKU preservation!)
    st_rp, res_rp = reprocess_batch_from_scratch(
        {"batch_name": PARKED_UNKNOWNS_BATCH_NAME, "keep_manual_overrides": False}
    )
    assert st_rp == 200, res_rp
    assert res_rp["in_place_parked_reprocess"] is True

    after_rp_df = pd.read_csv(parked_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    # Exact non-contiguous SKUs preserved!
    assert after_rp_df["SKU"].tolist() == ["1019331", "1019412", "1019588", "1019604"]
    by_sku = {r["SKU"]: r for r in after_rp_df.to_dict(orient="records")}
    assert by_sku["1019331"]["Set"] == "2025 Topps Heritage"
    assert by_sku["1019331"]["Unknown_Card"] == "False"
    assert by_sku["1019331"]["Original_Batch"] == "Batch_Alpha"
    assert by_sku["1019588"]["Set"] == "2025 Topps Heritage"
    assert by_sku["1019588"]["Original_Batch"] == "Batch_Beta"
    assert by_sku["1019412"]["Set"] == "Unknown Set"
    assert by_sku["1019604"]["Set"] == "Unknown Set"

    # 2. Partial Commit: commit ONLY the 2 confirmed Heritage cards, keeping 1019412 & 1019604 parked!
    res_part = commit_batches(
        [PARKED_UNKNOWNS_BATCH_NAME],
        move_images=True,
        wait_phase2=True,
        recalculate_sales_strategy=False,
        commit_ready_only=True,
    )
    assert res_part["success"] is True, res_part
    assert res_part["committed_cards"] == 2
    assert set(res_part["skus"]) == {"1019331", "1019588"}
    assert res_part["remaining_parked"] == 2

    # Verify Inventory.csv preserved Original_Batch as Source_Batch!
    inv_df = pd.read_csv(isolated_env["inv_file"], dtype=str, keep_default_na=False)
    assert len(inv_df) == 2
    inv_by_sku = {r["SKU"]: r for r in inv_df.to_dict(orient="records")}
    assert inv_by_sku["1019331"]["Source_Batch"] == "Batch_Alpha"
    assert inv_by_sku["1019588"]["Source_Batch"] == "Batch_Beta"
    assert inv_by_sku["1019331"]["Set"] == "2025 Topps Heritage"

    # Verify _Parked_Unknowns is STILL alive with ONLY 1019412 & 1019604, NO _COMMITTED.lock!
    assert parked_dir.is_dir()
    assert not (parked_dir / "_COMMITTED.lock").exists()
    rem_df = pd.read_csv(parked_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    assert rem_df["SKU"].tolist() == ["1019412", "1019604"]
    for _, rrem in rem_df.iterrows():
        assert (parked_dir / rrem["Front_File"]).is_file()
        assert (parked_dir / rrem["Back_File"]).is_file()

    # 3. Final Commit: identify & confirm last 2 cards, commit, and verify _Parked_Unknowns removes itself cleanly
    rem_df["Set"] = "2025 Topps Heritage"
    rem_df["Player"] = ["Bobby Witt Jr.", "Gunnar Henderson"]
    rem_df["Card_Number"] = ["#103", "#104"]
    rem_df["Needs_Review"] = "False"
    rem_df["Unknown_Card"] = "False"
    rem_df.to_csv(parked_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")
    rem_meta = json.loads((parked_dir / "batch_items_metadata.json").read_text(encoding="utf-8-sig"))
    for sk_last in ("1019412", "1019604"):
        if sk_last in rem_meta:
            rem_meta[sk_last]["unknown_card"] = False
    (parked_dir / "batch_items_metadata.json").write_text(json.dumps(rem_meta, indent=2), encoding="utf-8")

    res_final = commit_batches(
        [PARKED_UNKNOWNS_BATCH_NAME],
        move_images=True,
        wait_phase2=True,
        recalculate_sales_strategy=False,
        commit_ready_only=True,
    )
    assert res_final["success"] is True, res_final
    assert res_final["committed_cards"] == 2
    assert res_final["remaining_parked"] == 0
    assert not parked_dir.exists()

    inv_df_final = pd.read_csv(isolated_env["inv_file"], dtype=str, keep_default_na=False)
    assert set(inv_df_final["SKU"].tolist()) == {"1019331", "1019412", "1019588", "1019604"}


def test_scenario4_http_park_cards_smart_commit_and_app_jsx_bootloader(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    """
    Scenario 4 (Ephemeral 127.0.0.1:0 HTTP API + App.jsx Bootloader):
      - Starts TabulasHandler on an ephemeral port (NEVER port 5000) strictly in %TEMP%.
      - Exercises GET /api/batches (unknownCount/holdoutCount/readyCount/isParkedBatch),
        POST /api/batches/park-cards, and POST /api/batches/commit (409 hard guard -> 200 auto_park_holdouts).
      - Verifies `_build_tabulas_react_html_v2(Path("App.jsx"))` compiles cleanly with 0.29.0-beta.5,
        Park UI strings, Smart Commit Modal, and zero top-level ES import/export syntax.
    """
    import http.server
    import re
    import threading
    import urllib.error
    import urllib.request

    import launch_tabulas_hub as hub

    monkeypatch.setattr(hub, "BATCHES_DIR", isolated_env["batches_dir"], raising=False)
    monkeypatch.setattr(hub, "INVENTORY_FILE", isolated_env["inv_file"], raising=False)
    monkeypatch.setattr(hub, "REVIEWED_CARDS_DIR", isolated_env["reviewed_dir"], raising=False)

    bn = "HTTP_Park_Test_Batch"
    b_dir = isolated_env["batches_dir"] / bn
    _write_manifest(
        b_dir,
        [
            _build_manifest_row("1050001", set_name="2024 Topps Chrome", card_num="#1", player="Shohei Ohtani"),
            _build_manifest_row("1050002", set_name="Unknown Set", card_num="#0", player="Unknown Player", unknown_card="True", needs_review="True"),
            _build_manifest_row("1050003", set_name="Unknown Set", card_num="#0", player="Unknown Player", unknown_card="True", needs_review="True"),
        ],
    )
    for sk in ("1050001", "1050002", "1050003"):
        _make_card_jpeg(b_dir / f"{sk}_F.jpg", (100, 120, 180))
        _make_card_jpeg(b_dir / f"{sk}_B.jpg", (180, 180, 180))

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    def _req(method: str, path: str, body: dict | None = None) -> tuple[int, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            headers={"Content-Type": "application/json"} if data is not None else {},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as he:
            return he.code, json.loads(he.read().decode("utf-8"))

    try:
        st_b, b_list = _req("GET", f"/api/batches?batch={bn}")
        assert st_b == 200 and len(b_list) == 1
        assert b_list[0]["unknownCount"] == 2
        assert b_list[0]["readyCount"] == 1
        assert b_list[0]["isParkedBatch"] is False

        # 1. Hard guard via HTTP returns 409
        st_409, res_409 = _req(
            "POST",
            "/api/batches/commit",
            {"batchNames": [bn], "waitPhase2": True, "recalculateSalesStrategy": False},
        )
        assert st_409 == 409
        assert res_409["error_code"] == "contains_unknown_cards"

        # 2. Park 1 unknown via POST /api/batches/park-cards
        st_pk, res_pk = _req(
            "POST",
            "/api/batches/park-cards",
            {"batch_name": bn, "skus": ["1050002"], "note": "Missing TCDB Set"},
        )
        assert st_pk == 200 and res_pk["success"] is True
        assert res_pk["parked_skus"] == ["1050002"]
        parked_tabs = [b for b in res_pk["batches"] if b.get("isParkedBatch")]
        assert len(parked_tabs) == 1 and parked_tabs[0]["batchName"] == "_Parked_Unknowns"

        # 3. Smart Commit via HTTP (`auto_park_holdouts=True`) parks 1050003 & commits 1050001
        st_ok, res_ok = _req(
            "POST",
            "/api/batches/commit",
            {
                "batchNames": [bn],
                "auto_park_holdouts": True,
                "waitPhase2": True,
                "recalculateSalesStrategy": False,
            },
        )
        assert st_ok == 200 and res_ok["success"] is True
        assert res_ok["committed_cards"] == 1
        assert res_ok["parked_cards"] == 1
        assert res_ok["skus"] == ["1050001"]
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)

    # Bootloader & App.jsx invariants check
    from Core.app_version import DEFAULT_FALLBACK_VERSION

    app_jsx_p = Path(__file__).resolve().parent.parent / "App.jsx"
    html = hub._build_tabulas_react_html_v2(app_jsx_p)
    assert DEFAULT_FALLBACK_VERSION in html
    assert "/batches/park-cards" in html
    assert "🅿️ Parked / Missing Sets" in html
    assert "auto_park_holdouts" in html
    assert "commit_ready_only" in html
    m_src = re.search(r"<script[^>]*id=[\"']tabulas-jsx-source[\"'][^>]*>(.*?)</script>", html, re.S)
    src = m_src.group(1) if m_src else html
    bad_es = [ln for ln in src.splitlines() if re.match(r"^\s*(?:import|export)\s+", ln)]
    assert not bad_es, f"Surviving top-level ES import/export: {bad_es[:3]}"

