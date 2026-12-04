from __future__ import annotations

from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from Core.comp_sources import (
    BUILTIN_COMP_SOURCE_IDS,
    DEFAULT_COMP_SOURCES,
    add_comp_source,
    build_source_search_url,
    delete_comp_source,
    load_comp_sources,
    reorder_comp_sources,
    reset_default_comp_sources,
    save_comp_sources,
    update_comp_source,
)
from Core.comp_validator import (
    audit_inventory_comp_accuracy,
    extract_grader_grade_pairs,
    extract_serial_denominators,
    validate_comp_candidate,
)
from Core.market_engine import is_comp_listing_exact_match
from Core.sales_engine import refresh_single_card_valuation


# ==============================================================================
# 1. Core/comp_sources.py — CRUD, Persistence, Ordering & URL Building
# ==============================================================================
class TestCompSources:
    def test_seeds_six_builtin_sources_when_missing(self, tmp_path: Path):
        store = tmp_path / "comp_sources.json"
        assert not store.exists()

        sources = load_comp_sources(path=store)
        assert store.exists()
        assert len(sources) == 6
        assert [s["id"] for s in sources] == [
            "sportscardspro",
            "130point",
            "ebay_sold",
            "psa_price_guide",
            "card_ladder",
            "pwcc_fanatics",
        ]
        assert [s["priority"] for s in sources] == [1, 2, 3, 4, 5, 6]

        required_keys = {
            "id",
            "name",
            "base_url",
            "search_url_template",
            "enabled",
            "priority",
            "supports_raw",
            "supports_graded",
            "source_type",
            "notes",
            "is_custom",
        }
        for src in sources:
            assert required_keys.issubset(src.keys())
            assert src["is_custom"] is False
            assert src["enabled"] is True

        by_id = {s["id"]: s for s in sources}
        assert by_id["psa_price_guide"]["supports_raw"] is False
        assert by_id["psa_price_guide"]["supports_graded"] is True
        assert by_id["pwcc_fanatics"]["supports_raw"] is False
        assert by_id["pwcc_fanatics"]["source_type"] == "comp"
        assert by_id["sportscardspro"]["source_type"] == "value"

    def test_add_update_delete_reorder_and_reset(self, tmp_path: Path):
        store = tmp_path / "comp_sources.json"
        load_comp_sources(path=store)

        added = add_comp_source(
            {
                "name": "Alt Market",
                "base_url": "https://app.alt.xyz",
                "search_url_template": "https://app.alt.xyz/research?q={query}",
                "supports_raw": False,
                "supports_graded": True,
                "source_type": "comp",
                "notes": "Custom graded tracker",
            },
            path=store,
        )
        assert added["id"] == "alt_market"
        assert added["is_custom"] is True
        assert added["priority"] == 7

        # Duplicate id rejected
        with pytest.raises(ValueError, match="already exists"):
            add_comp_source(
                {
                    "id": "alt_market",
                    "name": "Alt Duplicate",
                    "base_url": "https://app.alt.xyz",
                    "search_url_template": "https://app.alt.xyz/research?q={query}",
                },
                path=store,
            )

        # Update source
        updated = update_comp_source(
            "alt_market",
            {"enabled": False, "notes": "Paused temporarily", "is_custom": False},
            path=store,
        )
        assert updated["enabled"] is False
        assert updated["notes"] == "Paused temporarily"
        assert updated["is_custom"] is True  # protected field

        # Refuse deleting built-in sources
        for builtin_id in BUILTIN_COMP_SOURCE_IDS:
            with pytest.raises(ValueError, match="built-in"):
                delete_comp_source(builtin_id, path=store)

        # Reorder sources
        reordered = reorder_comp_sources(["ebay_sold", "alt_market", "130point"], path=store)
        assert [s["id"] for s in reordered[:3]] == ["ebay_sold", "alt_market", "130point"]
        assert [s["priority"] for s in reordered] == list(range(1, len(reordered) + 1))

        # Delete custom source
        remaining = delete_comp_source("alt_market", path=store)
        assert len(remaining) == 6
        assert all(s["id"] != "alt_market" for s in remaining)

        # Reset defaults restores original priority order
        reset = reset_default_comp_sources(path=store)
        assert [s["id"] for s in reset] == [d["id"] for d in DEFAULT_COMP_SOURCES]

    def test_build_source_search_url_placeholders(self):
        source = {
            "id": "custom",
            "base_url": "https://example.com",
            "search_url_template": (
                "https://example.com/search?q={query}&set={set}&sub={subset}"
                "&num={card_number}&player={player}&par={parallel}&grade={grade}"
            ),
        }
        card = {
            "Set": "2024 Topps Chrome",
            "Subset": "Base",
            "Parallel": "Refractor",
            "Card Number": "#1",
            "Player": "Aaron Judge",
            "Print Run": "99",
            "Is_Graded": "True",
            "Grading_Company": "PSA",
            "Graded_Grade": "10",
        }
        url = build_source_search_url(source, card)
        parsed = urlparse(url)
        qs = parse_qs(parsed.query)
        assert qs["set"] == ["2024 Topps Chrome"]
        assert qs["sub"] == ["Base"]
        assert qs["num"] == ["1"]
        assert qs["player"] == ["Aaron Judge"]
        assert qs["par"] == ["Refractor"]
        assert qs["grade"] == ["PSA 10"]
        assert "2024 Topps Chrome Refractor #1 Aaron Judge /99 PSA 10" == qs["q"][0]


# ==============================================================================
# 2. Core/comp_validator.py — Strict Mismatch Rejection Rules
# ==============================================================================
class TestCompValidator:
    @pytest.fixture
    def raw_base_card(self) -> dict:
        return {
            "Set": "2024 Topps",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Ronald Acuña Jr.",
            "Print Run": "",
            "Is_Graded": "False",
        }

    def test_valid_raw_base_match(self, raw_base_card: dict):
        res = validate_comp_candidate(raw_base_card, "2024 Topps #1 Ronald Acuna Jr")
        assert res["is_valid"] is True
        assert res["value_kind"] == "raw"
        assert res["match_score"] == 100.0
        assert res["rejection_reasons"] == []
        assert "year:2024" in res["matched_tokens"]
        assert "card_number:1" in res["matched_tokens"]

        # First initial + surname also valid
        res_init = validate_comp_candidate(raw_base_card, "2024 Topps #1 R. Acuna")
        assert res_init["is_valid"] is True

    @pytest.mark.parametrize(
        "bad_title",
        [
            "2024 Topps #1 Ronald Acuna Jr Lot of 5 Cards",
            "2024 Topps #1 Ronald Acuna Jr Team Break",
            "2024 Topps Bunt Digital #1 Ronald Acuna Jr",
            "2024 Topps #1 Ronald Acuna Jr Empty Box",
            "2024 Topps #1 Ronald Acuna Jr Wax Pack",
            "2024 Topps #1 Ronald Acuna Jr Reprint",
            "2024 Topps #1 Ronald Acuna Jr Custom Proxy",
        ],
    )
    def test_rejects_lots_breaks_digital_boxes_reprints_proxies(self, raw_base_card: dict, bad_title: str):
        res = validate_comp_candidate(raw_base_card, bad_title)
        assert res["is_valid"] is False
        assert any(r.startswith("lot_or_non_single:") for r in res["rejection_reasons"])

    def test_year_parity(self, raw_base_card: dict):
        # Missing year
        res_missing = validate_comp_candidate(raw_base_card, "Topps #1 Ronald Acuna Jr")
        assert res_missing["is_valid"] is False
        assert any(r.startswith("year_mismatch") for r in res_missing["rejection_reasons"])

        # Wrong year
        res_wrong = validate_comp_candidate(raw_base_card, "2023 Topps #1 Ronald Acuna Jr")
        assert res_wrong["is_valid"] is False
        assert any(r.startswith("year_mismatch") for r in res_wrong["rejection_reasons"])

        # Conflicting extra year
        res_conflict = validate_comp_candidate(raw_base_card, "2023 2024 Topps #1 Ronald Acuna Jr")
        assert res_conflict["is_valid"] is False
        assert any(r.startswith("year_conflict") for r in res_conflict["rejection_reasons"])

        # Throwback subset year is allowed when present in target subset
        throwback = {
            "Set": "2024 Topps",
            "Subset": "1989 Topps Baseball",
            "Card Number": "89B-1",
            "Player": "Aaron Judge",
        }
        res_tb = validate_comp_candidate(throwback, "2024 Topps 1989 Topps Baseball #89B-1 Aaron Judge")
        assert res_tb["is_valid"] is True

    def test_card_number_boundary_and_serial_stripping(self, raw_base_card: dict):
        # #1 must NOT match #10, #100, #11, or serial 1/25
        for title in (
            "2024 Topps #10 Ronald Acuna Jr",
            "2024 Topps #100 Ronald Acuna Jr",
            "2024 Topps #11 Ronald Acuna Jr",
            "2024 Topps #99 Ronald Acuna Jr 1/25",
        ):
            res = validate_comp_candidate(raw_base_card, title)
            assert res["is_valid"] is False
            assert any(r.startswith("card_number_mismatch") for r in res["rejection_reasons"])

        # #10 must NOT match /10 or PSA 10 on another card number
        card_10 = {
            "Set": "2024 Topps",
            "Subset": "Base",
            "Card Number": "10",
            "Player": "Aaron Judge",
        }
        res_serial = validate_comp_candidate(card_10, "2024 Topps #99 Aaron Judge 3/10")
        assert res_serial["is_valid"] is False
        assert any(r.startswith("card_number_mismatch") for r in res_serial["rejection_reasons"])

        res_slab = validate_comp_candidate(
            {**card_10, "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "10"},
            "2024 Topps #99 Aaron Judge PSA 10",
        )
        assert res_slab["is_valid"] is False
        assert any(r.startswith("card_number_mismatch") for r in res_slab["rejection_reasons"])

    def test_set_brand_edition_parity(self, raw_base_card: dict):
        for title in (
            "2024 Topps Chrome #1 Ronald Acuna Jr",
            "2024 Bowman #1 Ronald Acuna Jr",
            "2024 Topps Heritage #1 Ronald Acuna Jr",
            "2024 Topps Update #1 Ronald Acuna Jr",
            "2024 Topps Stadium Club #1 Ronald Acuna Jr",
            "2024 Donruss #1 Ronald Acuna Jr",
            "2024 Prizm #1 Ronald Acuna Jr",
            "2024 Topps Allen & Ginter #1 Ronald Acuna Jr",
        ):
            res = validate_comp_candidate(raw_base_card, title)
            assert res["is_valid"] is False

        ag_card = {
            "Set": "2024 Topps Allen & Ginter",
            "Subset": "Base",
            "Card Number": "15",
            "Player": "Shohei Ohtani",
        }
        assert validate_comp_candidate(ag_card, "2024 Topps Allen & Ginter #15 Shohei Ohtani")["is_valid"] is True
        assert validate_comp_candidate(ag_card, "2024 Topps A&G #15 Shohei Ohtani")["is_valid"] is True
        assert validate_comp_candidate(ag_card, "2024 Topps #15 Shohei Ohtani")["is_valid"] is False

    def test_parallel_subset_size_and_print_run_parity(self, raw_base_card: dict):
        # Base rejects /25, Auto, Relic, Patch, Refractor, Chrome, Foil, Color, SP/SSP, Mini, Oversized
        for bad_title in (
            "2024 Topps #1 Ronald Acuna Jr /25",
            "2024 Topps #1 Ronald Acuna Jr Autograph",
            "2024 Topps #1 Ronald Acuna Jr Auto",
            "2024 Topps #1 Ronald Acuna Jr Relic Patch",
            "2024 Topps #1 Ronald Acuna Jr Refractor",
            "2024 Topps #1 Ronald Acuna Jr Rainbow Foil",
            "2024 Topps #1 Ronald Acuna Jr Gold",
            "2024 Topps #1 Ronald Acuna Jr SSP",
            "2024 Topps #1 Ronald Acuna Jr Mini",
            "2024 Topps #1 Ronald Acuna Jr Oversized",
        ):
            res = validate_comp_candidate(raw_base_card, bad_title)
            assert res["is_valid"] is False, f"Expected rejection for: {bad_title}"

        # Numbered parallel requires matching color + denominator, rejects conflicting finish/denom
        orange_25 = {
            "Set": "2024 Topps Chrome",
            "Subset": "Orange Refractor",
            "Card Number": "50",
            "Player": "Shohei Ohtani",
            "Print Run": "25",
        }
        assert validate_comp_candidate(
            orange_25, "2024 Topps Chrome Orange Refractor #50 Shohei Ohtani 12/25"
        )["is_valid"] is True
        # Missing denominator
        assert validate_comp_candidate(
            orange_25, "2024 Topps Chrome Orange Refractor #50 Shohei Ohtani"
        )["is_valid"] is False
        # Wrong denominator
        assert validate_comp_candidate(
            orange_25, "2024 Topps Chrome Orange Refractor #50 Shohei Ohtani 12/50"
        )["is_valid"] is False
        # Conflicting finish (Auto added)
        assert validate_comp_candidate(
            orange_25, "2024 Topps Chrome Orange Refractor Auto #50 Shohei Ohtani 12/25"
        )["is_valid"] is False

        # Mini parity
        mini_card = {
            "Set": "2024 Topps Allen & Ginter",
            "Subset": "Mini",
            "Card Number": "15",
            "Player": "Shohei Ohtani",
        }
        assert validate_comp_candidate(mini_card, "2024 Topps Allen & Ginter Mini #15 Shohei Ohtani")["is_valid"] is True
        assert validate_comp_candidate(mini_card, "2024 Topps Allen & Ginter #15 Shohei Ohtani")["is_valid"] is False

    def test_raw_vs_graded_and_exact_grade_parity(self, raw_base_card: dict):
        # Raw rejects ALL slabs
        for slab_title in (
            "2024 Topps #1 Ronald Acuna Jr PSA 10",
            "2024 Topps #1 Ronald Acuna Jr BGS 9.5",
            "2024 Topps #1 Ronald Acuna Jr SGC 10",
            "2024 Topps #1 Ronald Acuna Jr CGC 9.5",
            "2024 Topps #1 Ronald Acuna Jr BVG 8",
            "2024 Topps #1 Ronald Acuna Jr CSG 9",
            "2024 Topps #1 Ronald Acuna Jr HGA 9.5",
            "2024 Topps #1 Ronald Acuna Jr TAG 10",
            "2024 Topps #1 Ronald Acuna Jr GEM MT 10",
            "2024 Topps #1 Ronald Acuna Jr Graded Slab",
            "2024 Topps #1 Ronald Acuna Jr Beckett 9.5",
        ):
            res = validate_comp_candidate(raw_base_card, slab_title)
            assert res["is_valid"] is False
            assert "graded_slab_on_raw_target" in res["rejection_reasons"]

        # Graded PSA 10 on Card #10: PSA 8 must NOT falsely match PSA 10!
        psa10_card = {
            "Set": "2024 Topps",
            "Subset": "Base",
            "Card Number": "10",
            "Player": "Aaron Judge",
            "Is_Graded": "True",
            "Grading_Company": "PSA",
            "Graded_Grade": "10",
        }
        assert validate_comp_candidate(psa10_card, "2024 Topps #10 Aaron Judge PSA 10")["is_valid"] is True
        assert validate_comp_candidate(psa10_card, "2024 Topps #10 Aaron Judge PSA GEM MT 10")["is_valid"] is True
        assert validate_comp_candidate(psa10_card, "2024 Topps #10 Aaron Judge PSA 8")["is_valid"] is False
        assert validate_comp_candidate(psa10_card, "2024 Topps #10 Aaron Judge PSA 9")["is_valid"] is False
        assert validate_comp_candidate(psa10_card, "2024 Topps #10 Aaron Judge BGS 10")["is_valid"] is False
        assert validate_comp_candidate(psa10_card, "2024 Topps #10 Aaron Judge")["is_valid"] is False

        # BGS 9 must NOT match BGS 9.5
        bgs9_card = {**psa10_card, "Grading_Company": "BGS", "Graded_Grade": "9"}
        assert validate_comp_candidate(bgs9_card, "2024 Topps #10 Aaron Judge BGS 9.5")["is_valid"] is False
        assert validate_comp_candidate(bgs9_card, "2024 Topps #10 Aaron Judge BGS 9")["is_valid"] is True

        # Helper extraction sanity
        assert extract_grader_grade_pairs("2024 Topps #10 Judge PSA 8") == [("PSA", "8")]
        assert extract_serial_denominators("05/12/2024 Topps #1 Judge 3/25") == {"25"}


# ==============================================================================
# 3. audit_inventory_comp_accuracy
# ==============================================================================
class TestAuditInventoryCompAccuracy:
    def test_audit_detects_missing_inversions_stale_and_unvalidated(self):
        ref_now = datetime(2026, 6, 1, 12, 0, 0)
        records = [
            # 1. Clean raw card
            {
                "SKU": "0000001",
                "Player": "Aaron Judge",
                "Set": "2024 Topps",
                "Is_Graded": "False",
                "Ungraded": "5.00",
                "PSA_10": "45.00",
                "Grade_9": "15.00",
                "Valuation_Source": "Verified Median Comp",
                "Last_Updated": "2026-05-25 10:00:00",
            },
            # 2. Missing value
            {
                "SKU": "0000002",
                "Player": "Shohei Ohtani",
                "Set": "2024 Topps",
                "Is_Graded": "False",
                "Ungraded": "",
                "Valuation_Source": "Uncomped",
                "Last_Updated": "2026-05-25 10:00:00",
            },
            # 3. Raw > PSA 10 inversion + stale (>45d)
            {
                "SKU": "0000003",
                "Player": "Juan Soto",
                "Set": "2024 Topps",
                "Is_Graded": "False",
                "Ungraded": "30.00",
                "PSA_10": "20.00",
                "Valuation_Source": "Verified SCP Exact",
                "Last_Updated": "2026-03-01 10:00:00",
            },
            # 4. Unvalidated proxy source
            {
                "SKU": "0000004",
                "Player": "Mookie Betts",
                "Set": "2024 Topps",
                "Is_Graded": "False",
                "Ungraded": "4.00",
                "PSA_10": "35.00",
                "Valuation_Source": "Estimated Proxy",
                "Last_Updated": "2026-05-28 10:00:00",
            },
        ]

        report = audit_inventory_comp_accuracy(records, stale_days=45, now=ref_now)
        assert report["total_cards"] == 4
        assert report["validated_count"] == 1
        assert report["missing_value_count"] == 1
        assert report["inversion_count"] == 1
        assert report["stale_count"] == 1
        assert report["unvalidated_source_count"] == 1
        assert report["health_score"] == 25.0
        issue_types = {w["issue_type"] for w in report["warnings"]}
        assert issue_types == {
            "missing_value",
            "raw_graded_inversion",
            "stale_comp",
            "unvalidated_source",
        }


# ==============================================================================
# 4. Hardened Core/market_engine.py — is_comp_listing_exact_match
# ==============================================================================
class TestMarketEngineHardening:
    def test_grade_regex_does_not_match_card_number_or_serial(self):
        # Card #10 with PSA 8 must NOT match expected PSA 10
        ok, reason = is_comp_listing_exact_match(
            "2024 Topps #10 Aaron Judge PSA 8",
            set_name="2024 Topps",
            subset_name="Base",
            card_number="10",
            player_name="Aaron Judge",
            expected_raw=False,
            expected_grader="PSA",
            expected_grade="10",
        )
        assert ok is False
        assert reason == "grade_mismatch"

        # Serial 3/10 with PSA 8 must NOT match expected PSA 10
        ok2, reason2 = is_comp_listing_exact_match(
            "2024 Topps Chrome #1 Aaron Judge 3/10 PSA 8",
            set_name="2024 Topps Chrome",
            subset_name="Base",
            card_number="1",
            player_name="Aaron Judge",
            print_run="10",
            expected_raw=False,
            expected_grader="PSA",
            expected_grade="10",
        )
        assert ok2 is False
        assert reason2 == "grade_mismatch"

        # BGS 9.5 must NOT match expected BGS 9
        ok3, reason3 = is_comp_listing_exact_match(
            "2024 Topps #10 Aaron Judge BGS 9.5",
            set_name="2024 Topps",
            subset_name="Base",
            card_number="10",
            player_name="Aaron Judge",
            expected_raw=False,
            expected_grader="BGS",
            expected_grade="9",
        )
        assert ok3 is False
        assert reason3 == "grade_mismatch"

        # Exact PSA 10 passes
        ok4, reason4 = is_comp_listing_exact_match(
            "2024 Topps #10 Aaron Judge PSA GEM MT 10",
            set_name="2024 Topps",
            subset_name="Base",
            card_number="10",
            player_name="Aaron Judge",
            expected_raw=False,
            expected_grader="PSA",
            expected_grade="10",
        )
        assert ok4 is True
        assert reason4 == ""

    def test_card_number_does_not_match_serial_fraction_or_grade(self):
        # Card #1 must NOT match serial 1/25 on card #99
        ok, reason = is_comp_listing_exact_match(
            "2024 Topps #99 Aaron Judge 1/25",
            set_name="2024 Topps",
            subset_name="Base",
            card_number="1",
            player_name="Aaron Judge",
            print_run="25",
            expected_raw=True,
        )
        assert ok is False
        assert reason == "card_number_mismatch"

        # Card #10 must NOT match PSA 10 on card #99
        ok2, reason2 = is_comp_listing_exact_match(
            "2024 Topps #99 Aaron Judge PSA 10",
            set_name="2024 Topps",
            subset_name="Base",
            card_number="10",
            player_name="Aaron Judge",
            expected_raw=False,
            expected_grader="PSA",
            expected_grade="10",
        )
        assert ok2 is False
        assert reason2 == "card_number_mismatch"

    def test_slab_tokens_mini_oversized_and_numbered_print_run(self):
        for slab in ("TAG 10", "HGA 9.5", "CSG 9", "Beckett 9.5"):
            ok, reason = is_comp_listing_exact_match(
                f"2024 Topps #1 Aaron Judge {slab}",
                set_name="2024 Topps",
                subset_name="Base",
                card_number="1",
                player_name="Aaron Judge",
                expected_raw=True,
            )
            assert ok is False
            assert reason == "graded_slab"

        # Base rejects Mini and Oversized
        for variant in ("Mini", "Oversized"):
            ok, reason = is_comp_listing_exact_match(
                f"2024 Topps #1 Aaron Judge {variant}",
                set_name="2024 Topps",
                subset_name="Base",
                card_number="1",
                player_name="Aaron Judge",
                expected_raw=True,
            )
            assert ok is False
            assert reason.startswith("non_base_token:")

        # Numbered /25 rejects unnumbered listing
        ok_unnum, reason_unnum = is_comp_listing_exact_match(
            "2024 Topps Orange #1 Aaron Judge",
            set_name="2024 Topps",
            subset_name="Orange",
            card_number="1",
            player_name="Aaron Judge",
            print_run="25",
            expected_raw=True,
        )
        assert ok_unnum is False
        assert reason_unnum == "print_run_mismatch"


# ==============================================================================
# 5. Core/sales_engine.py — refresh_single_card_valuation (Mocked Offline)
# ==============================================================================
class TestRefreshSingleCardValuation:
    def test_raw_card_valuation_filters_mismatches_and_computes_trimmed_median(self, tmp_path: Path):
        sources = load_comp_sources(path=tmp_path / "comp_sources.json")
        card = {
            "Set": "2024 Topps",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Is_Graded": "False",
        }

        def fake_fetcher(source: dict, search_url: str, target_card: dict) -> list[dict]:
            if source["id"] == "sportscardspro":
                return [
                    {"title": "2024 Topps #1 Aaron Judge", "price": 5.00, "url": "https://scp/1"},
                    {"title": "2024 Topps #1 Aaron Judge", "price": 6.00, "url": "https://scp/2"},
                    {"title": "2024 Topps #1 Aaron Judge", "price": 5.50, "url": "https://scp/3"},
                    # Mismatches that must be rejected:
                    {"title": "2024 Topps #10 Aaron Judge", "price": 50.00, "url": "https://scp/bad1"},
                    {"title": "2024 Topps #1 Aaron Judge Auto /25", "price": 250.00, "url": "https://scp/bad2"},
                    {"title": "2024 Topps #1 Aaron Judge Lot of 10 Cards", "price": 40.00, "url": "https://scp/bad3"},
                    # Graded comps captured into PSA / BGS buckets:
                    {"title": "2024 Topps #1 Aaron Judge PSA 10", "price": 45.00, "url": "https://scp/psa1"},
                    {"title": "2024 Topps #1 Aaron Judge BGS 9.5", "price": 32.00, "url": "https://scp/bgs1"},
                ]
            return []

        fixed_now = datetime(2026, 6, 1, 14, 30, 0)
        res = refresh_single_card_valuation(card, sources=sources, fetcher=fake_fetcher, now=fixed_now)

        assert res["value_kind"] == "raw"
        assert res["raw_value"] == 5.5
        assert res["active_value"] == 5.5
        assert res["psa_value"] == 45.0
        assert res["bgs_value"] == 32.0
        assert res["source"] == "SportsCardsPro"
        assert res["refreshed_at"] == "2026-06-01T14:30:00"
        assert len(res["matched_comps"]) == 5
        assert len(res["rejected_comps"]) == 3
        assert len(res["sources_checked"]) == 6

    def test_graded_card_valuation_enforces_exact_grade_and_offline_default(self, tmp_path: Path):
        sources = load_comp_sources(path=tmp_path / "comp_sources.json")
        card = {
            "Set": "2024 Topps",
            "Subset": "Base",
            "Card Number": "10",
            "Player": "Aaron Judge",
            "Is_Graded": "True",
            "Grading_Company": "PSA",
            "Graded_Grade": "10",
        }

        def fake_fetcher(source: dict, search_url: str, target_card: dict) -> list[dict]:
            if source["id"] == "psa_price_guide":
                return [
                    {"title": "2024 Topps #10 Aaron Judge PSA 10", "price": 60.00},
                    {"title": "2024 Topps #10 Aaron Judge PSA GEM MT 10", "price": 64.00},
                    # Must be rejected (wrong grade on card #10):
                    {"title": "2024 Topps #10 Aaron Judge PSA 8", "price": 12.00},
                ]
            return []

        res = refresh_single_card_valuation(card, sources=sources, fetcher=fake_fetcher)
        assert res["value_kind"] == "graded"
        assert res["psa_value"] == 62.0
        assert res["active_value"] == 62.0
        assert res["raw_value"] is None
        assert res["source"] == "PSA Price Guide"
        assert len(res["matched_comps"]) == 2
        assert len(res["rejected_comps"]) == 1

        # Offline safety when fetcher is None
        res_offline = refresh_single_card_valuation(card, sources=sources, fetcher=None)
        assert res_offline["active_value"] is None
        assert res_offline["source"] == "Uncomped"
        assert res_offline["matched_comps"] == []


# ==============================================================================
# 6. Unified Smart Token-Set Variant Matcher & Word-Boundary Safety
# ==============================================================================
class TestVariantTokenMatcher:
    def test_variant_token_normalization_and_comparison_matrix(self):
        from Core.comp_validator import compare_variant_tokens, normalize_variant_tokens

        # 1. Mini vs [Mini] -> EXACT
        res_mini = compare_variant_tokens("Mini", "[Mini]")
        assert res_mini["is_match"] is True
        assert res_mini["match_kind"] == "EXACT"
        assert res_mini["extra_tokens"] == set()
        assert res_mini["missing_tokens"] == set()

        # 2. Mini vs [Mini Stained Glass] -> MISMATCH with extra_tokens
        res_sg = compare_variant_tokens("Mini", "[Mini Stained Glass]")
        assert res_sg["is_match"] is False
        assert res_sg["match_kind"] == "MISMATCH"
        assert {"stained", "glass"}.issubset(res_sg["extra_tokens"])

        # 3. Mini vs [Gold Mini Chrome] /50 -> MISMATCH on extra tokens AND print run
        res_gmc = compare_variant_tokens("Mini", "[Gold Mini Chrome] /50")
        assert res_gmc["is_match"] is False
        assert res_gmc["match_kind"] == "MISMATCH"
        assert {"gold", "chrome"}.issubset(res_gmc["extra_tokens"])
        assert "unexpected_print_run:/50" in res_gmc["reason"]

        # 4. X-Fractor vs [X-Fractors] -> EXACT
        res_xf = compare_variant_tokens("X-Fractor", "[X-Fractors]")
        assert res_xf["is_match"] is True
        assert res_xf["match_kind"] == "EXACT"
        assert normalize_variant_tokens("X-Fractor") == frozenset({"xfractor"})
        assert normalize_variant_tokens("[X-Fractors]") == frozenset({"xfractor"})

        # 5. Light Blue Foil vs [2025 Stadium Club Light Blue Foil] (with set context) -> EXACT
        res_lbf = compare_variant_tokens(
            "Light Blue Foil",
            "[2025 Stadium Club Light Blue Foil]",
            context={"set": "2025 Topps Stadium Club"},
        )
        assert res_lbf["is_match"] is True
        assert res_lbf["match_kind"] == "EXACT"
        assert res_lbf["candidate_tokens"] == {"light", "blue", "foil"}

        # 6. Base Rainbow Foil - Yellow vs [Base Yellow Rainbow Foil] -> EXACT
        res_rfy = compare_variant_tokens("Base Rainbow Foil - Yellow", "[Base Yellow Rainbow Foil]")
        assert res_rfy["is_match"] is True
        assert res_rfy["match_kind"] == "EXACT"
        assert res_rfy["target_tokens"] == {"rainbow", "foil", "yellow"}

        # 7. Mini A&G Back vs [Mini] -> MISMATCH (preserves ag + back!)
        res_ag = compare_variant_tokens(
            "Mini A&G Back",
            "[Mini]",
            context={"set": "2026 Topps Allen & Ginter Baseball"},
        )
        assert res_ag["is_match"] is False
        assert {"ag", "back"}.issubset(res_ag["missing_tokens"])

        # 8. Mini Black Border vs [Mini Gold Border] -> MISMATCH (preserves border!)
        res_bb = compare_variant_tokens("Mini Black Border", "[Mini Gold Border]")
        assert res_bb["is_match"] is False
        assert res_bb["extra_tokens"] == {"gold"}
        assert res_bb["missing_tokens"] == {"black"}

        # 9. Base / Base Set / "" all normalize to empty frozenset
        assert normalize_variant_tokens("Base") == frozenset()
        assert normalize_variant_tokens("Base Set") == frozenset()
        assert normalize_variant_tokens("") == frozenset()

    def test_word_boundary_safety_red_vs_bordered_and_rip_vs_pinstripe(self):
        from Core.comp_validator import _contains_token_phrase, compare_variant_tokens

        # "red" must NOT match "bordered"; "rip" must NOT match "pinstripe"
        assert _contains_token_phrase("Mini Black Bordered", "red") is False
        assert _contains_token_phrase("Yankees Pinstripe Jersey", "rip") is False
        assert _contains_token_phrase("Mini Rip Card", "rip") is True

        # Black Bordered matches Black Border (singularized), NOT Red
        assert compare_variant_tokens("Mini Black Border", "Mini Black Bordered")["is_match"] is True
        assert compare_variant_tokens("Red", "Black Bordered")["is_match"] is False
        assert compare_variant_tokens("Rip", "Pinstripe")["is_match"] is False

        # validate_comp_candidate rejects Mini Stained Glass and Mini A&G Back when target is Mini
        mini_olson = {
            "Set": "2026 Topps Allen & Ginter Baseball",
            "Subset": "Mini",
            "Card Number": "254",
            "Player": "Matt Olson",
        }
        assert validate_comp_candidate(
            mini_olson, "2026 Topps Allen & Ginter Matt Olson [Mini Stained Glass] #254"
        )["is_valid"] is False
        assert validate_comp_candidate(
            mini_olson, "2026 Topps Allen & Ginter Matt Olson [Mini A&G Back] #254"
        )["is_valid"] is False
        assert validate_comp_candidate(
            mini_olson, "2026 Topps Allen & Ginter Matt Olson [Mini] #254"
        )["is_valid"] is True


# ==============================================================================
# 7. SportsCardsPro Slug/Search Rejection & Comp Provenance Capture
# ==============================================================================
class TestSportsCardsProMatchingAndProvenance:
    def test_slug_and_search_results_reject_mini_stained_glass(self, monkeypatch):
        import Core.market_engine as me

        bad_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-allen-&-ginter/matt-olson-mini-stained-glass-254"
        good_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-allen-&-ginter/matt-olson-mini-254"

        assert (
            me._classify_sportscardspro_slug_match(
                bad_url, "2026 Topps Allen & Ginter Baseball", "Mini", "254", "Matt Olson"
            )
            == "MISMATCH"
        )
        assert (
            me._classify_sportscardspro_slug_match(
                good_url, "2026 Topps Allen & Ginter Baseball", "Mini", "254", "Matt Olson"
            )
            == "EXACT"
        )

        # Search results HTML containing ONLY [Mini Stained Glass] must return None (no live HTTP!)
        monkeypatch.setattr(me, "_adaptive_http_get", lambda *a, **kw: None)
        search_html_bad = """
        <table>
          <tr>
            <td class="title"><a href="/game/baseball-cards-2026-topps-allen-&-ginter/matt-olson-mini-stained-glass-254">Matt Olson [Mini Stained Glass] #254</a></td>
            <td class="price">$178.25</td>
            <td class="price">$250.00</td>
            <td class="price">$400.00</td>
          </tr>
        </table>
        """
        res_bad = me._parse_sportscardspro_search_results(
            search_html_bad,
            set_name="2026 Topps Allen & Ginter Baseball",
            card_number="254",
            player_name="Matt Olson",
            subset_name="Mini",
            headers={},
        )
        assert res_bad is None

        # Even if slug looked clean, [Mini Stained Glass] bracket in row title must be rejected
        search_html_bracket_bad = """
        <table>
          <tr>
            <td class="title"><a href="/game/baseball-cards-2026-topps-allen-&-ginter/matt-olson-mini-254">Matt Olson [Mini Stained Glass] #254</a></td>
            <td class="price">$178.25</td>
          </tr>
        </table>
        """
        res_bracket_bad = me._parse_sportscardspro_search_results(
            search_html_bracket_bad,
            set_name="2026 Topps Allen & Ginter Baseball",
            card_number="254",
            player_name="Matt Olson",
            subset_name="Mini",
            headers={},
        )
        assert res_bracket_bad is None

        # Clean [Mini] row returns inline match cleanly
        search_html_good = """
        <table>
          <tr>
            <td class="title"><a href="/game/baseball-cards-2026-topps-allen-&-ginter/matt-olson-mini-254">Matt Olson [Mini] #254</a></td>
            <td class="price">$2.50</td>
            <td class="price">$12.00</td>
            <td class="price">$30.00</td>
          </tr>
        </table>
        """
        res_good = me._parse_sportscardspro_search_results(
            search_html_good,
            set_name="2026 Topps Allen & Ginter Baseball",
            card_number="254",
            player_name="Matt Olson",
            subset_name="Mini",
            headers={},
        )
        assert res_good is not None
        assert res_good["Ungraded"] == "2.50"
        assert res_good["direct_url"] == good_url

    def test_parse_html_captures_comps_used_and_provenance_roundtrip(self, tmp_path: Path):
        import Core.market_engine as me
        from Core.comp_provenance import (
            get_card_provenance,
            prune_comp_provenance,
            upsert_card_provenance,
        )

        html = """
        <html>
          <head><title>Aaron Judge #1 - 2024 Topps</title></head>
          <body>
            <h1>2024 Topps Aaron Judge #1</h1>
            <table>
              <tr>
                <td id="used_price"><span class="price">$5.00</span></td>
                <td id="graded_price"><span class="price">$18.00</span></td>
                <td id="manual_only_price"><span class="price">$45.00</span></td>
              </tr>
            </table>
            <table id="completed-auctions-used">
              <tr>
                <td class="date">2026-05-10</td>
                <td class="title"><a href="/ebay/item/111">2024 Topps #1 Aaron Judge</a></td>
                <td class="numeric">$4.50</td>
              </tr>
              <tr>
                <td class="date">2026-05-18</td>
                <td class="title"><a href="https://www.ebay.com/itm/222">2024 Topps #1 Aaron Judge</a></td>
                <td class="numeric">$5.50</td>
              </tr>
              <tr>
                <td class="date">2026-05-19</td>
                <td class="title"><a href="https://www.ebay.com/itm/bad">2024 Topps #1 Aaron Judge Gold /2024</a></td>
                <td class="numeric">$99.00</td>
              </tr>
            </table>
            <table id="completed-auctions-manual-only">
              <tr>
                <td class="date">2026-05-20</td>
                <td class="title"><a href="https://www.ebay.com/itm/333">2024 Topps #1 Aaron Judge PSA 10</a></td>
                <td class="numeric">$48.00</td>
              </tr>
            </table>
          </body>
        </html>
        """
        direct_u = "https://www.sportscardspro.com/game/baseball-cards-2024-topps/aaron-judge-1"
        parsed = me._parse_sportscardspro_html(
            html,
            url=direct_u,
            set_name="2024 Topps",
            subset_name="Base",
            card_number="1",
            player_name="Aaron Judge",
        )
        assert parsed is not None
        assert parsed["Valuation_Source"] == "Verified Median Comp"
        assert parsed["Ungraded"] == "5.00"
        assert parsed["PSA_10"] == "48.00"
        assert parsed["matched_title"] == "2024 Topps Aaron Judge #1"
        assert parsed["direct_url"] == direct_u
        assert parsed["match_kind"] == "VERIFIED_MEDIAN"
        assert len(parsed["comps_used"]) == 3
        # Sorted newest date first
        assert parsed["comps_used"][0]["date"] == "2026-05-20"
        assert parsed["comps_used"][0]["grade_bucket"] == "PSA 10"
        assert parsed["comps_used"][0]["source"] == "SportsCardsPro"
        assert parsed["comps_used"][2]["url"] == "https://www.sportscardspro.com/ebay/item/111"
        assert "sportscardspro" in parsed["source_quotes"]
        assert parsed["source_quotes"]["sportscardspro"]["comp_count"] == 3

        # Atomic store round-trip + card_key fallback + source merging + prune
        prov_path = tmp_path / "comp_provenance.json"
        ck = me.build_comp_key("2024 Topps", "Base", "1", "Aaron Judge")
        card_key = "2024 topps|base|1|aaron judge|"
        upsert_card_provenance(
            ck,
            parsed["source_quotes"],
            parsed["comps_used"],
            card_key=card_key,
            matched_title=parsed["matched_title"],
            direct_url=direct_u,
            match_kind=parsed["match_kind"],
            path=prov_path,
        )
        # Merge a second source quote without clobbering sportscardspro
        upsert_card_provenance(
            ck,
            [{"source_id": "130point", "source_name": "130point", "raw_value": 5.25, "direct_url": "https://130point.com/x", "comp_count": 2}],
            parsed["comps_used"],
            path=prov_path,
        )
        got_by_ck = get_card_provenance(ck, path=prov_path)
        assert got_by_ck is not None
        assert set(got_by_ck["source_quotes"].keys()) == {"sportscardspro", "130point"}
        assert got_by_ck["source_quotes"]["130point"]["raw_value"] == 5.25

        got_by_card_key = get_card_provenance("", card_key=card_key, path=prov_path)
        assert got_by_card_key is not None
        assert got_by_card_key["comp_key"] == ck

        # Add a second entry and prune it
        ck2 = me.build_comp_key("2026 Topps Allen & Ginter Baseball", "Mini", "254", "Matt Olson")
        upsert_card_provenance(ck2, {}, [], path=prov_path)
        removed = prune_comp_provenance({ck}, path=prov_path)
        assert removed == 1
        assert get_card_provenance(ck2, path=prov_path) is None
        assert get_card_provenance(ck, path=prov_path) is not None


# ==============================================================================
# 8. Audit Modal Real Inventory.csv Columns, Overrides, Freshness & Siblings
# ==============================================================================
class TestAuditInventoryRealColumnsAndSiblings:
    def test_audit_reads_inventory_columns_overrides_freshness_and_siblings(self):
        import Core.market_engine as me

        ref_now = datetime(2026, 6, 1, 12, 0, 0)
        judge_ck = me.build_comp_key("2025 Topps", "Base", "1", "Aaron Judge")
        soto_ck = me.build_comp_key("2025 Topps", "Base", "2", "Juan Soto")

        records = [
            # Copy 1 of Aaron Judge — valued via Inventory.csv Raw_Price
            {
                "SKU": "SKU-JUDGE-1",
                "Set": "2025 Topps",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Aaron Judge",
                "Status": "In Stock",
                "Is_Graded": "False",
                "Raw_Price": "4.50",
                "PSA_9_Price": "15.00",
                "PSA_10_Price": "45.00",
                "Valuation_Source": "Verified Median Comp",
            },
            # Copy 2 of Aaron Judge — unvalued sibling -> missing_value + SIBLING_UNALLOCATED
            {
                "SKU": "SKU-JUDGE-2",
                "Set": "2025 Topps",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Aaron Judge",
                "Status": "In Stock",
                "Is_Graded": "False",
                "Raw_Price": "",
                "Valuation_Source": "Uncomped",
            },
            # Juan Soto — valued but stale in market_comps_by_key (>45d)
            {
                "SKU": "SKU-SOTO-1",
                "Set": "2025 Topps",
                "Subset": "Base",
                "Card Number": "2",
                "Player": "Juan Soto",
                "Status": "In Stock",
                "Is_Graded": "False",
                "Raw_Price": "3.00",
                "PSA_10_Price": "30.00",
                "Valuation_Source": "Verified SCP Exact",
            },
            # Shohei Ohtani — blank Raw_Price on CSV, but valued via manual override!
            {
                "SKU": "SKU-OHTANI-1",
                "Set": "2025 Topps",
                "Subset": "Base",
                "Card Number": "17",
                "Player": "Shohei Ohtani",
                "Status": "In Stock",
                "Is_Graded": "False",
                "Raw_Price": "",
                "Valuation_Source": "Uncomped",
            },
        ]

        overrides = {
            "manual_values": {
                "SKU-OHTANI-1": {
                    "sku": "SKU-OHTANI-1",
                    "amount": 12.50,
                    "grade_context": "raw",
                    "source": "Manual Entry",
                    "updated_at": "2026-05-30T10:00:00",
                }
            },
            "custom_comps": {},
        }
        market_comps_by_key = {
            judge_ck: {"Last_Updated": "2026-05-29 12:00"},
            soto_ck: {"Last_Updated": "2026-03-01 12:00"},
        }

        report = audit_inventory_comp_accuracy(
            records,
            stale_days=45,
            now=ref_now,
            overrides=overrides,
            market_comps_by_key=market_comps_by_key,
        )

        assert report["total_cards"] == 4
        # Judge-1 and Ohtani-1 (via override) are clean -> 2/4 = 50.0%
        assert report["validated_count"] == 2
        assert report["health_score"] == 50.0
        assert report["missing_value_count"] == 1
        assert report["stale_count"] == 1
        assert report["sibling_unallocated_count"] == 1

        sib_warns = [w for w in report["warnings"] if w["issue_type"] == "SIBLING_UNALLOCATED"]
        assert len(sib_warns) == 1
        sw = sib_warns[0]
        assert sw["sku"] == "SKU-JUDGE-2"
        assert sw["set_name"] == "2025 Topps"
        assert sw["set"] == "2025 Topps"
        assert sw["card_number"] == "1"
        assert sw["player"] == "Aaron Judge"
        assert sw["severity"] == "warning"

        for w in report["warnings"]:
            assert {"sku", "set_name", "set", "card_number", "player", "subset", "issue_type", "severity", "message"}.issubset(w.keys())


# ==============================================================================
# 9. Purge Poisoned Comps & Bulk Refresh Modes (Offline / Mocked)
# ==============================================================================
class TestPurgeAndBulkRefreshModes:
    def test_purge_evicts_poisoned_mini_stained_glass_and_prunes_provenance(self, tmp_path: Path, monkeypatch):
        import pandas as pd
        import Core.config as cfg
        import Core.market_engine as me
        from Core.comp_provenance import get_card_provenance, upsert_card_provenance

        data_dir = tmp_path / "Data"
        data_dir.mkdir(parents=True, exist_ok=True)
        comps_csv = data_dir / "Market_Comps.csv"
        hist_csv = data_dir / "Collection_Value_History.csv"
        tiers_json = tmp_path / "grading_tiers.json"
        settings_json = tmp_path / "market_settings.json"
        pricing_json = tmp_path / "pricing_cfg.json"

        monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
        monkeypatch.setattr(me, "MARKET_COMPS_CACHE_FILE", comps_csv)
        monkeypatch.setattr(me, "COLLECTION_HISTORY_FILE", hist_csv)
        monkeypatch.setattr(me, "GRADING_TIERS_CACHE_FILE", tiers_json)
        monkeypatch.setattr(me, "MARKET_SETTINGS_FILE", settings_json)
        monkeypatch.setattr(me, "EXPENSES_PRICING_CONFIG_FILE", pricing_json)
        monkeypatch.setattr(me, "ensure_directories", lambda: None)

        bad_ck = me.build_comp_key("2026 Topps Allen & Ginter Baseball", "Mini", "254", "Matt Olson")
        good_ck = me.build_comp_key("2024 Topps", "Base", "1", "Aaron Judge")

        poisoned_df = pd.DataFrame(
            [
                {
                    "Comp_Key": bad_ck,
                    "Set": "2026 Topps Allen & Ginter Baseball",
                    "Subset": "Mini",
                    "Card Number": "254",
                    "Player": "Matt Olson",
                    "Print Run": "",
                    "Ungraded": "178.25",
                    "Valuation_Source": "Verified SCP Exact",
                    "Card_URL": "https://www.sportscardspro.com/game/baseball-cards-2026-topps-allen-&-ginter/matt-olson-mini-stained-glass-254",
                    "Source_URL": "https://www.sportscardspro.com/game/baseball-cards-2026-topps-allen-&-ginter/matt-olson-mini-stained-glass-254",
                    "Last_Updated": "2026-05-30 10:00",
                },
                {
                    "Comp_Key": good_ck,
                    "Set": "2024 Topps",
                    "Subset": "Base",
                    "Card Number": "1",
                    "Player": "Aaron Judge",
                    "Print Run": "",
                    "Ungraded": "5.00",
                    "Valuation_Source": "Verified SCP Exact",
                    "Card_URL": "https://www.sportscardspro.com/game/baseball-cards-2024-topps/aaron-judge-1",
                    "Source_URL": "https://www.sportscardspro.com/game/baseball-cards-2024-topps/aaron-judge-1",
                    "Last_Updated": "2026-05-30 10:00",
                },
            ]
        )
        me.save_market_comps_cache(poisoned_df)

        # Seed provenance for both keys
        upsert_card_provenance(bad_ck, {"sportscardspro": {"source_id": "sportscardspro", "raw_value": 178.25}}, [])
        upsert_card_provenance(good_ck, {"sportscardspro": {"source_id": "sportscardspro", "raw_value": 5.00}}, [])

        inv_df = pd.DataFrame(
            [
                {
                    "SKU": "SKU-OLSON",
                    "Set": "2026 Topps Allen & Ginter Baseball",
                    "Subset": "Mini",
                    "Card Number": "254",
                    "Player": "Matt Olson",
                    "Print Run": "",
                    "Raw_Price": "178.25",
                    "Valuation_Source": "Verified SCP Exact",
                    "Status": "In Stock",
                },
                {
                    "SKU": "SKU-JUDGE",
                    "Set": "2024 Topps",
                    "Subset": "Base",
                    "Card Number": "1",
                    "Player": "Aaron Judge",
                    "Print Run": "",
                    "Raw_Price": "5.00",
                    "Valuation_Source": "Verified SCP Exact",
                    "Status": "In Stock",
                },
            ]
        )

        updated_inv, reset_count = me.purge_mismatched_comps_and_recalculate_inventory(inv_df)
        assert reset_count == 1
        olson_row = updated_inv.loc[updated_inv["SKU"] == "SKU-OLSON"].iloc[0]
        assert olson_row["Valuation_Source"] == "Uncomped"
        assert str(olson_row["Raw_Price"]).strip() in ("", "0", "0.0", "0.00")

        # Poisoned provenance pruned; good provenance preserved
        assert get_card_provenance(bad_ck) is None
        assert get_card_provenance(good_ck) is not None

    def test_refresh_inventory_unvalued_only_force_refresh_and_sibling_propagation(self, tmp_path: Path, monkeypatch):
        import pandas as pd
        import Core.config as cfg
        import Core.market_engine as me
        from Core.comp_provenance import get_card_provenance

        data_dir = tmp_path / "Data"
        data_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
        monkeypatch.setattr(me, "MARKET_COMPS_CACHE_FILE", data_dir / "Market_Comps.csv")
        monkeypatch.setattr(me, "COLLECTION_HISTORY_FILE", data_dir / "Collection_Value_History.csv")
        monkeypatch.setattr(me, "GRADING_TIERS_CACHE_FILE", tmp_path / "grading_tiers.json")
        monkeypatch.setattr(me, "MARKET_SETTINGS_FILE", tmp_path / "market_settings.json")
        monkeypatch.setattr(me, "MARKET_ALERTS_FILE", tmp_path / "market_alerts.json")
        monkeypatch.setattr(me, "EXPENSES_PRICING_CONFIG_FILE", tmp_path / "pricing_cfg.json")
        monkeypatch.setattr(me, "ensure_directories", lambda: None)

        # Ensure zero live HTTP requests can happen
        def _forbid_http(*args, **kwargs):
            raise AssertionError("Live HTTP call attempted during offline test!")

        monkeypatch.setattr(me, "_adaptive_http_get", _forbid_http)

        fetched_calls: list[str] = []

        def fake_fetch(set_name, subset_name, card_number, player_name, print_run="", fallback_raw_price=0.0):
            ck = me.build_comp_key(set_name, subset_name, card_number, player_name, print_run=print_run)
            fetched_calls.append(ck)
            price = "10.00" if "judge" in player_name.lower() else "7.50"
            return {
                "Comp_Key": ck,
                "Set": set_name,
                "Subset": subset_name,
                "Card Number": card_number,
                "Player": player_name,
                "Print Run": print_run,
                "Ungraded": price,
                "Grade_7": "12.00",
                "Grade_8": "15.00",
                "Grade_9": "25.00",
                "BGS_9_5": "40.00",
                "PSA_10": "60.00",
                "BGS_10": "80.00",
                "Sales_Volume": "live_scp",
                "Valuation_Source": "Verified Median Comp",
                "Comp_Count": "3",
                "Comp_Confidence": "High",
                "Card_URL": f"https://www.sportscardspro.com/game/baseball-cards-2025-topps/{player_name.lower().replace(' ', '-')}-{card_number}",
                "Comp_URL": "",
                "Source_URL": f"https://www.sportscardspro.com/game/baseball-cards-2025-topps/{player_name.lower().replace(' ', '-')}-{card_number}",
                "Last_Updated": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "comps_used": [{"title": f"{set_name} #{card_number} {player_name}", "price": float(price), "date": "2026-05-20", "grade_bucket": "Raw", "url": "https://ebay.com/1", "source": "SportsCardsPro"}],
                "direct_url": f"https://www.sportscardspro.com/game/baseball-cards-2025-topps/{player_name.lower().replace(' ', '-')}-{card_number}",
                "matched_title": f"{set_name} {player_name} #{card_number}",
                "match_kind": "VERIFIED_MEDIAN",
                "source_quotes": {"sportscardspro": {"source_id": "sportscardspro", "source_name": "SportsCardsPro", "raw_value": float(price), "comp_count": 1}},
            }

        monkeypatch.setattr(me, "fetch_card_market_comps", fake_fetch)

        inv_df = pd.DataFrame(
            [
                # Already valued card
                {
                    "SKU": "SKU-OHTANI-1",
                    "Set": "2025 Topps",
                    "Subset": "Base",
                    "Card Number": "17",
                    "Player": "Shohei Ohtani",
                    "Print Run": "",
                    "Raw_Price": "9.00",
                    "Valuation_Source": "Verified SCP Exact",
                    "Status": "In Stock",
                },
                # Two active siblings of Aaron Judge (one valued, one unvalued) + one Sold copy
                {
                    "SKU": "SKU-JUDGE-1",
                    "Set": "2025 Topps",
                    "Subset": "Base",
                    "Card Number": "1",
                    "Player": "Aaron Judge",
                    "Print Run": "",
                    "Raw_Price": "4.00",
                    "Valuation_Source": "Verified SCP Exact",
                    "Status": "In Stock",
                },
                {
                    "SKU": "SKU-JUDGE-2",
                    "Set": "2025 Topps",
                    "Subset": "Base",
                    "Card Number": "1",
                    "Player": "Aaron Judge",
                    "Print Run": "",
                    "Raw_Price": "",
                    "Valuation_Source": "Uncomped",
                    "Status": "In Stock",
                },
                {
                    "SKU": "SKU-JUDGE-SOLD",
                    "Set": "2025 Topps",
                    "Subset": "Base",
                    "Card Number": "1",
                    "Player": "Aaron Judge",
                    "Print Run": "",
                    "Raw_Price": "",
                    "Valuation_Source": "Uncomped",
                    "Status": "Sold",
                },
            ]
        )

        # 1. unvalued_only=True should fetch ONLY Judge (skipping already-valued Ohtani)
        #    and propagate to BOTH active Judge siblings while leaving Sold & Ohtani untouched!
        out_unval, _, _ = me.refresh_inventory_market_valuations(
            inv_df,
            fetch_live_web_comps=True,
            refresh_grading_tiers=False,
            unvalued_only=True,
        )
        judge_ck = me.build_comp_key("2025 Topps", "Base", "1", "Aaron Judge")
        ohtani_ck = me.build_comp_key("2025 Topps", "Base", "17", "Shohei Ohtani")
        assert fetched_calls == [judge_ck]

        assert out_unval.loc[out_unval["SKU"] == "SKU-OHTANI-1", "Raw_Price"].iloc[0] == "9.00"
        assert out_unval.loc[out_unval["SKU"] == "SKU-JUDGE-1", "Raw_Price"].iloc[0] == "10.00"
        assert out_unval.loc[out_unval["SKU"] == "SKU-JUDGE-2", "Raw_Price"].iloc[0] == "10.00"
        assert out_unval.loc[out_unval["SKU"] == "SKU-JUDGE-SOLD", "Raw_Price"].iloc[0] == ""
        assert get_card_provenance(judge_ck) is not None

        # 2. Without force_refresh, Judge is fresh today so only Ohtani is fetched on full refresh
        fetched_calls.clear()
        out_normal, _, _ = me.refresh_inventory_market_valuations(
            out_unval,
            fetch_live_web_comps=True,
            refresh_grading_tiers=False,
            unvalued_only=False,
            force_refresh=False,
        )
        assert fetched_calls == [ohtani_ck]

        # 3. With force_refresh=True, BOTH Judge and Ohtani bypass same-day cache and re-fetch!
        fetched_calls.clear()
        out_forced, _, _ = me.refresh_inventory_market_valuations(
            out_normal,
            fetch_live_web_comps=True,
            refresh_grading_tiers=False,
            unvalued_only=False,
            force_refresh=True,
        )
        assert set(fetched_calls) == {judge_ck, ohtani_ck}
        assert out_forced.loc[out_forced["SKU"] == "SKU-OHTANI-1", "Raw_Price"].iloc[0] == "7.50"


# ==============================================================================
# 10. Sprint A.5: SCP <set_slug> Hardening, Flagship Series-2, Blocklist & Pins
# ==============================================================================
class TestSprintA5SetSlugAndMatchControls:
    def test_set_slug_rejects_real_one_relic_for_base_and_accepts_series_2_and_true_relic(self):
        import Core.market_engine as me
        from Core.comp_validator import compare_sportscardspro_set_slug

        # 1. 2026 Topps Baseball Base #500 Shohei Ohtani REJECTS real-one-relic
        bad_relic_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-real-one-relic/shohei-ohtani-500"
        good_s2_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-series-2/shohei-ohtani-500"
        good_s1_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-series-1/aaron-judge-1"
        good_bare_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps/aaron-judge-1"

        cmp_bad = compare_sportscardspro_set_slug(
            "2026 Topps Baseball", "Base", "baseball-cards-2026-topps-real-one-relic"
        )
        assert cmp_bad["is_match"] is False
        assert cmp_bad["match_kind"] == "MISMATCH"
        assert {"real", "one", "relic"}.issubset(cmp_bad["extra_tokens"])

        assert (
            me._classify_sportscardspro_slug_match(
                bad_relic_url, "2026 Topps Baseball", "Base", "500", "Shohei Ohtani"
            )
            == "MISMATCH"
        )

        # 2. 2026 Topps Baseball Base #500 Shohei Ohtani ACCEPTS series-2 (and series-1 / bare flagship)
        cmp_s2 = compare_sportscardspro_set_slug(
            "2026 Topps Baseball", "Base", "baseball-cards-2026-topps-series-2"
        )
        assert cmp_s2["is_match"] is True
        assert cmp_s2["match_kind"] == "EXACT"
        assert (
            me._classify_sportscardspro_slug_match(
                good_s2_url, "2026 Topps Baseball", "Base", "500", "Shohei Ohtani"
            )
            == "EXACT"
        )
        assert (
            me._classify_sportscardspro_slug_match(
                good_s1_url, "2026 Topps Baseball", "Base", "1", "Aaron Judge"
            )
            == "EXACT"
        )
        assert (
            me._classify_sportscardspro_slug_match(
                good_bare_url, "2026 Topps Baseball", "Base", "1", "Aaron Judge"
            )
            == "EXACT"
        )

        # 3. 2026 Topps Baseball Real One Relic #500 Shohei Ohtani STILL ACCEPTS real-one-relic
        cmp_true_relic = compare_sportscardspro_set_slug(
            "2026 Topps Baseball", "Real One Relic", "baseball-cards-2026-topps-real-one-relic"
        )
        assert cmp_true_relic["is_match"] is True
        assert {"real", "one", "relic"}.issubset(cmp_true_relic["matched_subset_tokens"])
        assert (
            me._classify_sportscardspro_slug_match(
                bad_relic_url, "2026 Topps Baseball", "Real One Relic", "500", "Shohei Ohtani"
            )
            == "EXACT"
        )

        # 4. Other sub-product / insert / spin-off set_slugs must all hard-reject for Base
        for bad_slug in (
            "baseball-cards-2026-topps-update",
            "baseball-cards-2026-topps-chrome",
            "baseball-cards-2026-topps-heritage",
            "baseball-cards-2026-topps-holiday",
            "baseball-cards-2026-topps-celebracion",
            "baseball-cards-2026-topps-all-star",
            "baseball-cards-2026-topps-rookie-cup",
            "baseball-cards-2026-topps-silver-pack",
            "baseball-cards-2026-topps-1990",
            "baseball-cards-2026-topps-now",
            "baseball-cards-2026-topps-tier-one",
            "baseball-cards-2026-topps-autographs",
        ):
            res = compare_sportscardspro_set_slug("2026 Topps Baseball", "Base", bad_slug)
            assert res["is_match"] is False, f"Expected MISMATCH for {bad_slug}"

        # 5. Flagship candidate URL ordering: #500 tries series-2 first, #10 tries series-1 first
        cands_500 = me.build_sportscardspro_candidate_urls("2026 Topps Baseball", "Base", "500", "Shohei Ohtani")
        assert cands_500[0] == good_s2_url
        cands_10 = me.build_sportscardspro_candidate_urls("2026 Topps Baseball", "Base", "10", "Aaron Judge")
        assert cands_10[0] == "https://www.sportscardspro.com/game/baseball-cards-2026-topps-series-1/aaron-judge-10"

    def test_purge_evicts_real_one_relic_base_leak_and_preserves_pinned_cards_and_blocklist(
        self, tmp_path: Path, monkeypatch
    ):
        import pandas as pd
        import Core.config as cfg
        import Core.market_engine as me
        from Core.comp_provenance import (
            add_rejected_comp_url,
            get_pinned_comp_url,
            get_rejected_comp_urls,
            set_pinned_comp_url,
            upsert_card_provenance,
        )

        data_dir = tmp_path / "Data"
        data_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
        monkeypatch.setattr(me, "MARKET_COMPS_CACHE_FILE", data_dir / "Market_Comps.csv")
        monkeypatch.setattr(me, "COLLECTION_HISTORY_FILE", data_dir / "Collection_Value_History.csv")
        monkeypatch.setattr(me, "GRADING_TIERS_CACHE_FILE", tmp_path / "grading_tiers.json")
        monkeypatch.setattr(me, "MARKET_SETTINGS_FILE", tmp_path / "market_settings.json")
        monkeypatch.setattr(me, "EXPENSES_PRICING_CONFIG_FILE", tmp_path / "pricing_cfg.json")
        monkeypatch.setattr(me, "ensure_directories", lambda: None)

        ohtani_ck = me.build_comp_key("2026 Topps Baseball", "Base", "500", "Shohei Ohtani")
        cole_ck = me.build_comp_key("2026 Topps Baseball", "Base", "420", "Gerrit Cole")
        bad_ohtani_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-real-one-relic/shohei-ohtani-500"
        pinned_cole_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-custom-pin/gerrit-cole-420"

        # Seed Market_Comps.csv with a leaked real-one-relic Base card and a user-pinned card
        me.save_market_comps_cache(
            pd.DataFrame(
                [
                    {
                        "Comp_Key": ohtani_ck,
                        "Set": "2026 Topps Baseball",
                        "Subset": "Base",
                        "Card Number": "500",
                        "Player": "Shohei Ohtani",
                        "Print Run": "",
                        "Ungraded": "45.00",
                        "Valuation_Source": "Verified SCP Exact",
                        "Card_URL": bad_ohtani_url,
                        "Source_URL": bad_ohtani_url,
                        "Last_Updated": "2026-12-02 10:00",
                    },
                    {
                        "Comp_Key": cole_ck,
                        "Set": "2026 Topps Baseball",
                        "Subset": "Base",
                        "Card Number": "420",
                        "Player": "Gerrit Cole",
                        "Print Run": "",
                        "Ungraded": "3.25",
                        "Valuation_Source": "Pinned SCP Match",
                        "Card_URL": pinned_cole_url,
                        "Source_URL": pinned_cole_url,
                        "Last_Updated": "2026-12-02 10:00",
                    },
                ]
            )
        )

        # Persist a rejected URL on Ohtani and a pin on Cole
        add_rejected_comp_url(ohtani_ck, bad_ohtani_url)
        set_pinned_comp_url(cole_ck, pinned_cole_url)
        upsert_card_provenance(
            cole_ck,
            {"sportscardspro": {"source_id": "sportscardspro", "raw_value": 3.25, "direct_url": pinned_cole_url}},
            [],
            direct_url=pinned_cole_url,
            match_kind="PINNED_EXACT",
        )

        inv_df = pd.DataFrame(
            [
                {
                    "SKU": "SKU-OHTANI-500",
                    "Set": "2026 Topps Baseball",
                    "Subset": "Base",
                    "Card Number": "500",
                    "Player": "Shohei Ohtani",
                    "Print Run": "",
                    "Raw_Price": "45.00",
                    "Valuation_Source": "Verified SCP Exact",
                    "Status": "In Stock",
                },
                {
                    "SKU": "SKU-COLE-420",
                    "Set": "2026 Topps Baseball",
                    "Subset": "Base",
                    "Card Number": "420",
                    "Player": "Gerrit Cole",
                    "Print Run": "",
                    "Raw_Price": "3.25",
                    "Valuation_Source": "Pinned SCP Match",
                    "Status": "In Stock",
                },
            ]
        )

        updated_inv, reset_count = me.purge_mismatched_comps_and_recalculate_inventory(inv_df)
        assert reset_count == 1

        ohtani_row = updated_inv.loc[updated_inv["SKU"] == "SKU-OHTANI-500"].iloc[0]
        assert ohtani_row["Valuation_Source"] == "Uncomped"
        assert str(ohtani_row["Raw_Price"]).strip() == ""

        # Pinned Cole row is preserved!
        cole_row = updated_inv.loc[updated_inv["SKU"] == "SKU-COLE-420"].iloc[0]
        assert cole_row["Valuation_Source"] == "Pinned SCP Match"
        assert float(cole_row["Raw_Price"]) == 3.25

        # Both Ohtani's rejected_urls and Cole's pinned_url survive prune_comp_provenance
        assert get_rejected_comp_urls(ohtani_ck) == [bad_ohtani_url]
        assert get_pinned_comp_url(cole_ck) == pinned_cole_url

    def test_fetch_card_market_comps_honors_rejected_urls_and_pinned_url_offline(self, tmp_path: Path, monkeypatch):
        import Core.config as cfg
        import Core.market_engine as me

        data_dir = tmp_path / "Data"
        data_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(cfg, "DATA_DIR", data_dir)

        class _Resp:
            def __init__(self, status_code: int, text: str, url: str):
                self.status_code = status_code
                self.text = text
                self.url = url

        s2_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-series-2/shohei-ohtani-500"
        bare_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps/shohei-ohtani-500"
        pinned_url = "https://www.sportscardspro.com/game/baseball-cards-2026-topps-series-2/shohei-ohtani-500"

        html_page = """
        <html>
          <body>
            <h1>2026 Topps Series 2 Shohei Ohtani #500</h1>
            <table>
              <tr><th>Ungraded</th><th>Grade 9</th><th>PSA 10</th></tr>
              <tr>
                <td id="used_price"><span class="price">$4.25</span></td>
                <td id="graded_price"><span class="price">$16.00</span></td>
                <td id="manual_only_price"><span class="price">$42.00</span></td>
              </tr>
            </table>
            <table id="completed-auctions-used">
              <tr>
                <td class="date">2026-11-30</td>
                <td class="title"><a href="https://www.ebay.com/itm/9001">2026 Topps Series 2 #500 Shohei Ohtani</a></td>
                <td class="numeric">$4.50</td>
              </tr>
            </table>
          </body>
        </html>
        """

        requested_urls: list[str] = []

        def fake_http_get(url: str, headers=None):
            requested_urls.append(url)
            if url == bare_url:
                return _Resp(200, html_page, bare_url)
            if url == pinned_url:
                return _Resp(200, html_page, pinned_url)
            return _Resp(404, "", url)

        # 1. When series-2 URL is in rejected_urls, fetcher skips it and falls through to bare_url
        res_skip = me.fetch_card_market_comps(
            "2026 Topps Baseball",
            "Base",
            "500",
            "Shohei Ohtani",
            rejected_urls={s2_url},
            http_get=fake_http_get,
        )
        assert s2_url not in requested_urls
        assert bare_url in requested_urls
        assert res_skip["Ungraded"] == "4.50"
        assert res_skip["Card_URL"] == bare_url

        # 2. When pinned_url is set, fetch_valuation_from_pinned_url stamps Pinned SCP Match directly
        requested_urls.clear()
        res_pin = me.fetch_card_market_comps(
            "2026 Topps Baseball",
            "Base",
            "500",
            "Shohei Ohtani",
            pinned_url=pinned_url,
            http_get=fake_http_get,
        )
        assert requested_urls == [pinned_url]
        assert res_pin["Valuation_Source"] == "Pinned SCP Match"
        assert res_pin["Card_URL"] == pinned_url
        assert res_pin["Ungraded"] == "4.50"
        assert len(res_pin["comps_used"]) == 1

    def test_scp_2026_div_wrapper_tables_and_uncomped_live_fallback(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        import Core.market_engine as me
        import Core.sales_engine as se

        # 1. Live 2026 SCP markup: empty tab div + wrapper `<div class="completed-auctions-used"><table>...`
        html_2026 = """
        <html><body>
          <td id="used_price"><span class="price">$1.59</span></td>
          <td id="manual_only_price"><span class="price">$34.99</span></td>
          <div class="tab selected completed-auctions-used">Ungraded (3)</div>
          <div class="completed-auctions-used">
            <table class="hoverable-rows sortable">
              <tr>
                <td>2026-11-28</td>
                <td class="title"><a href="https://www.ebay.com/itm/101">2024 Topps #1 Ronald Acuna Jr. [eBay]</a></td>
                <td class="numeric">$1.50</td>
              </tr>
              <tr>
                <td>2026-11-29</td>
                <td class="title"><a href="https://www.ebay.com/itm/102">2024 Topps #1 Ronald Acuna Jr. [PWCC]</a></td>
                <td class="numeric">$1.75</td>
              </tr>
            </table>
          </div>
        </body></html>
        """
        parsed = me._parse_sportscardspro_html(
            html_2026,
            url="https://www.sportscardspro.com/game/baseball-cards-2024-topps/ronald-acuna-jr-1",
            set_name="2024 Topps",
            subset_name="Base",
            card_number="1",
            player_name="Ronald Acuna Jr.",
        )
        assert parsed is not None
        assert len(parsed["comps_used"]) == 2
        assert parsed["Ungraded"] == "1.62"  # median of 1.50 & 1.75

        # 2. When live SCP returns uncomped (`active_value is None`), `refresh_single_card_valuation` falls through to secondary sources
        sources = load_comp_sources(path=tmp_path / "comp_sources.json")
        monkeypatch.setattr(se._cfg if hasattr(se, "_cfg") else me, "MARKET_COMPS_CACHE_FILE", tmp_path / "comps.csv", raising=False)
        monkeypatch.setattr(
            me,
            "fetch_card_market_comps",
            lambda **_kw: {"Ungraded": "", "PSA_10": "", "comps_used": [], "Valuation_Source": "Uncomped"},
        )
        monkeypatch.setattr(
            se,
            "_fetch_live_fallback_comp_candidates",
            lambda src, url, c, timeout=6.0: (
                [{"title": "2024 Bowman #1 Shohei Ohtani", "price": 2.25, "url": "https://www.ebay.com/itm/555"}]
                if src.get("id") == "ebay_sold"
                else []
            ),
        )
        res_fb = refresh_single_card_valuation(
            {"Set": "2024 Bowman", "Subset": "Base", "Card Number": "1", "Player": "Shohei Ohtani", "Is_Graded": "False"},
            sources=sources,
            allow_live_scp=True,
        )
        assert res_fb["active_value"] == 2.25
        assert res_fb["source"] == "eBay Sold"
        checked_ids = [s["id"] for s in res_fb["sources_checked"]]
        assert "sportscardspro" in checked_ids
        assert "ebay_sold" in checked_ids



