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


def test_enrich_source_links_with_quotes_and_fallback_url(isolated_data_dir: Path):
    from Core.comp_sources import enrich_source_links_with_quotes

    sources = [
        {
            "id": "ebay_sold",
            "name": "eBay Sold",
            "search_url_template": "https://www.ebay.com/sch/i.html?_nkw={query}",
            "enabled": True,
            "priority": 3,
            "source_type": "comp",
        },
        {
            "id": "sportscardspro",
            "name": "SportsCardsPro",
            "search_url_template": "https://www.sportscardspro.com/search-products?q={query}",
            "enabled": True,
            "priority": 1,
            "source_type": "value",
        },
        {
            "id": "disabled_src",
            "name": "Disabled Source",
            "search_url_template": "https://example.com?q={query}",
            "enabled": False,
            "priority": 2,
            "source_type": "comp",
        },
    ]
    card = {
        "Set": "2024 Topps",
        "Subset": "Base",
        "Card Number": "1",
        "Player": "Aaron Judge",
        "Raw_Price": "15.00",
        "PSA_10_Price": "85.00",
        "BGS_9_5_Price": "70.00",
        "Valuation_Source": "Verified SCP Exact",
    }
    prov = {
        "source_quotes": {
            "sportscardspro": {
                "source_id": "sportscardspro",
                "source_name": "SportsCardsPro",
                "raw_value": 16.5,
                "psa_value": 90.0,
                "bgs_value": 75.0,
                "direct_url": "https://www.sportscardspro.com/game/baseball-cards-2024-topps/aaron-judge-1",
                "fetched_at": "2026-12-01T12:00:00Z",
                "match_kind": "EXACT",
                "comp_count": 4,
            }
        }
    }

    links = enrich_source_links_with_quotes(sources, card, provenance=prov)
    assert [l["id"] for l in links] == ["sportscardspro", "ebay_sold"]

    scp = links[0]
    assert scp["has_direct_quote"] is True
    assert scp["raw_value"] == 16.5
    assert scp["psa_value"] == 90.0
    assert scp["bgs_value"] == 75.0
    assert scp["direct_url"] == "https://www.sportscardspro.com/game/baseball-cards-2024-topps/aaron-judge-1"
    assert scp["effective_url"] == scp["direct_url"]
    assert scp["url"] == scp["direct_url"]
    assert scp["comp_count"] == 4

    ebay = links[1]
    assert ebay["has_direct_quote"] is False
    assert ebay["direct_url"] == ""
    assert ebay["effective_url"] == ebay["search_url"]
    assert ebay["raw_value"] is None

    # Fallback card_url populates SportsCardsPro direct_url and card prices when no quote exists
    links_fallback = enrich_source_links_with_quotes(
        sources,
        card,
        provenance={"source_quotes": []},
        fallback_card_url="https://www.sportscardspro.com/game/baseball-cards-2024-topps/aaron-judge-1",
    )
    scp_fb = links_fallback[0]
    assert scp_fb["has_direct_quote"] is True
    assert scp_fb["direct_url"] == "https://www.sportscardspro.com/game/baseball-cards-2024-topps/aaron-judge-1"
    assert scp_fb["effective_url"] == scp_fb["direct_url"]
    assert scp_fb["raw_value"] == 15.0
    assert scp_fb["psa_value"] == 85.0
    assert scp_fb["bgs_value"] == 70.0
    # Never fabricate values for other sources
    assert links_fallback[1]["raw_value"] is None


def test_list_unvalued_siblings_ignores_sold_and_all_unvalued(isolated_data_dir: Path):
    inventory = [
        # Group 1: 2 valued active, 1 unvalued active, 1 unvalued Sold -> unvalued_copy_count == 1
        {
            "SKU": "JDG-1",
            "Set": "2024 Topps",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Raw_Price": "12.00",
            "Status": "In Stock",
        },
        {
            "SKU": "JDG-2",
            "Set": "2024 Topps",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Raw_Price": "12.00",
            "Status": "In Stock",
        },
        {
            "SKU": "JDG-3",
            "Set": "2024 Topps",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Raw_Price": "",
            "Valuation_Source": "Uncomped",
            "Status": "In Stock",
        },
        {
            "SKU": "JDG-4-SOLD",
            "Set": "2024 Topps",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Raw_Price": "",
            "Status": "Sold",
        },
        # Group 2: ALL active copies unvalued -> has_unallocated_siblings == False, unvalued_copy_count == 0
        {
            "SKU": "UNV-1",
            "Set": "2024 Topps",
            "Subset": "Base",
            "Card Number": "2",
            "Player": "Juan Soto",
            "Raw_Price": "",
            "Status": "In Stock",
        },
        {
            "SKU": "UNV-2",
            "Set": "2024 Topps",
            "Subset": "Base",
            "Card Number": "2",
            "Player": "Juan Soto",
            "Raw_Price": "",
            "Status": "In Stock",
        },
    ]

    rows = vs.build_values_comps_list(inventory)
    by_player = {r["player"]: r for r in rows}

    judge = by_player["Aaron Judge"]
    assert judge["copy_count"] == 4
    assert judge["active_copy_count"] == 3
    assert judge["unvalued_copy_count"] == 1
    assert judge["has_unallocated_siblings"] is True

    soto = by_player["Juan Soto"]
    assert soto["active_copy_count"] == 2
    assert soto["unvalued_copy_count"] == 0
    assert soto["has_unallocated_siblings"] is False


def test_detail_surfaces_provenance_comps_used_and_enriched_sources(isolated_data_dir: Path):
    inventory = [
        {
            "SKU": "OLS-1",
            "Set": "2026 Topps Allen & Ginter",
            "Subset": "Mini",
            "Card Number": "254",
            "Player": "Matt Olson",
            "Raw_Price": "4.50",
            "Valuation_Source": "Verified SCP Exact",
            "Status": "In Stock",
        }
    ]
    provenance = {
        "direct_url": "https://www.sportscardspro.com/game/baseball-cards-2026-topps-allen-&-ginter/matt-olson-mini-254",
        "matched_title": "Matt Olson [Mini] #254",
        "match_kind": "EXACT",
        "comps_used": [
            {
                "title": "Matt Olson Mini #254",
                "price": 4.00,
                "date": "2026-11-10",
                "grade_bucket": "raw",
                "url": "https://www.ebay.com/itm/111",
                "source": "eBay",
            },
            {
                "title": "Matt Olson Mini #254 Lot",
                "price": 5.00,
                "date": "2026-11-28",
                "grade_bucket": "raw",
                "url": "https://www.ebay.com/itm/222",
                "source": "eBay",
            },
        ],
        "source_quotes": {
            "sportscardspro": {
                "source_id": "sportscardspro",
                "raw_value": 4.50,
                "direct_url": "https://www.sportscardspro.com/game/baseball-cards-2026-topps-allen-&-ginter/matt-olson-mini-254",
                "comp_count": 2,
            }
        },
    }

    detail = vs.build_values_comps_detail("OLS-1", inventory, provenance=provenance)
    assert detail["direct_url"] == provenance["direct_url"]
    assert detail["matched_title"] == "Matt Olson [Mini] #254"
    assert detail["match_kind"] == "EXACT"
    assert [c["date"] for c in detail["comps_used"]] == ["2026-11-28", "2026-11-10"]
    assert len(detail["source_links"]) >= 1
    scp_link = next(s for s in detail["source_links"] if s["id"] == "sportscardspro")
    assert scp_link["raw_value"] == 4.50
    assert scp_link["effective_url"] == provenance["direct_url"]

    missing_detail = vs.build_values_comps_detail("NONEXISTENT-SKU", inventory, provenance=provenance)
    assert missing_detail["comps_used"] == []
    assert missing_detail["direct_url"] == ""
    assert missing_detail["source_links"] == []


def test_history_card_key_sharing_across_siblings(isolated_data_dir: Path):
    card_key = "2024 topps|base|1|aaron judge|"
    vs.record_valuation_snapshot(
        "JDG-1",
        {
            "timestamp": "2026-11-01T10:00:00+00:00",
            "active_value": 10.0,
            "source": "Market Valuation",
            "card_key": card_key,
        },
    )
    vs.record_valuation_snapshot(
        "JDG-2",
        {
            "timestamp": "2026-11-15T10:00:00+00:00",
            "active_value": 14.0,
            "source": "Manual Entry",
        },
    )

    # JDG-2 sees both its own manual snapshot and JDG-1's card_key snapshot
    hist_2 = vs.get_valuation_history("JDG-2", card_key=card_key)
    assert [h["active_value"] for h in hist_2] == [10.0, 14.0]
    assert [h["timestamp"] for h in hist_2] == [
        "2026-11-01T10:00:00+00:00",
        "2026-11-15T10:00:00+00:00",
    ]


def test_propagate_skus_for_manual_and_custom_comp(isolated_data_dir: Path):
    res_man = vs.set_manual_value(
        "SIB-1",
        25.0,
        grade_context="raw",
        note="Propagated",
        propagate_skus=["SIB-2", "SIB-3", "SIB-1", ""],
    )
    assert res_man["applied_skus"] == ["SIB-1", "SIB-2", "SIB-3"]
    ov = vs.load_valuation_overrides()
    assert ov["manual_values"]["SIB-1"]["amount"] == 25.0
    assert ov["manual_values"]["SIB-2"]["amount"] == 25.0
    assert ov["manual_values"]["SIB-3"]["amount"] == 25.0
    assert len(vs.get_valuation_history("SIB-2")) == 1

    res_comp = vs.set_custom_comp_card(
        "SIB-1",
        {
            "player": "Aaron Judge",
            "card_number": "1",
            "comp_value": 50.0,
            "multiplier": 0.9,
        },
        propagate_skus=["SIB-2"],
    )
    assert res_comp["applied_skus"] == ["SIB-1", "SIB-2"]
    ov2 = vs.load_valuation_overrides()
    assert ov2["custom_comps"]["SIB-1"]["effective_value"] == 45.0
    assert ov2["custom_comps"]["SIB-2"]["effective_value"] == 45.0
    assert len(vs.get_valuation_history("SIB-2")) == 2
