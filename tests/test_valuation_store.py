from __future__ import annotations

from pathlib import Path

import pytest

import Core.config as cfg
import Core.valuation_store as vs


@pytest.fixture
def isolated_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data_dir = tmp_path / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    return data_dir


def test_build_values_card_key_groups_same_card_and_separates_parallels():
    k_base_1 = vs.build_values_card_key(
        {
            "Set": "2024 Topps Chrome",
            "Subset": "Base Set",
            "Card Number": "#150",
            "Player": "Shohei Ohtani",
            "Parallel": "",
        }
    )
    k_base_2 = vs.build_values_card_key(
        "2024 Topps Chrome",
        subset="Base",
        card_number="150",
        player="Shohei Ohtani",
        parallel="",
    )
    k_gold_subset = vs.build_values_card_key(
        "2024 Topps Chrome",
        subset="Gold Foil",
        card_number="150",
        player="Shohei Ohtani",
    )
    k_gold_parallel = vs.build_values_card_key(
        "2024 Topps Chrome",
        subset="Base",
        card_number="150",
        player="Shohei Ohtani",
        parallel="Gold Foil",
    )

    assert k_base_1 == k_base_2
    assert k_base_1 != k_gold_subset
    assert k_base_1 != k_gold_parallel


def test_snapshot_history_same_day_dedup_and_force(isolated_data_dir: Path):
    snap = {
        "timestamp": "2026-12-01T10:00:00+00:00",
        "raw_value": 25.0,
        "psa_value": 120.0,
        "bgs_value": 110.0,
        "active_value": 25.0,
        "value_kind": "value",
        "source": "Market Valuation",
        "grade_label": "NM-MT 8",
        "note": "Initial",
    }
    vs.record_valuation_snapshot("SKU-1", snap)
    # Same day + identical values -> deduplicated
    vs.record_valuation_snapshot(
        "SKU-1",
        {**snap, "timestamp": "2026-12-01T15:30:00+00:00"},
    )
    hist = vs.get_valuation_history("SKU-1")
    assert len(hist) == 1

    # force=True records even on same day with identical values
    vs.record_valuation_snapshot(
        "SKU-1",
        {**snap, "timestamp": "2026-12-01T16:00:00+00:00"},
        force=True,
    )
    # Next day records normally
    vs.record_valuation_snapshot(
        "SKU-1",
        {**snap, "timestamp": "2026-12-02T09:00:00+00:00"},
    )
    hist_after = vs.get_valuation_history("SKU-1")
    assert len(hist_after) == 3
    assert [h["timestamp"] for h in hist_after] == sorted(h["timestamp"] for h in hist_after)
    assert (isolated_data_dir / "valuation_history.json").exists()


def test_manual_value_set_and_clear(isolated_data_dir: Path):
    card_rec = {
        "SKU": "SKU-MAN-1",
        "Set": "2024 Topps",
        "Subset": "Base",
        "Card Number": "1",
        "Player": "Aaron Judge",
        "Raw_Price": "12.00",
        "PSA_10_Price": "90.00",
        "BGS_9_5_Price": "80.00",
    }
    res = vs.set_manual_value("SKU-MAN-1", 42.5, grade_context="raw", note="Card show", card_record=card_rec)
    assert res["amount"] == 42.5
    assert res["value_kind"] == "value"
    assert res["source"] == "Manual Entry"

    overrides = vs.load_valuation_overrides()
    assert overrides["manual_values"]["SKU-MAN-1"]["amount"] == 42.5

    hist = vs.get_valuation_history("SKU-MAN-1")
    assert len(hist) == 1
    assert hist[0]["active_value"] == 42.5
    assert hist[0]["psa_value"] == 90.0
    assert hist[0]["source"] == "Manual Entry"

    cleared = vs.clear_manual_value("SKU-MAN-1")
    assert cleared["cleared"] is True
    assert "SKU-MAN-1" not in vs.load_valuation_overrides()["manual_values"]


def test_custom_comp_card_binding_multiplier_and_clear(isolated_data_dir: Path):
    res = vs.set_custom_comp_card(
        "SKU-COMP-1",
        {
            "comp_sku": "COMP-99",
            "set_name": "2024 Topps Chrome",
            "card_number": "150",
            "player": "Shohei Ohtani",
            "grade": "PSA 10",
            "comp_value": 200.0,
            "multiplier": 0.85,
            "note": "85% of Chrome PSA 10",
        },
    )
    assert res["effective_value"] == 170.0
    assert res["value_kind"] == "comp"
    assert res["source"].startswith("Comp: ")
    assert "Shohei Ohtani" in res["source"]

    hist = vs.get_valuation_history("SKU-COMP-1")
    assert len(hist) == 1
    assert hist[0]["active_value"] == 170.0
    assert hist[0]["value_kind"] == "comp"

    cleared = vs.clear_custom_comp_card("SKU-COMP-1")
    assert cleared["cleared"] is True
    assert "SKU-COMP-1" not in vs.load_valuation_overrides()["custom_comps"]


def test_list_highest_value_copy_mixed_raw_psa_bgs_and_detail_navigation(isolated_data_dir: Path):
    inventory = [
        {
            "SKU": "OHT-RAW-1",
            "Set": "2024 Topps Chrome",
            "Subset": "Base",
            "Card Number": "150",
            "Player": "Shohei Ohtani",
            "Parallel": "",
            "Copy_Number": "1",
            "Is_Graded": "False",
            "Est_Grade": "NM-MT 8",
            "Est_PSA": "8",
            "Est_BGS": "8.5",
            "Raw_Price": "18.00",
            "PSA_10_Price": "140.00",
            "BGS_9_5_Price": "115.00",
            "Front_File": "oht_raw_front.png",
            "Back_File": "oht_raw_back.png",
            "Corners_File": "",
            "Status": "In Stock",
        },
        {
            "SKU": "OHT-BGS-1",
            "Set": "2024 Topps Chrome",
            "Subset": "Base",
            "Card Number": "150",
            "Player": "Shohei Ohtani",
            "Parallel": "",
            "Copy_Number": "2",
            "Is_Graded": "True",
            "Grading_Company": "BGS",
            "Graded_Grade": "9.5",
            "Cert_Number": "00123456",
            "Graded_Subgrades": '{"C": "9.5", "Co": "9.5", "E": "9.5", "S": "9.0"}',
            "Raw_Price": "18.00",
            "PSA_10_Price": "140.00",
            "BGS_9_5_Price": "115.00",
            "Front_File": "oht_bgs_front.png",
            "Back_File": "oht_bgs_back.png",
            "Corners_File": "oht_bgs_corners.png",
            "Status": "In Stock",
        },
        {
            "SKU": "OHT-PSA-1",
            "Set": "2024 Topps Chrome",
            "Subset": "Base",
            "Card Number": "150",
            "Player": "Shohei Ohtani",
            "Parallel": "",
            "Copy_Number": "3",
            "Is_Graded": "True",
            "Grading_Company": "PSA",
            "Graded_Grade": "10",
            "Cert_Number": "88990011",
            "Raw_Price": "18.00",
            "PSA_10_Price": "140.00",
            "BGS_9_5_Price": "115.00",
            "Front_File": "oht_psa_front.png",
            "Back_File": "",
            "Corners_File": "",
            "Status": "Hold",
            "Hold_Tag": "PC",
        },
        {
            "SKU": "OHT-GOLD-1",
            "Set": "2024 Topps Chrome",
            "Subset": "Gold Foil",
            "Card Number": "150",
            "Player": "Shohei Ohtani",
            "Parallel": "Gold Foil",
            "Is_Graded": "False",
            "Est_Grade": "MINT 9",
            "Raw_Price": "95.00",
            "PSA_10_Price": "350.00",
            "BGS_9_5_Price": "290.00",
        },
        {
            "SKU": "JUD-BASE-1",
            "Set": "2024 Topps Series 1",
            "Subset": "Base",
            "Card Number": "99",
            "Player": "Aaron Judge",
            "Parallel": "",
            "Is_Graded": "False",
            "Est_Grade": "NM 7",
            "Raw_Price": "5.00",
        },
    ]

    rows = vs.build_values_comps_list(inventory)
    assert len(rows) == 3

    expected_cols = {
        "card_key",
        "set_name",
        "subset",
        "card_number",
        "player",
        "parallel",
        "copy_count",
        "raw_copy_count",
        "graded_copy_count",
        "highest_sku",
        "est_grade",
        "raw_value",
        "psa_value",
        "bgs_value",
        "highest_value",
        "value_kind",
        "value_source",
        "has_manual_or_custom_comp",
    }
    assert expected_cols.issubset(rows[0].keys())

    # Highest card overall is Ohtani Base PSA 10 ($140)
    top = rows[0]
    assert top["highest_sku"] == "OHT-PSA-1"
    assert top["highest_value"] == 140.0
    assert top["est_grade"] == "PSA 10"
    assert top["copy_count"] == 3
    assert top["raw_copy_count"] == 1
    assert top["graded_copy_count"] == 2

    # Detail lookup by SKU resolves card_key and sorts copies highest-first
    detail = vs.build_values_comps_detail("OHT-RAW-1", inventory)
    assert detail["card_key"] == top["card_key"]
    assert [c["sku"] for c in detail["copies"]] == ["OHT-PSA-1", "OHT-BGS-1", "OHT-RAW-1"]

    # 3-image flags
    bgs_copy = detail["copies"][1]
    assert bgs_copy["has_front_image"] is True
    assert bgs_copy["has_back_image"] is True
    assert bgs_copy["has_corners_image"] is True

    psa_copy = detail["copies"][0]
    assert psa_copy["has_front_image"] is True
    assert psa_copy["has_back_image"] is False
    assert psa_copy["has_corners_image"] is False
    # Baseline history synthesized when none saved yet
    assert len(psa_copy["history"]) == 1
    assert psa_copy["history"][0]["active_value"] == 140.0

    # Navigation checks
    nav = detail["navigation"]
    assert nav["sets"] == ["2024 Topps Chrome", "2024 Topps Series 1"]
    assert len(nav["cards_in_set"]) == 2
    assert len(nav["parallels_for_card"]) == 2
    assert nav["card_index"] == 0
    assert nav["prev_card_key"] is None
    assert nav["next_card_key"] == rows[1]["card_key"]
    assert nav["total_cards"] == 3
