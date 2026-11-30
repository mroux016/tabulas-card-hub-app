import io
import json
import os
import tempfile
import threading
import time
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

    def test_scope_tracked_excludes_directory_only_vintage_sets(self):
        url_tracked = "https://www.tcdb.com/ViewSet.cfm/sid/800001/2026-Topps-Chrome"
        url_cart = "https://www.tcdb.com/ViewSet.cfm/sid/800002/2025-Bowman-Draft"
        url_vintage = "https://www.tcdb.com/ViewSet.cfm/sid/800100/1900-Vintage-Cards"
        url_dir_2026 = "https://www.tcdb.com/ViewSet.cfm/sid/800101/2026-Directory-Only"

        self._seed_stores(
            tracked={
                url_tracked: {
                    "folder_name": "2026_Topps_Chrome",
                    "sport": "Baseball",
                    "year": "2026",
                    "manufacturer": "Topps",
                    "release_date": "",
                }
            },
            directory_rows=[
                {
                    "SID": "800100",
                    "Year": "1900",
                    "Era": "1900s",
                    "Sport": "Baseball",
                    "Set_Name": "1900 Vintage Cards",
                    "Manufacturer": "Old Co",
                    "Category": "Major Releases",
                    "Release_Date": "",
                    "Release_Status": "",
                    "Image_Pct": "0%",
                    "Folder_Name": "1900_Vintage_Cards",
                    "TCDB_URL": url_vintage,
                    "Last_Crawled": "2026-11-01",
                },
                {
                    "SID": "800101",
                    "Year": "2026",
                    "Era": "2026",
                    "Sport": "Baseball",
                    "Set_Name": "2026 Directory Only",
                    "Manufacturer": "Topps",
                    "Category": "Major Releases",
                    "Release_Date": "",
                    "Release_Status": "",
                    "Image_Pct": "0%",
                    "Folder_Name": "2026_Directory_Only",
                    "TCDB_URL": url_dir_2026,
                    "Last_Crawled": "2026-11-01",
                },
            ],
        )
        self.cart_file.write_text(
            json.dumps(
                [
                    {
                        "SID": "800002",
                        "Year": "2025",
                        "Set_Name": "2025 Bowman Draft",
                        "Folder_Name": "2025_Bowman_Draft",
                        "TCDB_URL": url_cart,
                    }
                ]
            ),
            encoding="utf-8",
        )

        collected = rds.collect_all_sets_for_release_date_sync(scope="tracked")
        sids = [item["sid"] for item in collected]
        self.assertEqual(sids, ["800001", "800002"])
        self.assertNotIn("800100", sids)
        self.assertNotIn("800101", sids)

        fetched = []
        res = rds.sync_set_release_dates(
            scope="tracked",
            fetcher=lambda u: (fetched.append(u) or (200, "<dl><dt>Release Date</dt><dd>November 4, 2026</dd></dl>")),
            backoff_base_sec=0.0,
        )
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["scope"], "tracked")
        self.assertEqual(res["total"], 2)
        self.assertEqual(len(fetched), 2)
        self.assertTrue(all("800100" not in u for u in fetched))

    def test_scope_modern_directory_filters_by_year_and_sorts_newest_first(self):
        url_tracked = "https://www.tcdb.com/ViewSet.cfm/sid/810001/1993-Tracked-Classic"
        url_cart = "https://www.tcdb.com/ViewSet.cfm/sid/810002/2023-Cart-Pick"

        def _dir_row(sid: str, year: str, name: str):
            return {
                "SID": sid,
                "Year": year,
                "Era": year,
                "Sport": "Baseball",
                "Set_Name": name,
                "Manufacturer": "Topps",
                "Category": "Major Releases",
                "Release_Date": "",
                "Release_Status": "",
                "Image_Pct": "0%",
                "Folder_Name": name.replace(" ", "_"),
                "TCDB_URL": f"https://www.tcdb.com/ViewSet.cfm/sid/{sid}",
                "Last_Crawled": "2026-11-01",
            }

        self._seed_stores(
            tracked={
                url_tracked: {
                    "folder_name": "1993_Tracked_Classic",
                    "sport": "Baseball",
                    "year": "1993",
                    "manufacturer": "Upper Deck",
                    "release_date": "",
                }
            },
            directory_rows=[
                _dir_row("810100", "1900", "1900 Vintage Base"),
                _dir_row("810101", "2023", "2023 Topps Chrome"),
                _dir_row("810102", "2024", "2024 Topps Series 1"),
                _dir_row("810103", "2025", "2025 Bowman Chrome"),
                _dir_row("810104", "2026", "2026 Topps Update"),
                _dir_row("810105", "2026", "2026 Bowman Draft"),
            ],
        )
        self.cart_file.write_text(
            json.dumps(
                [
                    {
                        "SID": "810002",
                        "Year": "2023",
                        "Set_Name": "2023 Cart Pick",
                        "Folder_Name": "2023_Cart_Pick",
                        "TCDB_URL": url_cart,
                    }
                ]
            ),
            encoding="utf-8",
        )

        modern = rds.collect_all_sets_for_release_date_sync(scope="modern_directory", min_year=2024)
        self.assertEqual(
            [item["sid"] for item in modern],
            [
                "810001",  # Tracked set always first
                "810002",  # Cart set next
                "810105",  # 2026 Bowman Draft (2026 before 2025/2024, alphabetical within year)
                "810104",  # 2026 Topps Update
                "810103",  # 2025 Bowman Chrome
                "810102",  # 2024 Topps Series 1
            ],
        )

        # Full scope also sorts directory sets newest-first (2026 -> 2025 -> 2024 -> 2023 -> 1900)
        all_sets = rds.collect_all_sets_for_release_date_sync(scope="all")
        self.assertEqual(
            [item["sid"] for item in all_sets],
            ["810001", "810002", "810105", "810104", "810103", "810102", "810101", "810100"],
        )

    def test_api_start_registers_live_task_monitor_and_clears_on_stop_or_finish(self):
        class _FakeHandler(hub._TabulasPythonApiAndReactHandler):
            def __init__(self):
                self.responses = []
                self.wfile = io.BytesIO()
                self.headers = {}
                self.rfile = io.BytesIO()

            def _send_json(self, data, status: int = 200):
                self.responses.append((status, data))

        url_1 = "https://www.tcdb.com/ViewSet.cfm/sid/820001/2026-Topps-Series-1"
        url_2 = "https://www.tcdb.com/ViewSet.cfm/sid/820002/2026-Topps-Series-2"
        self._seed_stores(
            tracked={
                url_1: {"folder_name": "2026_Topps_Series_1", "year": "2026", "release_date": ""},
                url_2: {"folder_name": "2026_Topps_Series_2", "year": "2026", "release_date": ""},
            },
            directory_rows=[],
        )

        # Ensure clean inline task registry before test
        hub._end_inline_tasks_by_type("release_date_sync")

        entered_first = threading.Event()
        release_first = threading.Event()

        def _blocking_fetch(sid, tcdb_url="", **_kwargs):
            entered_first.set()
            release_first.wait(timeout=5.0)
            return {
                "status": "found",
                "release_date": "2026-02-11",
                "release_date_display": "Feb 11, 2026",
                "is_unreleased": False,
                "release_status": "",
                "error": "",
            }

        # 1. Start via /api/maintenance/release-dates/start and verify Stop via /api/jobs/stop
        with mock.patch.object(rds, "fetch_viewset_release_date", side_effect=_blocking_fetch), \
             mock.patch.object(rds._se, "connect_session", return_value=object()):
            body_start = json.dumps({"scope": "tracked", "force_refresh": False}).encode("utf-8")
            h_start = _FakeHandler()
            h_start.path = "/api/maintenance/release-dates/start"
            h_start.headers = {"Content-Length": str(len(body_start))}
            h_start.rfile = io.BytesIO(body_start)
            h_start.do_POST()
            self.assertEqual(h_start.responses[0][0], 200)
            self.assertTrue(h_start.responses[0][1]["success"])
            self.assertEqual(h_start.responses[0][1]["scope"], "tracked")

            self.assertTrue(entered_first.wait(timeout=3.0), "Background sync worker did not start in time")

            # Verify Live Task Monitor endpoint exposes active release_date_sync task
            snapshot = hub._get_live_lanes_and_logs()
            rel_tasks = [t for t in snapshot.get("inline_tasks", []) if t.get("job_type") == "release_date_sync"]
            self.assertEqual(len(rel_tasks), 1)
            self.assertEqual(rel_tasks[0]["status"], "RUNNING")
            self.assertEqual(rel_tasks[0]["total"], 2)
            self.assertTrue(rel_tasks[0].get("stoppable"))
            self.assertTrue(bool(rel_tasks[0].get("logs")))
            task_id = rel_tasks[0]["task_id"]

            # Wire Live Task Monitor Stop button (/api/jobs/stop) -> stop_release_date_sync_job()
            body_stop = json.dumps({"task_id": task_id, "job_type": "release_date_sync"}).encode("utf-8")
            h_stop = _FakeHandler()
            h_stop.path = "/api/jobs/stop"
            h_stop.headers = {"Content-Length": str(len(body_stop))}
            h_stop.rfile = io.BytesIO(body_stop)
            h_stop.do_POST()
            self.assertEqual(h_stop.responses[0][0], 200)

            release_first.set()
            if rds._SYNC_MANAGER._thread is not None:
                rds._SYNC_MANAGER._thread.join(timeout=5.0)

            # Inline task must clear cleanly on stop
            after_stop = hub._get_live_lanes_and_logs()
            self.assertEqual([t for t in after_stop.get("inline_tasks", []) if t.get("job_type") == "release_date_sync"], [])

            # /api/maintenance/release-dates/status still reports stopped status
            h_status = _FakeHandler()
            h_status.path = "/api/maintenance/release-dates/status"
            h_status.do_GET()
            self.assertEqual(h_status.responses[0][0], 200)
            self.assertFalse(h_status.responses[0][1]["running"])
            self.assertEqual(h_status.responses[0][1]["status"], "stopped")

        # 2. Verify normal completion also clears the Live Task Monitor inline task
        with mock.patch.object(
            rds,
            "fetch_viewset_release_date",
            return_value={
                "status": "found",
                "release_date": "2026-06-10",
                "release_date_display": "Jun 10, 2026",
                "is_unreleased": False,
                "release_status": "",
                "error": "",
            },
        ), mock.patch.object(rds._se, "connect_session", return_value=object()):
            body_start2 = json.dumps({"scope": "tracked", "force_refresh": True}).encode("utf-8")
            h_start2 = _FakeHandler()
            h_start2.path = "/api/maintenance/release-dates/start"
            h_start2.headers = {"Content-Length": str(len(body_start2))}
            h_start2.rfile = io.BytesIO(body_start2)
            h_start2.do_POST()
            self.assertEqual(h_start2.responses[0][0], 200)
            if rds._SYNC_MANAGER._thread is not None:
                rds._SYNC_MANAGER._thread.join(timeout=5.0)

            after_done = hub._get_live_lanes_and_logs()
            self.assertEqual([t for t in after_done.get("inline_tasks", []) if t.get("job_type") == "release_date_sync"], [])
            st_done = rds.get_release_date_sync_status()
            self.assertFalse(st_done["running"])
            self.assertEqual(st_done["status"], "completed")
            self.assertEqual(st_done["processed"], 2)


if __name__ == "__main__":
    unittest.main()
