from __future__ import annotations

import csv
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from Core.tcdb_directory import (
    build_tracked_lookup,
    canonical_tcdb_sid,
    deduplicate_tracked_sets,
    deduplicate_tracked_sets_csv,
    deduplicate_tracked_sets_json,
    enrich_directory_rows_with_status,
    filter_new_tracked_sets,
    match_directory_entry_status,
    normalize_directory_set_name,
)


# ---------------------------------------------------------------------------
# 1. Canonical TCDB SID extraction & normalization
# ---------------------------------------------------------------------------
class TestCanonicalTcdbSid:
    @pytest.mark.parametrize(
        "sid,url,expected",
        [
            (563439, None, "563439"),
            ("563439", None, "563439"),
            ("00563439", None, "563439"),
            ("  0563439  ", None, "563439"),
            (563439.0, None, "563439"),
            ("563439.0", None, "563439"),
            ("00563439.00", None, "563439"),
            (None, "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-&-Ginter", "563439"),
            ("", "https://www.tcdb.com/ViewSet.cfm/sid/00563439/2025-Topps-Allen-Ginter", "563439"),
            ("", "https://www.tcdb.com/Checklist.cfm/sid/563439/2025-Topps-Allen-&-Ginter", "563439"),
            ("", "https://www.tcdb.com/ViewSet.cfm?sid=563439", "563439"),
            ("", "https://www.tcdb.com/Checklist.cfm?mode=view&SID=00563439&page=1", "563439"),
            ("nan", "https://www.tcdb.com/Gallery.cfm/sid/563439", "563439"),
            (float("nan"), "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps", "563439"),
            ("https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps", None, "563439"),
            ("sid=00563439", None, "563439"),
            ("0", None, ""),
            ("0000", "", ""),
            (0, None, ""),
            (-42, None, ""),
            (True, None, ""),
            (False, None, ""),
            (None, None, ""),
            ("abc", "https://www.tcdb.com/ViewAll.cfm/sp/Baseball/year/2025", ""),
        ],
    )
    def test_canonical_sid_cases(self, sid, url, expected):
        assert canonical_tcdb_sid(sid=sid, url=url) == expected


# ---------------------------------------------------------------------------
# 2. Directory set name normalization & trailing sport suffix stripping
# ---------------------------------------------------------------------------
class TestNormalizeDirectorySetName:
    def test_allen_and_ginter_sport_suffix_and_variants(self):
        expected = "2025 topps allen and ginter"
        variants = [
            "2025 Topps Allen & Ginter",
            "2025 Topps Allen & Ginter Baseball",
            "2025_Topps_Allen_&_Ginter_Baseball",
            "2025   Topps   Allen   and   Ginter   Baseball",
            "2025 Topps Allen Ginter Baseball",
            "2025 Topps A&G Baseball",
            "2025 Topps Allen & Ginter (Baseball)",
        ]
        for v in variants:
            assert normalize_directory_set_name(v, strip_sport=True) == expected

    def test_strip_sport_false_preserves_sport(self):
        assert (
            normalize_directory_set_name("2025 Topps Allen & Ginter Baseball", strip_sport=False)
            == "2025 topps allen and ginter baseball"
        )
        assert (
            normalize_directory_set_name("2025 Topps Allen & Ginter", strip_sport=False)
            == "2025 topps allen and ginter"
        )

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("2025 Panini Prizm Basketball", "2025 panini prizm"),
            ("2025 Panini Prizm Football", "2025 panini prizm"),
            ("2024-25 Upper Deck Series One Hockey", "2024 25 upper deck series 1"),
            ("2025 Topps Chrome Soccer", "2025 topps chrome"),
            ("2025 Topps Chrome Racing", "2025 topps chrome"),
            ("2025 Panini Select Wrestling", "2025 panini select"),
            ("2025 Upper Deck Artifacts Golf", "2025 upper deck artifacts"),
            ("2025 Topps Chrome Tennis", "2025 topps chrome"),
            ("2025 Topps Finest MMA", "2025 topps finest"),
            ("2025 Topps Star Wars Chrome Non-Sport", "2025 topps star wars chrome"),
            ("2025 Leaf Metal Multi-Sport", "2025 leaf metal"),
            ("2025 Leaf Pop Century Boxing", "2025 leaf pop century"),
            ("2025 Topps Heritage Cricket", "2025 topps heritage"),
            ("2025 Pokemon Scarlet Gaming", "2025 pokemon scarlet"),
        ],
    )
    def test_all_sport_suffixes_stripped(self, raw, expected):
        assert normalize_directory_set_name(raw, strip_sport=True) == expected

    def test_series_1_and_series_2_remain_distinct(self):
        assert normalize_directory_set_name("2025 Topps Series 1 Baseball") != normalize_directory_set_name(
            "2025 Topps Series 2 Baseball"
        )
        assert normalize_directory_set_name("2025 Topps Series One Baseball") == normalize_directory_set_name(
            "2025 Topps Series 1"
        )

    def test_bare_sport_not_stripped_to_empty(self):
        assert normalize_directory_set_name("Baseball") == "baseball"
        assert normalize_directory_set_name("1989 Baseball") == "1989 baseball"


# ---------------------------------------------------------------------------
# 3. Directory <-> Tracked status matching (SID-first + sport-suffix fallback)
# ---------------------------------------------------------------------------
class TestDirectoryTrackedMatching:
    def test_sid_match_takes_precedence_over_differing_names(self):
        tracked_rows = [
            {
                "Folder_Name": "2025_Topps_Custom_Alias_Name",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "NEVER",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/00563439/2025-Topps-Custom-Alias",
            }
        ]
        lookup = build_tracked_lookup(tracked_rows)

        dir_entry = {
            "SID": "563439",
            "Set_Name": "2025 Topps Allen & Ginter",
            "Sport": "Baseball",
            "Year": "2025",
            "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-%26-Ginter",
        }
        res = match_directory_entry_status(dir_entry, lookup)
        assert res["status"] == "Tracked"
        assert res["is_tracked"] is True
        assert res["is_downloaded"] is False
        assert res["matched_by"] == "sid"
        assert res["canonical_sid"] == "563439"

    def test_allen_and_ginter_directory_matches_tracked_baseball_with_sid(self):
        # Exact real-world regression scenario:
        # Directory has "2025 Topps Allen & Ginter" (SID 563439, different URL slug)
        # Tracked has "2025 Topps Allen & Ginter Baseball" (SID 563439, scraped)
        tracked_meta = {
            "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-Ginter-Baseball": {
                "folder_name": "2025_Topps_Allen_&_Ginter_Baseball",
                "sport": "Baseball",
                "year": "2025",
                "last_scraped": "2026-11-23 14:30",
            }
        }
        lookup = build_tracked_lookup(tracked_meta)
        dir_entry = {
            "SID": 563439.0,
            "Set_Name": "2025 Topps Allen & Ginter",
            "Sport": "Baseball",
            "Year": "2025",
            "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-&-Ginter",
        }
        res = match_directory_entry_status(dir_entry, lookup)
        assert res["status"] == "Downloaded"
        assert res["is_tracked"] is True
        assert res["is_downloaded"] is True
        assert res["matched_by"] == "sid"

    def test_allen_and_ginter_name_fallback_without_sid(self):
        tracked_rows = [
            {
                "Folder_Name": "2025_Topps_Allen_&_Ginter_Baseball",
                "Set_Name": "2025 Topps Allen & Ginter Baseball",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "",
                "TCDB_URL": "",
            }
        ]
        lookup = build_tracked_lookup(tracked_rows)
        dir_entry = {
            "SID": "",
            "Set_Name": "2025 Topps Allen & Ginter",
            "Sport": "Baseball",
            "Year": "2025",
            "TCDB_URL": "",
        }
        res = match_directory_entry_status(dir_entry, lookup)
        assert res["status"] == "Tracked"
        assert res["is_tracked"] is True
        assert res["matched_by"] == "name"

    def test_cross_sport_sets_do_not_falsely_collide_on_name_fallback(self):
        tracked_rows = [
            {
                "Folder_Name": "2025_Panini_Prizm_Football",
                "Sport": "Football",
                "Year": "2025",
                "Last_Scraped": "2026-11-20 10:00",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/111111/2025-Panini-Prizm-Football",
            }
        ]
        lookup = build_tracked_lookup(tracked_rows)
        bball_entry = {
            "SID": "222222",
            "Set_Name": "2025 Panini Prizm",
            "Sport": "Basketball",
            "Year": "2025",
            "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/222222/2025-Panini-Prizm",
        }
        res = match_directory_entry_status(bball_entry, lookup)
        assert res["status"] == "Available"
        assert res["is_tracked"] is False
        assert res["matched_by"] == ""

    def test_enrich_directory_rows_distinguishes_all_statuses(self):
        tracked_rows = [
            {
                "Folder_Name": "2025_Topps_Allen_&_Ginter_Baseball",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "2026-11-24 09:00",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-Ginter-Baseball",
            },
            {
                "Folder_Name": "2025_Topps_Chrome_Baseball",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "NEVER",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/500001/2025-Topps-Chrome",
            },
        ]
        cart_rows = [
            {
                "Set_Name": "2025 Bowman Chrome",
                "Sport": "Baseball",
                "Year": "2025",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/500002/2025-Bowman-Chrome",
            }
        ]
        downloaded_rows = [
            {
                "Set_Name": "2024 Topps Series 1 Baseball",
                "Sport": "Baseball",
                "Year": "2024",
                "SID": "400001",
            }
        ]
        dir_rows = [
            {"SID": "00563439", "Set_Name": "2025 Topps Allen & Ginter", "Sport": "Baseball", "Year": "2025", "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-&-Ginter"},
            {"SID": "500001", "Set_Name": "2025 Topps Chrome", "Sport": "Baseball", "Year": "2025", "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/500001/2025-Topps-Chrome-Baseball"},
            {"SID": "500002", "Set_Name": "2025 Bowman Chrome", "Sport": "Baseball", "Year": "2025", "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/500002/2025-Bowman-Chrome-Baseball"},
            {"SID": "400001", "Set_Name": "2024 Topps Series 1", "Sport": "Baseball", "Year": "2024", "TCDB_URL": ""},
            {"SID": "500003", "Set_Name": "2027 Topps Future", "Sport": "Baseball", "Year": "2027", "Release_Status": "Pre-Release", "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/500003/2027-Topps-Future"},
            {"SID": "500004", "Set_Name": "2025 Topps Heritage", "Sport": "Baseball", "Year": "2025", "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/500004/2025-Topps-Heritage"},
        ]
        out = enrich_directory_rows_with_status(
            dir_rows,
            tracked_rows=tracked_rows,
            downloaded_rows=downloaded_rows,
            cart_rows=cart_rows,
        )
        by_sid = {r["SID"]: r for r in out}
        assert by_sid["563439"]["Status"] == "Downloaded"
        assert by_sid["563439"]["Is_Tracked"] is True
        assert by_sid["563439"]["Is_Downloaded"] is True
        assert by_sid["500001"]["Status"] == "Tracked"
        assert by_sid["500001"]["Is_Tracked"] is True
        assert by_sid["500001"]["Is_Downloaded"] is False
        assert by_sid["500002"]["Status"] == "In Cart"
        assert by_sid["400001"]["Status"] == "Downloaded"
        assert by_sid["400001"]["Is_Tracked"] is False
        assert by_sid["500003"]["Status"] == "Pre-Release"
        assert by_sid["500004"]["Status"] == "Available"


# ---------------------------------------------------------------------------
# 4. Duplicate SID blocking on staging/saving
# ---------------------------------------------------------------------------
class TestFilterNewTrackedSets:
    def test_blocks_duplicate_sid_against_existing_and_within_batch(self):
        existing = {
            "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-Ginter-Baseball": {
                "folder_name": "2025_Topps_Allen_&_Ginter_Baseball",
                "sport": "Baseball",
                "year": "2025",
            }
        }
        incoming = [
            # Duplicate of existing SID with different URL slug & leading zeros
            {
                "SID": "00563439",
                "Set_Name": "2025 Topps Allen & Ginter",
                "Sport": "Baseball",
                "Year": "2025",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-&-Ginter",
            },
            # Brand new set
            {
                "SID": "600100",
                "Set_Name": "2025 Topps Stadium Club",
                "Sport": "Baseball",
                "Year": "2025",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/600100/2025-Topps-Stadium-Club",
            },
            # Intra-batch duplicate of 600100 (float SID, query-param URL)
            {
                "SID": 600100.0,
                "Set_Name": "2025 Topps Stadium Club Baseball",
                "Sport": "Baseball",
                "Year": "2025",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm?sid=600100",
            },
        ]
        accepted, skipped, msg = filter_new_tracked_sets(existing, incoming)
        assert len(accepted) == 1
        assert accepted[0]["SID"] == "600100"
        assert len(skipped) == 2
        assert "563439" in msg
        assert "600100" in msg
        assert "skipped 2 duplicate" in msg.lower()


# ---------------------------------------------------------------------------
# 5. One-click deduplication keeping most recently scraped entry
# ---------------------------------------------------------------------------
class TestDeduplicateTrackedSets:
    def test_dedupes_by_canonical_sid_keeping_most_recently_scraped(self):
        rows = [
            {
                "SID": "00563439",
                "Folder_Name": "2025_Topps_Allen_&_Ginter",
                "Sport": "Baseball",
                "Year": "2025",
                "Release_Date": "2025-10-30",
                "Last_Scraped": "2026-11-18 08:15",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-Ginter",
            },
            {
                "SID": 563439.0,
                "Folder_Name": "2025_Topps_Allen_&_Ginter_Baseball",
                "Sport": "Baseball",
                "Year": "2025",
                "Release_Date": "",
                "Last_Scraped": "2026-11-25 19:45",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-&-Ginter",
            },
            {
                "SID": "",
                "Folder_Name": "2025_Topps_Allen_&_Ginter_Baseball",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "NEVER",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm?sid=563439",
            },
            # Distinct valid SID with same year/sport must NOT be merged
            {
                "SID": "563440",
                "Folder_Name": "2025_Topps_Allen_&_Ginter_Chrome_Baseball",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "2026-11-10 09:00",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563440/2025-Topps-Allen-&-Ginter-Chrome",
            },
        ]
        deduped, removed, stats = deduplicate_tracked_sets(rows)
        assert stats["before_count"] == 4
        assert stats["after_count"] == 2
        assert stats["removed_count"] == 2
        assert stats["removed_by_sid"] == 2
        assert len(removed) == 2

        by_sid = {r["SID"]: r for r in deduped}
        assert set(by_sid.keys()) == {"563439", "563440"}
        # Winner is the 2026-11-25 19:45 row, and it backfilled Release_Date from the older duplicate
        assert by_sid["563439"]["Last_Scraped"] == "2026-11-25 19:45"
        assert by_sid["563439"]["Release_Date"] == "2025-10-30"

    def test_dedupes_sid_less_rows_by_normalized_name_and_year(self):
        rows = [
            {
                "Set_Name": "2025 Topps Allen & Ginter",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "2026-11-10",
            },
            {
                "Set_Name": "2025 Topps Allen & Ginter Baseball",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "2026-11-22 14:00",
            },
            # Different year must stay distinct
            {
                "Set_Name": "2024 Topps Allen & Ginter Baseball",
                "Sport": "Baseball",
                "Year": "2024",
                "Last_Scraped": "2026-11-11",
            },
        ]
        deduped, removed, stats = deduplicate_tracked_sets(rows)
        assert stats["before_count"] == 3
        assert stats["after_count"] == 2
        assert stats["removed_count"] == 1
        assert stats["removed_by_name"] == 1
        kept_2025 = [r for r in deduped if r["Year"] == "2025"][0]
        assert kept_2025["Last_Scraped"] == "2026-11-22 14:00"

    def test_atomic_csv_and_json_dedupe_helpers(self, tmp_path):
        csv_file = tmp_path / "Tracked_Sets.csv"
        fieldnames = ["SID", "Set_Name", "Sport", "Year", "Last_Scraped", "TCDB_URL"]
        with open(csv_file, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerow({
                "SID": "00563439",
                "Set_Name": "2025 Topps Allen & Ginter",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "NEVER",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-Ginter",
            })
            writer.writerow({
                "SID": "563439",
                "Set_Name": "2025 Topps Allen & Ginter Baseball",
                "Sport": "Baseball",
                "Year": "2025",
                "Last_Scraped": "2026-11-26 11:00",
                "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-&-Ginter",
            })

        res1 = deduplicate_tracked_sets_csv(csv_file)
        assert res1["modified"] is True
        assert res1["before_count"] == 2
        assert res1["after_count"] == 1
        assert res1["removed_count"] == 1

        with open(csv_file, "r", encoding="utf-8-sig", newline="") as f:
            reloaded = list(csv.DictReader(f))
        assert len(reloaded) == 1
        assert reloaded[0]["SID"] == "563439"
        assert reloaded[0]["Last_Scraped"] == "2026-11-26 11:00"

        # Second run is a no-op
        res2 = deduplicate_tracked_sets_csv(csv_file)
        assert res2["modified"] is False
        assert res2["removed_count"] == 0

        # Atomic JSON dedupe ({url: meta} format)
        json_file = tmp_path / "tracked_sets.json"
        json_file.write_text(
            json.dumps(
                {
                    "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-Ginter": {
                        "folder_name": "2025_Topps_Allen_&_Ginter",
                        "sport": "Baseball",
                        "year": "2025",
                        "last_scraped": "2026-11-10 08:00",
                    },
                    "https://www.tcdb.com/ViewSet.cfm/sid/00563439/2025-Topps-Allen-Ginter-Baseball": {
                        "folder_name": "2025_Topps_Allen_&_Ginter_Baseball",
                        "sport": "Baseball",
                        "year": "2025",
                        "last_scraped": "2026-11-28 16:00",
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        jres = deduplicate_tracked_sets_json(json_file)
        assert jres["modified"] is True
        assert jres["after_count"] == 1
        loaded_json = json.loads(json_file.read_text(encoding="utf-8"))
        assert len(loaded_json) == 1
        kept_meta = next(iter(loaded_json.values()))
        assert kept_meta["last_scraped"] == "2026-11-28 16:00"


# ---------------------------------------------------------------------------
# 6. Isolated integration with Core/scraper_engine.py (tmp_path only!)
# ---------------------------------------------------------------------------
class TestScraperEngineIntegration:
    def test_commit_cart_blocks_duplicate_sid_and_dedupe_cleans_legacy_dupes(self, tmp_path):
        env = {
            "CARDS_BASE_DIR": str(tmp_path),
            "TABULAS_SET_LIBRARY_DIR": str(tmp_path / "SetLibrary"),
            "TABULAS_ARCHIVE_DIR": str(tmp_path / "Archive"),
        }
        with mock.patch.dict(os.environ, env):
            import Core.scraper_engine as se

            cache_dir = tmp_path / "Cache" / "Checklists"
            data_dir = tmp_path / "Data" / "Checklists_and_Resources"
            cache_dir.mkdir(parents=True, exist_ok=True)
            data_dir.mkdir(parents=True, exist_ok=True)
            tracking_file = cache_dir / "tracked_sets.json"
            cart_file = cache_dir / "tcdb_set_cart.json"
            dir_file = data_dir / "TCDB_Set_Directory.csv"

            with (
                mock.patch.object(se, "TRACKING_FILE", tracking_file),
                mock.patch.object(se, "SET_CART_FILE", cart_file),
                mock.patch.object(se, "MASTER_DIRECTORY_FILE", dir_file),
            ):
                # 1. Seed tracked_sets.json with SID 563439 ("2025 Topps Allen & Ginter Baseball")
                se.save_all_tracked_sets(
                    {
                        "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-Ginter-Baseball": {
                            "folder_name": "2025_Topps_Allen_&_Ginter_Baseball",
                            "sport": "Baseball",
                            "year": "2025",
                            "manufacturer": "Topps",
                            "last_scraped": "2026-11-24 10:00",
                        }
                    }
                )

                # 2. Attempt to stage & commit directory row for same SID 563439 with different slug/name
                se.save_set_cart(
                    [
                        {
                            "SID": "563439",
                            "Set_Name": "2025 Topps Allen & Ginter",
                            "Folder_Name": "2025_Topps_Allen_&_Ginter",
                            "Sport": "Baseball",
                            "Year": "2025",
                            "Manufacturer": "Topps",
                            "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-&-Ginter",
                        },
                        {
                            "SID": "777001",
                            "Set_Name": "2025 Topps Chrome",
                            "Folder_Name": "2025_Topps_Chrome_Baseball",
                            "Sport": "Baseball",
                            "Year": "2025",
                            "Manufacturer": "Topps",
                            "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/777001/2025-Topps-Chrome",
                        },
                    ]
                )
                commit_res = se.commit_set_cart_to_tracked()
                assert commit_res["committed_count"] == 1
                assert commit_res["skipped_duplicates"] == 1
                assert "563439" in commit_res["message"]

                saved = json.loads(tracking_file.read_text(encoding="utf-8"))
                assert len(saved) == 2
                assert "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-Ginter-Baseball" in saved
                assert "https://www.tcdb.com/ViewSet.cfm/sid/777001/2025-Topps-Chrome" in saved

                # 3. Simulate legacy already-duplicated tracked_sets.json & run deduplicate_tracked_sets_and_directory()
                tracking_file.write_text(
                    json.dumps(
                        {
                            "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-Ginter": {
                                "folder_name": "2025_Topps_Allen_&_Ginter",
                                "sport": "Baseball",
                                "year": "2025",
                                "last_scraped": "2026-11-10 08:00",
                            },
                            "https://www.tcdb.com/ViewSet.cfm/sid/00563439/2025-Topps-Allen-Ginter-Baseball": {
                                "folder_name": "2025_Topps_Allen_&_Ginter_Baseball",
                                "sport": "Baseball",
                                "year": "2025",
                                "last_scraped": "2026-11-27 18:30",
                            },
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                df_dir = pd.DataFrame(
                    [
                        {
                            "SID": "00563439",
                            "Year": "2025",
                            "Era": "2025",
                            "Sport": "Baseball",
                            "Set_Name": "2025 Topps Allen & Ginter",
                            "Manufacturer": "Topps",
                            "Category": "Major Releases",
                            "Release_Date": "2025-10-30",
                            "Release_Status": "",
                            "Image_Pct": "95%",
                            "Folder_Name": "2025_Topps_Allen_&_Ginter_Baseball",
                            "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/563439/2025-Topps-Allen-&-Ginter",
                            "Last_Crawled": "2026-11-25",
                        }
                    ],
                    columns=se.MASTER_DIRECTORY_COLUMNS,
                )
                df_dir.to_csv(dir_file, index=False, encoding="utf-8-sig")

                dedup_res = se.deduplicate_tracked_sets_and_directory()
                assert dedup_res["before_tracked"] == 2
                assert dedup_res["after_tracked"] == 1
                assert dedup_res["removed_tracked"] == 1

                after_tracked = json.loads(tracking_file.read_text(encoding="utf-8"))
                assert len(after_tracked) == 1
                kept = next(iter(after_tracked.values()))
                assert kept["last_scraped"] == "2026-11-27 18:30"

                after_dir = pd.read_csv(dir_file, dtype=str, keep_default_na=False)
                assert after_dir.loc[0, "SID"] == "563439"
