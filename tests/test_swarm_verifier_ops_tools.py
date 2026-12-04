from __future__ import annotations

"""
Independent Swarm Verifier Test Suite (`@verifier`) for:
  1. `Core/inventory_auditor.py` + `/api/dev/inventory-audit` & `/api/dev/inventory-audit/repair`
  2. `Core/sku_editor.py` + `/api/inventory/edit-sku/preview` & `/api/inventory/edit-sku`
  3. `tools/dedupe_stadium_club_batch.py` (`--dry-run` & `--apply` on exact 209 -> 143 Stadium Club split)
  4. `launch_tabulas_hub.py` (`_UNDO_MEMORY_ROUTE_PREFIXES` & `_build_tabulas_react_html_v2`)
  5. `App.jsx` static wiring & Test Chime consolidation into `dev_tools`

STRICT SANDBOX ISOLATION:
  All filesystem reads/writes are 100% confined to pytest `tmp_path` (`%TEMP%`).
"""

import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
from PIL import Image

import Core.config as cfg
import Core.database as db
from Core.color_calibration import LocalScannerPrototypeBank


REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_card_img(
    path: Path,
    color: tuple[int, int, int] = (40, 130, 220),
    size: tuple[int, int] = (80, 112),
) -> Path:
    """Writes a deterministic solid-RGB image file to `path` inside `tmp_path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fmt = "PNG" if path.suffix.lower() == ".png" else "JPEG"
    img = Image.new("RGB", size, color=color)
    if fmt == "JPEG":
        # Subsampling=0 + high quality keeps RGB channel dominance deterministic
        img.save(path, format=fmt, quality=98, subsampling=0)
    else:
        img.save(path, format=fmt)
    return path


def _dominant_rgb(path: Path) -> tuple[int, int, int]:
    """Reads back mean RGB tuple so tests can prove zero pixel clobbering on SKU swaps."""
    with Image.open(path) as im:
        arr = np.asarray(im.convert("RGB"), dtype=np.float32)
    means = arr.mean(axis=(0, 1))
    return int(round(means[0])), int(round(means[1])), int(round(means[2]))


def _inv_row(
    sku: str,
    *,
    set_name: str = "2025 Topps Stadium Club",
    subset: str = "Base",
    card_number: str = "1",
    player: str = "Shohei Ohtani",
    source_batch: str = "Penny_Sleeves_-_12022026_-_142231",
    front_file: str = "",
    back_file: str = "",
    corners_file: str = "",
    centering_lr: str = "50/50",
    centering_tb: str = "50/50",
    est_psa: str = "9",
    ocr_confidence: str = "195",
    template_similarity: str = "0.9125",
    raw_price: str = "4.50",
    rec_sale_price: str = "5.25",
    print_label: str = "Yes",
    copy_number: str = "1",
    status: str = "In Stock",
    hold_tag: str = "For Sale",
) -> dict[str, str]:
    row = {col: "" for col in db.EFFECTIVE_INVENTORY_COLUMNS}
    row.update(
        {
            "SKU": str(sku),
            "Status": status,
            "Hold_Tag": hold_tag,
            "Set": set_name,
            "Subset": subset,
            "Card Number": str(card_number),
            "Player": player,
            "Team": "Los Angeles Dodgers",
            "Copy_Number": str(copy_number),
            "Centering_LR": centering_lr,
            "Centering_TB": centering_tb,
            "Est_Grade": est_psa,
            "Est_PSA": est_psa,
            "Est_BGS": "9.0",
            "Raw_Price": raw_price,
            "Rec_Sale_Price": rec_sale_price,
            "Front_File": front_file,
            "Back_File": back_file,
            "Corners_File": corners_file,
            "OCR_Confidence": ocr_confidence,
            "Template_Similarity": template_similarity,
            "Needs_Review": "False",
            "Print Label": print_label,
            "Label_Printed": "True" if print_label == "No" else "False",
            "Date_Added": "2026-12-02 14:22:31",
            "Source_Batch": source_batch,
        }
    )
    return row


def _write_inventory_csv(inv_file: Path, rows: list[dict[str, Any]]) -> Path:
    inv_file.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame(rows, columns=db.EFFECTIVE_INVENTORY_COLUMNS).fillna("")
    df.to_csv(inv_file, index=False, encoding="utf-8-sig")
    return inv_file


def _create_canonical_card_images(
    reviewed_dir: Path,
    row: dict[str, str],
    *,
    sides: tuple[str, ...] = ("F", "B", "C"),
    color: tuple[int, int, int] = (40, 130, 220),
    ext: str = ".jpg",
) -> dict[str, Path]:
    """Creates canonical `_My_Collection/<SanitizedSet>/[Set]_[Subset]_[#Card]_[Player]_[SKU]_{F|B|C}` files."""
    norm_set = db.normalize_set_name(row["Set"])
    set_dir = reviewed_dir / cfg.sanitize_filename_part(norm_set)
    f_name, b_name, c_name = cfg.build_card_image_filenames(
        norm_set,
        row["Subset"],
        row["Card Number"],
        row["Player"],
        row["SKU"],
        ext=ext,
    )
    created: dict[str, Path] = {}
    if "F" in sides:
        row["Front_File"] = f_name
        created["F"] = _make_card_img(set_dir / f_name, color=color)
    if "B" in sides:
        row["Back_File"] = b_name
        created["B"] = _make_card_img(set_dir / b_name, color=color)
    if "C" in sides:
        row["Corners_File"] = c_name
        created["C"] = _make_card_img(set_dir / c_name, color=color)
    return created


@pytest.fixture
def isolated_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Redirects all 3-drive Tabulas paths strictly into `tmp_path` (`%TEMP%`)."""
    base_dir = tmp_path / "HubBase"
    set_lib = tmp_path / "SetLibrary"
    archive_dir = tmp_path / "Archive"

    data_dir = base_dir / "Data"
    inv_dir = data_dir / "Inventory_Management"
    chk_dir = data_dir / "Checklists_and_Resources"
    cache_dir = base_dir / "Cache"
    cache_sys = cache_dir / "System"
    prototypes_dir = cache_dir / "Scanner_Prototypes"
    logs_root = base_dir / "Logs"
    daily_logs = logs_root / "Logs"
    labels_dir = inv_dir / "Labels"

    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"
    input_dir = set_lib / "Unprocessed_Cards" / "Incoming_Scans"
    fallback_scan_dir = set_lib / "Unprocessed_Cards" / "Raw_Scans"
    reviewed_dir = set_lib / "_My_Collection"
    ref_dir = set_lib / "Reference_Library"

    arc_scans = archive_dir / "Raw_Scans"
    arc_batches = archive_dir / "Committed_Batches"

    for d in (
        base_dir,
        data_dir,
        inv_dir,
        chk_dir,
        cache_dir,
        cache_sys,
        prototypes_dir,
        logs_root,
        daily_logs,
        labels_dir,
        batches_dir,
        input_dir,
        fallback_scan_dir,
        reviewed_dir,
        ref_dir,
        archive_dir,
        arc_scans,
        arc_batches,
    ):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))

    inv_file = inv_dir / "Inventory.csv"
    chk_file = chk_dir / "Master_Checklist.csv"
    journal_file = inv_dir / "commit_history.json"

    attrs = {
        "BASE_DIR": base_dir,
        "DATA_DIR": data_dir,
        "CACHE_DIR": cache_dir,
        "CACHE_SYSTEM_DIR": cache_sys,
        "LOGS_ROOT_DIR": logs_root,
        "DAILY_LOGS_ROOT": daily_logs,
        "LOGS_DIR": cache_sys,
        "INVENTORY_DIR": inv_dir,
        "INVENTORY_FILE": inv_file,
        "SKU_COUNTER_FILE": inv_dir / ".sku_counter.json",
        "LABELS_OUTPUT_DIR": labels_dir,
        "CHECKLIST_DIR": chk_dir,
        "CHECKLIST_PATH": chk_file,
        "SET_CHECKLISTS_DIR": chk_dir / "Set_Checklists",
        "SET_LIBRARY_ROOT": set_lib,
        "BATCHES_DIR": batches_dir,
        "INPUT_PATH": input_dir,
        "FALLBACK_SCAN_PATH": fallback_scan_dir,
        "REVIEWED_CARDS_DIR": reviewed_dir,
        "REFERENCE_TEMPLATES_DIR": ref_dir,
        "ARCHIVE_DIR": archive_dir,
        "ARCHIVE_SCAN_PATH": arc_scans,
        "PROCESSED_ARCHIVE_DIR": arc_batches,
    }
    for mod in (cfg, db):
        for k, v in attrs.items():
            if hasattr(mod, k):
                monkeypatch.setattr(mod, k, v)

    monkeypatch.setattr(db, "ACTIVE_JOB_STATE_FILE", cache_sys / "job_state_ingest_inventory.json")
    monkeypatch.setattr(db, "ACTIVE_JOB_LOG_FILE", cache_sys / "job_log_ingest_inventory.log")
    monkeypatch.setattr(db, "LEGACY_JOB_LOG_FILE", cache_sys / "active_job_terminal.log")
    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)
    monkeypatch.setattr(db, "ensure_directories", lambda: None)
    monkeypatch.setattr(
        "Core.sales_engine.recalculate_sales_strategy_from_cache",
        lambda **_kw: {"success": True, "summary": {}},
    )
    monkeypatch.setattr("Core.vision_grader.invalidate_all_visual_caches", lambda **_kw: {})

    return {
        "base_dir": base_dir,
        "set_lib": set_lib,
        "archive_dir": archive_dir,
        "inv_dir": inv_dir,
        "inv_file": inv_file,
        "journal_file": journal_file,
        "cache_dir": cache_dir,
        "prototypes_dir": prototypes_dir,
        "reviewed_dir": reviewed_dir,
    }


# ==============================================================================
# 1. INTEGRITY AUDITOR — ALL 5 CATEGORIES
# ==============================================================================
def test_auditor_missing_images_and_non_critical_corners(isolated_hub: dict[str, Path]) -> None:
    from Core.undo_memory_routes import handle_undo_memory_http_request

    reviewed_dir = isolated_hub["reviewed_dir"]
    inv_file = isolated_hub["inv_file"]

    # Card 1: Full F/B/C valid card -> zero issues
    r_ok = _inv_row("1000101", card_number="10", player="Mookie Betts")
    _create_canonical_card_images(reviewed_dir, r_ok, sides=("F", "B", "C"))

    # Card 2: Stage-1 Fast ID card (F & B exist, Corners_File empty / missing) -> non-critical ONLY
    r_fast_id = _inv_row("1000102", card_number="11", player="Freddie Freeman")
    _create_canonical_card_images(reviewed_dir, r_fast_id, sides=("F", "B"))
    r_fast_id["Corners_File"] = ""

    # Card 3: Missing Back_File on disk -> critical missing_images
    r_missing_b = _inv_row("1000103", card_number="12", player="Yoshinobu Yamamoto")
    _create_canonical_card_images(reviewed_dir, r_missing_b, sides=("F",))
    r_missing_b["Back_File"] = "[2025_Topps_Stadium_Club]_[Base]_[#12]_[Yoshinobu_Yamamoto]_[1000103]_B.jpg"

    # Card 4: CSV Front_File points to ANOTHER SKU's image (`_[1000101]_F.jpg`) -> MUST still flag critical missing!
    r_spoofed = _inv_row(
        "1000104",
        card_number="10",
        player="Mookie Betts",
        front_file=r_ok["Front_File"],
        back_file=r_ok["Back_File"],
    )

    _write_inventory_csv(inv_file, [r_ok, r_fast_id, r_missing_b, r_spoofed])

    res_pair = handle_undo_memory_http_request("GET", "/api/dev/inventory-audit")
    assert res_pair is not None
    status, data = res_pair
    assert status == 200
    assert data["ok"] is True and data["success"] is True

    crit_skus = {item["sku"] for item in data["missing_images"]}
    assert "1000103" in crit_skus
    assert "1000104" in crit_skus
    assert "1000101" not in crit_skus
    assert "1000102" not in crit_skus
    assert data["summary"]["missing_images_count"] == len(data["missing_images"])

    m_103 = next(x for x in data["missing_images"] if x["sku"] == "1000103")
    assert m_103["front_missing"] is False
    assert m_103["back_missing"] is True
    assert m_103["severity"] == "critical"

    non_crit_skus = {item["sku"] for item in data["missing_corners_non_critical"]}
    assert "1000102" in non_crit_skus
    assert "1000101" not in non_crit_skus
    c_102 = next(x for x in data["missing_corners_non_critical"] if x["sku"] == "1000102")
    assert c_102["severity"] == "non_critical"
    assert data["summary"]["missing_corners_only_count"] == len(data["missing_corners_non_critical"])


def test_auditor_filename_mismatches_and_zero_sanitization_false_positives(
    isolated_hub: dict[str, Path],
) -> None:
    from Core.undo_memory_routes import handle_undo_memory_http_request

    reviewed_dir = isolated_hub["reviewed_dir"]
    inv_file = isolated_hub["inv_file"]

    # Punctuation / accents / slashes that sanitize legitimately -> MUST produce ZERO false positives
    r_acuna = _inv_row(
        "1000201",
        set_name="2025 Topps Allen & Ginter",
        subset="Chrome /99",
        card_number="13",
        player="Ronald Acuña Jr.",
    )
    _create_canonical_card_images(reviewed_dir, r_acuna, sides=("F", "B", "C"))

    r_jt = _inv_row(
        "1000202",
        set_name="2025 Topps Stadium Club",
        subset="Red Foil",
        card_number="BC-10",
        player="J.T. Realmuto",
    )
    _create_canonical_card_images(reviewed_dir, r_jt, sides=("F", "B", "C"))

    # Intentional mismatch 1: Player, Card #, and Subset changed in CSV after file creation
    r_stale_tokens = _inv_row(
        "1000203",
        set_name="2025 Topps Stadium Club",
        subset="Base",
        card_number="55",
        player="Wrong Old Player",
    )
    _create_canonical_card_images(reviewed_dir, r_stale_tokens, sides=("F", "B"))
    # Now update CSV metadata without renaming files on disk
    r_stale_tokens["Player"] = "Bobby Witt Jr."
    r_stale_tokens["Card Number"] = "7"
    r_stale_tokens["Subset"] = "Black Foil"

    # Intentional mismatch 2: Set changed in CSV (wrong subfolder AND wrong [Set] token)
    r_wrong_set = _inv_row(
        "1000204",
        set_name="2024 Bowman Baseball",
        subset="Base",
        card_number="25",
        player="Paul Skenes",
    )
    _create_canonical_card_images(reviewed_dir, r_wrong_set, sides=("F", "B"))
    r_wrong_set["Set"] = "2025 Topps Stadium Club"

    _write_inventory_csv(inv_file, [r_acuna, r_jt, r_stale_tokens, r_wrong_set])

    status, data = handle_undo_memory_http_request("GET", "/api/dev/inventory-audit")
    assert status == 200
    mismatches = data["filename_mismatches"]
    mismatch_skus = {m["sku"] for m in mismatches}

    # Zero false positives on Acuña / Realmuto!
    assert "1000201" not in mismatch_skus
    assert "1000202" not in mismatch_skus

    # Both real mismatches caught!
    assert "1000203" in mismatch_skus
    assert "1000204" in mismatch_skus

    m_203_f = next(m for m in mismatches if m["sku"] == "1000203" and m["side"] == "F")
    fields_203 = {f.lower() for f in m_203_f["mismatched_fields"]}
    assert "player" in fields_203
    assert any("card" in f for f in fields_203)
    assert "subset" in fields_203

    m_204_f = next(m for m in mismatches if m["sku"] == "1000204" and m["side"] == "F")
    fields_204 = {f.lower() for f in m_204_f["mismatched_fields"]}
    assert any("set" in f or "folder" in f or "dir" in f for f in fields_204)


def test_auditor_orphan_images_and_orphan_prototypes(isolated_hub: dict[str, Path]) -> None:
    from Core.undo_memory_routes import handle_undo_memory_http_request

    reviewed_dir = isolated_hub["reviewed_dir"]
    prototypes_dir = isolated_hub["prototypes_dir"]
    journal_file = isolated_hub["journal_file"]
    inv_file = isolated_hub["inv_file"]

    r_valid = _inv_row("1000301", set_name="2025 Topps Stadium Club", subset="Red Foil", card_number="1", player="Shohei Ohtani")
    _create_canonical_card_images(reviewed_dir, r_valid, sides=("F", "B"))
    _write_inventory_csv(inv_file, [r_valid])

    # Orphan image in _My_Collection (SKU 1099999 not in Inventory.csv)
    orphan_set_dir = reviewed_dir / "2025_Topps_Stadium_Club"
    orphan_f = _make_card_img(
        orphan_set_dir / "[2025_Topps_Stadium_Club]_[Base]_[#99]_[Ghost_Card]_[1099999]_F.jpg"
    )
    # Quarantined image inside _Quarantine should be ignored
    _make_card_img(
        reviewed_dir / "_Quarantine_Old" / "[2025_Topps_Stadium_Club]_[Base]_[#88]_[Ignored]_[1088888]_F.jpg"
    )

    # Seed Scanner_Prototypes bank with 1 valid prototype + 2 orphan prototypes + 1 orphan image file
    bank = LocalScannerPrototypeBank(storage_dir=prototypes_dir)
    rng = np.random.default_rng(42)
    bank.add_prototype(
        "2025 Topps Stadium Club",
        "Red Foil",
        "fi-8170",
        rng.normal(size=(16,)).astype(np.float32),
    )
    bank.add_prototype(
        "2022 Deleted Set",
        "Gold Refractor",
        "fi-8170",
        rng.normal(size=(16,)).astype(np.float32),
    )
    bank.add_prototype(
        "2025 Topps Stadium Club",
        "Red Foil",
        "orphan-sku-source",
        rng.normal(size=(16,)).astype(np.float32),
    )
    _, meta_path = bank.save()

    # Inject explicit `skus` on entry 0 (valid) and entry 2 (orphan SKU even though Set/Subset exists!)
    meta_payload = json.loads(meta_path.read_text(encoding="utf-8"))
    meta_payload["prototypes"][0]["skus"] = ["1000301"]
    meta_payload["prototypes"][2]["skus"] = ["1077777"]
    meta_path.write_text(json.dumps(meta_payload, indent=2), encoding="utf-8")

    # Orphan image inside Scanner_Prototypes
    proto_orphan_img = _make_card_img(
        prototypes_dir / "[2025_Topps_Stadium_Club]_[Orange]_[#5]_[Orphan_Proto]_[1066666]_F.jpg"
    )

    # Commit journal entry whose SKUs are all absent from Inventory.csv
    journal_file.write_text(
        json.dumps(
            {
                "commits": [
                    {
                        "commit_id": "cmt_orphan_1",
                        "source_batch": "Old_Batch",
                        "skus": ["1055555"],
                        "scanner_prototypes": [
                            {"set_name": "2022 Deleted Set", "subset_name": "Gold Refractor", "scanner_source": "fi-8170"}
                        ],
                    }
                ]
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    status, data = handle_undo_memory_http_request("GET", "/api/dev/inventory-audit")
    assert status == 200

    orphan_skus = {item["sku"] for item in data["orphan_images"]}
    assert "1099999" in orphan_skus
    assert "1088888" not in orphan_skus
    assert "1000301" not in orphan_skus
    assert any(Path(item["path"]).name == orphan_f.name for item in data["orphan_images"])

    orphan_protos = data["orphan_prototypes"]
    assert data["summary"]["orphan_prototypes_count"] == len(orphan_protos)
    assert len(orphan_protos) >= 3
    # Valid entry 0 (2025 Topps Stadium Club / Red Foil / fi-8170 with SKU 1000301) must NOT be flagged!
    assert not any(
        p.get("set_name") == "2025 Topps Stadium Club"
        and p.get("subset_name") == "Red Foil"
        and p.get("scanner_source") == "fi-8170"
        for p in orphan_protos
    )
    assert any(p.get("set_name") == "2022 Deleted Set" for p in orphan_protos)
    assert any(p.get("scanner_source") == "orphan-sku-source" for p in orphan_protos)
    assert any(proto_orphan_img.name in str(p.get("file_path") or "") for p in orphan_protos)


def _build_stadium_club_209_fixture(isolated_hub: dict[str, Path]) -> tuple[list[str], list[str], set[str]]:
    """
    Builds the exact 209-row `Penny_Sleeves_-_12022026_-_142231` Stadium Club fixture:
      - 143 real rows (`1012450..1012591` + `1012668`) with real `_My_Collection` images on disk
        (including genuine 2-copy real cards that BOTH have real `_My_Collection` images!)
      - 66 imageless ghost rows (`1012669..1012734`) matching the first 66 real cards' signatures
        (with subtle float formatting variants like `0.912` vs `0.9120` and `9` vs `9.0`, plus
        `Print Label = "No"` on 10 ghost rows and 8 real rows to verify `"No"` preservation!).
    Returns `(real_skus_143, ghost_skus_66, expected_print_label_no_skus)`.
    """
    reviewed_dir = isolated_hub["reviewed_dir"]
    inv_file = isolated_hub["inv_file"]

    real_skus = [str(s) for s in range(1012450, 1012592)] + ["1012668"]
    ghost_skus = [str(s) for s in range(1012669, 1012735)]
    assert len(real_skus) == 143
    assert len(ghost_skus) == 66

    rows: list[dict[str, str]] = []
    expected_no_skus: set[str] = set()

    for i, r_sku in enumerate(real_skus):
        # Make real index 140 and 141 two genuine physical copies of the EXACT SAME card & signature,
        # BOTH owning real `_My_Collection` images on disk -> NEITHER may be flagged as a ghost!
        card_idx = 140 if i == 141 else i
        cnum = str(card_idx + 1)
        plr = f"Stadium Player {card_idx + 1}"
        p_lbl = "No" if (i < 8) else "Yes"
        if p_lbl == "No":
            expected_no_skus.add(r_sku)

        r = _inv_row(
            r_sku,
            set_name="2025 Topps Stadium Club",
            subset="Base",
            card_number=cnum,
            player=plr,
            source_batch="Penny_Sleeves_-_12022026_-_142231",
            centering_lr="51/49",
            centering_tb="50/50",
            est_psa="9",
            ocr_confidence="192",
            template_similarity="0.9120",
            print_label=p_lbl,
        )
        _create_canonical_card_images(reviewed_dir, r, sides=("F", "B"))
        rows.append(r)

    for j, g_sku in enumerate(ghost_skus):
        target_real_sku = real_skus[j]
        cnum = str(j + 1)
        plr = f"Stadium Player {j + 1}"
        # Give ghosts j in [10..19] Print Label="No" while their real row had "Yes"!
        g_lbl = "No" if (10 <= j < 20) else "Yes"
        if g_lbl == "No":
            expected_no_skus.add(target_real_sku)

        # Also exercise numeric string canonicalization ("9.0" vs "9", "0.912" vs "0.9120")
        g = _inv_row(
            g_sku,
            set_name="2025 Topps Stadium Club",
            subset="Base",
            card_number=cnum,
            player=plr,
            source_batch="Penny_Sleeves_-_12022026_-_142231",
            centering_lr="51/49",
            centering_tb="50/50",
            est_psa="9.0" if (j % 2 == 0) else "9",
            ocr_confidence="192.0" if (j % 3 == 0) else "192",
            template_similarity="0.912" if (j % 2 == 0) else "0.9120",
            front_file=f"[2025_Topps_Stadium_Club]_[Base]_[#{cnum}]_[{plr.replace(' ', '_')}]_[{g_sku}]_F.jpg",
            back_file=f"[2025_Topps_Stadium_Club]_[Base]_[#{cnum}]_[{plr.replace(' ', '_')}]_[{g_sku}]_B.jpg",
            print_label=g_lbl,
        )
        # Crucially: DO NOT create disk images for ghost rows `1012669..1012734`!
        rows.append(g)

    assert len(rows) == 209
    _write_inventory_csv(inv_file, rows)
    return real_skus, ghost_skus, expected_no_skus


def test_auditor_signature_duplicates_66_ghost_rows_vs_two_imaged_copies(
    isolated_hub: dict[str, Path],
) -> None:
    from Core.undo_memory_routes import handle_undo_memory_http_request

    real_skus, ghost_skus, expected_no_skus = _build_stadium_club_209_fixture(isolated_hub)

    status, data = handle_undo_memory_http_request("GET", "/api/dev/inventory-audit")
    assert status == 200
    sig_dupes = data["signature_duplicates"]
    assert data["summary"]["signature_duplicates_count"] == 66
    assert len(sig_dupes) == 66

    flagged_ghosts = {d["ghost_sku"] for d in sig_dupes}
    assert flagged_ghosts == set(ghost_skus)
    # Neither of the 2 genuine imaged copies (`real_skus[140]` & `real_skus[141]`) is flagged as ghost!
    assert real_skus[140] not in flagged_ghosts
    assert real_skus[141] not in flagged_ghosts

    # Check preserved_print_label on a ghost row that had Print Label="No" while real row had "Yes"
    sample_upgrade = next(d for d in sig_dupes if d["real_sku"] == real_skus[12])
    assert sample_upgrade["ghost_print_label"] == "No"
    assert sample_upgrade["real_print_label"] == "Yes"
    assert sample_upgrade["preserved_print_label"] == "No"


# ==============================================================================
# 2. SELECTIVE AUDIT REPAIRS (`POST /api/dev/inventory-audit/repair`)
# ==============================================================================
def test_audit_repairs_backup_rename_quarantine_dedupe_and_purge_prototypes(
    isolated_hub: dict[str, Path],
) -> None:
    from Core.undo_memory_routes import handle_undo_memory_http_request

    reviewed_dir = isolated_hub["reviewed_dir"]
    prototypes_dir = isolated_hub["prototypes_dir"]
    inv_file = isolated_hub["inv_file"]

    # 1. Mismatched filename card (Print Label = "No" must stay "No"!)
    r_mismatch = _inv_row(
        "1000501",
        set_name="2025 Topps Stadium Club",
        subset="Base",
        card_number="50",
        player="Stale Name",
        print_label="No",
    )
    old_files = _create_canonical_card_images(reviewed_dir, r_mismatch, sides=("F", "B", "C"))
    r_mismatch["Player"] = "Gunnar Henderson"
    r_mismatch["Subset"] = "Chrome Refractor"
    r_mismatch["Card Number"] = "22"

    # 2. Real card + Imageless Ghost duplicate where ONLY ghost has Print Label = "No"
    r_real = _inv_row(
        "1000502",
        set_name="2025 Topps Stadium Club",
        subset="Base",
        card_number="99",
        player="Aaron Judge",
        centering_lr="50/50",
        centering_tb="50/50",
        est_psa="10",
        ocr_confidence="198",
        template_similarity="0.9500",
        print_label="Yes",
    )
    real_files = _create_canonical_card_images(reviewed_dir, r_real, sides=("F", "B"))

    r_ghost = _inv_row(
        "1000503",
        set_name="2025 Topps Stadium Club",
        subset="Base",
        card_number="99",
        player="Aaron Judge",
        centering_lr="50/50",
        centering_tb="50/50",
        est_psa="10",
        ocr_confidence="198",
        template_similarity="0.9500",
        front_file="[2025_Topps_Stadium_Club]_[Base]_[#99]_[Aaron_Judge]_[1000503]_F.jpg",
        back_file="[2025_Topps_Stadium_Club]_[Base]_[#99]_[Aaron_Judge]_[1000503]_B.jpg",
        print_label="No",
    )

    # 3. Card with Print Label = "Yes" (must remain "Yes", not corrupted to "No")
    r_yes = _inv_row(
        "1000504",
        set_name="2025 Topps Stadium Club",
        subset="Base",
        card_number="77",
        player="Julio Rodriguez",
        print_label="Yes",
    )
    _create_canonical_card_images(reviewed_dir, r_yes, sides=("F", "B"))

    _write_inventory_csv(inv_file, [r_mismatch, r_real, r_ghost, r_yes])

    # 4. Orphan image in _My_Collection
    orphan_img = _make_card_img(
        reviewed_dir / "2025_Topps_Stadium_Club" / "[2025_Topps_Stadium_Club]_[Base]_[#404]_[Orphan]_[1099404]_F.jpg"
    )

    # 5. Valid + Orphan prototype in Scanner_Prototypes
    bank = LocalScannerPrototypeBank(storage_dir=prototypes_dir)
    rng = np.random.default_rng(7)
    bank.add_prototype("2025 Topps Stadium Club", "Base", "fi-8170", rng.normal(size=(16,)).astype(np.float32))
    bank.add_prototype("1999 Nonexistent Set", "Parallel", "fi-8170", rng.normal(size=(16,)).astype(np.float32))
    bank.save()

    # Dry-run first: zero mutations, zero .bak.csv
    st_dry, res_dry = handle_undo_memory_http_request(
        "POST",
        "/api/dev/inventory-audit/repair",
        payload={
            "actions": [
                "rename_mismatched_files",
                "quarantine_orphan_images",
                "remove_ghost_duplicates",
                "purge_orphan_prototypes",
            ],
            "dry_run": True,
        },
    )
    assert st_dry == 200 and res_dry["dry_run"] is True
    assert list(inv_file.parent.glob("Inventory.*.bak.csv")) == []
    assert orphan_img.is_file()

    # Execute actual repairs
    st_rep, res_rep = handle_undo_memory_http_request(
        "POST",
        "/api/dev/inventory-audit/repair",
        payload={
            "actions": [
                "rename_mismatched_files",
                "quarantine_orphan_images",
                "remove_ghost_duplicates",
                "purge_orphan_prototypes",
            ],
            "dry_run": False,
        },
    )
    assert st_rep == 200
    assert res_rep["ok"] is True and res_rep["success"] is True

    # Verify timestamped .bak.csv backup created before mutation
    bak_files = list(inv_file.parent.glob("Inventory.*.bak.csv"))
    assert len(bak_files) >= 1
    assert Path(res_rep["backup_path"]).is_file()
    bak_df = pd.read_csv(res_rep["backup_path"], dtype=str, keep_default_na=False)
    assert len(bak_df) == 4  # Original pre-mutation 4 rows

    # Verify `rename_mismatched_files` renamed F/B/C on disk and updated CSV
    exp_f, exp_b, exp_c = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club",
        "Chrome Refractor",
        "22",
        "Gunnar Henderson",
        "1000501",
    )
    set_folder = reviewed_dir / "2025_Topps_Stadium_Club"
    assert (set_folder / exp_f).is_file()
    assert (set_folder / exp_b).is_file()
    assert (set_folder / exp_c).is_file()
    assert not old_files["F"].exists()

    # Verify `quarantine_orphan_images` moved orphan without deleting real card files
    assert not orphan_img.exists()
    assert res_rep["quarantined_images_count"] == 1
    q_dir = Path(res_rep["quarantine_dir"])
    assert q_dir.is_dir()
    assert any(p.name == orphan_img.name for p in q_dir.rglob("*"))
    assert real_files["F"].is_file() and real_files["B"].is_file()

    # Verify `remove_ghost_duplicates` removed 1000503, kept 1000502, and preserved Print Label!
    after_df = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    by_sku = {r["SKU"]: r for r in after_df.to_dict(orient="records")}
    assert set(by_sku.keys()) == {"1000501", "1000502", "1000504"}
    assert by_sku["1000501"]["Front_File"] == exp_f
    assert by_sku["1000501"]["Print Label"] == "No"
    assert by_sku["1000502"]["Print Label"] == "No"  # Upgraded from ghost 1000503's "No"!
    assert by_sku["1000504"]["Print Label"] == "Yes"  # Kept "Yes"!

    # Verify `purge_orphan_prototypes` purged 1999 Nonexistent Set while keeping 2025 Topps Stadium Club
    assert res_rep["purged_prototypes_count"] >= 1
    reloaded_bank = LocalScannerPrototypeBank(storage_dir=prototypes_dir)
    assert len(reloaded_bank) == 1
    assert reloaded_bank._meta[0]["set_name"] == "2025 Topps Stadium Club"


# ==============================================================================
# 3. SAFE SKU EDITOR (`POST /api/inventory/edit-sku/preview` & `/api/inventory/edit-sku`)
# ==============================================================================
def test_sku_editor_single_reassign_updates_files_csv_journal_and_prototypes(
    isolated_hub: dict[str, Path],
) -> None:
    from Core.undo_memory_routes import handle_undo_memory_http_request

    reviewed_dir = isolated_hub["reviewed_dir"]
    prototypes_dir = isolated_hub["prototypes_dir"]
    journal_file = isolated_hub["journal_file"]
    inv_file = isolated_hub["inv_file"]

    # Two copies of the same card design so Copy_Number refresh is also verified
    r1 = _inv_row(
        "1000601",
        set_name="2025 Topps Stadium Club",
        subset="Gold Minted",
        card_number="1",
        player="Shohei Ohtani",
        est_psa="10",
        raw_price="125.00",
        print_label="No",
        copy_number="1",
    )
    old_imgs = _create_canonical_card_images(reviewed_dir, r1, sides=("F", "B", "C"), color=(200, 40, 40))

    r2 = _inv_row(
        "1000602",
        set_name="2025 Topps Stadium Club",
        subset="Gold Minted",
        card_number="1",
        player="Shohei Ohtani",
        est_psa="9",
        raw_price="45.00",
        print_label="Yes",
        copy_number="2",
    )
    _create_canonical_card_images(reviewed_dir, r2, sides=("F", "B", "C"), color=(40, 200, 80))

    _write_inventory_csv(inv_file, [r1, r2])

    # Commit journal referencing 1000601
    journal_file.write_text(
        json.dumps(
            {
                "commits": [
                    {
                        "commit_id": "cmt_601",
                        "source_batch": "Penny_Sleeves_-_12022026_-_142231",
                        "skus": ["1000601", "1000602"],
                        "moved_files": [str(old_imgs["F"]), str(old_imgs["B"])],
                    }
                ]
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Prototype metadata + prototype image referencing 1000601
    bank = LocalScannerPrototypeBank(storage_dir=prototypes_dir)
    bank.add_prototype(
        "2025 Topps Stadium Club",
        "Gold Minted",
        "fi-8170",
        np.ones((16,), dtype=np.float32),
    )
    _, meta_path = bank.save()
    meta_json = json.loads(meta_path.read_text(encoding="utf-8"))
    meta_json["prototypes"][0]["sku"] = "1000601"
    meta_json["prototypes"][0]["skus"] = ["1000601"]
    meta_path.write_text(json.dumps(meta_json, indent=2), encoding="utf-8")
    proto_img = _make_card_img(
        prototypes_dir / "[2025_Topps_Stadium_Club]_[Gold_Minted]_[#1]_[Shohei_Ohtani]_[1000601]_F.jpg"
    )

    # Preview reassign 1000601 -> 1000999
    st_prev, prev = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/edit-sku/preview",
        payload={"old_sku": "1000601", "new_sku": "1000999", "mode": "auto"},
    )
    assert st_prev == 200
    assert prev["valid"] is True
    assert prev["collision"] is False and prev["target_exists"] is False
    assert prev["recommended_mode"] == "reassign"
    assert len(prev["file_operations"]) == 3
    for op in prev["file_operations"]:
        assert op.get("src_filename") or op.get("src") or op.get("src_path"), f"EditSkuModal requires src_filename/src/src_path: {op}"
        assert op.get("dst_filename") or op.get("dst") or op.get("dst_path"), f"EditSkuModal requires dst_filename/dst/dst_path: {op}"
    assert prev["journal_refs_count"] >= 1
    assert prev["prototype_refs_count"] >= 1

    # Execute reassign 1000601 -> 1000999
    st_exec, res = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/edit-sku",
        payload={"old_sku": "1000601", "new_sku": "1000999", "mode": "reassign"},
    )
    assert st_exec == 200
    assert res["ok"] is True and res["success"] is True
    assert res["swapped"] is False
    assert Path(res["backup_path"]).is_file()

    # Verify _F/_B/_C renamed on disk
    exp_f, exp_b, exp_c = cfg.build_card_image_filenames(
        "2025 Topps Stadium Club", "Gold Minted", "1", "Shohei Ohtani", "1000999"
    )
    set_dir = reviewed_dir / "2025_Topps_Stadium_Club"
    assert (set_dir / exp_f).is_file()
    assert (set_dir / exp_b).is_file()
    assert (set_dir / exp_c).is_file()
    assert not old_imgs["F"].exists()

    # Verify Inventory.csv updated, Copy_Number refreshed, Print Label preserved
    after_df = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    by_sku = {r["SKU"]: r for r in after_df.to_dict(orient="records")}
    assert "1000601" not in by_sku
    assert "1000999" in by_sku and "1000602" in by_sku
    assert by_sku["1000999"]["Front_File"] == exp_f
    assert by_sku["1000999"]["Est_PSA"] == "10"
    assert by_sku["1000999"]["Raw_Price"] == "125.00"
    assert by_sku["1000999"]["Print Label"] == "No"
    assert by_sku["1000602"]["Print Label"] == "Yes"
    assert {by_sku["1000999"]["Copy_Number"], by_sku["1000602"]["Copy_Number"]} == {"1", "2"}

    # Verify commit_history.json updated
    j_after = json.loads(journal_file.read_text(encoding="utf-8"))
    cmt_entry = (j_after.get("commits") or j_after)[0]
    assert "1000999" in cmt_entry["skus"]
    assert "1000601" not in cmt_entry["skus"]
    assert all("1000601" not in str(mf) for mf in cmt_entry["moved_files"])
    assert any("1000999" in str(mf) for mf in cmt_entry["moved_files"])

    # Verify Scanner_Prototypes updated
    meta_after = json.loads(meta_path.read_text(encoding="utf-8"))
    p0 = meta_after["prototypes"][0]
    assert p0.get("sku") == "1000999" or "1000999" in (p0.get("skus") or [])
    assert not proto_img.exists()
    assert any("1000999" in p.name for p in prototypes_dir.iterdir() if p.suffix.lower() == ".jpg")


def test_sku_editor_collision_409_and_atomic_same_card_swap_without_clobbering(
    isolated_hub: dict[str, Path],
) -> None:
    from Core.undo_memory_routes import handle_undo_memory_http_request

    reviewed_dir = isolated_hub["reviewed_dir"]
    journal_file = isolated_hub["journal_file"]
    inv_file = isolated_hub["inv_file"]

    # Two copies of the EXACT SAME card design in the EXACT SAME Set folder!
    # Card A (1000701): RED pixels (230, 20, 20), Est_PSA="10", Raw_Price="80.00", Print Label="No"
    card_a = _inv_row(
        "1000701",
        set_name="2025 Topps Stadium Club",
        subset="Base",
        card_number="200",
        player="Elly De La Cruz",
        est_psa="10",
        raw_price="80.00",
        print_label="No",
    )
    imgs_a = _create_canonical_card_images(reviewed_dir, card_a, sides=("F", "B", "C"), color=(230, 20, 20))

    # Card B (1000702): BLUE pixels (20, 50, 230), Est_PSA="8", Raw_Price="9.00", Print Label="Yes"
    card_b = _inv_row(
        "1000702",
        set_name="2025 Topps Stadium Club",
        subset="Base",
        card_number="200",
        player="Elly De La Cruz",
        est_psa="8",
        raw_price="9.00",
        print_label="Yes",
    )
    imgs_b = _create_canonical_card_images(reviewed_dir, card_b, sides=("F", "B", "C"), color=(20, 50, 230))

    _write_inventory_csv(inv_file, [card_a, card_b])

    journal_file.write_text(
        json.dumps(
            {
                "commits": [
                    {
                        "commit_id": "cmt_swap",
                        "source_batch": "Penny_Sleeves_-_12022026_-_142231",
                        "skus": ["1000701", "1000702"],
                        "moved_files": [str(imgs_a["F"]), str(imgs_b["F"])],
                    }
                ]
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # 1. Preview detects collision and recommends swap even when mode="reassign" is passed
    st_prev, prev = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/edit-sku/preview",
        payload={"old_sku": "1000701", "new_sku": "1000702", "mode": "reassign"},
    )
    assert st_prev == 200
    assert prev["collision"] is True and prev["target_exists"] is True
    assert prev["recommended_mode"] == "swap"
    assert prev["target_card"]["sku"] == "1000702"

    # 2. Execute WITHOUT swap enabled MUST reject with HTTP 409!
    st_409, res_409 = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/edit-sku",
        payload={"old_sku": "1000701", "new_sku": "1000702", "mode": "reassign", "allow_swap": False},
    )
    assert st_409 == 409
    assert res_409["collision"] is True

    # 3. Execute atomic two-card swap (`mode="swap", allow_swap=True`)
    st_swap, res_swap = handle_undo_memory_http_request(
        "POST",
        "/api/inventory/edit-sku",
        payload={"old_sku": "1000701", "new_sku": "1000702", "mode": "swap", "allow_swap": True},
    )
    assert st_swap == 200
    assert res_swap["ok"] is True and res_swap["success"] is True
    assert res_swap["swapped"] is True
    assert Path(res_swap["backup_path"]).is_file()

    # 4. Prove ZERO clobbering: both sets of _F/_B/_C exist, NO leftover __sku_tmp_ files,
    #    and pixel colors swapped cleanly (`[1000702]_F` now has RED pixels; `[1000701]_F` now has BLUE pixels)!
    set_dir = reviewed_dir / "2025_Topps_Stadium_Club"
    assert list(set_dir.glob("*__sku_tmp_*")) == []
    for side in ("F", "B", "C"):
        assert imgs_a[side].is_file()
        assert imgs_b[side].is_file()
        r_701, _, b_701 = _dominant_rgb(imgs_a[side])  # Filename with [1000701] now holds Card B (BLUE)
        r_702, _, b_702 = _dominant_rgb(imgs_b[side])  # Filename with [1000702] now holds Card A (RED)
        assert b_701 > 180 and r_701 < 80, f"Expected BLUE pixels on [1000701]_{side}, got {(r_701, b_701)}"
        assert r_702 > 180 and b_702 < 80, f"Expected RED pixels on [1000702]_{side}, got {(r_702, b_702)}"

    # 5. Prove grading/valuation AND Print Label stayed with each physical card (now under swapped SKU)!
    after_df = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    by_sku = {r["SKU"]: r for r in after_df.to_dict(orient="records")}
    assert set(by_sku.keys()) == {"1000701", "1000702"}

    # Physical Card A is now SKU 1000702:
    assert by_sku["1000702"]["Est_PSA"] == "10"
    assert by_sku["1000702"]["Raw_Price"] == "80.00"
    assert by_sku["1000702"]["Print Label"] == "No"
    assert "[1000702]_F" in by_sku["1000702"]["Front_File"]

    # Physical Card B is now SKU 1000701:
    assert by_sku["1000701"]["Est_PSA"] == "8"
    assert by_sku["1000701"]["Raw_Price"] == "9.00"
    assert by_sku["1000701"]["Print Label"] == "Yes"
    assert "[1000701]_F" in by_sku["1000701"]["Front_File"]

    # 6. Prove commit_history.json did simultaneous swap (still contains BOTH 1000701 and 1000702!)
    j_after = json.loads(journal_file.read_text(encoding="utf-8"))
    cmt_entry = (j_after.get("commits") or j_after)[0]
    assert set(cmt_entry["skus"]) == {"1000701", "1000702"}


# ==============================================================================
# 4. CLI BATCH DEDUPE (`tools/dedupe_stadium_club_batch.py`)
# ==============================================================================
def test_cli_dedupe_stadium_club_batch_209_to_143_dry_run_and_apply(
    isolated_hub: dict[str, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tools.dedupe_stadium_club_batch import main as dedupe_cli_main

    inv_file = isolated_hub["inv_file"]
    real_skus, ghost_skus, expected_no_skus = _build_stadium_club_209_fixture(isolated_hub)

    # 1. CLI --dry-run
    rc_dry = dedupe_cli_main(
        [
            "--csv",
            str(inv_file),
            "--source-batch",
            "Penny_Sleeves_-_12022026_-_142231",
            "--set",
            "2025 Topps Stadium Club",
            "--dry-run",
        ]
    )
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["success"] is True
    assert dry_out["dry_run"] is True
    assert dry_out["applied"] is False
    assert dry_out["total_inventory_before"] == 209
    assert dry_out["scope_rows_before"] == 209
    assert dry_out["duplicates_removed"] == 66
    assert dry_out["scope_rows_after"] == 143
    assert set(dry_out["removed_skus"]) == set(ghost_skus)
    assert set(dry_out["kept_skus"]) == set(real_skus)
    assert list(inv_file.parent.glob("Inventory.*.bak.csv")) == []
    assert len(pd.read_csv(inv_file, dtype=str, keep_default_na=False)) == 209

    # 2. CLI --apply
    rc_apply = dedupe_cli_main(
        [
            "--csv",
            str(inv_file),
            "--source-batch",
            "Penny_Sleeves_-_12022026_-_142231",
            "--set",
            "2025 Topps Stadium Club",
            "--apply",
        ]
    )
    assert rc_apply == 0
    app_out = json.loads(capsys.readouterr().out)
    assert app_out["success"] is True
    assert app_out["dry_run"] is False
    assert app_out["applied"] is True
    assert app_out["total_inventory_before"] == 209
    assert app_out["total_inventory_after"] == 143
    assert app_out["duplicates_removed"] == 66
    assert Path(app_out["backup_path"]).is_file()

    # Verify disk CSV now has exact 143 real rows and Print Label="No" preserved
    after_df = pd.read_csv(inv_file, dtype=str, keep_default_na=False)
    assert len(after_df) == 143
    by_sku = {r["SKU"]: r for r in after_df.to_dict(orient="records")}
    assert set(by_sku.keys()) == set(real_skus)
    for sku in expected_no_skus:
        assert by_sku[sku]["Print Label"] == "No"
        assert by_sku[sku]["Label_Printed"] == "True"


# ==============================================================================
# 5. LAUNCHER ROUTE PREFIXES, REACT/BABEL BOOTLOADER & APP.JSX WIRING CHECKS
# ==============================================================================
def test_launcher_route_prefixes_and_app_jsx_build_and_wiring() -> None:
    import launch_tabulas_hub as launcher

    # 1. Verify route prefixes registered in `launch_tabulas_hub.py`
    prefixes = tuple(getattr(launcher, "_UNDO_MEMORY_ROUTE_PREFIXES", ()))
    assert "/api/dev/inventory-audit" in prefixes
    assert "/api/inventory/edit-sku" in prefixes

    # 2. Verify `_build_tabulas_react_html_v2(Path('App.jsx'))` builds cleanly
    jsx_path = REPO_ROOT / "App.jsx"
    built_html = launcher._build_tabulas_react_html_v2(jsx_path)
    assert "<script id=\"tabulas-jsx-source\" type=\"text/plain\">" in built_html

    m_src = re.search(
        r'<script id="tabulas-jsx-source" type="text/plain">(.*?)</script>',
        built_html,
        flags=re.DOTALL,
    )
    assert m_src is not None, "Could not extract embedded JSX payload (possible unescaped </script tag!)"
    embedded_jsx = m_src.group(1)
    assert len(embedded_jsx) > 500_000

    # Zero leftover top-level ES import/export statements
    bad_module_lines = [
        (idx + 1, ln)
        for idx, ln in enumerate(embedded_jsx.splitlines())
        if re.match(r"^\s*(import|export)\s+", ln)
    ]
    assert bad_module_lines == [], f"Leftover ES import/export lines in built JSX: {bad_module_lines[:5]}"

    # 3. Verify `App.jsx` wires all 4 endpoints & consolidates Test Chime into `dev_tools`
    raw_jsx = jsx_path.read_text(encoding="utf-8-sig")
    for required_endpoint in (
        "/dev/inventory-audit",
        "/dev/inventory-audit/repair",
        "/inventory/edit-sku/preview",
        "/inventory/edit-sku",
    ):
        assert required_endpoint in raw_jsx, f"Missing endpoint wiring in App.jsx: {required_endpoint}"

    # Verify expected backend response keys are referenced in App.jsx
    for required_key in (
        "missing_images",
        "filename_mismatches",
        "orphan_images",
        "signature_duplicates",
        "orphan_prototypes",
        "file_operations",
        "allow_swap",
    ):
        assert required_key in raw_jsx, f"Missing backend response/request key in App.jsx: {required_key}"

    # Verify `Test Chime` buttons are NOT left in Monitor Workspace header or Monitor Sidebar header
    lines = raw_jsx.splitlines()
    chime_btn_lines = [
        (i + 1, ln.strip())
        for i, ln in enumerate(lines)
        if ("Test Chime" in ln or "playCloudflareAlertChime(" in ln)
    ]
    assert len(chime_btn_lines) >= 2  # Definition + Dev Mode button (+ actual CF alert trigger)

    # Specifically confirm no `Test Chime` button remains inside Monitor Workspace / Monitor Sidebar
    for lineno, text in chime_btn_lines:
        if "Test Chime" in text:
            ctx_window = "\n".join(lines[max(0, lineno - 40) : min(len(lines), lineno + 25)])
            assert "activePage === 'monitor'" not in ctx_window, (
                f"Test Chime button still inside Monitor Workspace around line {lineno}"
            )
            assert "Live Monitor Sidebar" not in ctx_window and "monitorSidebarOpen" not in ctx_window, (
                f"Test Chime button still inside Monitor Sidebar around line {lineno}"
            )

    # Confirm `function App(` is defined cleanly in embedded JSX
    assert re.search(r"^\s*function\s+App\s*\(", embedded_jsx, flags=re.MULTILINE) is not None


def test_live_sandbox_http_server_end_to_end_dispatch(
    isolated_hub: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Spins up an isolated HTTP server using `launch_tabulas_hub._TabulasPythonApiAndReactHandler`
    on localhost (preferring port 5051, never touching 5000) pointed strictly at `%TEMP%`,
    verifies real HTTP round-trips for HTML bootloader + all 4 new REST endpoints (including 409),
    and stops the server cleanly in `finally`.
    """
    import http.client
    from http.server import ThreadingHTTPServer
    import threading

    import launch_tabulas_hub as launcher

    # Bind launcher module-level paths to isolated `%TEMP%` directories
    monkeypatch.setattr(launcher, "HUB_DIR", isolated_hub["base_dir"])
    monkeypatch.setattr(launcher, "INVENTORY_FILE", isolated_hub["inv_file"])
    monkeypatch.setattr(launcher, "REVIEWED_CARDS_DIR", isolated_hub["reviewed_dir"])
    monkeypatch.setattr(launcher, "ARCHIVE_DIR", isolated_hub["archive_dir"])
    monkeypatch.setattr(launcher, "DAILY_LOGS_ROOT", isolated_hub["base_dir"] / "Logs" / "Logs")
    monkeypatch.setattr(launcher, "_log_ui_action_to_file", lambda *_a, **_kw: None)

    r1 = _inv_row("1000801", card_number="1", player="Shohei Ohtani", print_label="No")
    r2 = _inv_row("1000802", card_number="2", player="Mookie Betts", print_label="Yes")
    _create_canonical_card_images(isolated_hub["reviewed_dir"], r1, sides=("F", "B"))
    _create_canonical_card_images(isolated_hub["reviewed_dir"], r2, sides=("F", "B"))
    _write_inventory_csv(isolated_hub["inv_file"], [r1, r2])

    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", 5051), launcher._TabulasPythonApiAndReactHandler)
    except OSError:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), launcher._TabulasPythonApiAndReactHandler)

    port = httpd.server_address[1]
    assert port != 5000
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    def _http_req(
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            payload_bytes = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if body is not None else {}
            conn.request(method, path, body=payload_bytes, headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def _http_json(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        st, raw = _http_req(method, path, body)
        return st, json.loads(raw.decode("utf-8"))

    try:
        # 1. GET / serves compiled bootloader HTML with new components
        st_root, raw_root = _http_req("GET", "/")
        assert st_root == 200
        html_body = raw_root.decode("utf-8")
        assert "DevToolsInventoryAuditPanel" in html_body
        assert "EditSkuModal" in html_body

        # 2. GET /api/dev/inventory-audit
        st_aud, aud = _http_json("GET", "/api/dev/inventory-audit")
        assert st_aud == 200 and aud["success"] is True
        assert aud["summary"]["total_inventory_rows"] == 2

        # 3. POST /api/dev/inventory-audit/repair (dry_run)
        st_rep, rep = _http_json(
            "POST",
            "/api/dev/inventory-audit/repair",
            {"action": "remove_ghost_duplicates", "dry_run": True},
        )
        assert st_rep == 200 and rep["dry_run"] is True

        # 4. POST /api/inventory/edit-sku/preview
        st_prv, prv = _http_json(
            "POST",
            "/api/inventory/edit-sku/preview",
            {"old_sku": "1000801", "new_sku": "1000802", "mode": "auto"},
        )
        assert st_prv == 200 and prv["collision"] is True and prv["recommended_mode"] == "swap"

        # 5. POST /api/inventory/edit-sku without allow_swap -> HTTP 409
        st_409, r_409 = _http_json(
            "POST",
            "/api/inventory/edit-sku",
            {"old_sku": "1000801", "new_sku": "1000802", "mode": "reassign", "allow_swap": False},
        )
        assert st_409 == 409 and r_409["collision"] is True

        # 6. POST /api/inventory/edit-sku with allow_swap -> HTTP 200
        st_swp, r_swp = _http_json(
            "POST",
            "/api/inventory/edit-sku",
            {"old_sku": "1000801", "new_sku": "1000802", "mode": "swap", "allow_swap": True},
        )
        assert st_swp == 200 and r_swp["swapped"] is True
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv_thread.join(timeout=5)

