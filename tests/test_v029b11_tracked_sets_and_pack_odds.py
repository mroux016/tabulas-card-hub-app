from __future__ import annotations

import base64
import csv
import json
import io
from pathlib import Path

import pandas as pd
import pymupdf
import pytest


def _make_fake_handler(hub_mod):
    class _FakeHandler(hub_mod._TabulasPythonApiAndReactHandler):
        def __init__(self):
            self.responses: list[tuple[int, object]] = []
            self.wfile = io.BytesIO()
            self.headers = {}

        def _send_json(self, data, status: int = 200, no_cache: bool = False):
            self.responses.append((status, data))

    return _FakeHandler


def _invoke_get(hub_mod, path: str):
    cls = _make_fake_handler(hub_mod)
    h = cls()
    h.path = path
    h.do_GET()
    assert h.responses, f"No response recorded for GET {path}"
    return h.responses[0]


def _invoke_post_json(hub_mod, path: str, payload):
    cls = _make_fake_handler(hub_mod)
    body = json.dumps(payload).encode("utf-8")
    h = cls()
    h.path = path
    h.headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
    h.rfile = io.BytesIO(body)
    h.do_POST()
    assert h.responses, f"No response recorded for POST {path}"
    return h.responses[0]


def _invoke_post_multipart(hub_mod, path: str, fields: dict[str, str], files: dict[str, tuple[str, bytes]]):
    boundary = "----TabulasTestBoundary987654"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n"
            ).encode("utf-8")
        )
    for k, (fname, fbytes) in files.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                f"Content-Type: application/pdf\r\n\r\n"
            ).encode("utf-8")
            + fbytes
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)

    cls = _make_fake_handler(hub_mod)
    h = cls()
    h.path = path
    h.headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body)),
    }
    h.rfile = io.BytesIO(body)
    h.do_POST()
    assert h.responses, f"No response recorded for POST {path}"
    return h.responses[0]


def _build_pdf_bytes(lines: list[str]) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=792)
    y = 50
    for ln in lines:
        page.insert_text((45, y), ln, fontsize=10)
        y += 16
        if y > 740:
            page = doc.new_page(width=612, height=792)
            y = 50
    data = doc.tobytes()
    doc.close()
    return data


def _setup_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import Core.config as cfg
    import Core.scraper_engine as se
    import launch_tabulas_hub as hub

    cache_chk = tmp_path / "Cache" / "Checklists"
    cp_dir = cache_chk / "Checkpoints"
    data_chk = tmp_path / "Data" / "Checklists_and_Resources"
    set_chk_dir = data_chk / "Set_Checklists"
    ref_dir = tmp_path / "SetLibrary" / "Reference_Library"
    for d in (cache_chk, cp_dir, data_chk, set_chk_dir, ref_dir):
        d.mkdir(parents=True, exist_ok=True)

    trk_file = cache_chk / "tracked_sets.json"
    cart_file = cache_chk / "tcdb_set_cart.json"
    rel_file = cache_chk / "set_release_dates.json"
    dir_csv = data_chk / "TCDB_Set_Directory.csv"
    master_csv = data_chk / "Master_Checklist.csv"

    monkeypatch.setattr(cfg, "BASE_DIR", tmp_path)
    monkeypatch.setattr(cfg, "DATA_DIR", tmp_path / "Data")
    monkeypatch.setattr(cfg, "CACHE_DIR", tmp_path / "Cache")
    monkeypatch.setattr(cfg, "CACHE_CHECKLISTS_DIR", cache_chk)
    monkeypatch.setattr(cfg, "CACHE_CHECKPOINTS_DIR", cp_dir)
    monkeypatch.setattr(cfg, "CHECKLIST_DIR", data_chk)
    monkeypatch.setattr(cfg, "SET_CHECKLISTS_DIR", set_chk_dir)
    monkeypatch.setattr(cfg, "CHECKLIST_PATH", master_csv)
    monkeypatch.setattr(cfg, "MASTER_DIRECTORY_CSV_FILE", dir_csv)
    monkeypatch.setattr(cfg, "TRACKING_FILE", trk_file)
    monkeypatch.setattr(cfg, "SET_CART_JSON_FILE", cart_file)
    monkeypatch.setattr(cfg, "SET_RELEASE_DATES_FILE", rel_file)

    monkeypatch.setattr(se, "TRACKING_FILE", trk_file)
    monkeypatch.setattr(se, "CACHE_CHECKPOINTS_DIR", cp_dir)
    monkeypatch.setattr(se, "SET_CART_FILE", cart_file)
    monkeypatch.setattr(se, "MASTER_DIRECTORY_FILE", dir_csv)
    monkeypatch.setattr(se, "SET_CHECKLISTS_DIR", set_chk_dir)
    monkeypatch.setattr(se, "REFERENCE_TEMPLATES_DIR", ref_dir)
    se._DIR_RELEASE_DATE_CACHE.update({"mtime": -1.0, "path": "", "by_sid": {}, "by_key": {}})

    monkeypatch.setattr(hub, "TRACKING_FILE", trk_file)
    monkeypatch.setattr(hub, "SET_CART_JSON_FILE", cart_file)
    monkeypatch.setattr(hub, "MASTER_DIRECTORY_CSV_FILE", dir_csv)
    monkeypatch.setattr(hub, "SET_CHECKLISTS_DIR", set_chk_dir)
    monkeypatch.setattr(hub, "CHECKLIST_PATH", master_csv)
    monkeypatch.setattr(hub, "_log_ui_action_to_file", lambda *_a, **_kw: None)
    with hub._MEM_CACHE_LOCK:
        hub._DIR_MEM_CACHE["mtime"] = -1.0
        hub._CHK_MASTER_CACHE.update({"mtime": -1.0, "path": "", "df": None, "known_sets": [], "known_years": []})
        hub._CHK_SET_CACHE.clear()

    return {
        "trk_file": trk_file,
        "bak_file": cache_chk / "tracked_sets.bak.json",
        "cp_dir": cp_dir,
        "rel_file": rel_file,
        "dir_csv": dir_csv,
        "set_chk_dir": set_chk_dir,
        "master_csv": master_csv,
        "data_chk": data_chk,
        "se": se,
        "hub": hub,
    }


def _sample_tracked_entry(sid: int, name_slug: str, folder: str, last_scraped: str = "2026-03-01 10:00"):
    url = f"https://www.tcdb.com/ViewSet.cfm/sid/{sid}/{name_slug}"
    meta = {
        "folder_name": folder,
        "sport": "Baseball",
        "year": "2026",
        "manufacturer": "Topps",
        "checklist_source": "Auto",
        "checklist_set_name": folder.replace("_", " "),
        "last_scraped": last_scraped,
        "last_upgraded": "",
        "release_date": "2026-02-11",
        "release_date_display": "Feb 11, 2026",
        "release_status": "",
    }
    return url, meta


# ==============================================================================
# 1. TRACKED SETS MERGE, BACKUP, GUARDRAIL & CHECKPOINT RECOVERY
# ==============================================================================
def test_tracked_sets_merge_backup_and_bulk_shrink_guardrail(tmp_path, monkeypatch):
    env = _setup_isolated_env(tmp_path, monkeypatch)
    se = env["se"]
    hub = env["hub"]
    trk_file = env["trk_file"]
    bak_file = env["bak_file"]

    # Seed 6 existing tracked sets
    initial = {}
    for idx in range(1, 7):
        u, m = _sample_tracked_entry(500000 + idx, f"2026-Topps-Set-{idx}", f"2026_Topps_Set_{idx}_Baseball")
        initial[u] = m
    trk_file.write_text(json.dumps(initial, indent=2), encoding="utf-8")

    # 1. Adding 1 new set via save_all_tracked_sets merges instead of overwriting!
    u_new, m_new = _sample_tracked_entry(500099, "2026-Topps-Chrome-Baseball", "2026_Topps_Chrome_Baseball")
    merged = se.save_all_tracked_sets({u_new: m_new})
    assert len(merged) == 7
    assert bak_file.exists()
    bak_loaded = json.loads(bak_file.read_text(encoding="utf-8"))
    assert len(bak_loaded) == 6  # rolling backup captured pre-mutation state!

    # Verify exact 11-key schema preserved
    expected_keys = {
        "folder_name",
        "sport",
        "year",
        "manufacturer",
        "checklist_source",
        "checklist_set_name",
        "last_scraped",
        "last_upgraded",
        "release_date",
        "release_date_display",
        "release_status",
    }
    assert set(merged[u_new].keys()) == expected_keys

    # 2. Updating same SID under a different slug merges in-place (still 7 sets, no duplicate)
    u_alt_slug = "https://www.tcdb.com/ViewSet.cfm/sid/500099/2026-Topps-Chrome"
    merged2 = se.save_all_tracked_sets({u_alt_slug: {"folder_name": "2026_Topps_Chrome_Baseball", "last_scraped": "2026-04-01 12:00"}})
    assert len(merged2) == 7

    # 3. Bulk-shrink guardrail blocks saving 2 of 7 sets (>50% drop) via POST /api/config/tracked-sets -> HTTP 409
    current_list = hub._load_tracked_sets_list()
    assert len(current_list) == 7
    st_409, res_409 = _invoke_post_json(hub, "/api/config/tracked-sets", current_list[:2])
    assert st_409 == 409
    assert res_409["success"] is False
    assert res_409["code"] == "BULK_SHRINK_BLOCKED"
    assert res_409["existingCount"] == 7
    assert res_409["proposedCount"] == 2
    assert len(se.load_tracked_sets_meta(prioritize=False)) == 7

    # 4. Single-row delete (7 -> 6) via legacy list succeeds!
    st_del1, res_del1 = _invoke_post_json(hub, "/api/config/tracked-sets", current_list[:-1])
    assert st_del1 == 200
    assert res_del1["success"] is True
    assert len(res_del1["trackedSets"]) == 6

    # 5. Dict payload with explicit allow_shrink=True succeeds for intentional shrink (6 -> 2)
    st_allow, res_allow = _invoke_post_json(
        hub,
        "/api/config/tracked-sets",
        {"items": current_list[:2], "allow_shrink": True},
    )
    assert st_allow == 200
    assert res_allow["success"] is True
    assert len(res_allow["trackedSets"]) == 2

    # 6. Single-row delete when existing == 2 -> 1 is also allowed (2 - 1 <= 1)
    st_two_to_one, res_two_to_one = _invoke_post_json(hub, "/api/config/tracked-sets", current_list[:1])
    assert st_two_to_one == 200
    assert len(res_two_to_one["trackedSets"]) == 1


def test_tracked_sets_health_and_checkpoint_recovery(tmp_path, monkeypatch):
    env = _setup_isolated_env(tmp_path, monkeypatch)
    se = env["se"]
    hub = env["hub"]
    trk_file = env["trk_file"]
    cp_dir = env["cp_dir"]

    # Seed Directory & release_dates store for enrichment
    pd.DataFrame([
        {
            "SID": "610002",
            "Year": "2026",
            "Era": "2026",
            "Sport": "Basketball",
            "Set_Name": "2026 Topps Chrome Basketball",
            "Manufacturer": "Topps",
            "Category": "Major Releases",
            "Release_Date": "2026-07-15",
            "Release_Status": "",
            "Image_Pct": "90%",
            "Folder_Name": "2026_Topps_Chrome_Basketball",
            "TCDB_URL": "https://www.tcdb.com/ViewSet.cfm/sid/610002/2026-Topps-Chrome-Basketball",
            "Last_Crawled": "2026-07-20",
        }
    ]).to_csv(env["dir_csv"], index=False, encoding="utf-8-sig")

    env["rel_file"].write_text(
        json.dumps({
            "by_sid": {
                "610003": {
                    "release_date": "2026-09-01",
                    "release_status": "",
                    "tcdb_url": "https://www.tcdb.com/ViewSet.cfm/sid/610003/2026-Bowman-Baseball",
                }
            },
            "by_key": {},
        }),
        encoding="utf-8",
    )

    # Existing tracked_sets has ONLY set 610001 with custom last_scraped that must NOT be overwritten!
    u_ex, m_ex = _sample_tracked_entry(610001, "2026-Topps-Series-1", "2026_Topps_Series_1_Baseball", last_scraped="2026-08-08 08:08")
    trk_file.write_text(json.dumps({u_ex: m_ex}, indent=2), encoding="utf-8")

    # Local CSVs for 3 scraped sets
    for fn in ("2026_Topps_Series_1_Baseball", "2026_Topps_Chrome_Basketball", "2026_Bowman_Baseball"):
        (env["set_chk_dir"] / f"{fn}.csv").write_text("Set,Subset,Card Number,Player\n", encoding="utf-8")

    # Checkpoint 1: already in tracked_sets (older timestamp - should NOT overwrite existing)
    (cp_dir / "2026_Topps_Series_1_Baseball_checkpoint.json").write_text(
        json.dumps({
            "schema_version": 1,
            "set_key": "2026_Topps_Series_1_Baseball",
            "set_name": "2026 Topps Series 1 Baseball",
            "subsets": {
                "base": {
                    "subset_name": "Base",
                    "subset_url": "https://www.tcdb.com/Checklist.cfm/sid/610001/2026-Topps-Series-1",
                    "is_base": True,
                    "last_verified_at": "2026-01-01T00:00:00",
                }
            },
        }),
        encoding="utf-8",
    )

    # Checkpoint 2: missing from tracked_sets, uses is_base=True + Directory enrichment
    (cp_dir / "2026_Topps_Chrome_Basketball_checkpoint.json").write_text(
        json.dumps({
            "schema_version": 1,
            "set_key": "2026_Topps_Chrome_Basketball",
            "set_name": "2026 Topps Chrome Basketball",
            "subsets": {
                "s1": {
                    "subset_name": "Base Set",
                    "subset_url": "https://www.tcdb.com/Checklist.cfm/sid/610002/2026-Topps-Chrome-Basketball",
                    "is_base": True,
                    "last_verified_at": "2026-07-16T09:00:00",
                },
                "s2": {
                    "subset_name": "Refractors",
                    "subset_url": "https://www.tcdb.com/Checklist.cfm/sid/610002/2026-Topps-Chrome-Basketball",
                    "is_base": False,
                    "last_verified_at": "2026-07-18T11:30:00",
                },
            },
        }),
        encoding="utf-8",
    )

    # Checkpoint 3: missing, no is_base flag -> fallback subset_name == "Base" + release_dates.json enrichment
    (cp_dir / "2026_Bowman_Baseball_checkpoint.json").write_text(
        json.dumps({
            "schema_version": 1,
            "set_key": "2026_Bowman_Baseball",
            "set_name": "2026 Bowman Baseball",
            "subsets": {
                "b": {
                    "subset_name": "Base",
                    "subset_url": "https://www.tcdb.com/Checklist.cfm/sid/610003/2026-Bowman-Baseball",
                    "last_verified_at": "2026-09-02T14:20:00",
                }
            },
        }),
        encoding="utf-8",
    )

    # Checkpoint 4: empty upcoming-set checkpoint (`subsets: {}`) -> reported in `unresolved`
    (cp_dir / "2027_Topps_Upcoming_checkpoint.json").write_text(
        json.dumps({
            "schema_version": 1,
            "set_key": "2027_Topps_Upcoming_Baseball",
            "set_name": "2027 Topps Upcoming Baseball",
            "subsets": {},
        }),
        encoding="utf-8",
    )

    # Health check before recovery
    st_h1, h1 = _invoke_get(hub, "/api/tracked-sets/health")
    assert st_h1 == 200
    assert h1["success"] is True
    assert h1["trackedCount"] == 1
    assert h1["localChecklistCount"] == 3
    assert h1["missingCount"] == 2
    assert h1["needsRecovery"] is True

    # Recover via POST /api/tracked-sets/recover
    st_rec, rec = _invoke_post_json(hub, "/api/tracked-sets/recover", {})
    assert st_rec == 200
    assert rec["success"] is True
    assert rec["existingCount"] == 1
    assert rec["recoveredCount"] == 2
    assert rec["totalCount"] == 3
    assert len(rec["unresolved"]) == 1
    assert rec["unresolved"][0]["set_key"] == "2027_Topps_Upcoming_Baseball"
    assert rec["unresolved"][0]["reason"] == "empty_subsets"

    meta_after = se.load_tracked_sets_meta(prioritize=False)
    assert len(meta_after) == 3
    # Existing entry was NOT overwritten
    assert meta_after[u_ex]["last_scraped"] == "2026-08-08 08:08"

    # Recovered ViewSet.cfm keys + enriched fields
    u_bball = "https://www.tcdb.com/ViewSet.cfm/sid/610002/2026-Topps-Chrome-Basketball"
    assert u_bball in meta_after
    assert meta_after[u_bball]["sport"] == "Basketball"
    assert meta_after[u_bball]["release_date"] == "2026-07-15"
    assert meta_after[u_bball]["last_scraped"] == "2026-07-18T11:30:00"

    u_bowman = "https://www.tcdb.com/ViewSet.cfm/sid/610003/2026-Bowman-Baseball"
    assert u_bowman in meta_after
    assert meta_after[u_bowman]["manufacturer"] == "Bowman"
    assert meta_after[u_bowman]["release_date"] == "2026-09-01"

    # Health check after recovery
    st_h2, h2 = _invoke_get(hub, "/api/tracked-sets/health")
    assert st_h2 == 200
    assert h2["trackedCount"] == 3
    assert h2["missingCount"] == 0
    assert h2["needsRecovery"] is False


# ==============================================================================
# 2. CASE-INSENSITIVE SET DEDUPLICATION (SCOPE BUILDER, CLEANER & CHECKLISTS)
# ==============================================================================
def test_case_insensitive_set_dedup_across_cleaner_scope_and_checklists(tmp_path, monkeypatch):
    env = _setup_isolated_env(tmp_path, monkeypatch)
    hub = env["hub"]

    from Core.checklist_cleaner import normalize_set_name_casing
    import Core.scope_filters as sf
    import Core.scope_staging as ss

    sf.clear_scope_filter_caches()

    # Checklist cleaner casing helper
    assert normalize_set_name_casing("2026 topps baseball") == "2026 Topps Baseball"
    assert normalize_set_name_casing("Unknown set") == "Unknown Set"
    assert normalize_set_name_casing("unknown SET") == "Unknown Set"
    assert normalize_set_name_casing("2025 topps allen & ginter") == "2025 Topps Allen & Ginter"

    # Build Master_Checklist.csv with duplicate case variants
    df_chk = pd.DataFrame([
        {"Set": "2026 topps baseball", "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "Yankees", "Print Run": "", "Attributes": "", "TCDB_CID": "1", "Front_Downloaded": "Yes", "Back_Downloaded": "Yes"},
        {"Set": "2026 Topps Baseball", "Subset": "Rainbow Foil", "Card Number": "1", "Player": "Aaron Judge", "Team": "Yankees", "Print Run": "", "Attributes": "", "TCDB_CID": "2", "Front_Downloaded": "Yes", "Back_Downloaded": "Yes"},
        {"Set": "2026 TOPPS BASEBALL", "Subset": "Stars of MLB", "Card Number": "SMLB-1", "Player": "Shohei Ohtani", "Team": "Dodgers", "Print Run": "", "Attributes": "", "TCDB_CID": "3", "Front_Downloaded": "No", "Back_Downloaded": "No"},
        {"Set": "Unknown set", "Subset": "Base", "Card Number": "99", "Player": "Mystery Player", "Team": "", "Print Run": "", "Attributes": "", "TCDB_CID": "", "Front_Downloaded": "No", "Back_Downloaded": "No"},
        {"Set": "Unknown Set", "Subset": "Insert", "Card Number": "100", "Player": "Mystery Insert", "Team": "", "Print Run": "", "Attributes": "", "TCDB_CID": "", "Front_Downloaded": "No", "Back_Downloaded": "No"},
    ])
    df_chk.to_csv(env["master_csv"], index=False, encoding="utf-8-sig")

    # 1. scope_filters options & preview_scope_filter_counts merge cleanly
    opts_all = sf.get_scope_filter_options(df=df_chk)
    assert opts_all["sets"] == ["2026 Topps Baseball", "Unknown Set"]

    opts_2026 = sf.get_scope_filter_options(set_name="2026 topps baseball", df=df_chk)
    assert opts_2026["set"] == "2026 Topps Baseball"
    assert opts_2026["total_rows"] == 3
    assert set(opts_2026["subsets"]) == {"Base", "Stars of MLB"}
    assert "Rainbow Foil" in opts_2026["parallels"]

    prev = sf.preview_scope_filter_counts(df=df_chk)
    assert prev["per_set_counts"] == {"2026 Topps Baseball": 3, "Unknown Set": 2}

    # 2. scope_staging normalizes and deduplicates case-variant rules
    deduped_rules = ss._dedupe_scope_filter_sets(
        sf.normalize_scope_filters([
            {"set": "2026 topps baseball", "mode": "filtered", "include_subsets": ["Base"]},
            {"set": "2026 Topps Baseball", "mode": "filtered", "include_subsets": ["Stars of MLB"]},
            {"set": "Unknown set", "mode": "all"},
        ])
    )
    assert len(deduped_rules) == 2
    assert deduped_rules[0]["set"] == "2026 Topps Baseball"
    assert deduped_rules[1]["set"] == "Unknown Set"

    # 3. /api/checklists knownSets has zero case-insensitive duplicates
    st_chk, chk_res = _invoke_get(hub, "/api/checklists")
    assert st_chk == 200
    assert chk_res["knownSets"] == ["2026 Topps Baseball", "Unknown Set"]


# ==============================================================================
# 3. PACK ODDS ENGINE, ANCHOR MATH, PDF PARSING, FALLBACK, SCHEDULER & ROUTES
# ==============================================================================
def test_pack_odds_anchor_math_and_deterministic_fallback(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    import Core.pack_odds_engine as poe

    store_p = tmp_path / "Data" / "Checklists_and_Resources" / "Set_Pack_Odds.json"

    # Anchor math: Gold /50 * 350 cards * 1:100 Hobby odds => 1,750,000 packs
    # Unnumbered Rainbow Foil at 1:10 Hobby odds / 350 cards => 500 est_print_run
    derived, total_packs = poe.compute_derived_print_runs(
        [
            {"subset_name": "Base", "odds_by_format": {"Hobby": 1.0}, "serial_max": None, "card_count": 350},
            {"subset_name": "Rainbow Foil", "odds_by_format": {"Hobby": 10.0}, "serial_max": None, "card_count": 350},
            {"subset_name": "Gold", "odds_by_format": {"Hobby": 100.0}, "serial_max": 50, "card_count": 350},
            {"subset_name": "Red", "odds_by_format": {"Hobby": 1000.0}, "serial_max": 5, "card_count": 350},
        ],
        default_card_count=350,
    )
    assert total_packs["Hobby"] == 1_750_000
    by_name = {d["subset_name"]: d for d in derived}
    assert by_name["Gold"]["est_print_run"] == 50
    assert by_name["Rainbow Foil"]["est_print_run"] == 500
    assert by_name["Red"]["est_print_run"] == 5

    # Universal deterministic fallback (Panini Prizm — no odds store entry):
    # Subset_Tier ASC -> Serial Print Run DESC (Unnumbered -> /299 -> /199 -> /10 -> /1) -> Alphabetical
    ranked = poe.rank_subsets_for_set(
        "2025 Panini Prizm Basketball",
        [
            {"subset_name": "Black Finite", "subset_tier": 3, "serial_max": 1},
            {"subset_name": "Gold Prizm", "subset_tier": 2, "serial_max": 10},
            {"subset_name": "Red Prizm", "subset_tier": 2, "serial_max": 299},
            {"subset_name": "Blue Prizm", "subset_tier": 2, "serial_max": 199},
            {"subset_name": "Silver Prizm", "subset_tier": 1, "serial_max": None},
            {"subset_name": "Hyper Prizm", "subset_tier": 1, "serial_max": None},
            {"subset_name": "Base", "subset_tier": 0, "serial_max": None},
        ],
        store_path=store_p,
    )
    assert [r["subset_name"] for r in ranked] == [
        "Base",
        "Hyper Prizm",
        "Silver Prizm",
        "Red Prizm",
        "Blue Prizm",
        "Gold Prizm",
        "Black Finite",
    ]
    assert [r["rarity_rank"] for r in ranked] == [1, 2, 3, 4, 5, 6, 7]

    info_fb = poe.get_subset_rarity_info("2025 Panini Prizm Basketball", "Base", store_path=store_p)
    assert info_fb["source"] == "deterministic_fallback"
    assert info_fb["subset_tier"] == 0


def test_pack_odds_pdf_ingestion_topps_and_print_run_guide(tmp_path, monkeypatch):
    env = _setup_isolated_env(tmp_path, monkeypatch)
    hub = env["hub"]
    import Core.pack_odds_engine as poe

    # Seed checklist subsets for fuzzy/token matching
    pd.DataFrame([
        {"Set": "2026 Topps Series 1 Baseball", "Subset": "Base", "Card Number": "1", "Player": "P1"},
        {"Set": "2026 Topps Series 1 Baseball", "Subset": "Base Foil Filigree", "Card Number": "1", "Player": "P1"},
        {"Set": "2026 Topps Series 1 Baseball", "Subset": "Gold", "Card Number": "1", "Player": "P1"},
        {"Set": "2026 Topps Series 1 Baseball", "Subset": "Rainbow Foil", "Card Number": "1", "Player": "P1"},
        {"Set": "2026 Topps Series 1 Baseball", "Subset": "Orange Foil", "Card Number": "1", "Player": "P1"},
    ]).to_csv(env["set_chk_dir"] / "2026_Topps_Series_1_Baseball.csv", index=False, encoding="utf-8-sig")

    # 1. Topps Odds PDF with wrapped label & scrambled colon ratios
    topps_pdf = _build_pdf_bytes([
        "2026 Topps Series 1 Baseball Odds",
        "Hobby (12 cards per pack)  Jumbo (40 cards per pack)",
        "Subset   Hobby   Jumbo",
        "Rainbow Foil   1 : 10   1:2",
        "Orange Foil",
        "/25   1:1,250   1:250",
        "Gold /2026   1:20   1:5",
    ])
    parsed_topps = poe.parse_topps_odds_pdf(
        topps_pdf,
        set_name="2026 Topps Series 1 Baseball",
        checklist_subsets=["Base", "Rainbow Foil", "Orange Foil", "Gold"],
        default_card_count=350,
    )
    assert parsed_topps["pack_configs"]["Hobby"] == 12
    assert parsed_topps["pack_configs"]["Jumbo"] == 40
    subs_t = parsed_topps["subsets"]
    assert subs_t["rainbow foil"]["odds_by_format"] == {"Hobby": 10.0, "Jumbo": 2.0}
    assert subs_t["orange foil"]["serial_max"] == 25
    assert subs_t["orange foil"]["odds_by_format"] == {"Hobby": 1250.0, "Jumbo": 250.0}
    assert subs_t["rainbow foil"]["est_print_run"] is not None
    assert subs_t["rainbow foil"]["rarity_rank"] < subs_t["orange foil"]["rarity_rank"]

    # 2. Third-party Print-Run Guide PDF (SlabSquatch style: `Base Foil Filagree- ~820 ea`)
    guide_pdf = _build_pdf_bytes([
        "2026 Topps Series 1 Print Run Deep Dive",
        "Base Foil Filagree- ~820 ea",
        "Gold /2026",
        "Rainbow Foil ~1,500 copies",
    ])

    # Upload via POST /api/pack-odds/upload (JSON base64)
    b64_guide = base64.b64encode(guide_pdf).decode("ascii")
    st_up, res_up = _invoke_post_json(
        hub,
        "/api/pack-odds/upload",
        {
            "filename": "2026_Topps_Print_Runs.pdf",
            "content_base64": b64_guide,
            "set_name": "2026 Topps Series 1 Baseball",
            "source_type": "auto",
        },
    )
    assert st_up == 200
    assert res_up["success"] is True
    assert res_up["sourceType"] == "print_run_guide"
    assert res_up["subsetsUpdated"] == 3

    # Verify fuzzy match mapped `Base Foil Filagree` -> `Base Foil Filigree`
    info_fil = poe.get_subset_rarity_info("2026 Topps Series 1 Baseball", "Base Foil Filigree")
    assert info_fil["est_print_run"] == 820
    assert info_fil["source"] == "print_run_guide_pdf"

    # Verify JSON + CSV files were persisted
    json_p = poe.get_pack_odds_json_path()
    csv_p = poe.get_pack_odds_csv_path()
    assert json_p.exists()
    assert csv_p.exists()
    store_loaded = poe.load_pack_odds_store()
    assert "2026 topps series 1 baseball" in store_loaded["sets"]

    # Upload Topps Odds PDF via multipart/form-data
    st_mp, res_mp = _invoke_post_multipart(
        hub,
        "/api/pack-odds/upload",
        {"set_name": "2026 Topps Series 1 Baseball", "source_type": "topps_odds"},
        {"file": ("topps_odds.pdf", topps_pdf)},
    )
    assert st_mp == 200
    assert res_mp["success"] is True
    assert res_mp["sourceType"] == "topps_odds"

    # Verify /api/devtools/refresh-pack-odds
    st_ref, res_ref = _invoke_post_json(hub, "/api/devtools/refresh-pack-odds", {})
    assert st_ref == 200
    assert res_ref["success"] is True
    assert res_ref["setsProcessed"] >= 1
    assert res_ref["subsetsRanked"] >= 4


def test_maintenance_scheduler_refresh_pack_odds_task(tmp_path, monkeypatch):
    env = _setup_isolated_env(tmp_path, monkeypatch)
    import Core.maintenance_scheduler as ms

    assert "refresh_pack_odds" in ms.TASK_DEFINITIONS
    assert ms.TASK_DEFINITIONS["refresh_pack_odds"]["label"] == "Refresh Pack Odds & Card Counts"

    # Seed one checklist CSV so refresh_pack_odds processes it cleanly
    pd.DataFrame([
        {"Set": "2026 Heritage Baseball", "Subset": "Base", "Card Number": "1", "Player": "A"},
        {"Set": "2026 Heritage Baseball", "Subset": "Chrome /999", "Card Number": "1", "Player": "A"},
    ]).to_csv(env["set_chk_dir"] / "2026_Heritage_Baseball.csv", index=False, encoding="utf-8-sig")

    sched_p = tmp_path / "Data" / "maintenance_schedule.json"
    res = ms.run_maintenance_task(
        "refresh_pack_odds",
        schedule_path=sched_p,
        manual=True,
        respect_idle_guard=False,
    )
    assert res["success"] is True
    assert res["status"] == "ok"
    assert "2026 heritage baseball" in (tmp_path / "Data" / "Checklists_and_Resources" / "Set_Pack_Odds.json").read_text(encoding="utf-8").lower()
