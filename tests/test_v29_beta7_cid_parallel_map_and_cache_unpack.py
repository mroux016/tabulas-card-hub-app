from __future__ import annotations

import csv
import http.server
import json
import threading
import urllib.request
from pathlib import Path

import pytest
from PIL import Image


def _save_tiny_jpg(path: Path, color: tuple[int, int, int], size: tuple[int, int] = (48, 64)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="JPEG", quality=90)


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)


@pytest.fixture()
def isolated_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Strictly `%TEMP%`-isolated vault with zero writes to live Data / Set Library / Archive."""
    vault = tmp_path / "vault"
    data_dir = vault / "Data"
    set_checklists_dir = data_dir / "Set_Checklists"
    ref_lib_dir = vault / "Set_Library" / "Reference_Library"
    batches_dir = vault / "Batches"
    for d in (data_dir, set_checklists_dir, ref_lib_dir, batches_dir):
        d.mkdir(parents=True, exist_ok=True)

    master_chk = data_dir / "Master_Checklist.csv"

    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault))
    monkeypatch.setenv("CARDS_BASE_DIR", str(vault))

    import Core.config as cfg
    import Core.review_api_helpers as rah
    import Core.vision_grader as vg

    monkeypatch.setattr(cfg, "CHECKLIST_PATH", master_chk, raising=False)
    monkeypatch.setattr(cfg, "SET_CHECKLISTS_DIR", set_checklists_dir, raising=False)
    monkeypatch.setattr(cfg, "REFERENCE_TEMPLATES_DIR", ref_lib_dir, raising=False)
    monkeypatch.setattr(vg, "REFERENCE_TEMPLATES_DIR", ref_lib_dir, raising=False)

    rah.clear_checklist_ram_index_cache()
    vg.clear_reference_tolerant_index()

    yield {
        "vault": vault,
        "data_dir": data_dir,
        "master_chk": master_chk,
        "set_checklists_dir": set_checklists_dir,
        "ref_lib_dir": ref_lib_dir,
        "batches_dir": batches_dir,
    }

    rah.clear_checklist_ram_index_cache()
    vg.clear_reference_tolerant_index()


# ------------------------------------------------------------------------------
# 1. `_CHECKLIST_RAM_INDEX_CACHE` 3+-tuple keys + live HTTP GET `/api/templates/card-parallels-map`
# ------------------------------------------------------------------------------
def test_checklist_ram_index_cache_3tuple_keys_and_http_endpoint(
    isolated_vault: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.review_api_helpers as rah
    import launch_tabulas_hub as hub

    ref_root = isolated_vault["ref_lib_dir"]
    set_dir = ref_root / "2026_Topps"
    _save_tiny_jpg(set_dir / "[2026_Topps]_[Base]_[#1]_[Aaron_Judge]_[TCDB11111111]_F.jpg", (200, 30, 30))
    _save_tiny_jpg(set_dir / "[2026_Topps]_[Base]_[#1]_[Aaron_Judge]_[TCDB11111111]_B.jpg", (180, 180, 180))

    monkeypatch.setattr(hub, "REFERENCE_TEMPLATES_DIR", ref_root, raising=False)
    monkeypatch.setattr(hub, "SET_LIBRARY_DIR", ref_root, raising=False)
    monkeypatch.setattr(hub, "CHECKLIST_PATH", isolated_vault["master_chk"], raising=False)

    # Pre-populate `_CHECKLIST_RAM_INDEX_CACHE` with 3-tuple, 4-tuple, and string keys (matching live [PRELOAD])
    with rah._CHECKLIST_RAM_INDEX_LOCK:
        rah._CHECKLIST_RAM_INDEX_CACHE[("2026 topps", 1733500000000, 4096)] = {
            "subsets": ["Base", "Gold", "Holiday Polka Dots"],
        }
        rah._CHECKLIST_RAM_INDEX_CACHE[("2026 topps", 1733500000000, 4096, "preload_v2")] = (
            1733500000000,
            {"subsets_sorted": ["Base", "Rainbow Foil"]},
        )
        rah._CHECKLIST_RAM_INDEX_CACHE["set::2026 topps"] = (
            1733500000000,
            {"subsets_sorted": ["Base", "Silver Crackle"]},
        )

    direct = rah.resolve_card_parallels_map("2026 Topps", "1", reference_templates_dir=ref_root)
    assert direct["ok"] is True
    assert direct["success"] is True
    assert direct["by_parallel"]["Base"]["exact_card_match"] is True
    assert "TCDB11111111" in direct["by_parallel"]["Base"]["front_url"]

    # Real HTTP GET /api/templates/card-parallels-map against _TabulasPythonApiAndReactHandler -> HTTP 200, zero ValueError!
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{port}/api/templates/card-parallels-map?set_name=2026+Topps&card_number=1"
        with urllib.request.urlopen(url, timeout=5) as resp:
            assert resp.status == 200
            payload = json.loads(resp.read().decode("utf-8"))
        assert payload["ok"] is True
        assert payload["by_parallel"]["Base"]["exact_card_match"] is True
        assert "TCDB11111111" in payload["by_parallel"]["Base"]["front_url"]
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=3)


# ------------------------------------------------------------------------------
# 2. 42-char truncated `1991 Topps Baseball 35th Anniversary All Stars` CID-first resolution
# ------------------------------------------------------------------------------
def test_42char_truncated_35th_anniversary_subsets_resolved_by_cid_never_collide(
    isolated_vault: dict[str, Path],
):
    import Core.prototype_composites as pc
    import Core.review_api_helpers as rah
    import Core.vision_grader as vg

    set_name = "2026 Topps"
    sub_base = "1991 Topps Baseball 35th Anniversary All Stars"
    sub_asg = "1991 Topps Baseball 35th Anniversary All Stars All-Star Game"
    sub_pink = "1991 Topps Baseball 35th Anniversary All Stars Pink"
    trunc_42 = "1991_Topps_Baseball_35th_Anniversary_All_S"
    assert len(trunc_42) == 42

    # Checklist rows with distinct TCDB CIDs sharing the identical 42-char filename prefix!
    chk_rows = [
        {
            "Set": set_name,
            "Subset": sub_base,
            "Parallel": "",
            "Card Number": "91AS-15",
            "Player": "Ken Griffey Jr.",
            "Team": "Seattle Mariners",
            "Print Run": "",
            "Attributes": "",
            "TCDB_CID": "36743669",
        },
        {
            "Set": set_name,
            "Subset": sub_asg,
            "Parallel": "",
            "Card Number": "91AS-15",
            "Player": "Ken Griffey Jr.",
            "Team": "Seattle Mariners",
            "Print Run": "",
            "Attributes": "",
            "TCDB_CID": "38999999",  # Missing on disk!
        },
        {
            "Set": set_name,
            "Subset": sub_asg,
            "Parallel": "",
            "Card Number": "91AS-1",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "",
            "Attributes": "",
            "TCDB_CID": "38999901",  # Sibling ON DISK!
        },
        {
            "Set": set_name,
            "Subset": sub_pink,
            "Parallel": "",
            "Card Number": "91AS-15",
            "Player": "Ken Griffey Jr.",
            "Team": "Seattle Mariners",
            "Print Run": "",
            "Attributes": "",
            "TCDB_CID": "38999955",  # Missing on disk, zero Pink siblings on disk!
        },
    ]
    cols = ["Set", "Subset", "Parallel", "Card Number", "Player", "Team", "Print Run", "Attributes", "TCDB_CID"]
    _write_csv(isolated_vault["set_checklists_dir"] / "2026_Topps.csv", cols, chk_rows)
    _write_csv(isolated_vault["master_chk"], cols, chk_rows)

    ref_root = isolated_vault["ref_lib_dir"]
    set_dir = ref_root / "2026_Topps"
    # Base #91AS-15 (TCDB36743669) on disk
    f_base = set_dir / f"[2026_Topps]_[{trunc_42}]_[#91AS-15]_[Ken_Griffey_Jr.]_[TCDB36743669]_F.jpg"
    b_base = set_dir / f"[2026_Topps]_[{trunc_42}]_[#91AS-15]_[Ken_Griffey_Jr.]_[TCDB36743669]_B.jpg"
    # Sibling All-Star Game #91AS-1 (TCDB38999901) on disk
    f_asg_sib = set_dir / f"[2026_Topps]_[{trunc_42}]_[#91AS-1]_[Shohei_Ohtani]_[TCDB38999901]_F.jpg"
    b_asg_sib = set_dir / f"[2026_Topps]_[{trunc_42}]_[#91AS-1]_[Shohei_Ohtani]_[TCDB38999901]_B.jpg"
    _save_tiny_jpg(f_base, (40, 120, 220))
    _save_tiny_jpg(b_base, (210, 210, 210))
    _save_tiny_jpg(f_asg_sib, (230, 40, 80))
    _save_tiny_jpg(b_asg_sib, (220, 200, 180))

    res = rah.resolve_card_parallels_map(set_name, "91AS-15", reference_templates_dir=ref_root)
    by_par = res["by_parallel"]

    # 1. Base returns TCDB36743669 as exact_cid
    assert sub_base in by_par
    assert by_par[sub_base]["exact_card_match"] is True
    assert by_par[sub_base]["match_type"] == "exact_cid"
    assert "TCDB36743669" in by_par[sub_base]["front_url"]
    assert "TCDB36743669" in by_par[sub_base]["back_url"]

    # 2. All-Star Game NEVER returns TCDB36743669 as exact_card_match; returns sibling TCDB38999901 + base_front_url!
    assert sub_asg in by_par
    asg_entry = by_par[sub_asg]
    assert asg_entry["exact_card_match"] is False
    assert asg_entry["match_type"] == "parallel_sample"
    assert "TCDB38999901" in asg_entry["front_url"]
    assert "TCDB36743669" not in asg_entry["front_url"]
    assert "#91AS-1" in asg_entry["sample_label"]
    assert "Shohei Ohtani" in asg_entry["sample_label"]
    assert "TCDB36743669" in asg_entry["base_front_url"]

    # 3. Pink has zero scans on disk -> NEVER returns unmarked Base in front_url; returns base_fallback + base_front_url!
    assert sub_pink in by_par
    pink_entry = by_par[sub_pink]
    assert pink_entry["exact_card_match"] is False
    assert pink_entry["match_type"] == "base_fallback"
    assert pink_entry["front_url"] == ""
    assert "TCDB36743669" in pink_entry["base_front_url"]

    # 4. `enrich_batch_cards_for_guided_review` must NOT leak stale Base `Matched_Template_Front` onto All-Star Game!
    b_dir = isolated_vault["batches_dir"] / "Test_Batch"
    b_dir.mkdir(parents=True, exist_ok=True)
    cards = [
        {
            "SKU": "1000001",
            "Set": set_name,
            "Subset_Parallel": sub_asg,
            "Card_Number": "91AS-15",
            "TCDB_CID": "36743669",  # Stale Base CID on row!
            "Matched_Template_Front": f"2026_Topps/{f_base.name}",
            "Matched_Template_Back": f"2026_Topps/{b_base.name}",
            "Front_File": "",
            "Back_File": "",
        }
    ]
    enriched = rah.enrich_batch_cards_for_guided_review(b_dir, "Test_Batch", cards, reference_templates_dir=ref_root)
    assert enriched[0]["tcdb_exact_match"] is False
    assert enriched[0]["tcdb_match_type"] == "parallel_sample"
    assert "TCDB38999901" in enriched[0]["tcdb_front_url"]
    assert "TCDB36743669" not in enriched[0]["tcdb_front_url"]
    assert "TCDB36743669" in enriched[0]["tcdb_base_front_url"]

    # 5. `vision_grader.resolve_reference_card_tolerant` stops when checklist CID (38999999) is missing on disk!
    vg.clear_reference_tolerant_index()
    hit_base = vg.resolve_reference_card_tolerant(set_name, sub_base, "91AS-15", templates_dir=ref_root)
    assert hit_base is not None
    assert hit_base["match"] == "TCDB"
    assert "TCDB36743669" in hit_base["front_path"]

    hit_asg_missing = vg.resolve_reference_card_tolerant(set_name, sub_asg, "91AS-15", templates_dir=ref_root)
    assert hit_asg_missing is None

    # 6. `prototype_composites._build_set_prototypes` buckets TCDB36743669 & TCDB38999901 into distinct `proto_finishes` subsets!
    discovered = pc._discover_set_template_pairs(ref_root)
    all_items = [it for lst in discovered.values() for it in lst]
    assert len(all_items) == 2
    _proto_cards, proto_finishes, _fam_meta = pc._build_set_prototypes(all_items, catalog_reader=None)
    subsets_built = {f["parallel_subset"] for f in proto_finishes}
    assert sub_base in subsets_built
    assert sub_asg in subsets_built
    assert len(subsets_built) == 2


# ------------------------------------------------------------------------------
# 3. Short subset names ("Holiday", "Holo Foil", "Dugout Peeks") NEVER prefix-match longer parallels
# ------------------------------------------------------------------------------
def test_short_subset_names_never_prefix_match_longer_parallels(isolated_vault: dict[str, Path]):
    import Core.review_api_helpers as rah

    set_name = "2026 Topps"
    ref_root = isolated_vault["ref_lib_dir"]
    set_dir = ref_root / "2026_Topps"

    # Non-CID files (<40-char brackets) on disk
    _save_tiny_jpg(set_dir / "2026_Topps_[Holiday_Polka_Dots_Green_Pink]_[#100]_Aaron_Judge_[TCDB0]_F.jpg", (50, 200, 120))
    _save_tiny_jpg(set_dir / "2026_Topps_[Pink_Holo_Foil]_[#100]_Aaron_Judge_[TCDB0]_F.jpg", (230, 100, 180))
    _save_tiny_jpg(set_dir / "2026_Topps_[Dugout_Peeks_Gold]_[#100]_Aaron_Judge_[TCDB0]_F.jpg", (220, 180, 40))

    # Query via resolve_parallel_preview -> ZERO false prefix matches!
    for short_sub in ("Holiday", "Holo Foil", "Dugout Peeks"):
        prev = rah.resolve_parallel_preview(set_name, "100", short_sub, reference_templates_dir=ref_root)
        assert prev["found"] is False, f"{short_sub!r} must NOT prefix-match longer parallel on disk!"
        assert prev["front_url"] == ""
        assert prev["exact_card_match"] is False

        tol = rah.resolve_template_reference_paths_tolerant(
            set_name, short_sub, "100", reference_templates_dir=ref_root
        )
        assert tol["front_rel"] == ""
        assert tol["exact_card_match"] is False

    # Exact full subset name DOES match cleanly as exact_filename!
    exact_prev = rah.resolve_parallel_preview(
        set_name, "100", "Holiday Polka Dots Green Pink", reference_templates_dir=ref_root
    )
    assert exact_prev["found"] is True
    assert exact_prev["exact_card_match"] is True
    assert exact_prev["match_type"] == "exact_filename"
    assert "Holiday_Polka_Dots_Green_Pink" in exact_prev["front_url"]

    # Also verify resolve_card_parallels_map with extra_subsets=["Holiday", "Dugout Peeks"] does NOT assign wrong URLs
    pmap = rah.resolve_card_parallels_map(
        set_name,
        "100",
        reference_templates_dir=ref_root,
        extra_subsets=["Holiday", "Holo Foil", "Dugout Peeks"],
    )
    assert "Holiday" not in pmap["by_parallel"] or pmap["by_parallel"]["Holiday"]["front_url"] == ""
    assert "Holo Foil" not in pmap["by_parallel"] or pmap["by_parallel"]["Holo Foil"]["front_url"] == ""
    assert "Dugout Peeks" not in pmap["by_parallel"] or pmap["by_parallel"]["Dugout Peeks"]["front_url"] == ""
    assert pmap["by_parallel"]["Holiday Polka Dots Green Pink"]["exact_card_match"] is True


# ------------------------------------------------------------------------------
# 4. Checklist CID extraction fallback (`TCDB_ID`, `Card_ID`, `Front_URL` digits)
# ------------------------------------------------------------------------------
def test_checklist_cid_extraction_from_tcdb_id_card_id_and_front_url(isolated_vault: dict[str, Path]):
    from Core.config import extract_checklist_row_cid
    import Core.review_api_helpers as rah

    assert extract_checklist_row_cid({"TCDB_CID": "", "TCDB_ID": "TCDB55511122"}) == "55511122"
    assert extract_checklist_row_cid({"TCDB_CID": "0", "Card_ID": "77788899"}) == "77788899"
    assert (
        extract_checklist_row_cid(
            {"TCDB_CID": "", "Front_URL": "https://www.tcdb.com/Images/Cards/Baseball/441234/441234-36743669Fr.jpg"}
        )
        == "36743669"
    )
    assert extract_checklist_row_cid({"TCDB_CID": "0", "TCDB_ID": "TCDB0"}) == ""

    cols = ["Set", "Subset", "Parallel", "Card Number", "Player", "Team", "Print Run", "Attributes", "TCDB_CID", "TCDB_ID", "Front_URL"]
    _write_csv(
        isolated_vault["set_checklists_dir"] / "2026_Topps.csv",
        cols,
        [
            {
                "Set": "2026 Topps",
                "Subset": "Gold",
                "Parallel": "",
                "Card Number": "7",
                "Player": "Bobby Witt Jr.",
                "Team": "Kansas City Royals",
                "Print Run": "/2026",
                "Attributes": "",
                "TCDB_CID": "",
                "TCDB_ID": "",
                "Front_URL": "https://www.tcdb.com/Images/Cards/Baseball/500001/500001-99887766Fr.jpg",
            }
        ],
    )
    cid_idx = rah.get_set_checklist_cid_index("2026 Topps")
    assert cid_idx["row_by_cid"]["99887766"]["subset"] == "Gold"
    assert cid_idx["row_by_cid"]["99887766"]["player"] == "Bobby Witt Jr."


# ------------------------------------------------------------------------------
# 5. `App.jsx` Babel compile + retry cooldown & honest sample/base toggle guards
# ------------------------------------------------------------------------------
def test_app_jsx_babel_compile_and_ui_guards():
    import Core.app_version as app_version
    import launch_tabulas_hub as hub

    app_jsx_path = Path(__file__).resolve().parent.parent / "App.jsx"
    html = hub._build_tabulas_react_html_v2(app_jsx_path)
    assert app_version.compare_versions(app_version.APP_VERSION, "0.29.0-beta.7") >= 0
    assert app_version.APP_VERSION in html

    src = app_jsx_path.read_text(encoding="utf-8")
    assert "_failedCardParallelsMap" in src
    assert "CARD_PARALLELS_FAIL_COOLDOWN_MS" in src
    assert "const truncPrefix = normSub.slice(0, 32)" not in src
    assert "No TCDB Scan for #" in src
    assert "No TCDB Scan for ${cleanCurSub}" in src
    assert "🎨 Parallel Sample" in src
    assert "👤 #${cleanCardNum || '?'} Base" in src or "👤 #{cleanCardNum || '?'} Base" in src
