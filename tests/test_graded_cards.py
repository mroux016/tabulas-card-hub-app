from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from PIL import Image

import Core.config as cfg
import Core.database as db
import Core.graded_cards as gc


def _make_png_bytes(color: tuple[int, int, int] = (20, 120, 220), size: tuple[int, int] = (120, 168)) -> bytes:
    im = Image.new("RGB", size, color=color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolates all Core.config and Core.database file paths into tmp_path."""
    data_dir = tmp_path / "Data"
    inv_dir = data_dir / "Inventory_Management"
    inv_file = inv_dir / "Inventory.csv"
    reviewed_dir = tmp_path / "Set_Library" / "_My_Collection"
    batches_dir = tmp_path / "Set_Library" / "Unprocessed_Cards" / "Batches"
    input_dir = tmp_path / "Set_Library" / "Unprocessed_Cards" / "Incoming_Scans"
    archive_dir = tmp_path / "Archive"
    logs_dir = tmp_path / "Cache" / "System"

    for d in (data_dir, inv_dir, reviewed_dir, batches_dir, input_dir, archive_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cfg, "DATA_DIR", data_dir)
    monkeypatch.setattr(cfg, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(cfg, "INVENTORY_DIR", inv_dir)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(cfg, "REVIEWED_CARDS_DIR", reviewed_dir)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(cfg, "INPUT_PATH", input_dir)
    monkeypatch.setattr(cfg, "ARCHIVE_DIR", archive_dir)
    monkeypatch.setattr(cfg, "ARCHIVE_SCAN_PATH", archive_dir / "Raw_Scans")
    monkeypatch.setattr(cfg, "PROCESSED_ARCHIVE_DIR", archive_dir / "Committed_Batches")
    monkeypatch.setattr(cfg, "ensure_directories", lambda: None)

    monkeypatch.setattr(db, "INVENTORY_DIR", inv_dir)
    monkeypatch.setattr(db, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(db, "REVIEWED_CARDS_DIR", reviewed_dir)
    monkeypatch.setattr(db, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(db, "INPUT_PATH", input_dir)
    monkeypatch.setattr(db, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(db, "ACTIVE_JOB_STATE_FILE", logs_dir / "job_state_ingest_inventory.json")
    monkeypatch.setattr(db, "ACTIVE_JOB_LOG_FILE", logs_dir / "job_log_ingest_inventory.log")
    monkeypatch.setattr(db, "LEGACY_JOB_LOG_FILE", logs_dir / "active_job_terminal.log")
    monkeypatch.setattr(db, "ensure_directories", lambda: None)

    return SimpleNamespace(
        root=tmp_path,
        data_dir=data_dir,
        inv_file=inv_file,
        reviewed_dir=reviewed_dir,
        batches_dir=batches_dir,
    )


def _base_inventory_row(sku: str, **overrides) -> dict:
    row = {col: "" for col in db.EFFECTIVE_INVENTORY_COLUMNS}
    row.update(
        {
            "SKU": sku,
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2024 Topps Chrome",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Copy_Number": "1",
            "Needs_Review": "False",
            "Label_Printed": "False",
            "Is_Graded": "False",
            "Slab_Verified": "False",
            "Skip_Label": "False",
            "Raw_Price": "25.00",
            "Rec_Sale_Price": "25.00",
            "Min_Sale_Price": "20.00",
        }
    )
    row.update(overrides)
    return row


# ==============================================================================
# 1. GRADED FIELD NORMALIZATION, GROUPING KEYS & BADGES
# ==============================================================================
def test_is_card_graded_and_normalize_fields():
    assert gc.is_card_graded({"Is_Graded": "False"}) is False
    assert gc.is_card_graded({"Is_Graded": "true"}) is True
    assert gc.is_card_graded({"Is_Graded": "1"}) is True
    assert gc.is_card_graded({"Is_Graded": "yes"}) is True
    assert gc.is_card_graded({"Is_Graded": True}) is True
    assert gc.is_card_graded({"Grading_Company": "PSA", "Graded_Grade": "10"}) is True
    assert gc.is_card_graded({"Grading_Company": "PSA", "Graded_Grade": ""}) is False

    norm_psa = gc.normalize_graded_fields(
        {
            "Grading_Company": "psa",
            "Graded_Grade": "GEM MT 10",
            "Cert_Number": " #84729103 ",
            "Slab_Verified": True,
        }
    )
    assert norm_psa["Is_Graded"] == "True"
    assert norm_psa["Grading_Company"] == "PSA"
    assert norm_psa["Graded_Grade"] == "10"
    assert norm_psa["Cert_Number"] == "84729103"
    assert norm_psa["Cert_Lookup_URL"] == "https://www.psacard.com/cert/84729103"
    assert norm_psa["Slab_Verified"] == "True"
    assert norm_psa["Skip_Label"] == "True"

    norm_bgs = gc.normalize_graded_fields(
        {
            "Grading_Company": "Beckett",
            "Graded_Grade": "9.5",
            "Cert_Number": "0012345678",
            "Graded_Subgrades": {"centering": "9.5", "corners": "9.5", "edges": "9.0", "surface": "9.5"},
            "Skip_Label": "False",
        }
    )
    assert norm_bgs["Grading_Company"] == "BGS"
    assert norm_bgs["Graded_Grade"] == "9.5"
    assert norm_bgs["Cert_Lookup_URL"] == "https://www.beckett.com/grading/card-lookup?item_type=BGS&item_id=0012345678"
    assert json.loads(norm_bgs["Graded_Subgrades"]) == {
        "Centering": "9.5",
        "Corners": "9.5",
        "Edges": "9",
        "Surface": "9.5",
    }
    assert norm_bgs["Skip_Label"] == "False"

    norm_cgc = gc.normalize_graded_fields(
        {"Grading_Company": "cgc", "Graded_Grade": "10.0", "Cert_Number": "1401001234"}
    )
    assert norm_cgc["Cert_Lookup_URL"] == "https://www.cgccards.com/certlookup/1401001234"
    assert norm_cgc["Graded_Grade"] == "10"

    norm_raw = gc.normalize_graded_fields({})
    assert norm_raw["Is_Graded"] == "False"
    assert norm_raw["Skip_Label"] == "False"
    assert gc.graded_group_key(norm_raw) == ("RAW", "", "")
    assert gc.format_graded_badge(norm_raw) == ""
    assert gc.graded_group_key(norm_psa) == ("GRADED", "PSA", "10")
    assert gc.format_graded_badge(norm_psa) == "PSA 10"
    assert gc.graded_group_key(norm_bgs) == ("GRADED", "BGS", "9.5")
    assert gc.format_graded_badge(norm_bgs) == "BGS 9.5"


# ==============================================================================
# 2. QR URL PARSING & SLAB IMAGE EXTRACTION
# ==============================================================================
@pytest.mark.parametrize(
    "url,expected_company,expected_cert",
    [
        ("https://www.psacard.com/cert/84729103", "PSA", "84729103"),
        ("http://psacard.com/cert/12345678/psa", "PSA", "12345678"),
        ("https://www.beckett.com/grading/card-lookup?item_type=BGS&item_id=0014567890", "BGS", "0014567890"),
        ("https://www.beckett.com/grading/card-lookup?cert=9876543", "BGS", "9876543"),
        ("https://www.cgccards.com/certlookup/1401001234567/", "CGC", "1401001234567"),
        ("https://www.gosgc.com/cert-code-lookup?code=4567891", "SGC", "4567891"),
    ],
)
def test_parse_cert_from_qr_text(url: str, expected_company: str, expected_cert: str):
    parsed = gc.parse_cert_from_qr_text(url)
    assert parsed["detected"] is True
    assert parsed["company"] == expected_company
    assert parsed["cert_number"] == expected_cert
    assert parsed["cert_url"] != ""


def test_parse_cert_from_qr_text_unrecognized():
    parsed = gc.parse_cert_from_qr_text("https://example.com/not-a-slab")
    assert parsed["detected"] is False
    assert parsed["company"] == ""
    assert parsed["cert_number"] == ""


def test_extract_slab_cert_from_image_ocr_psa_and_bgs():
    dummy_img = Image.new("RGB", (300, 500), color=(255, 255, 255))

    psa_res = gc.extract_slab_cert_from_image(
        dummy_img,
        ocr_text_override="PSA\n2024 TOPPS CHROME #1\nSHOHEI OHTANI\nGEM MT 10\n84729103",
    )
    assert psa_res["detected"] is True
    assert psa_res["company"] == "PSA"
    assert psa_res["cert_number"] == "84729103"
    assert psa_res["grade"] == "10"
    assert psa_res["cert_url"] == "https://www.psacard.com/cert/84729103"
    assert psa_res["source"] == "ocr"
    assert psa_res["confidence"] >= 0.8

    bgs_res = gc.extract_slab_cert_from_image(
        dummy_img,
        ocr_text_override=(
            "BECKETT BGS 9.5\n"
            "Centering 9.5 Corners 9.5 Edges 9.0 Surface 9.5\n"
            "Cert #0014567890"
        ),
    )
    assert bgs_res["detected"] is True
    assert bgs_res["company"] == "BGS"
    assert bgs_res["cert_number"] == "0014567890"
    assert bgs_res["grade"] == "9.5"
    assert bgs_res["subgrades"] == {
        "Centering": "9.5",
        "Corners": "9.5",
        "Edges": "9",
        "Surface": "9.5",
    }


def test_extract_slab_cert_from_image_qr_and_ocr_merge(monkeypatch: pytest.MonkeyPatch):
    dummy_img = Image.new("RGB", (300, 500), color=(255, 255, 255))
    monkeypatch.setattr(gc, "_decode_qr_from_bgr", lambda _bgr: "https://www.psacard.com/cert/55443322")

    res = gc.extract_slab_cert_from_image(dummy_img, ocr_text_override="GEM MT 10")
    assert res["detected"] is True
    assert res["company"] == "PSA"
    assert res["cert_number"] == "55443322"
    assert res["grade"] == "10"
    assert res["source"] == "qr+ocr"
    assert res["confidence"] >= 0.95


# ==============================================================================
# 3. CERT LOOKUP (MOCKED PSA API, PSA HTML, BGS HTML, ERROR FALLBACKS)
# ==============================================================================
class _FakeResponse:
    def __init__(self, status_code: int = 200, text: str = "", json_data=None):
        self.status_code = status_code
        self.text = text
        self._json = json_data

    def json(self):
        if self._json is None:
            raise ValueError("No JSON")
        return self._json


def test_lookup_graded_cert_psa_bearer_api():
    captured = {}

    def fake_get(url, headers=None, timeout=10.0):
        captured["url"] = url
        captured["headers"] = headers
        return _FakeResponse(
            status_code=200,
            json_data={
                "PSACert": {
                    "CertNumber": "84729103",
                    "Year": "2024",
                    "Brand": "TOPPS CHROME",
                    "CardNumber": "1",
                    "Subject": "SHOHEI OHTANI",
                    "Variety": "REFRACTOR",
                    "CardGrade": "GEM MT 10",
                }
            },
        )

    res = gc.lookup_graded_cert("PSA", "84729103", api_token="secret-token-1234", http_get=fake_get)
    assert captured["url"] == "https://api.psacard.com/publicapi/cert/GetByCertNumber/84729103"
    assert captured["headers"]["Authorization"] == "bearer secret-token-1234"
    assert res["success"] is True
    assert res["verified"] is True
    assert res["source"] == "psa_api"
    assert res["grade"] == "10"
    assert res["year"] == "2024"
    assert res["set_name"] == "TOPPS CHROME"
    assert res["player"] == "SHOHEI OHTANI"
    assert res["variety"] == "REFRACTOR"


def test_lookup_graded_cert_psa_html_fallback():
    html_doc = """
    <html><head>
    <title>PSA Cert #84729103 - PSA 10</title>
    <script type="application/ld+json">
    {"@type": "Product", "name": "2024 Topps Chrome #1 Shohei Ohtani", "description": "GEM MT 10"}
    </script>
    </head><body>
    <table>
      <tr><th>Variety/Pedigree</th><td>Refractor</td></tr>
    </table>
    </body></html>
    """

    def fake_get(url, headers=None, timeout=10.0):
        return _FakeResponse(status_code=200, text=html_doc)

    res = gc.lookup_graded_cert("PSA", "84729103", http_get=fake_get)
    assert res["success"] is True
    assert res["verified"] is True
    assert res["source"] == "psa_web"
    assert res["year"] == "2024"
    assert res["set_name"] == "Topps Chrome"
    assert res["card_number"] == "1"
    assert res["player"] == "Shohei Ohtani"
    assert res["variety"] == "Refractor"
    assert res["grade"] == "10"


def test_lookup_graded_cert_bgs_html():
    bgs_html = """
    <html><body>
      <table>
        <tr><th>Year</th><td>2024</td></tr>
        <tr><th>Set Name</th><td>Topps Chrome</td></tr>
        <tr><th>Card Number</th><td>#1</td></tr>
        <tr><th>Player</th><td>Shohei Ohtani</td></tr>
        <tr><th>Variety</th><td>Base</td></tr>
        <tr><th>Final Grade</th><td>9.5</td></tr>
        <tr><th>Centering</th><td>9.5</td></tr>
        <tr><th>Corners</th><td>9.5</td></tr>
        <tr><th>Edges</th><td>9.0</td></tr>
        <tr><th>Surface</th><td>9.5</td></tr>
        <tr><th>Estimated Value</th><td>$120.00</td></tr>
      </table>
    </body></html>
    """

    def fake_get(url, headers=None, timeout=10.0):
        assert "item_id=0014567890" in url
        return _FakeResponse(status_code=200, text=bgs_html)

    res = gc.lookup_graded_cert("BGS", "0014567890", http_get=fake_get)
    assert res["success"] is True
    assert res["verified"] is True
    assert res["source"] == "bgs_web"
    assert res["grade"] == "9.5"
    assert res["subgrades"] == {"Centering": "9.5", "Corners": "9.5", "Edges": "9", "Surface": "9.5"}
    assert res["estimated_value"] == "$120.00"


def test_lookup_graded_cert_error_handling_never_raises():
    def raise_timeout(url, headers=None, timeout=10.0):
        raise TimeoutError("simulated timeout")

    res_timeout = gc.lookup_graded_cert("PSA", "12345678", http_get=raise_timeout)
    assert res_timeout["success"] is False
    assert res_timeout["verified"] is False
    assert "timeout" in res_timeout["error"].lower()

    res_403 = gc.lookup_graded_cert(
        "PSA",
        "12345678",
        http_get=lambda url, headers=None, timeout=10.0: _FakeResponse(status_code=403, text="Forbidden"),
    )
    assert res_403["success"] is False
    assert "403" in res_403["error"]

    res_429 = gc.lookup_graded_cert(
        "BGS",
        "12345678",
        http_get=lambda url, headers=None, timeout=10.0: _FakeResponse(status_code=429, text="Too Many Requests"),
    )
    assert res_429["success"] is False
    assert "429" in res_429["error"]

    # SGC cert URL builder + lookup handling
    assert gc.build_cert_lookup_url("SGC", "4567891") == "https://www.gosgc.com/cert-code-lookup?code=4567891"
    sgc_html = """
    <html><head><title>SGC Cert #4567891 - SGC 10</title></head><body>
      <table>
        <tr><th>Year</th><td>2024</td></tr>
        <tr><th>Set</th><td>Bowman</td></tr>
        <tr><th>Card #</th><td>33</td></tr>
        <tr><th>Player</th><td>Shohei Ohtani</td></tr>
        <tr><th>Grade</th><td>10</td></tr>
      </table>
    </body></html>
    """
    res_sgc = gc.lookup_graded_cert(
        "SGC",
        "4567891",
        http_get=lambda url, headers=None, timeout=10.0: _FakeResponse(status_code=200, text=sgc_html),
    )
    assert res_sgc["success"] is True
    assert res_sgc["verified"] is True
    assert res_sgc["company"] == "SGC"
    assert res_sgc["source"] == "sgc_web"
    assert res_sgc["cert_url"] == "https://www.gosgc.com/cert-code-lookup?code=4567891"
    assert res_sgc["grade"] == "10"


# ==============================================================================
# 4. LOCAL SETTINGS PERSISTENCE
# ==============================================================================
def test_graded_settings_load_save_and_mask(isolated_env):
    initial = gc.load_graded_settings(mask_token=True)
    assert initial["psa_api_token"] == ""
    assert initial["has_psa_api_token"] is False

    saved = gc.save_graded_settings({"psa_api_token": "psa_live_token_9876"})
    assert saved["psa_api_token"] == "psa_live_token_9876"
    assert saved["has_psa_api_token"] is True

    unmasked = gc.load_graded_settings(mask_token=False)
    assert unmasked["psa_api_token"] == "psa_live_token_9876"

    masked = gc.load_graded_settings(mask_token=True)
    assert masked["has_psa_api_token"] is True
    assert masked["psa_api_token"].endswith("9876")
    assert "psa_live_token" not in masked["psa_api_token"]


# ==============================================================================
# 5. INVENTORY SEPARATION, COPY NUMBERING & ROLLUP GROUPING
# ==============================================================================
def test_legacy_inventory_loads_with_graded_defaults(isolated_env):
    legacy_df = pd.DataFrame(
        [
            {
                "SKU": "1000001",
                "Set": "2024 Topps Chrome",
                "Subset": "Base",
                "Card Number": "1",
                "Player": "Shohei Ohtani",
                "Raw_Price": "15.00",
            }
        ]
    )
    legacy_df.to_csv(isolated_env.inv_file, index=False, encoding="utf-8-sig")

    loaded = db.load_inventory_df()
    for col in gc.GRADED_INVENTORY_COLUMNS:
        assert col in loaded.columns
    assert loaded.loc[0, "Is_Graded"] == "False"
    assert loaded.loc[0, "Slab_Verified"] == "False"
    assert loaded.loc[0, "Skip_Label"] == "False"


def test_raw_vs_graded_copy_numbers_and_group_separation(isolated_env):
    rows = [
        _base_inventory_row("1000001", Is_Graded="False", Rec_Sale_Price="20.00"),
        _base_inventory_row("1000002", Is_Graded="False", Rec_Sale_Price="30.00"),
        _base_inventory_row(
            "1000003",
            Is_Graded="True",
            Grading_Company="PSA",
            Graded_Grade="10",
            Cert_Number="11111111",
            Rec_Sale_Price="150.00",
        ),
        _base_inventory_row(
            "1000004",
            Is_Graded="True",
            Grading_Company="PSA",
            Graded_Grade="10",
            Cert_Number="22222222",
            Rec_Sale_Price="170.00",
        ),
        _base_inventory_row(
            "1000005",
            Is_Graded="True",
            Grading_Company="PSA",
            Graded_Grade="9",
            Cert_Number="33333333",
            Rec_Sale_Price="60.00",
        ),
        _base_inventory_row(
            "1000006",
            Is_Graded="True",
            Grading_Company="BGS",
            Graded_Grade="9.5",
            Cert_Number="44444444",
            Rec_Sale_Price="110.00",
        ),
    ]
    inv_df = pd.DataFrame(rows, columns=db.EFFECTIVE_INVENTORY_COLUMNS)
    synced_df, _ = db.sync_inventory_copy_numbers_and_files(inv_df)
    db.save_inventory_df(synced_df)

    copies = dict(zip(synced_df["SKU"], synced_df["Copy_Number"]))
    assert copies["1000001"] == "1"
    assert copies["1000002"] == "2"
    assert copies["1000003"] == "1"
    assert copies["1000004"] == "2"
    assert copies["1000005"] == "1"
    assert copies["1000006"] == "1"

    assert db.get_existing_copy_count("2024 Topps Chrome", "Base", "1", "Shohei Ohtani") == 2
    assert (
        db.get_existing_copy_count(
            "2024 Topps Chrome",
            "Base",
            "1",
            "Shohei Ohtani",
            is_graded=True,
            grading_company="PSA",
            graded_grade="10",
        )
        == 2
    )
    assert (
        db.get_existing_copy_count(
            "2024 Topps Chrome",
            "Base",
            "1",
            "Shohei Ohtani",
            is_graded=True,
            grading_company="PSA",
            graded_grade="9",
        )
        == 1
    )
    assert (
        db.get_existing_copy_count(
            "2024 Topps Chrome",
            "Base",
            "1",
            "Shohei Ohtani",
            is_graded=True,
            grading_company="BGS",
            graded_grade="9.5",
        )
        == 1
    )

    grouped = db.group_inventory_with_graded_separation(synced_df)
    assert len(grouped) == 4
    by_badge = {r["Graded_Badge"]: r for _, r in grouped.iterrows()}
    assert by_badge[""]["Total_Owned"] == 2
    assert by_badge[""]["Avg_Value"] == 25.0
    assert by_badge[""]["Total_Value"] == 50.0

    assert by_badge["PSA 10"]["Total_Owned"] == 2
    assert by_badge["PSA 10"]["Cert_Numbers"] == ["11111111", "22222222"]
    assert by_badge["PSA 10"]["Avg_Value"] == 160.0
    assert by_badge["PSA 10"]["Total_Value"] == 320.0

    assert by_badge["PSA 9"]["Total_Owned"] == 1
    assert by_badge["BGS 9.5"]["Total_Owned"] == 1


# ==============================================================================
# 6. REPLACE INVENTORY CARD IMAGES (RAW VS GRADED)
# ==============================================================================
def test_replace_inventory_card_images_raw_reruns_corners_and_pregrade(isolated_env):
    inv_df = pd.DataFrame([_base_inventory_row("1000010")], columns=db.EFFECTIVE_INVENTORY_COLUMNS)
    db.save_inventory_df(inv_df)

    front_bytes = _make_png_bytes((200, 40, 40))
    back_bytes = _make_png_bytes((40, 40, 200))

    calls = {"corners": 0, "pregrade": 0}

    def fake_corners(f_img, b_img):
        calls["corners"] += 1
        return Image.new("RGB", (100, 100), color=(0, 200, 0))

    def fake_pregrade(f_img, b_img, **kwargs):
        calls["pregrade"] += 1
        return {
            "Est_Grade": "9.5",
            "Est_PSA": "10.0",
            "Est_BGS": "9.5",
            "Centering_LR": "51/49",
            "Centering_TB": "50/50",
            "Sub_Centering": "9.5",
            "Sub_Corners": "9.5",
            "Sub_Edges": "9.5",
            "Sub_Surface": "9.5",
            "Grading_Notes": "Gem tier | Sharp corners",
        }

    res = db.replace_inventory_card_images(
        "1000010",
        front_bytes=front_bytes,
        back_bytes=back_bytes,
        rerun_grading=True,
        corner_sheet_fn=fake_corners,
        pregrade_fn=fake_pregrade,
    )
    assert res["success"] is True
    assert res["is_graded"] is False
    assert res["skipped_grading"] is False
    assert res["skipped_corner_imaging"] is False
    assert res["replaced_sides"] == ["front", "back"]
    assert calls["corners"] == 1
    assert calls["pregrade"] == 1

    import Core.image_deskew as ideskew
    set_dir = isolated_env.reviewed_dir / cfg.sanitize_filename_part("2024 Topps Chrome")
    card = res["card"]
    assert not (set_dir / "_Raw_Originals").exists()
    assert (set_dir / card["Front_File"]).read_bytes() == front_bytes
    assert ideskew.get_raw_original_path(set_dir / card["Front_File"]).read_bytes() == front_bytes
    assert (set_dir / card["Back_File"]).read_bytes() == back_bytes
    assert ideskew.get_raw_original_path(set_dir / card["Back_File"]).read_bytes() == back_bytes
    assert card["Corners_File"] != ""
    assert (set_dir / card["Corners_File"]).exists()
    assert card["Est_Grade"] == "9.5"
    assert card["Est_PSA"] == "10.0"
    assert card["Centering_LR"] == "51/49"


def test_replace_inventory_card_images_graded_skips_corners_and_pregrade(isolated_env):
    inv_df = pd.DataFrame(
        [
            _base_inventory_row(
                "1000011",
                Is_Graded="True",
                Grading_Company="PSA",
                Graded_Grade="10",
                Cert_Number="99887766",
                Corners_File="stale_C.jpg",
            )
        ],
        columns=db.EFFECTIVE_INVENTORY_COLUMNS,
    )
    db.save_inventory_df(inv_df)

    def should_not_run(*args, **kwargs):
        raise AssertionError("Corner imaging / raw grading must NOT run for graded slabs")

    front_bytes = _make_png_bytes((10, 180, 90))
    res = db.replace_inventory_card_images(
        "1000011",
        front_bytes=front_bytes,
        rerun_grading=True,
        corner_sheet_fn=should_not_run,
        pregrade_fn=should_not_run,
    )
    assert res["success"] is True
    assert res["is_graded"] is True
    assert res["skipped_grading"] is True
    assert res["skipped_corner_imaging"] is True
    assert res["card"]["Corners_File"] == ""

    import Core.image_deskew as ideskew
    set_dir = isolated_env.reviewed_dir / cfg.sanitize_filename_part("2024 Topps Chrome")
    assert not (set_dir / "_Raw_Originals").exists()
    assert (set_dir / res["card"]["Front_File"]).read_bytes() == front_bytes
    assert ideskew.get_raw_original_path(set_dir / res["card"]["Front_File"]).read_bytes() == front_bytes


def test_replace_inventory_card_images_validation_errors(isolated_env):
    db.save_inventory_df(pd.DataFrame([_base_inventory_row("1000012")], columns=db.EFFECTIVE_INVENTORY_COLUMNS))

    assert db.replace_inventory_card_images("9999999", front_bytes=_make_png_bytes())["success"] is False
    assert db.replace_inventory_card_images("1000012")["success"] is False
    assert db.replace_inventory_card_images("1000012", front_bytes=b"not-a-valid-image")["success"] is False


# ==============================================================================
# 7. APPLY GRADING INFO TO SKU (WITH & WITHOUT SLAB IMAGES)
# ==============================================================================
def test_apply_grading_info_to_sku_without_and_with_images(isolated_env):
    inv_df = pd.DataFrame(
        [
            _base_inventory_row(
                "1000020",
                Copy_Number="1",
                Est_Grade="9.0",
                Est_PSA="9.0",
                Est_BGS="9.0",
                Centering_LR="52/48",
                Centering_TB="50/50",
                Sub_Centering="9.5",
                Sub_Corners="9.0",
                Sub_Edges="9.0",
                Sub_Surface="9.0",
                Corners_File="old_C.jpg",
            ),
            _base_inventory_row("1000021", Copy_Number="2"),
        ],
        columns=db.EFFECTIVE_INVENTORY_COLUMNS,
    )
    db.save_inventory_df(inv_df)

    # 1. Convert SKU 1000020 without slab image upload
    res1 = db.apply_grading_info_to_sku(
        "1000020",
        {
            "company": "psa",
            "grade": "GEM MT 10",
            "cert_number": "77665544",
            "verified": True,
            "estimated_value": "$185.00",
        },
    )
    assert res1["success"] is True
    assert res1["skipped_grading"] is True
    assert res1["skipped_corner_imaging"] is True
    card1 = res1["card"]
    assert card1["Is_Graded"] == "True"
    assert card1["Skip_Label"] == "True"
    assert card1["Grading_Company"] == "PSA"
    assert card1["Graded_Grade"] == "10"
    assert card1["Cert_Number"] == "77665544"
    assert card1["Cert_Lookup_URL"] == "https://www.psacard.com/cert/77665544"
    assert card1["Slab_Verified"] == "True"
    assert card1["Best_Grader"] == "PSA"
    assert card1["Recommended_Action"] == "GRADED SLAB"
    assert card1["Rec_Sale_Price"] == "185.00"
    for cleared in (
        "Est_Grade",
        "Est_PSA",
        "Est_BGS",
        "Centering_LR",
        "Centering_TB",
        "Sub_Centering",
        "Sub_Corners",
        "Sub_Edges",
        "Sub_Surface",
        "Corners_File",
    ):
        assert card1[cleared] == ""

    # Copy numbers must now separate: SKU 1000020 (PSA 10) is Copy 1 AND SKU 1000021 (RAW) is Copy 1
    reloaded = db.load_inventory_df()
    copies = dict(zip(reloaded["SKU"], reloaded["Copy_Number"]))
    assert copies["1000020"] == "1"
    assert copies["1000021"] == "1"

    # 2. Convert SKU 1000021 with slab image uploads
    slab_front = _make_png_bytes((220, 180, 40))
    slab_back = _make_png_bytes((90, 90, 90))
    res2 = db.apply_grading_info_to_sku(
        "1000021",
        {
            "Grading_Company": "BGS",
            "Graded_Grade": "9.5",
            "Cert_Number": "0099887766",
            "Graded_Subgrades": {"Centering": "9.5", "Corners": "9.5", "Edges": "9.0", "Surface": "9.5"},
        },
        front_bytes=slab_front,
        back_bytes=slab_back,
    )
    assert res2["success"] is True
    assert res2["skipped_grading"] is True
    assert res2["skipped_corner_imaging"] is True
    card2 = res2["card"]
    assert card2["Is_Graded"] == "True"
    assert card2["Grading_Company"] == "BGS"
    assert card2["Graded_Grade"] == "9.5"
    assert card2["Corners_File"] == ""

    import Core.image_deskew as ideskew
    set_dir = isolated_env.reviewed_dir / cfg.sanitize_filename_part("2024 Topps Chrome")
    assert not (set_dir / "_Raw_Originals").exists()
    assert (set_dir / card2["Front_File"]).read_bytes() == slab_front
    assert ideskew.get_raw_original_path(set_dir / card2["Front_File"]).read_bytes() == slab_front
    assert (set_dir / card2["Back_File"]).read_bytes() == slab_back
    assert ideskew.get_raw_original_path(set_dir / card2["Back_File"]).read_bytes() == slab_back
