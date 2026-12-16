from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from unittest import mock

import cv2
import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class _MockResponse:
    def __init__(
        self,
        status_code: int = 200,
        text: str = "",
        content: bytes = b"",
        headers: dict | None = None,
        url: str = "",
    ):
        self.status_code = status_code
        self.text = text
        self.content = content if content else text.encode("utf-8")
        default_ct = "image/jpeg" if content else "text/html; charset=utf-8"
        self.headers = headers if headers is not None else {"Content-Type": default_ct}
        self.url = url


class _FakeDriver:
    def __init__(self, title: str = "TCDB", page_source: str | None = None, cookies: list[dict] | None = None):
        self.window_handles = ["h1"]
        self.title = title
        self.page_source = page_source or ("<html><body>" + ("ok" * 80) + "</body></html>")
        self._cookies = cookies if cookies is not None else [{"name": "cf_clearance", "value": "cf_tok_ok"}]
        self.current_url = "https://www.tcdb.com/"

        class _SW:
            def window(self, _h):
                pass

        self.switch_to = _SW()

    def get_cookies(self):
        return list(self._cookies)

    def execute_script(self, script: str):
        if "readyState" in script:
            return "complete"
        return "Mozilla/5.0 PhaseBTestUA"


class _FakeSession:
    def __init__(self, handler=None):
        self.cookies: dict[str, str] = {}
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self._handler = handler
        self.calls: list[dict] = []

    def get(self, url: str, headers=None, cookies=None, timeout=15):
        self.calls.append({
            "url": url,
            "headers": dict(headers or {}),
            "proxies": dict(self.proxies),
        })
        if self._handler is not None:
            return self._handler(url, self)
        return _MockResponse(200, content=b"\xff\xd8\xff\xe0" + b"0" * 600, url=url)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CARDS_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(tmp_path / "SetLibrary"))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(tmp_path / "Archive"))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(tmp_path / "Vault"))

    import Core.config as cfg
    import Core.proxy_manager as pm
    import Core.rate_learner as rl
    import Core.scraper_engine as se

    data_dir = tmp_path / "Data"
    cache_dir = tmp_path / "Cache"
    sys_cache_dir = cache_dir / "System"
    lib_cache_dir = cache_dir / "Library"
    catalogs_dir = lib_cache_dir / "Catalogs"
    checklists_dir = data_dir / "Checklists"
    set_checklists_dir = checklists_dir / "Set_Checklists"
    ref_dir = tmp_path / "SetLibrary" / "Reference_Library"
    proxy_dir = tmp_path / "Proxy"
    logs_root = tmp_path / "Logs"

    for d in (
        data_dir,
        sys_cache_dir,
        catalogs_dir,
        set_checklists_dir,
        ref_dir,
        proxy_dir,
        logs_root,
    ):
        d.mkdir(parents=True, exist_ok=True)

    settings_file = sys_cache_dir / "scraper_settings.json"
    learner_file = sys_cache_dir / "adaptive_rate_learner.json"

    monkeypatch.setattr(cfg, "BASE_DIR", tmp_path)
    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    monkeypatch.setattr(cfg, "CACHE_DIR", cache_dir)
    monkeypatch.setattr(cfg, "CACHE_SYSTEM_DIR", sys_cache_dir)
    monkeypatch.setattr(cfg, "CACHE_LIBRARY_DIR", lib_cache_dir)
    monkeypatch.setattr(cfg, "CACHE_CATALOGS_DIR", catalogs_dir)
    monkeypatch.setattr(cfg, "LOGS_DIR", sys_cache_dir)
    monkeypatch.setattr(cfg, "DAILY_LOGS_ROOT", logs_root)
    monkeypatch.setattr(cfg, "PROXY_DIR", str(proxy_dir))
    monkeypatch.setattr(cfg, "SCRAPER_SETTINGS_FILE", settings_file)
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", checklists_dir / "Master_Checklist.csv")
    monkeypatch.setattr(cfg, "CHECKLIST_BACKUP_PATH", checklists_dir / "Master_Checklist_Backup.csv")
    monkeypatch.setattr(cfg, "SET_CHECKLISTS_DIR", set_checklists_dir)

    monkeypatch.setattr(se, "CHECKLIST_PATH", checklists_dir / "Master_Checklist.csv")
    monkeypatch.setattr(se, "CHECKLIST_BACKUP_PATH", checklists_dir / "Master_Checklist_Backup.csv")
    monkeypatch.setattr(se, "SET_CHECKLISTS_DIR", set_checklists_dir)
    monkeypatch.setattr(se, "REFERENCE_TEMPLATES_DIR", ref_dir)
    monkeypatch.setattr(se, "SET_LIBRARY_CACHE_DIR", lib_cache_dir)
    monkeypatch.setattr(se, "CACHE_CATALOGS_DIR", catalogs_dir)
    monkeypatch.setattr(se, "CACHE_CHECKPOINTS_DIR", lib_cache_dir / "Checkpoints")
    monkeypatch.setattr(se, "DEAD_BACKS_CACHE_FILE", lib_cache_dir / "tcdb_dead_backs_cache.json")
    monkeypatch.setattr(se, "DEAD_FRONTS_CACHE_FILE", lib_cache_dir / "tcdb_dead_fronts_cache.json")
    monkeypatch.setattr(se, "SUBSET_STABILITY_CACHE_FILE", lib_cache_dir / "subset_stability.json")
    monkeypatch.setattr(se, "RESUME_FILE", sys_cache_dir / "scraper_resume.json", raising=False)
    monkeypatch.setattr(se, "TRACKED_SETS_FILE", data_dir / "Tracked_Sets.csv", raising=False)
    monkeypatch.setattr(se, "TCDB_DIRECTORY_FILE", data_dir / "TCDB_Set_Directory.csv", raising=False)
    monkeypatch.setattr(se, "ensure_directories", lambda: None)
    monkeypatch.setattr(se, "cleanup_orphaned_drivers", lambda: None)
    monkeypatch.setattr(rl, "RATE_LEARNER_STATE_FILE", learner_file)
    monkeypatch.setattr(rl, "_SINGLETON_LEARNER", rl.AdaptiveRateLearner(state_file=learner_file))
    monkeypatch.setattr(rl.AdaptiveRateLearner, "wait_before_request", lambda _self, _ep: 0.0)

    pm.clear_capability_probe_cache()
    se.reset_proxy_pool_state()
    se.set_log_callback(None)
    se.set_progress_callback(None)
    se.set_stop_check_callback(None)
    se.set_pause_check_callback(None)
    se.set_pause_state_callback(None)

    yield {
        "root": tmp_path,
        "cfg": cfg,
        "pm": pm,
        "se": se,
        "proxy_dir": proxy_dir,
        "logs_root": logs_root,
        "sys_cache_dir": sys_cache_dir,
        "catalogs_dir": catalogs_dir,
        "checklists_dir": checklists_dir,
        "set_checklists_dir": set_checklists_dir,
        "ref_dir": ref_dir,
    }

    pm.clear_capability_probe_cache()
    se.reset_proxy_pool_state()
    se.set_log_callback(None)
    se.set_progress_callback(None)
    se.set_stop_check_callback(None)
    se.set_pause_check_callback(None)
    se.set_pause_state_callback(None)


# ------------------------------------------------------------------------------
# 1. Proxy WAF Hardblock Quarantine + Auto-Init on Boot/Worker Start
# ------------------------------------------------------------------------------
def test_proxy_quarantine_persistence_escalation_selection_and_status(isolated_env):
    pm = isolated_env["pm"]
    se = isolated_env["se"]
    proxy_dir: Path = isolated_env["proxy_dir"]
    sys_cache_dir: Path = isolated_env["sys_cache_dir"]

    (proxy_dir / "wp1.conf").write_text("WGConfig = wg_ca.conf\n[http]\nBindAddress = 127.0.0.1:8881\n", encoding="utf-8")
    (proxy_dir / "wp2.conf").write_text("WGConfig = wg_us.conf\n[http]\nBindAddress = 127.0.0.1:8882\n", encoding="utf-8")
    pool = ["http://127.0.0.1:8881", "http://127.0.0.1:8882"]

    t0 = 1_700_000_000.0
    # Escalating cooldowns: 15m (900s) -> 30m (1800s) -> 60m (3600s)
    q1 = pm.quarantine_proxy_profile(pool[0], reason="403_cf_block", now=t0)
    assert q1["quarantined"] is True
    assert q1["strikes"] == 1
    assert q1["cooldown_seconds"] == 900

    q_path = pm.get_proxy_quarantine_path()
    assert q_path == sys_cache_dir / "proxy_quarantine.json"
    assert q_path.exists()
    assert not list(q_path.parent.glob("*.tmp"))

    q2 = pm.quarantine_proxy_profile(pool[0], reason="403_cf_block", now=t0 + 910.0)
    assert q2["strikes"] == 2
    assert q2["cooldown_seconds"] == 1800

    q3 = pm.quarantine_proxy_profile(pool[0], reason="Cloudflare WAF hardblock", now=t0 + 2720.0)
    assert q3["strikes"] == 3
    assert q3["cooldown_seconds"] == 3600

    # Selection skips quarantined wp1 and routes to wp2
    sel = pm.select_best_available_proxy(pool, preferred_index=0, now=t0 + 2725.0)
    assert sel["all_quarantined"] is False
    assert sel["selected_proxy"] == pool[1]
    assert sel["available_proxies"] == [pool[1]]

    # Status exposes per-proxy quarantine state & remaining cooldown seconds
    with mock.patch.object(
        pm,
        "validate_proxy",
        side_effect=lambda u, timeout=6.0: {"proxy": u, "ok": True, "ip": "198.51.100.1", "loc": "US", "colo": "EWR", "latency_ms": 10, "error": ""},
    ), mock.patch.object(
        pm,
        "probe_tcdb_capabilities",
        return_value={"web_ok": True, "images_ok": True, "web_status_code": 200, "images_status_code": 200, "web_error": "", "images_error": "", "checked_at": t0, "cached": False},
    ):
        st = pm.get_proxies_status(pool, proxy_dir=proxy_dir)
    assert st["quarantine"][pool[0]]["proxy_url"] == pool[0]
    assert st["all_quarantined"] is False

    # Check live remaining seconds using same clock via _attach_quarantine_metadata
    res_mock = [{"proxy": p, "ok": True} for p in pool]
    q_map, all_q, min_rem = pm._attach_quarantine_metadata(res_mock, pool, now=t0 + 2725.0)
    assert res_mock[0]["quarantined"] is True
    assert res_mock[0]["quarantine_remaining_seconds"] == 3595
    assert res_mock[1]["quarantined"] is False
    assert res_mock[1]["quarantine_remaining_seconds"] == 0
    assert all_q is False
    assert min_rem == 0

    # Quarantine second profile -> all_quarantined=True with cooldown ETA
    pm.quarantine_proxy_profile(pool[1], reason="403_cf_block", now=t0 + 2725.0)
    sel_all = pm.select_best_available_proxy(pool, now=t0 + 2726.0)
    assert sel_all["all_quarantined"] is True
    assert sel_all["min_cooldown_remaining_s"] == 899
    assert "ETA" in sel_all["cooldown_eta_str"]

    # Boot/worker auto-attach selects configured proxy instead of Direct (No Proxy)
    pm.clear_proxy_quarantine()
    isolated_env["cfg"].save_scraper_settings({"scraper_proxy_pool": pool})
    fake_pm = {
        "healthy_proxies": pool,
        "results": [{"proxy": p, "ok": True, "ip": "198.51.100.9", "loc": "US", "colo": "ORD", "latency_ms": 9, "error": ""} for p in pool],
        "relaunched": False,
    }
    with mock.patch.object(se, "ensure_proxies_ready", return_value=fake_pm):
        init_res = se.initialize_configured_proxy(launch_local=True, proxy_dir=proxy_dir, reason="boot test")
    assert init_res["attached"] is True
    assert init_res["proxy_url"] == pool[0]
    meta = se.get_live_scraper_monitor_meta()
    assert meta["proxy_is_direct"] is False
    assert meta["proxy_profile_id"] == "wp1"

    # connect_session pauses with cooldown ETA when all profiles are quarantined (strict proxy-only)
    pm.quarantine_proxy_profile(pool[0], reason="Cloudflare WAF hardblock")
    pm.quarantine_proxy_profile(pool[1], reason="Cloudflare WAF hardblock")
    with mock.patch.object(se, "ensure_proxies_ready", return_value=fake_pm):
        with pytest.raises(se.CloudflareEdgeBlockPaused) as exc_info:
            se.connect_session(
                existing_session=_FakeSession(),
                proxy_pool=pool,
                max_attempts=1,
                include_direct_in_rotation=False,
            )
    assert "quarantined" in str(exc_info.value).lower()
    assert "eta" in str(exc_info.value).lower()


# ------------------------------------------------------------------------------
# 2. Fix Download Images Only False [FAST-SKIP]
# ------------------------------------------------------------------------------
def test_download_images_only_hydrates_empty_catalog_from_checklist_and_directory(isolated_env):
    se = isolated_env["se"]
    set_checklists_dir: Path = isolated_env["set_checklists_dir"]
    catalogs_dir: Path = isolated_env["catalogs_dir"]

    set_url = "https://www.tcdb.com/ViewSet.cfm/sid/999001/2026-Topps-Series-1"
    folder_name = "2026_Topps_Series_1"
    chk_title = "2026 Topps Series 1"

    # Checklist CSV exists with undownloaded card CID 555001, but catalog JSON is empty
    csv_path = set_checklists_dir / "2026_Topps_Series_1.csv"
    pd.DataFrame([{
        "Set": chk_title,
        "Subset": "Base",
        "Card Number": "1",
        "Player": "Shohei Ohtani",
        "Team": "Dodgers",
        "Print Run": "",
        "Attributes": "",
        "TCDB_CID": "555001",
        "Front_Downloaded": "No",
        "Back_Downloaded": "No",
        "TCDB_Image_Status": "Front & Back on TCDB",
    }]).to_csv(csv_path, index=False, encoding="utf-8-sig")

    (catalogs_dir / "2026_Topps_Series_1_catalog.json").write_text("{}", encoding="utf-8")

    # _count_pending_catalog_downloads must NOT return (0, 0)
    pend_f, pend_b = se._count_pending_catalog_downloads([(set_url, folder_name)], {}, {})
    assert pend_f >= 1

    # mode_download_all_catalog_images must hydrate catalog URLs instead of falsely [FAST-SKIP]ping
    logs: list[str] = []
    se.set_log_callback(logs.append)
    hydrated_calls: list[str] = []

    def _fake_hydrate(_sess, _url, fn, _title):
        hydrated_calls.append(fn)
        cat = {
            "Base": {
                "555001": {
                    "cid": "555001",
                    "card_number": "1",
                    "player": "Shohei Ohtani",
                    "url_rep_front": "https://www.tcdb.com/Images/Large/999001-555001RepFr.jpg",
                    "url_std_front": "https://www.tcdb.com/Images/Large/999001-555001Fr.jpg",
                    "url_rep_back": "https://www.tcdb.com/Images/Large/999001-555001RepBk.jpg",
                    "url_std_back": "https://www.tcdb.com/Images/Large/999001-555001Bk.jpg",
                }
            }
        }
        se.save_catalog(fn, cat)
        return cat

    fake_sess = _FakeSession()
    with mock.patch.object(se, "connect_session", return_value=fake_sess), \
         mock.patch.object(se, "prescan_queue_card_metrics", return_value={"total_cards": 1, "total_subsets": 1, "est_remaining_dl_cards": 1}), \
         mock.patch.object(se, "_hydrate_set_catalog_urls", side_effect=_fake_hydrate), \
         mock.patch.object(se, "_download_single_template_side", return_value="R"):
        se.mode_download_all_catalog_images(
            target_queue={set_url: folder_name},
            card_delay_range=(0.0, 0.0),
            breather_every_cards=0,
        )

    assert hydrated_calls == [folder_name]
    assert not any("[FAST-SKIP]" in ln for ln in logs)


# ------------------------------------------------------------------------------
# 3. Eliminate Synthetic pre_est -> known_subset_total Count Mismatch Noise
# ------------------------------------------------------------------------------
def test_synthetic_pre_est_not_passed_to_known_subset_total(isolated_env):
    se = isolated_env["se"]
    logs: list[str] = []
    se.set_log_callback(logs.append)

    captured_known_totals: list[int] = []

    def _fake_scrape_pages(_sess, _url, subset_name="Base", **kwargs):
        captured_known_totals.append(int(kwargs.get("known_subset_total") or 0))
        return [{
            "Set": "2026 Topps Series 1",
            "Subset": subset_name,
            "Card Number": "1",
            "Player": "Test Player",
            "Team": "Team A",
            "Print Run": "",
            "Attributes": "",
            "TCDB_CID": "123456",
            "Front_Downloaded": "No",
            "Back_Downloaded": "No",
            "TCDB_Image_Status": "No Image on TCDB",
        }]

    p_ctx = {
        "set_index": 1,
        "total_sets": 1,
        "completed_cards": 0,
        "total_cards": 400,
        "completed_subsets": 0,
        "total_subsets": 2,
        "mode_key": "checklist_only",
        "active_set_base_cards": 300,
        "active_set_verified_base_cards": 0,  # unverified synthetic placeholder
        # Synthetic pre_est (base_c // 4 = 50) present for ETA only:
        "active_set_subset_counts": {"Base": 300, "Gold Foil": 50},
    }

    with mock.patch.object(se, "_scrape_tcdb_subset_checklist_pages", side_effect=_fake_scrape_pages), \
         mock.patch.object(se, "safe_get", return_value=None):
        se.scrape_tcdb_checklist_set(
            _FakeSession(),
            "https://www.tcdb.com/ViewSet.cfm/sid/1001/2026-Topps-Series-1",
            "2026 Topps Series 1",
            folder_name="2026_Topps_Series_1",
            include_inserts=True,
            prefetched_inserts={"2001": ("https://www.tcdb.com/Checklist.cfm/sid/2001/Gold-Foil", "Gold Foil")},
            prefetched_insert_counts={},  # No verified TCDB count for Gold Foil!
            progress_ctx=p_ctx,
            incremental=False,
        )

    # Neither Base (unverified) nor Gold Foil (synthetic 50) should pass non-zero known_subset_total
    assert captured_known_totals == [0, 0]
    assert not any("count_mismatch" in ln for ln in logs)


# ------------------------------------------------------------------------------
# 4. Dirty-Set Skipping & Coalesced Visual Cache Refresh
# ------------------------------------------------------------------------------
def test_dirty_set_skipping_and_single_visual_cache_refresh(isolated_env):
    se = isolated_env["se"]
    ref_dir: Path = isolated_env["ref_dir"]
    set_checklists_dir: Path = isolated_env["set_checklists_dir"]
    master_csv: Path = isolated_env["checklists_dir"] / "Master_Checklist.csv"

    # Seed two sets on disk: SetA (will be touched) and SetB (untouched)
    (ref_dir / "Set_A").mkdir(parents=True, exist_ok=True)
    (ref_dir / "Set_B").mkdir(parents=True, exist_ok=True)
    (ref_dir / "Set_A" / "[Set_A]_[Base]_[#1]_[Player_A]_[TCDB101]_F.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 600)
    (ref_dir / "Set_B" / "[Set_B]_[Base]_[#1]_[Player_B]_[TCDB201]_F.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 600)

    df_a = pd.DataFrame([{
        "Set": "Set A", "Subset": "Base", "Card Number": "1", "Player": "Player A",
        "Team": "", "Print Run": "", "Attributes": "", "TCDB_CID": "101",
        "Front_Downloaded": "No", "Back_Downloaded": "No", "TCDB_Image_Status": "Front Only on TCDB",
    }])
    df_b = pd.DataFrame([{
        "Set": "Set B", "Subset": "Base", "Card Number": "1", "Player": "Player B",
        "Team": "", "Print Run": "", "Attributes": "", "TCDB_CID": "201",
        "Front_Downloaded": "Yes", "Back_Downloaded": "No", "TCDB_Image_Status": "Front Only on TCDB",
    }])
    df_a.to_csv(set_checklists_dir / "Set_A.csv", index=False, encoding="utf-8-sig")
    df_b.to_csv(set_checklists_dir / "Set_B.csv", index=False, encoding="utf-8-sig")
    pd.concat([df_a, df_b], ignore_index=True).to_csv(master_csv, index=False, encoding="utf-8-sig")

    refresh_calls: list[dict] = []
    with mock.patch("Core.vision_grader.invalidate_all_visual_caches", side_effect=lambda **kw: refresh_calls.append(kw)):
        res_sync = se.sync_set_library_download_status(target_set_name="Set A", rebuild_master_checklist=True)

    # Scoped sync only processed Set A (1 row) and fired visual cache refresh ONCE
    assert res_sync["updated_sets"] == 1
    assert res_sync["modified_sets"] == 1
    assert res_sync["total_rows"] == 1
    assert len(refresh_calls) == 1

    # Re-running scoped sync with 0 changes skips Master_Checklist.csv rewrite and cache refresh
    master_mtime_before = master_csv.stat().st_mtime_ns
    refresh_calls.clear()
    with mock.patch("Core.vision_grader.invalidate_all_visual_caches", side_effect=lambda **kw: refresh_calls.append(kw)):
        res_clean = se.sync_set_library_download_status(target_set_name="Set A", rebuild_master_checklist=True)
    assert res_clean["modified_sets"] == 0
    assert len(refresh_calls) == 0
    assert master_csv.stat().st_mtime_ns == master_mtime_before

    # Pre-release / 0-change pipeline run skips Master_Checklist.csv rebuild and visual cache refresh
    refresh_calls.clear()
    with mock.patch.object(se, "connect_session", return_value=_FakeSession()), \
         mock.patch.object(se, "prescan_queue_card_metrics", return_value={
             "total_cards": 1, "total_subsets": 1, "est_remaining_dl_cards": 0,
             "prefetched_inserts": {}, "prefetched_insert_counts": {},
             "prefetched_base_html": {"https://www.tcdb.com/ViewSet.cfm/sid/888/Pre": "The checklist for this set is not yet available"},
             "per_set_metrics": {},
         }), \
         mock.patch("Core.vision_grader.invalidate_all_visual_caches", side_effect=lambda **kw: refresh_calls.append(kw)), \
         mock.patch("Core.database.load_master_checklist"):
        se.run_tcdb_checklist_pipeline(selected_tcdb_sets={"https://www.tcdb.com/ViewSet.cfm/sid/888/Pre": "2027_Pre_Set"})
    assert len(refresh_calls) == 0
    assert master_csv.stat().st_mtime_ns == master_mtime_before


# ------------------------------------------------------------------------------
# 5. Incremental [Prototype Hook] (cli.py + Core/prototype_composites.py)
# ------------------------------------------------------------------------------
def test_incremental_prototype_hook_extracts_values_and_rebuilds(isolated_env):
    import cli
    import Core.prototype_composites as pc

    ref_dir: Path = isolated_env["ref_dir"]
    set_folder = ref_dir / "2026_Topps_Series_1"
    set_folder.mkdir(parents=True, exist_ok=True)
    img = np.full((350, 250, 3), 180, dtype=np.uint8)
    cv2.rectangle(img, (20, 20), (230, 330), (30, 90, 200), 6)
    cv2.imwrite(str(set_folder / "[2026_Topps_Series_1]_[Base]_[#1]_[Shohei_Ohtani]_[TCDB555001]_F.jpg"), img)

    # 1. cli hook extracts raw_tq.values() (normalized _ -> space), NOT raw_tq.keys() (URLs)
    captured_sets: list[list[str] | None] = []
    with mock.patch.object(
        pc,
        "rebuild_prototype_composites",
        side_effect=lambda set_names=None, incremental=True: (captured_sets.append(set_names) or {"rebuilt_sets": 1}),
    ):
        cli._run_incremental_prototype_hook_after_tcdb_scrape(
            "tcdb_checklist_and_images",
            {"target_queue": {"https://www.tcdb.com/ViewSet.cfm/sid/999001/2026-Topps-Series-1": "2026_Topps_Series_1"}},
        )
    assert captured_sets == [["2026 Topps Series 1"]]

    # 2. Real rebuild_prototype_composites rebuilds the changed set (rebuilt_sets > 0, last_built_at set)
    res = pc.rebuild_prototype_composites(
        set_names=["2026 Topps Series 1"],
        incremental=True,
        base_dir=isolated_env["root"],
        set_library_dir=isolated_env["root"] / "SetLibrary",
        checklist_path=isolated_env["checklists_dir"] / "Master_Checklist.csv",
    )
    assert res["rebuilt_sets"] == 1
    assert res["last_built_at"]

    # 3. Defensive URL fallback + unmatched_targets diagnostics
    res_url = pc.rebuild_prototype_composites(
        set_names=["https://www.tcdb.com/ViewSet.cfm/sid/999001/2026-Topps-Series-1"],
        incremental=True,
        base_dir=isolated_env["root"],
        set_library_dir=isolated_env["root"] / "SetLibrary",
        checklist_path=isolated_env["checklists_dir"] / "Master_Checklist.csv",
    )
    assert res_url["rebuilt_sets"] == 1
    assert res_url["matched_targets"] == ["2026 Topps Series 1"]
    assert res_url["last_built_at"]

    # 4. Unmatched target diagnostic check
    res_unmatched = pc.rebuild_prototype_composites(
        set_names=["Nonexistent_Set_XYZ_999"],
        incremental=True,
        base_dir=isolated_env["root"],
        set_library_dir=isolated_env["root"] / "SetLibrary",
        checklist_path=isolated_env["checklists_dir"] / "Master_Checklist.csv",
    )
    assert res_unmatched["rebuilt_sets"] == 0
    assert "Nonexistent_Set_XYZ_999" in res_unmatched["unmatched_targets"]


# ------------------------------------------------------------------------------
# 6. Daily Log Digest + Google Drive Sync + Startup Catch-Up
# ------------------------------------------------------------------------------
def test_daily_log_digest_classification_sanitization_catchup_and_gdrive_sync(isolated_env):
    from Core import log_digest as ld
    from Core import maintenance_scheduler as ms

    logs_root: Path = isolated_env["logs_root"]
    sched_path = isolated_env["root"] / "Data" / "maintenance_schedule.json"
    drive_mount = isolated_env["root"] / "MockGDrive" / "My Drive"
    drive_sync_dir = drive_mount / "Tabulas Card Hub" / "Log Digests"

    now_dt = datetime(2026, 12, 16, 0, 15, 0)
    yest_dt = now_dt - timedelta(days=1)
    two_days_ago_dt = now_dt - timedelta(days=2)

    def _write_log(dt_obj: datetime, lines: list[str]) -> Path:
        p = logs_root / dt_obj.strftime("%Y-%m-%d") / f"{dt_obj.strftime('%Y%m%d')}_master.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    # Yesterday's log with routine INFO lines, secrets, proxy creds, cookies, scraper noise, and real errors
    yest_log = _write_log(
        yest_dt,
        [
            "[2026-12-15 00:10:01.100] [PID:100:MainThread] [INFO] [STARTUP] Hub started",
            "[2026-12-15 01:00:00.000] [PID:100:MainThread] [INFO] [WORKER:slot_1] Downloading Images Only for '2026 Topps Series 1': 100 cards",
            "[2026-12-15 01:00:01.000] [PID:100:MainThread] [INFO] [WORKER:slot_1] No TCDB image available for #403 (500 cards)",
            "[2026-12-15 01:00:02.000] [PID:100:MainThread] [INFO] [WORKER:slot_1] Variations / Errors: 0 rows extracted.",
            "[2026-12-15 01:00:03.000] [PID:100:MainThread] [INFO] [WORKER:slot_1] [HTTP GET] Subset 'Gold Foil' Page 1/1 -> https://www.tcdb.com/x",
            "[2026-12-15 01:00:04.000] [PID:100:MainThread] [INFO] [HTTP] GET /api/inventory -> 200 (1542.3ms)",
            "[2026-12-15 01:00:05.000] [PID:100:MainThread] [WARN] [SCRAPER] Proxy http://alice:supersecret@proxy.example.com:8080 failed Authorization: Bearer tok_abc123 api_key=key_999 token=t_888 password=pw_777 cf_clearance=cf_secret_val",
            "[2026-12-15 01:00:06.000] [PID:100:MainThread] [ERROR] [HTTP] POST /api/sync -> 500 (120.0ms) | error=boom",
            "[2026-12-15 01:00:07.000] [PID:100:MainThread] [INFO] [STAGE2] Card #1 id=1.25s par=0.45s",
        ],
    )
    # 2 days ago log for 7-day startup catch-up
    _write_log(
        two_days_ago_dt,
        [
            "[2026-12-14 12:00:00.000] [PID:99:MainThread] [INFO] [STARTUP] Earlier boot",
        ],
    )

    # 1. Schedule registration & persistence
    ms.update_maintenance_schedule(
        {
            "daily_log_digest": {
                "enabled": True,
                "sync_to_gdrive": True,
                "gdrive_sync_dir": str(drive_sync_dir),
            }
        },
        schedule_path=sched_path,
    )
    sched = ms.load_maintenance_schedule(sched_path)
    d_cfg = sched["tasks"]["daily_log_digest"]
    assert d_cfg["time_of_day"] == "00:15"
    assert d_cfg["sync_to_gdrive"] is True
    assert d_cfg["gdrive_sync_dir"] == str(drive_sync_dir)
    assert ms.is_task_due(d_cfg, now=now_dt) is True

    # 2. Offline Drive fallback -> logs [WARN] cleanly without failing
    res_offline = ld.run_daily_log_digest(
        mode="yesterday",
        logs_root=logs_root,
        sync_to_gdrive=True,
        gdrive_sync_dir=str(drive_sync_dir),
        now=now_dt,
    )
    assert res_offline["ok"] is True
    assert res_offline["gdrive"]["offline"] is True
    assert "[WARN]" in res_offline["gdrive"]["message"]

    yest_digest_p = ld.get_digest_output_path(yest_dt, logs_root=logs_root)
    assert yest_digest_p.exists()
    digest_txt = yest_digest_p.read_text(encoding="utf-8")

    # Strict error classification: INFO lines never in ERROR / WARNING section
    err_section = digest_txt.split("--- TOP 25 ERROR / WARNING / 4XX-5XX PATTERNS ---", 1)[1].split("--- TOP 15 STRIPPED", 1)[0]
    assert "No TCDB image available" not in err_section
    assert "Variations / Errors" not in err_section
    assert "POST /api/sync -> <N>" in err_section

    # Secret/PII sanitization
    for leaked in ("supersecret", "tok_abc123", "key_999", "t_888", "pw_777", "cf_secret_val"):
        assert leaked not in digest_txt

    # Per-set rollup & Card ID timing present
    assert "2026 Topps Series 1" in digest_txt
    assert "CARD ID TIMING SUMMARY" in digest_txt

    # 3. Grow yesterday's raw log + mount Drive -> startup catch-up re-distills & syncs missed days
    drive_mount.mkdir(parents=True, exist_ok=True)
    with yest_log.open("a", encoding="utf-8") as fh:
        fh.write("[2026-12-15 23:59:00.000] [PID:100:MainThread] [INFO] [SHUTDOWN] Clean exit\n")

    catchup_res = ms.run_startup_log_digest_catchup(
        schedule_path=sched_path,
        logs_root=logs_root,
        now=now_dt,
    )
    assert catchup_res["ok"] is True
    assert any(r["ymd"] == yest_dt.strftime("%Y%m%d") for r in catchup_res["distilled"])
    assert catchup_res["gdrive"]["synced"] is True
    assert (drive_sync_dir / f"{yest_dt.strftime('%Y%m%d')}_tabulas_digest.txt").exists()
    assert (drive_sync_dir / f"{two_days_ago_dt.strftime('%Y%m%d')}_tabulas_digest.txt").exists()
    assert (drive_sync_dir / "LATEST_7_DAYS_SUMMARY.md").exists()
    assert "Clean exit" in yest_digest_p.read_text(encoding="utf-8")

    # 4. On-demand manual=True execution via run_maintenance_task targets today's live log immediately
    _write_log(
        now_dt,
        [
            "[2026-12-16 00:05:00.000] [PID:200:MainThread] [INFO] [STARTUP] Today live event",
        ],
    )
    res_manual = ms.run_maintenance_task(
        "daily_log_digest",
        schedule_path=sched_path,
        manual=True,
        respect_idle_guard=False,
        now=now_dt,
    )
    assert res_manual["success"] is True
    today_digest_p = ld.get_digest_output_path(now_dt, logs_root=logs_root)
    assert today_digest_p.exists()
    assert "Today live event" in today_digest_p.read_text(encoding="utf-8")


# ------------------------------------------------------------------------------
# 7. Phase B Add-On: Capability-Scoped Proxy Health (Web vs. Images) & Direct Slot
# ------------------------------------------------------------------------------
def test_capability_scoped_proxy_health_web_vs_images(isolated_env):
    pm = isolated_env["pm"]
    se = isolated_env["se"]
    proxy_dir: Path = isolated_env["proxy_dir"]

    (proxy_dir / "wp1.conf").write_text("WGConfig = wg_ca.conf\n[http]\nBindAddress = 127.0.0.1:8881\n", encoding="utf-8")
    (proxy_dir / "wp2.conf").write_text("WGConfig = wg_us.conf\n[http]\nBindAddress = 127.0.0.1:8882\n", encoding="utf-8")
    pool = ["http://127.0.0.1:8881", "http://127.0.0.1:8882"]
    t0 = 1_700_005_000.0

    # 1. Proxy with web_ok=True, images_ok=False (via probe status) is skipped when require_images=True
    #    but still selected when require_images=False.
    cap_status = {
        pool[0]: {"web_ok": True, "images_ok": False, "images_error": "Images HTTP 403"},
        pool[1]: {"web_ok": True, "images_ok": True},
    }
    sel_img = pm.select_best_available_proxy(
        pool,
        preferred_index=0,
        now=t0,
        require_images=True,
        include_direct=False,
        capability_status=cap_status,
    )
    assert sel_img["selected_proxy"] == pool[1]

    sel_web = pm.select_best_available_proxy(
        pool,
        preferred_index=0,
        now=t0,
        require_images=False,
        include_direct=False,
        capability_status=cap_status,
    )
    assert sel_web["selected_proxy"] == pool[0]

    # 2. Images-only quarantine leaves web eligible while removing proxy from image jobs
    q_img = pm.quarantine_proxy_profile(pool[0], reason="403_cf_block", capability="images", now=t0)
    assert q_img["images_quarantined"] is True
    assert q_img["web_quarantined"] is False
    assert q_img["images_quarantine_remaining_s"] == 900
    assert q_img["web_quarantine_remaining_s"] == 0

    sel_after_img_q_for_imgs = pm.select_best_available_proxy(pool, preferred_index=0, now=t0 + 5.0, require_images=True, include_direct=False)
    assert sel_after_img_q_for_imgs["selected_proxy"] == pool[1]
    sel_after_img_q_for_web = pm.select_best_available_proxy(pool, preferred_index=0, now=t0 + 5.0, require_images=False, include_direct=False)
    assert sel_after_img_q_for_web["selected_proxy"] == pool[0]

    # 3. Full HTML WAF hardblock quarantines BOTH web and images
    q_both = pm.quarantine_proxy_profile(pool[0], reason="Cloudflare WAF hardblock", capability="both", now=t0 + 10.0)
    assert q_both["web_quarantined"] is True
    assert q_both["images_quarantined"] is True

    # 4. get_proxies_status probes web + images (with TTL caching) and exposes structured fields
    pm.clear_proxy_quarantine()
    probe_calls = {"n": 0}

    def _fake_requests_get(url: str, **kwargs):
        probe_calls["n"] += 1
        px = (kwargs.get("proxies") or {}).get("https") or ""
        if "/Images/Large/" in url and px == pool[0]:
            return _MockResponse(403, text="Forbidden", url=url)
        if "/Images/Large/" in url:
            return _MockResponse(200, content=b"\xff\xd8\xff\xe0" + b"0" * 600, url=url)
        if "cdn-cgi/trace" in url:
            return _MockResponse(200, text="ip=198.51.100.5\ncolo=ORD\nloc=US\n", url=url)
        return _MockResponse(200, text="<html>TCDB</html>", url=url)

    with mock.patch.object(pm, "_tcp_port_open", return_value=True), \
         mock.patch.object(pm.requests, "get", side_effect=_fake_requests_get):
        st = pm.get_proxies_status(pool, proxy_dir=proxy_dir, include_direct=True, check_capabilities=True)
        calls_first = probe_calls["n"]
        # Second call within TTL uses cached capability probes
        st_cached = pm.get_proxies_status(pool, proxy_dir=proxy_dir, include_direct=True, check_capabilities=True)
        calls_second = probe_calls["n"]

    assert st["include_direct_in_rotation"] is True
    by_id = {r["profile_id"]: r for r in st["results"]}
    assert by_id["wp1"]["web_ok"] is True
    assert by_id["wp1"]["images_ok"] is False
    assert by_id["wp2"]["web_ok"] is True
    assert by_id["wp2"]["images_ok"] is True
    assert by_id["direct"]["is_direct"] is True
    assert by_id["direct"]["web_ok"] is True
    assert by_id["direct"]["images_ok"] is True
    assert "web_quarantine_remaining_s" in by_id["wp1"]
    assert "images_quarantine_remaining_s" in by_id["wp1"]
    # Cached call only ran trace checks, not TCDB web/image probes
    assert (calls_second - calls_first) == 3
    assert len(st_cached["results"]) == 3


def test_direct_no_proxy_rotation_slot_toggle_and_quarantine(isolated_env):
    pm = isolated_env["pm"]
    cfg = isolated_env["cfg"]

    # Default include_direct_in_rotation is True
    defaults = pm.load_proxy_rotation_settings()
    assert defaults["include_direct_in_rotation"] is True

    # Persist toggle False -> Direct excluded from rotation & status
    saved_off = pm.save_proxy_rotation_settings({"scraper_proxy_pool": ["http://127.0.0.1:8881"], "include_direct_in_rotation": False})
    assert saved_off["include_direct_in_rotation"] is False
    assert pm.load_proxy_rotation_settings()["include_direct_in_rotation"] is False

    pool = ["http://127.0.0.1:8881"]
    t0 = 1_700_010_000.0
    pm.quarantine_proxy_profile(pool[0], reason="403_cf_block", capability="images", now=t0)

    sel_no_direct = pm.select_best_available_proxy(pool, now=t0 + 1.0, require_images=True, include_direct=False)
    assert sel_no_direct["has_selection"] is False
    assert sel_no_direct["all_quarantined"] is True

    # Enable Direct -> falls back to Direct slot cleanly
    sel_with_direct = pm.select_best_available_proxy(pool, now=t0 + 1.0, require_images=True, include_direct=True)
    assert sel_with_direct["has_selection"] is True
    assert sel_with_direct["selected_is_direct"] is True
    assert sel_with_direct["selected_proxy"] == ""

    # Direct itself is subject to capability-scoped escalating quarantine (15m -> 30m -> 60m)
    qd1 = pm.quarantine_proxy_profile("", reason="403_cf_block", capability="images", now=t0 + 2.0)
    assert qd1["is_direct"] is True
    assert qd1["images_quarantined"] is True
    assert qd1["web_quarantined"] is False
    assert qd1["cooldown_seconds"] == 900

    qd2 = pm.quarantine_proxy_profile("direct", reason="403_cf_block", capability="images", now=t0 + 910.0)
    assert qd2["images_strikes"] == 2
    assert qd2["cooldown_seconds"] == 1800

    # With both proxy & Direct quarantined for images, images job has no selection,
    # while web-only job still selects (since web was not quarantined)
    pm.quarantine_proxy_profile(pool[0], reason="403_cf_block", capability="images", now=t0 + 905.0)
    sel_both_img = pm.select_best_available_proxy(pool, now=t0 + 915.0, require_images=True, include_direct=True)
    assert sel_both_img["has_selection"] is False
    assert sel_both_img["all_quarantined"] is True

    sel_both_web = pm.select_best_available_proxy(pool, now=t0 + 915.0, require_images=False, include_direct=True)
    assert sel_both_web["has_selection"] is True


def test_autopause_waits_until_all_eligible_profiles_including_direct_quarantined(isolated_env):
    pm = isolated_env["pm"]
    se = isolated_env["se"]
    proxy_dir: Path = isolated_env["proxy_dir"]

    (proxy_dir / "wp1.conf").write_text("WGConfig = wg_ca.conf\n[http]\nBindAddress = 127.0.0.1:8881\n", encoding="utf-8")
    (proxy_dir / "wp2.conf").write_text("WGConfig = wg_us.conf\n[http]\nBindAddress = 127.0.0.1:8882\n", encoding="utf-8")
    pool = ["http://127.0.0.1:8881", "http://127.0.0.1:8882"]
    fake_pm = {
        "healthy_proxies": pool,
        "results": [{"proxy": p, "ok": True, "ip": "198.51.100.1", "loc": "US", "colo": "EWR", "latency_ms": 10, "error": ""} for p in pool],
        "relaunched": False,
    }

    class _OkSB:
        def __init__(self, **_kw):
            self.driver = _FakeDriver()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def uc_open_with_reconnect(self, _u, _t):
            pass

        def sleep(self, _s):
            pass

    # Case A: Both proxies hit /Images/Large/ 403 -> rotates to Direct (No Proxy) -> succeeds!
    def _direct_succeeds_handler(_url, sess_obj):
        if sess_obj.proxies:
            return _MockResponse(403, text="Forbidden")
        return _MockResponse(200, content=b"\xff\xd8\xff\xe0" + b"0" * 600)

    sess_a = _FakeSession(handler=_direct_succeeds_handler)
    with mock.patch.object(se, "SB", _OkSB), \
         mock.patch.object(se, "ensure_proxies_ready", return_value=fake_pm), \
         mock.patch.object(se.time, "sleep", lambda _s: None):
        out_a = se.connect_session(
            existing_session=sess_a,
            proxy_pool=pool,
            max_attempts=1,
            require_image_probe=True,
            include_direct_in_rotation=True,
        )
    assert out_a is sess_a
    assert sess_a.proxies == {}
    assert se.get_live_scraper_monitor_meta()["proxy_is_direct"] is True

    # Both proxies are quarantined for images ONLY; web is still healthy so checklist-only succeeds!
    q_wp1 = pm.get_proxy_quarantine_info(pool[0])
    q_wp2 = pm.get_proxy_quarantine_info(pool[1])
    assert q_wp1["images_quarantined"] is True and q_wp1["web_quarantined"] is False
    assert q_wp2["images_quarantined"] is True and q_wp2["web_quarantined"] is False

    with mock.patch.object(se, "SB", _OkSB), \
         mock.patch.object(se, "ensure_proxies_ready", return_value=fake_pm), \
         mock.patch.object(se.time, "sleep", lambda _s: None):
        out_web = se.connect_session(
            existing_session=_FakeSession(),
            proxy_pool=pool,
            max_attempts=1,
            require_image_probe=False,
            include_direct_in_rotation=True,
        )
    assert out_web.proxies.get("https") == pool[0]

    # Case B: Reset, then all 3 (wp1, wp2, Direct) hit /Images/Large/ 403 -> auto-pauses with ETA
    pm.clear_proxy_quarantine()
    se.reset_proxy_pool_state()
    sess_all_403 = _FakeSession(handler=lambda _u, _s: _MockResponse(403, text="Forbidden"))
    with mock.patch.object(se, "SB", _OkSB), \
         mock.patch.object(se, "ensure_proxies_ready", return_value=fake_pm), \
         mock.patch.object(se.time, "sleep", lambda _s: None):
        with pytest.raises(se.CloudflareEdgeBlockPaused) as exc_all:
            se.connect_session(
                existing_session=sess_all_403,
                proxy_pool=pool,
                max_attempts=1,
                require_image_probe=True,
                include_direct_in_rotation=True,
            )
    assert "(+ Direct)" in str(exc_all.value)
    assert "eta" in str(exc_all.value).lower()
    # Direct was tried as the 3rd attempt after both proxies
    assert len(sess_all_403.calls) == 3
    assert sess_all_403.calls[2]["proxies"] == {}
