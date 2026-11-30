import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

import Core.config as cfg
import Core.release_date_sync as rds
import Core.scraper_engine as se
import launch_tabulas_hub as hub


class TestSetReleaseDateSync(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="tabulas_reldate_")
        self.root = Path(self._tmp.name)
        self.cache_dir = self.root / "Cache" / "Checklists"
        self.data_dir = self.root / "Data" / "Checklists_and_Resources"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.store_file = self.cache_dir / "set_release_dates.json"
        self.tracking_file = self.cache_dir / "tracked_sets.json"
        self.cart_file = self.cache_dir / "tcdb_set_cart.json"
        self.dir_file = self.data_dir / "TCDB_Set_Directory.csv"

        self._patches = [
            mock.patch.object(cfg, "SET_RELEASE_DATES_FILE", self.store_file),
            mock.patch.object(cfg, "TRACKING_FILE", self.tracking_file),
            mock.patch.object(cfg, "MASTER_DIRECTORY_CSV_FILE", self.dir_file),
            mock.patch.object(cfg, "SET_CART_JSON_FILE", self.cart_file),
            mock.patch.object(se, "TRACKING_FILE", self.tracking_file),
            mock.patch.object(se, "MASTER_DIRECTORY_FILE", self.dir_file),
            mock.patch.object(se, "SET_CART_FILE", self.cart_file),
            mock.patch.object(hub, "MASTER_DIRECTORY_CSV_FILE", self.dir_file),
            mock.patch.object(hub, "TRACKING_FILE", self.tracking_file),
        ]
        for p in self._patches:
            p.start()

        se._DIR_RELEASE_DATE_CACHE.update({"mtime": -1.0, "by_sid": {}, "by_key": {}})
        hub._DIR_MEM_CACHE.update({"mtime": -1.0, "rows": []})

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _seed_stores(self, tracked: dict, directory_rows: list[dict]):
        self.tracking_file.write_text(json.dumps(tracked, indent=2), encoding="utf-8")
        df = pd.DataFrame(directory_rows, columns=se.MASTER_DIRECTORY_COLUMNS)
        df.to_csv(self.dir_file, index=False, encoding="utf-8-sig")

    def test_parse_full_partial_year_and_missing_dates(self):
        html_full = "<html><body><dl><dt>Release Date</dt><dd>November 4, 2026</dd></dl></body></html>"
        html_numeric = "<html><body><table><tr><th>Release Date:</th><td>11/04/2026</td></tr></table></body></html>"
        html_month = "<html><body><p><strong>Release Date:</strong> October 2026</p></body></html>"
        html_year = "<html><body><dl><dt>Release Date</dt><dd>1993</dd></dl></body></html>"
        html_tba = "<html><body><p><strong>Release Date:</strong> TBA</p></body></html>"
        html_missing = "<html><body><h1>2026 Topps Chrome</h1><p>Cards: 300</p></body></html>"

        iso_full, unrel_full = se.extract_release_date_from_viewset_html(html_full)
        self.assertEqual(iso_full, "2026-11-04")
        self.assertFalse(unrel_full)
        self.assertEqual(se.format_release_date_display(iso_full), "Nov 4, 2026")

        iso_num, _ = se.extract_release_date_from_viewset_html(html_numeric)
        self.assertEqual(iso_num, "2026-11-04")

        iso_mo, _ = se.extract_release_date_from_viewset_html(html_month)
        self.assertEqual(iso_mo, "2026-10")
        self.assertEqual(se.format_release_date_display(iso_mo), "Oct 2026")

        iso_yr, _ = se.extract_release_date_from_viewset_html(html_year)
        self.assertEqual(iso_yr, "1993")
        self.assertEqual(se.format_release_date_display(iso_yr), "1993")

        iso_tba, unrel_tba = se.extract_release_date_from_viewset_html(html_tba)
        self.assertEqual(iso_tba, "")
        self.assertTrue(unrel_tba)

        iso_miss, unrel_miss = se.extract_release_date_from_viewset_html(html_missing)
        self.assertEqual(iso_miss, "")
        self.assertFalse(unrel_miss)

        # Sorting handles mixed full, month-only, year-only, and blank dates
        sorted_rows = se.sort_sets_by_release_date(
            [
                {"Set_Name": "Unknown Set", "Release_Date": ""},
                {"Set_Name": "1993 Classic", "Release_Date": "1993"},
                {"Set_Name": "Oct 2026 Set", "Release_Date": "2026-10"},
                {"Set_Name": "Nov 4 2026 Set", "Release_Date": "2026-11-04"},
            ]
        )
        self.assertEqual(
            [r["Set_Name"] for r in sorted_rows],
            ["Nov 4 2026 Set", "Oct 2026 Set", "1993 Classic", "Unknown Set"],
        )

    def test_fill_missing_only_vs_force_refresh_and_deduplication(self):
        url_shared = "https://www.tcdb.com/ViewSet.cfm/sid/500001/2026-Topps-Chrome"
        url_dated = "https://www.tcdb.com/ViewSet.cfm/sid/500002/2025-Topps-Series-1"
        url_dir_only = "https://www.tcdb.com/ViewSet.cfm/sid/500003/1993-SP-Baseball"
        url_missing = "https://www.tcdb.com/ViewSet.cfm/sid/500004/2027-Mystery-Set"

        self._seed_stores(
            tracked={
                url_shared: {
                    "folder_name": "2026_Topps_Chrome",
                    "sport": "Baseball",
                    "year": "2026",
                    "manufacturer": "Topps",
                    "release_date": "",
                },
                url_dated: {
                    "folder_name": "2025_Topps_Series_1",
                    "sport": "Baseball",
                    "year": "2025",
                    "manufacturer": "Topps",
                    "release_date": "2025-02-12",
                },
            },
            directory_rows=[
                {
                    "SID": "500001",
                    "Year": "2026",
                    "Era": "2026",
                    "Sport": "Baseball",
                    "Set_Name": "2026 Topps Chrome",
                    "Manufacturer": "Topps",
                    "Category": "Major Releases",
                    "Release_Date": "",
                    "Release_Status": "",
                    "Image_Pct": "10%",
                    "Folder_Name": "2026_Topps_Chrome",
                    "TCDB_URL": url_shared,
                    "Last_Crawled": "2026-11-01",
                },
                {
                    "SID": "500003",
                    "Year": "1993",
                    "Era": "1990s",
                    "Sport": "Baseball",
                    "Set_Name": "1993 SP Baseball",
                    "Manufacturer": "Upper Deck",
                    "Category": "Major Releases",
                    "Release_Date": "",
                    "Release_Status": "",
                    "Image_Pct": "95%",
                    "Folder_Name": "1993_SP_Baseball",
                    "TCDB_URL": url_dir_only,
                    "Last_Crawled": "2026-11-01",
                },
                {
                    "SID": "500004",
                    "Year": "2027",
                    "Era": "2027",
                    "Sport": "Baseball",
                    "Set_Name": "2027 Mystery Set",
                    "Manufacturer": "Topps",
                    "Category": "Major Releases",
                    "Release_Date": "",
                    "Release_Status": "",
                    "Image_Pct": "0%",
                    "Folder_Name": "2027_Mystery_Set",
                    "TCDB_URL": url_missing,
                    "Last_Crawled": "2026-11-01",
                },
            ],
        )

        mock_pages = {
            "https://www.tcdb.com/ViewSet.cfm/sid/500001": "<dl><dt>Release Date</dt><dd>November 4, 2026</dd></dl>",
            "https://www.tcdb.com/ViewSet.cfm/sid/500002": "<dl><dt>Release Date</dt><dd>February 14, 2025</dd></dl>",
            "https://www.tcdb.com/ViewSet.cfm/sid/500003": "<dl><dt>Release Date</dt><dd>1993</dd></dl>",
            "https://www.tcdb.com/ViewSet.cfm/sid/500004": "<p><strong>Release Date:</strong> TBA</p>",
        }
        fetched_urls: list[str] = []

        def fake_fetcher(url: str):
            fetched_urls.append(url)
            return (200, mock_pages[url])

        # Mode 1: Fill Missing Only (default)
        res1 = rds.sync_set_release_dates(force_refresh=False, fetcher=fake_fetcher, backoff_base_sec=0.0)
        self.assertEqual(res1["status"], "completed")
        self.assertEqual(res1["total"], 4)  # 500001 deduplicated across both stores!
        self.assertEqual(res1["processed"], 4)
        self.assertEqual(res1["updated"], 2)  # 500001 and 500003
        self.assertEqual(res1["skipped"], 1)  # 500002 already dated
        self.assertEqual(res1["not_found"], 1)  # 500004 TBA
        self.assertEqual(res1["errors"], 0)
        # Verify 500001 was fetched ONCE despite existing in both Checklist Builder and Set Browser
        self.assertEqual(fetched_urls.count("https://www.tcdb.com/ViewSet.cfm/sid/500001"), 1)
        # Verify 500002 was NOT fetched in Fill Missing Only mode
        self.assertNotIn("https://www.tcdb.com/ViewSet.cfm/sid/500002", fetched_urls)

        # Verify both stores persisted the normalized dates
        trk_after = json.loads(self.tracking_file.read_text(encoding="utf-8"))
        self.assertEqual(trk_after[url_shared]["release_date"], "2026-11-04")
        self.assertEqual(trk_after[url_dated]["release_date"], "2025-02-12")

        df_after = pd.read_csv(self.dir_file, dtype=str, keep_default_na=False)
        by_sid = {r["SID"]: r["Release_Date"] for _, r in df_after.iterrows()}
        self.assertEqual(by_sid["500001"], "2026-11-04")
        self.assertEqual(by_sid["500003"], "1993")
        self.assertEqual(by_sid["500004"], "")

        # Mode 2: Force Refresh All re-fetches already-dated 500002 and updates it
        fetched_urls.clear()
        res2 = rds.sync_set_release_dates(force_refresh=True, fetcher=fake_fetcher, backoff_base_sec=0.0)
        self.assertEqual(res2["status"], "completed")
        self.assertEqual(res2["skipped"], 0)
        self.assertEqual(res2["updated"], 3)  # 500001, 500002, 500003
        self.assertIn("https://www.tcdb.com/ViewSet.cfm/sid/500002", fetched_urls)
        trk_after2 = json.loads(self.tracking_file.read_text(encoding="utf-8"))
        self.assertEqual(trk_after2[url_dated]["release_date"], "2025-02-14")

    def test_atomic_writes_429_backoff_and_stop_signal(self):
        rows = []
        for idx, sid in enumerate(["600001", "600002", "600003"], start=1):
            rows.append({
                "SID": sid,
                "Year": "2026",
                "Era": "2026",
                "Sport": "Baseball",
                "Set_Name": f"2026 Test Set {idx}",
                "Manufacturer": "Topps",
                "Category": "Major Releases",
                "Release_Date": "",
                "Release_Status": "",
                "Image_Pct": "0%",
                "Folder_Name": f"2026_Test_Set_{idx}",
                "TCDB_URL": f"https://www.tcdb.com/ViewSet.cfm/sid/{sid}",
                "Last_Crawled": "2026-11-01",
            })
        self._seed_stores(tracked={}, directory_rows=rows)

        # Simulate a 429 on first attempt for 600001, then 200; stop after 1st set
        attempts = {"600001": 0}
        stop_flag = {"stop": False}

        def flaky_fetcher(url: str):
            if url.endswith("/600001"):
                attempts["600001"] += 1
                if attempts["600001"] == 1:
                    return (429, "Too Many Requests")
                stop_flag["stop"] = True  # Trigger stop before set 2
                return (200, "<p><strong>Release Date:</strong> October 2026</p>")
            raise AssertionError(f"Should not fetch after stop signal: {url}")

        real_replace = os.replace
        replace_calls = []

        def spy_replace(src, dst):
            replace_calls.append((src, dst))
            return real_replace(src, dst)

        with mock.patch("Core.config.os.replace", side_effect=spy_replace):
            res = rds.sync_set_release_dates(
                force_refresh=False,
                should_stop=lambda: stop_flag["stop"],
                fetcher=flaky_fetcher,
                backoff_base_sec=0.0,
            )

        self.assertEqual(res["status"], "stopped")
        self.assertEqual(res["processed"], 1)
        self.assertEqual(res["updated"], 1)
        self.assertEqual(attempts["600001"], 2)
        self.assertGreaterEqual(len(replace_calls), 2)  # store + directory atomic os.replace

        # Ensure no stray .tmp files left behind
        tmp_files = list(self.root.rglob("*.tmp"))
        self.assertEqual(tmp_files, [])

        # Partial progress persisted
        df_after = pd.read_csv(self.dir_file, dtype=str, keep_default_na=False)
        self.assertEqual(df_after.loc[df_after["SID"] == "600001", "Release_Date"].iloc[0], "2026-10")
        self.assertEqual(df_after.loc[df_after["SID"] == "600002", "Release_Date"].iloc[0], "")

    def test_api_payloads_expose_release_date_for_checklist_builder_and_set_browser(self):
        url_set = "https://www.tcdb.com/ViewSet.cfm/sid/700001/2026-Bowman-Chrome"
        self._seed_stores(
            tracked={
                url_set: {
                    "folder_name": "2026_Bowman_Chrome",
                    "sport": "Baseball",
                    "year": "2026",
                    "manufacturer": "Bowman",
                    "release_date": "",
                }
            },
            directory_rows=[
                {
                    "SID": "700001",
                    "Year": "2026",
                    "Era": "2026",
                    "Sport": "Baseball",
                    "Set_Name": "2026 Bowman Chrome",
                    "Manufacturer": "Bowman",
                    "Category": "Major Releases",
                    "Release_Date": "",
                    "Release_Status": "",
                    "Image_Pct": "50%",
                    "Folder_Name": "2026_Bowman_Chrome",
                    "TCDB_URL": url_set,
                    "Last_Crawled": "2026-11-01",
                }
            ],
        )

        # Sync via mocked fetcher
        rds.sync_set_release_dates(
            force_refresh=False,
            fetcher=lambda _u: (200, "<dl><dt>Release Date</dt><dd>November 4, 2026</dd></dl>"),
            backoff_base_sec=0.0,
        )

        # Checklist Builder payload (/api/config/tracked-sets -> _load_tracked_sets_list)
        tracked_payload = hub._load_tracked_sets_list()
        self.assertEqual(len(tracked_payload), 1)
        self.assertEqual(tracked_payload[0]["release_date"], "2026-11-04")
        self.assertEqual(tracked_payload[0]["Release_Date"], "2026-11-04")
        self.assertEqual(tracked_payload[0]["Release_Date_Display"], "Nov 4, 2026")

        # Set Browser payload (/api/directory -> _get_cached_directory_records)
        dir_payload = hub._get_cached_directory_records()
        self.assertEqual(len(dir_payload), 1)
        self.assertEqual(dir_payload[0]["release_date"], "2026-11-04")
        self.assertEqual(dir_payload[0]["Release_Date"], "2026-11-04")
        self.assertEqual(dir_payload[0]["Release_Date_Display"], "Nov 4, 2026")


if __name__ == "__main__":
    unittest.main()
