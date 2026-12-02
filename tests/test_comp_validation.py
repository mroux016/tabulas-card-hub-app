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
