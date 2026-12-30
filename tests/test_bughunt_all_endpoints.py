from __future__ import annotations

import ast
import base64
from decimal import Decimal
import io
import json
import math
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from PIL import Image
import pytest

import cli
import Core.ai_comp_analyst as ai_comp_analyst
import Core.bookkeeping_assets as bookkeeping_assets
import Core.collx_messaging as collx_messaging
import Core.comp_provenance as comp_provenance
import Core.comp_sources as comp_sources
import Core.config as core_config
import Core.database as core_database
import Core.graded_cards as graded_cards
import Core.health_checks as health_checks
import Core.inventory_analytics as inventory_analytics
import Core.label_engine as label_engine
import Core.marketplace_hub as marketplace_hub
import Core.master_logger as master_logger
import Core.pack_odds_engine as pack_odds_engine
import Core.pricing_policy as pricing_policy
import Core.rate_learner as rate_learner
import Core.sales_engine as sales_engine
import Core.scraper_engine as scraper_engine
import Core.secret_vault as secret_vault
import Core.valuation_engine as valuation_engine
import Core.valuation_store as valuation_store
import launch_tabulas_hub as hub

REPO_ROOT = Path(__file__).resolve().parent.parent
LIVE_HUB_DATA_RO = Path(r"C:\Tabulas Card Hub\Data")


def _forbid_nan_inf(const_str: str) -> Any:
    raise ValueError(f"Non-RFC-8259 JSON constant encountered: {const_str!r}")


def _strict_json_loads(raw_text: str) -> Any:
    return json.loads(raw_text, parse_constant=_forbid_nan_inf)


def extract_all_server_routes() -> dict[str, set[str]]:
    """
    Programmatically extracts 100% of `GET`, `POST`, `PUT`, `DELETE` route patterns from
    `launch_tabulas_hub.py`, `Core/scope_filters.py`, and `Core/undo_memory_routes.py`.
    """
    hub_src = (REPO_ROOT / "launch_tabulas_hub.py").read_text(encoding="utf-8")
    tree = ast.parse(hub_src)
    lines = hub_src.splitlines()

    method_map = {
        "_do_get_inner": "GET",
        "_do_post_inner": "POST",
        "_do_put_inner": "PUT",
        "_do_patch_inner": "PATCH",
        "_do_delete_inner": "DELETE",
    }
    routes: dict[str, set[str]] = {"GET": set(), "POST": set(), "PUT": set(), "PATCH": set(), "DELETE": set()}

    route_cond_re = re.compile(r"\broute\b\s*(?:==|!=|\bin\b|\.startswith\()")
    lit_re = re.compile(r"""(['"])(/(?:api|static|index\.html|favicon\.ico)[^'"{}]*)\1""")

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in method_map:
            verb = method_map[node.name]
            start = node.lineno
            end = node.end_lineno or len(lines)
            in_route_tuple = False
            for ln in range(start, end + 1):
                line = lines[ln - 1]
                stripped = line.strip()
                if route_cond_re.search(line):
                    for m in lit_re.finditer(line):
                        routes[verb].add(m.group(2))
                    if 'route in ("/", "/index.html")' in line or "route in ('/', '/index.html')" in line:
                        routes[verb].add("/")
                    if stripped.endswith("("):
                        in_route_tuple = True
                elif in_route_tuple:
                    for m in lit_re.finditer(line):
                        routes[verb].add(m.group(2))
                    if ")" in stripped:
                        in_route_tuple = False

    # Include delegated routes in Core/scope_filters.py and Core/undo_memory_routes.py
    sf_src = (REPO_ROOT / "Core" / "scope_filters.py").read_text(encoding="utf-8")
    for m in re.finditer(r"""['"](/api/scope-filters[^'"]+)['"]""", sf_src):
        rt = m.group(1)
        if rt.endswith("/delete") or rt.endswith("/"):
            routes["DELETE"].add(rt)
        elif "preview-count" in rt:
            routes["GET"].add(rt)
            routes["POST"].add(rt)
        elif "presets" in rt:
            routes["GET"].add(rt)
            routes["POST"].add(rt)
            routes["PUT"].add(rt)
            routes["DELETE"].add(rt)
        else:
            routes["GET"].add(rt)

    um_src = (REPO_ROOT / "Core" / "undo_memory_routes.py").read_text(encoding="utf-8")
    um_get = {
        "/api/inventory/committed-batches",
        "/api/dev/orphan-collection-images",
        "/api/dev/inventory-audit",
        "/api/dev/checklist-cleanup/rules",
        "/api/dev/checklist-cleanup/preview",
        "/api/dev/memory-stats",
        "/api/inventory/edit-sku/preview",
        "/api/review/guided/potential-matches",
        "/api/review/guided/undo-stack",
    }
    um_post = {
        "/api/inventory/undo-commit/preview",
        "/api/inventory/undo-commit",
        "/api/dev/orphan-collection-images/clean",
        "/api/dev/inventory-audit/repair",
        "/api/dev/checklist-cleanup/rules",
        "/api/dev/checklist-cleanup/apply",
        "/api/dev/checklist-cleanup/restore",
        "/api/dev/purge-memory",
        "/api/system/shutdown",
        "/api/shutdown",
        "/api/inventory/edit-sku/preview",
        "/api/inventory/edit-sku",
        "/api/review/guided/potential-matches",
        "/api/review/guided/apply-match",
        "/api/review/guided/split",
        "/api/review/guided/undo",
    }
    assert all(
        (r in um_src or r.removeprefix("/api/review/guided/") in um_src)
        for r in (um_get | um_post)
    )
    routes["GET"].update(um_get)
    routes["POST"].update(um_post)
    return routes


class _TestableHubHandler(hub._TabulasPythonApiAndReactHandler):
    def _apply_simulated_client_ip(self) -> None:
        sim_ip = str(self.headers.get("X-Tabulas-Test-Client-IP") or "").strip()
        if sim_ip:
            port = (
                self.client_address[1]
                if isinstance(self.client_address, tuple) and len(self.client_address) > 1
                else 55000
            )
            self.client_address = (sim_ip, port)

    def do_GET(self):
        self._apply_simulated_client_ip()
        return super().do_GET()

    def do_POST(self):
        self._apply_simulated_client_ip()
        return super().do_POST()

    def do_PUT(self):
        self._apply_simulated_client_ip()
        return super().do_PUT()

    def do_DELETE(self):
        self._apply_simulated_client_ip()
        return super().do_DELETE()


class _MockHttpResp:
    def __init__(self, status_code: int = 200, json_data: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.text = text or (json.dumps(self._json) if json_data is not None else "")
        self.content = self.text.encode("utf-8")
        self.headers = {"Content-Type": "application/json"}

    def json(self) -> Any:
        return self._json

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"HTTP {self.status_code}")


def _seed_isolated_dataset(base_dir: Path, set_lib: Path) -> dict[str, Any]:
    """
    Seeds isolated `tmp_path` with read-only samples of live CSVs when available on the
    machine (strictly read-only), plus deterministic synthetic edge-case rows (Unicode,
    graded slabs, Rip Cards, zero-padded SKUs, NaN/empty fields) so tests pass anywhere.
    """
    inv_dir = base_dir / "Data" / "Inventory_Management"
    chk_dir = base_dir / "Data" / "Checklists_and_Resources"
    set_chk_dir = chk_dir / "Set_Checklists"
    bk_dir = base_dir / "Data" / "Bookkeeping"
    sales_dir = base_dir / "Data" / "Sales_Hub"
    coll_dir = base_dir / "Data" / "Collection"
    settings_dir = base_dir / "Data" / "Settings"
    cache_chk = base_dir / "Cache" / "Checklists"
    cache_sm = base_dir / "Cache" / "Sales_and_Market"
    cache_sys = base_dir / "Cache" / "System"
    vendor_dir = cache_sys / "vendor_js"
    logs_dir = base_dir / "Logs" / "Logs"
    labels_dir = inv_dir / "Labels"

    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"
    input_dir = set_lib / "Unprocessed_Cards" / "Incoming_Scans"
    fallback_dir = set_lib / "Unprocessed_Cards" / "Raw_Scans"
    splitter_dir = set_lib / "Unprocessed_Cards" / "Splitter_Staging"
    reviewed_dir = set_lib / "_My_Collection"
    ref_dir = set_lib / "Reference_Library"

    for d in (
        inv_dir, chk_dir, set_chk_dir, bk_dir, sales_dir, coll_dir, settings_dir,
        cache_chk, cache_sm, cache_sys, vendor_dir, logs_dir, labels_dir,
        batches_dir, input_dir, fallback_dir, splitter_dir, reviewed_dir, ref_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    # Cached vendor JS for static UI shell tests
    for vname in ("react.production.min.js", "react-dom.production.min.js", "babel.min.js"):
        (vendor_dir / vname).write_text(f"/* mock {vname} */", encoding="utf-8")

    # Sample read-only live Inventory.csv (up to 180 rows) if present + append edge-case rows
    inv_rows: list[dict[str, Any]] = []
    ro_inv = LIVE_HUB_DATA_RO / "Inventory_Management" / "Inventory.csv"
    if ro_inv.is_file():
        try:
            df_ro = pd.read_csv(ro_inv, dtype=str, keep_default_na=False, nrows=180)
            inv_rows.extend(df_ro.to_dict(orient="records"))
        except Exception:
            inv_rows = []

    synthetic_cards = [
        {
            "SKU": "1000001",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Print Run": "",
            "Attributes": "",
            "Est_Grade": "9.5",
            "Est_PSA": "10",
            "Est_BGS": "9.5",
            "Raw_Price": "2.50",
            "Rec_Sale_Price": "3.49",
            "Valuation_Source": "✓ Verified Sold (4)",
            "Print Label": "Yes",
            "Label_Printed": "False",
            "Is_Graded": "False",
            "Source_Batch": "2026_Topps_Intake_1",
            "Front_File": "1000001_F.png",
            "Back_File": "1000001_B.png",
        },
        {
            "SKU": "1000002",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2025 Topps Allen & Ginter Baseball",
            "Subset": "Mini — Pink Holo Foil “Refractor”",
            "Card Number": "A&G-7",
            "Player": "Ronald Acuña Jr. / Julio Rodríguez",
            "Team": "Atlanta Braves/Seattle Mariners",
            "Print Run": "25",
            "Attributes": "SN, RC",
            "Est_Grade": "9",
            "Est_PSA": "9",
            "Est_BGS": "9",
            "Raw_Price": "35.00",
            "Rec_Sale_Price": "44.99",
            "Valuation_Source": "CardSightAI Verified",
            "Print Label": "Yes",
            "Label_Printed": "False",
            "Is_Graded": "False",
            "Source_Batch": "2026_Topps_Intake_1",
            "Front_File": "1000002_F.png",
            "Back_File": "1000002_B.png",
        },
        {
            "SKU": "1000003",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Allen & Ginter",
            "Subset": "Rip Card",
            "Card Number": "RIP-10",
            "Player": "Paul Skenes",
            "Team": "Pittsburgh Pirates",
            "Print Run": "99",
            "Attributes": "SN, Unripped",
            "Est_Grade": "9",
            "Est_PSA": "9",
            "Est_BGS": "9",
            "Raw_Price": "85.00",
            "Rec_Sale_Price": "109.99",
            "Valuation_Source": "≈ Est. (Model)",
            "Print Label": "Yes",
            "Label_Printed": "False",
            "Is_Graded": "False",
            "Source_Batch": "2026_Topps_Intake_1",
            "Front_File": "1000003_F.png",
            "Back_File": "1000003_B.png",
        },
        {
            "SKU": "1000004",
            "Status": "In Stock",
            "Hold_Tag": "Personal Collection",
            "Set": "2025 Topps Chrome Baseball",
            "Subset": "Gold Refractor",
            "Card Number": "50",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "50",
            "Attributes": "SN",
            "Is_Graded": "True",
            "Grading_Company": "PSA",
            "Graded_Grade": "10",
            "Cert_Number": "87654321",
            "PSA_10_Price": "450.00",
            "Raw_Price": "120.00",
            "Rec_Sale_Price": "495.00",
            "Print Label": "No",
            "Label_Printed": "True",
            "Source_Batch": "2025_Slabs",
            "Front_File": "1000004_F.png",
            "Back_File": "1000004_B.png",
        },
    ]
    existing_skus = {str(r.get("SKU") or "").strip() for r in inv_rows}
    for sc in synthetic_cards:
        if sc["SKU"] not in existing_skus:
            inv_rows.insert(0, sc)
        else:
            for idx_e, r_e in enumerate(inv_rows):
                if str(r_e.get("SKU") or "").strip() == sc["SKU"]:
                    inv_rows[idx_e].update(sc)
                    break

    inv_df = pd.DataFrame(inv_rows)
    for col in core_config.INVENTORY_COLUMNS:
        if col not in inv_df.columns:
            inv_df[col] = ""
    inv_file = inv_dir / "Inventory.csv"
    inv_df.to_csv(inv_file, index=False, encoding="utf-8-sig")

    # Create real card images for synthetic SKUs so crop/static/listing-image routes succeed
    for sc in synthetic_cards:
        s_folder = reviewed_dir / core_config.sanitize_filename_part(sc["Set"])
        s_folder.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (260, 360), (40, 100, 190)).save(s_folder / sc["Front_File"], format="PNG")
        Image.new("RGB", (260, 360), (60, 120, 170)).save(s_folder / sc["Back_File"], format="PNG")

    # Seed Master_Checklist.csv (read-only sample if present + synthetic)
    chk_rows: list[dict[str, str]] = []
    ro_chk = LIVE_HUB_DATA_RO / "Checklists_and_Resources" / "Master_Checklist.csv"
    if ro_chk.is_file():
        try:
            df_chk_ro = pd.read_csv(ro_chk, dtype=str, keep_default_na=False, nrows=500)
            chk_rows.extend(df_chk_ro.to_dict(orient="records"))
        except Exception:
            chk_rows = []
    chk_rows.extend([
        {
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Print Run": "",
            "Attributes": "",
        },
        {
            "Set": "2026 Topps Baseball",
            "Subset": "Gold Foil",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Print Run": "50",
            "Attributes": "SN",
        },
        {
            "Set": "2025 Topps Allen & Ginter Baseball",
            "Subset": "Mini",
            "Card Number": "A&G-7",
            "Player": "Ronald Acuña Jr.",
            "Team": "Atlanta Braves",
            "Print Run": "",
            "Attributes": "",
        },
    ])
    chk_df = pd.DataFrame(chk_rows)
    for col in core_config.CHECKLIST_COLUMNS:
        if col not in chk_df.columns:
            chk_df[col] = ""
    chk_file = chk_dir / "Master_Checklist.csv"
    chk_df[core_config.CHECKLIST_COLUMNS].to_csv(chk_file, index=False, encoding="utf-8-sig")
    chk_df[chk_df["Set"] == "2026 Topps Baseball"][core_config.CHECKLIST_COLUMNS].to_csv(
        set_chk_dir / "2026_Topps_Baseball.csv", index=False, encoding="utf-8-sig"
    )

    # Seed TCDB_Set_Directory.csv
    ro_dir = LIVE_HUB_DATA_RO / "Checklists_and_Resources" / "TCDB_Set_Directory.csv"
    dir_file = chk_dir / "TCDB_Set_Directory.csv"
    if ro_dir.is_file():
        try:
            pd.read_csv(ro_dir, dtype=str, keep_default_na=False, nrows=150).to_csv(
                dir_file, index=False, encoding="utf-8-sig"
            )
        except Exception:
            pass
    if not dir_file.is_file():
        pd.DataFrame(
            [
                {
                    "Sport": "Baseball",
                    "Year": "2026",
                    "Set_Name": "2026 Topps Baseball",
                    "SID": "400001",
                    "URL": "https://www.tcdb.com/ViewSet.cfm/sid/400001/2026-Topps",
                    "Release_Date": "2026-02-12",
                }
            ]
        ).to_csv(dir_file, index=False, encoding="utf-8-sig")

    # Seed Expenses.csv, Sold_Cards.csv, Collection_Value_History.csv, Market_Comps.csv
    ro_exp = LIVE_HUB_DATA_RO / "Bookkeeping" / "Expenses.csv"
    exp_file = bk_dir / "Expenses.csv"
    if ro_exp.is_file():
        try:
            pd.read_csv(ro_exp, dtype=str, keep_default_na=False, nrows=50).to_csv(
                exp_file, index=False, encoding="utf-8-sig"
            )
        except Exception:
            pass
    if not exp_file.is_file():
        pd.DataFrame(
            [
                {
                    "ID": "EXP-001",
                    "Date": "2026-11-01",
                    "Category": "Boxes / Packs / Cases (COGS)",
                    "Vendor": "Topps",
                    "Description": "2026 Topps Hobby Box",
                    "Set Scope": "2026 Topps Baseball",
                    "Cost": "119.99",
                }
            ]
        ).to_csv(exp_file, index=False, encoding="utf-8-sig")

    sold_file = sales_dir / "Sold_Cards.csv"
    pd.DataFrame(columns=core_config.SOLD_CARDS_CSV_COLUMNS).to_csv(sold_file, index=False, encoding="utf-8-sig")
    (cache_chk / "tracked_sets.json").write_text(json.dumps(["2026 Topps Baseball"]), encoding="utf-8")
    (cache_chk / "tcdb_set_cart.json").write_text(json.dumps([]), encoding="utf-8")

    # Seed an uncommitted batch + incoming scan folder + splitter image + template image
    b_name = "Test_Uncommitted_Batch"
    b_dir = batches_dir / b_name
    b_dir.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (240, 340), (30, 140, 210)).save(b_dir / "2000001_F.png", format="PNG")
    Image.new("RGB", (240, 340), (50, 120, 190)).save(b_dir / "2000001_B.png", format="PNG")
    Image.new("RGB", (240, 340), (35, 145, 215)).save(b_dir / "2000002_F.png", format="PNG")
    Image.new("RGB", (240, 340), (55, 125, 195)).save(b_dir / "2000002_B.png", format="PNG")
    man_cols = list(core_config.BATCH_MANIFEST_COLUMNS) + ["Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq"]
    b_row = {c: "" for c in man_cols}
    b_row.update(
        {
            "Scan_Order": "1",
            "SKU": "2000001",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Needs_Review": "False",
            "Set": "2026 Topps Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": "1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Est_Grade": "9.5",
            "Est_PSA": "10",
            "Est_BGS": "9.5",
            "Front_File": "2000001_F.png",
            "Back_File": "2000001_B.png",
            "Stack_ID": "STK_JUDGE_1",
            "Stack_Role": "leader",
            "Stack_Count": "1",
            "Stack_Seq": "1",
        }
    )
    b_row2 = {c: "" for c in man_cols}
    b_row2.update(
        {
            "Scan_Order": "2",
            "SKU": "2000002",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Needs_Review": "False",
            "Set": "2026 Topps Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": "1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Est_Grade": "9.0",
            "Est_PSA": "9",
            "Est_BGS": "9.0",
            "Front_File": "2000002_F.png",
            "Back_File": "2000002_B.png",
            "Stack_ID": "STK_JUDGE_2",
            "Stack_Role": "leader",
            "Stack_Count": "1",
            "Stack_Seq": "1",
        }
    )
    pd.DataFrame([b_row, b_row2], columns=man_cols).to_csv(
        b_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig"
    )
    (b_dir / "batch_items_metadata.json").write_text(
        json.dumps(
            {
                "2000001": {"sku": "2000001", "batch_name": b_name, "queue_order": 1},
                "2000002": {"sku": "2000002", "batch_name": b_name, "queue_order": 2},
            }
        ),
        encoding="utf-8",
    )

    inc_batch = input_dir / "Incoming_Test_Scans"
    inc_batch.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (240, 340), (90, 110, 180)).save(inc_batch / "PS_0001_F.png", format="PNG")
    Image.new("RGB", (240, 340), (90, 110, 180)).save(inc_batch / "PS_0001_B.png", format="PNG")
    Image.new("RGB", (240, 340), (120, 90, 180)).save(inc_batch / "ORPHAN_0099_F.png", format="PNG")

    tmpl_set_dir = ref_dir / "2026_Topps_Baseball"
    tmpl_set_dir.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (200, 280), (70, 130, 180)).save(tmpl_set_dir / "sample_tmpl.jpg", format="JPEG")
    Image.new("RGB", (200, 280), (100, 100, 100)).save(splitter_dir / "split_preview.jpg", format="JPEG")

    # Daily log file for /api/logs/download test
    day_log_dir = logs_dir / datetime.now().strftime("%Y%m%d")
    day_log_dir.mkdir(parents=True, exist_ok=True)
    sample_log_rel = f"{datetime.now().strftime('%Y%m%d')}/probe_test.log"
    (logs_dir / sample_log_rel).write_text("probe log ok\n", encoding="utf-8")

    return {
        "inv_file": inv_file,
        "chk_file": chk_file,
        "dir_file": dir_file,
        "exp_file": exp_file,
        "sold_file": sold_file,
        "batch_name": b_name,
        "inc_batch_name": "Incoming_Test_Scans",
        "sample_log_rel": sample_log_rel,
    }


@pytest.fixture()
def isolated_bughunt_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base_dir = tmp_path / "Base"
    set_lib = tmp_path / "SetLib"
    arc_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "Vault"
    sandbox_dir = tmp_path / "SandboxData"
    for d in (base_dir, set_lib, arc_dir, vault_dir, sandbox_dir, base_dir / "Downloads", base_dir / "Cache" / "Checklists" / "Checkpoints"):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")
    monkeypatch.setenv("TABULAS_DISABLE_HEALTH_NET_PROBES", "1")

    seeded = _seed_isolated_dataset(base_dir, set_lib)
    secret_vault.clear_all_mobile_sessions()
    pack_odds_engine.clear_pack_odds_cache()

    stale_tmp = base_dir / "Cache" / "System" / "bughunt_stale.tmp"
    stale_tmp.write_text("stale", encoding="utf-8")
    aged_ts = time.time() - 3600.0
    os.utime(stale_tmp, (aged_ts, aged_ts))

    path_overrides = {
        "BASE_DIR": base_dir,
        "HUB_DIR": base_dir,
        "DATA_DIR": base_dir / "Data",
        "CACHE_DIR": base_dir / "Cache",
        "CACHE_SYSTEM_DIR": base_dir / "Cache" / "System",
        "CACHE_CHECKLISTS_DIR": base_dir / "Cache" / "Checklists",
        "CACHE_CHECKPOINTS_DIR": base_dir / "Cache" / "Checklists" / "Checkpoints",
        "DOWNLOADED_FILES_DIR": base_dir / "Downloads",
        "SETTINGS_DIR": base_dir / "Data" / "Settings",
        "APP_MODE_FILE": base_dir / "Cache" / "System" / "app_mode.json",
        "SANDBOX_DATA_DIR": sandbox_dir,
        "LOGS_DIR": base_dir / "Cache" / "System",
        "LOGS_ROOT_DIR": base_dir / "Logs",
        "DAILY_LOGS_ROOT": base_dir / "Logs" / "Logs",
        "RUNTIME_DIR": base_dir / "Cache" / "System",
        "INVENTORY_DIR": base_dir / "Data" / "Inventory_Management",
        "INVENTORY_FILE": seeded["inv_file"],
        "LABELS_OUTPUT_DIR": base_dir / "Data" / "Inventory_Management" / "Labels",
        "CHECKLIST_DIR": base_dir / "Data" / "Checklists_and_Resources",
        "CHECKLIST_PATH": seeded["chk_file"],
        "SET_CHECKLISTS_DIR": base_dir / "Data" / "Checklists_and_Resources" / "Set_Checklists",
        "MASTER_DIRECTORY_CSV_FILE": seeded["dir_file"],
        "EXPENSES_CSV_FILE": seeded["exp_file"],
        "EXPENSES_PRICING_CONFIG_FILE": base_dir / "Cache" / "Sales_and_Market" / "pricing_strategy.json",
        "SOLD_CARDS_CSV": seeded["sold_file"],
        "LISTING_DRAFTS_FILE": base_dir / "Data" / "Sales_Hub" / "Listing_Drafts.csv",
        "MARKET_COMPS_CACHE_FILE": base_dir / "Data" / "Sales_Hub" / "Market_Comps.csv",
        "MARKET_ALERTS_FILE": base_dir / "Cache" / "Sales_and_Market" / "market_alerts.json",
        "MARKET_SETTINGS_FILE": base_dir / "Cache" / "Sales_and_Market" / "market_alert_settings.json",
        "RECOMMENDED_LOTS_FILE": base_dir / "Cache" / "Sales_and_Market" / "recommended_lots.json",
        "CARD_LEVEL_TARGETS_FILE": base_dir / "Cache" / "Sales_and_Market" / "card_level_targets.json",
        "COLLECTION_HISTORY_FILE": base_dir / "Data" / "Collection" / "Collection_Value_History.csv",
        "TRACKING_FILE": base_dir / "Cache" / "Checklists" / "tracked_sets.json",
        "SET_CART_JSON_FILE": base_dir / "Cache" / "Checklists" / "tcdb_set_cart.json",
        "SET_LIBRARY_ROOT": set_lib,
        "BATCHES_DIR": set_lib / "Unprocessed_Cards" / "Batches",
        "INPUT_PATH": set_lib / "Unprocessed_Cards" / "Incoming_Scans",
        "FALLBACK_SCAN_PATH": set_lib / "Unprocessed_Cards" / "Raw_Scans",
        "SPLITTER_STAGING_DIR": set_lib / "Unprocessed_Cards" / "Splitter_Staging",
        "REVIEWED_CARDS_DIR": set_lib / "_My_Collection",
        "REFERENCE_TEMPLATES_DIR": set_lib / "Reference_Library",
        "SET_LIBRARY_DIR": set_lib / "Reference_Library",
        "ARCHIVE_DIR": arc_dir,
        "ARCHIVE_SCAN_PATH": arc_dir / "Raw_Scans",
        "PROCESSED_ARCHIVE_DIR": arc_dir / "Committed_Batches",
    }
    for _sub_d in (
        base_dir / "Cache" / "System",
        base_dir / "Cache" / "Grading_Diagnostics",
        base_dir / "Cache" / "Grading_Feedback",
        base_dir / "Cache" / "Sales_and_Market",
        base_dir / "Data" / "Collection",
        base_dir / "Updates",
    ):
        _sub_d.mkdir(parents=True, exist_ok=True)

    import sys as _sys
    import importlib as _importlib

    for _mname in (
        "updater",
        "Core.vision_grader",
        "Core.image_deskew",
        "Core.market_engine",
        "Core.maintenance_scheduler",
        "Core.compute_backend",
        "Core.undo_commit",
        "Core.commit_pipeline",
        "Core.inventory_auditor",
        "Core.release_date_sync",
    ):
        try:
            _importlib.import_module(_mname)
        except Exception:
            pass

    _orig_base = Path(r"C:\Tabulas Card Hub")
    _orig_set_lib = Path(r"D:\Tabulas Set Library")
    _orig_arc_d = Path(r"D:\Tabulas Archive")
    _orig_arc_f = Path(r"F:\Tabulas Archive")
    _swept_mods: list[Any] = []
    for _mname, _mod in list(_sys.modules.items()):
        if _mod is None or not (_mname == "Core" or _mname.startswith("Core.") or _mname in ("cli", "launch_tabulas_hub", "updater")):
            continue
        _swept_mods.append(_mod)
        for _ak, _av in list(vars(_mod).items()):
            if _ak.startswith("__") or _ak in ("REPO_ROOT", "LIVE_HUB_DATA_RO", "_CLI_SCRIPT_DIR"):
                continue
            if not isinstance(_av, Path):
                continue
            if _av.is_relative_to(REPO_ROOT):
                continue
            if _ak == "APP_DIR" and _av.is_relative_to(REPO_ROOT):
                continue
            if _av.is_relative_to(_orig_base / "App"):
                monkeypatch.setattr(_mod, _ak, base_dir / "App" / _av.relative_to(_orig_base / "App"))
            elif _av.is_relative_to(_orig_base):
                monkeypatch.setattr(_mod, _ak, base_dir / _av.relative_to(_orig_base))
            elif _av.is_relative_to(_orig_set_lib):
                monkeypatch.setattr(_mod, _ak, set_lib / _av.relative_to(_orig_set_lib))
            elif _av.is_relative_to(_orig_arc_d):
                monkeypatch.setattr(_mod, _ak, arc_dir / _av.relative_to(_orig_arc_d))
            elif _av.is_relative_to(_orig_arc_f):
                monkeypatch.setattr(_mod, _ak, arc_dir / _av.relative_to(_orig_arc_f))

    for mod in _swept_mods:
        for attr_k, attr_v in path_overrides.items():
            if hasattr(mod, attr_k):
                monkeypatch.setattr(mod, attr_k, attr_v)

    val_db_path = base_dir / "Cache" / "System" / "valuation_cache.sqlite3"
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", val_db_path)
    monkeypatch.setattr(valuation_store, "DEFAULT_VALUATION_DB_PATH", val_db_path, raising=False)
    if hasattr(valuation_engine, "DEFAULT_VALUATION_DB_PATH"):
        monkeypatch.setattr(valuation_engine, "DEFAULT_VALUATION_DB_PATH", val_db_path)

    def _mock_val_transport(req: dict[str, Any]) -> Any:
        src = str(req.get("source") or "")
        if src == "130point":
            card = req.get("card") or {}
            return [
                {
                    "title": f"{card.get('Set', '2026 Topps')} #{card.get('Card_Number', '1')} {card.get('Player', 'Aaron Judge')}",
                    "item_price": 3.25,
                    "shipping_price": 1.00,
                    "sale_date": "2026-12-01",
                    "url": "https://www.ebay.com/itm/1111111111",
                }
            ]
        if src == "cardsight_pop":
            return {"psa10_pop": 45, "total_pop": 100}
        if src in ("cardsight_bulk", "cardsight_single"):
            return {"raw_price": 4.50, "psa9_price": 12.0, "psa10_price": 28.0}
        return {}

    def _mock_ai_transport(req: dict[str, Any]) -> Any:
        if str(req.get("source") or "") == "gemini_interactions":
            return {
                "id": "int_mock_bughunt_1",
                "usage": {
                    "total_input_tokens": 5000,
                    "total_cached_tokens": 4200,
                    "total_output_tokens": 120,
                    "total_thought_tokens": 80,
                },
                "output_text": json.dumps(
                    {
                        "disambiguation_confidence": "HIGH",
                        "card_role": "Rookie_Base",
                        "auto_type": "None",
                        "relic_tier": "None",
                        "disambiguated_subset": "Base",
                        "disambiguated_print_run": 0,
                        "stale_warning": False,
                        "sell_through_rate_pct": 50.0,
                        "pop_dilution_risk": "LOW",
                        "sold_low_usd": 45.0,
                        "sold_median_usd": 55.0,
                        "sold_high_usd": 65.0,
                        "active_floor_usd": 59.99,
                        "active_median_usd": 69.99,
                        "active_high_usd": 85.0,
                        "quick_liquidation_usd": 52.0,
                        "market_clearing_bin_obo_usd": 64.99,
                        "patient_breakout_ask_usd": 79.99,
                        "needs_neon_review": False,
                        "accepted_comp_urls": ["https://130point.com/sales"],
                        "rejected_comp_reasons": [],
                        "comp_audit_notes": "Mock Gemini 4 Interactions valuation.",
                    }
                ),
            }
        return {
            "candidates": [
                {
                    "groundingMetadata": {
                        "groundingChunks": [{"web": {"uri": "https://130point.com/sales", "title": "130point"}}]
                    },
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "market_value": "$55.00",
                                        "suggested_list_price": "$74.99",
                                        "projected_psa9": "N/A",
                                        "projected_psa10": "$185.00",
                                        "confidence": "high",
                                        "direct_comps": [
                                            {"title": "Direct Sold", "item_price": None, "price": "$55.00", "sale_date": "2026-12-02"}
                                        ],
                                        "lateral_comps": [
                                            {"title": "Lateral Sold", "item_price": None, "price": "$50.00", "relationship": "Same tier"}
                                        ],
                                        "rationale": "Mock grounded valuation.",
                                    }
                                )
                            }
                        ]
                    },
                }
            ]
        }

    _mock_comc_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        "<rss version=\"2.0\"><channel>"
        "<title>COMC Sweep Feed</title><ttl>60</ttl>"
        "<item><title>2026 Topps Baseball - [Base] #1 Aaron Judge</title>"
        "<link>https://www.comc.com/Cards/Baseball/2026/Topps_-_Base/1/Aaron_Judge/1001</link>"
        "<description>Sale Price: $1.25&lt;br/&gt;Qty: 4</description></item>"
        "</channel></rss>"
    )

    def _mock_comc_transport(req: dict[str, Any]) -> dict[str, Any]:
        src = str(req.get("source") or "")
        if src == "comc_directory":
            return {
                "status_code": 200,
                "text": '<html><body><a href="/Cards/Baseball/2026/Topps">2026 Topps</a></body></html>',
            }
        if src == "comc_card_page":
            return {"status_code": 200, "text": ""}
        return {"status_code": 200, "text": _mock_comc_xml}

    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_TRANSPORT", _mock_val_transport)
    monkeypatch.setattr(hub, "_DEFAULT_AI_COMP_TRANSPORT", _mock_ai_transport)
    monkeypatch.setattr(hub, "_DEFAULT_COMC_RSS_TRANSPORT", _mock_comc_transport)

    # Strictly mock 100% of external HTTP & OS process spawns/exits
    import requests

    def _mock_http_dispatch(*args: Any, **kwargs: Any) -> _MockHttpResp:
        url = ""
        for a in args:
            if isinstance(a, str) and a.startswith("http"):
                url = a
                break
        url = url or str(kwargs.get("url") or "")
        if "psacard.com" in url:
            return _MockHttpResp(
                200,
                {
                    "PSACert": {
                        "CertNumber": "87654321",
                        "Year": "2025",
                        "Brand": "TOPPS CHROME",
                        "CardNumber": "50",
                        "Subject": "SHOHEI OHTANI",
                        "Variety": "GOLD REFRACTOR",
                        "CardGrade": "GEM MT 10",
                    }
                },
            )
        if "cardsight.ai" in url:
            return _MockHttpResp(200, {"raw_price": 38.0, "psa9_price": 75.0, "psa10_price": 160.0, "psa10_pop": 12, "total_pop": 30})
        if "api.github.com" in url:
            return _MockHttpResp(200, {"tag_name": "v0.29.0-beta.8", "html_url": "https://github.com/example/r", "body": "Test"})
        return _MockHttpResp(200, {"ok": True}, text="<html><title>Mock</title></html>")

    monkeypatch.setattr(requests, "get", _mock_http_dispatch)
    monkeypatch.setattr(requests, "post", _mock_http_dispatch)
    monkeypatch.setattr(requests.Session, "request", _mock_http_dispatch)
    monkeypatch.setattr(webbrowser, "open", lambda *_a, **_kw: True)
    if hasattr(os, "startfile"):
        monkeypatch.setattr(os, "startfile", lambda *_a, **_kw: None)
    monkeypatch.setattr(os, "_exit", lambda _code=0: None)
    monkeypatch.setattr(
        cli,
        "start_or_queue_background_job",
        lambda **kw: {
            "queued": False,
            "started": True,
            "lane": kw.get("lane") or "slot_1",
            "job_id": "mock_job_bughunt",
            "job_type": kw.get("job_type", "mock"),
        },
    )
    monkeypatch.setattr(
        hub,
        "request_clean_server_restart",
        lambda **_kw: {"ok": True, "success": True, "restarting": True, "mocked": True},
    )

    class _DummyPopen:
        pid = 88888
        returncode = 0

        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def poll(self) -> int:
            return 0

        def wait(self, timeout: Any = None) -> int:
            return 0

        def communicate(self, input: Any = None, timeout: Any = None) -> tuple[bytes, bytes]:
            return (b"", b"")

    monkeypatch.setattr(subprocess, "Popen", _DummyPopen)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **_kw: subprocess.CompletedProcess(args=a[0] if a else [], returncode=0, stdout="", stderr=""),
    )

    with hub._MEM_CACHE_LOCK:
        hub._INV_MEM_CACHE["mtime"] = -1.0
        hub._INV_MEM_CACHE["rows"] = []
        hub._INV_META_MTIME_CACHE["mtime"] = -1.0
        hub._INV_META_MTIME_CACHE["map"] = {}
        hub._DIR_MEM_CACHE["mtime"] = -1.0
        hub._CHK_MASTER_CACHE["mtime"] = -1.0
        hub._CHK_SET_CACHE.clear()
        hub._INV_DF_MEM_CACHE["mtime"] = -1.0
        hub._INV_DF_MEM_CACHE["df"] = None
        hub._COMPLETION_RESP_CACHE.clear()
        hub._PURCHASE_PLANNER_CACHE.clear()
        hub._invalidate_quarantined_multifeeds_cache()

    server = hub._QuietThreadingHTTPServer(("127.0.0.1", 0), _TestableHubHandler)
    port = server.server_address[1]
    assert port != 5000, "Test server must never bind live port 5000"
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    real_urlopen = urllib.request.urlopen

    def _local_only_urlopen(req: Any, *a: Any, **kw: Any) -> Any:
        u = req.full_url if hasattr(req, "full_url") else str(req)
        if not u.startswith(f"http://127.0.0.1:{port}"):
            raise AssertionError(f"Forbidden outbound network call attempted: {u}")
        return real_urlopen(req, *a, **kw)

    monkeypatch.setattr(urllib.request, "urlopen", _local_only_urlopen)

    def _call(
        method: str,
        path: str,
        payload: Any = None,
        *,
        headers: dict[str, str] | None = None,
        client_ip: str | None = None,
        raw_body_bytes: bytes | None = None,
        content_type: str | None = None,
    ) -> tuple[int, dict[str, str], Any, bytes]:
        url = f"http://127.0.0.1:{port}{path}"
        req_headers = {"Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        if client_ip:
            req_headers["X-Tabulas-Test-Client-IP"] = client_ip
        if raw_body_bytes is not None:
            data_b = raw_body_bytes
            if content_type:
                req_headers["Content-Type"] = content_type
        elif payload is not None:
            data_b = json.dumps(payload).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        else:
            data_b = None

        req = urllib.request.Request(url, data=data_b, headers=req_headers, method=method.upper())
        try:
            with real_urlopen(req, timeout=20.0) as resp:
                status = resp.status
                resp_hdrs = {k.lower(): v for k, v in resp.headers.items()}
                raw_b = resp.read()
        except urllib.error.HTTPError as err:
            status = err.code
            resp_hdrs = {k.lower(): v for k, v in err.headers.items()}
            raw_b = err.read()

        ctype = resp_hdrs.get("content-type", "").lower()
        parsed: Any = None
        if "application/json" in ctype and raw_b:
            parsed = _strict_json_loads(raw_b.decode("utf-8"))
        return status, resp_hdrs, parsed, raw_b

    try:
        yield {
            "base_dir": base_dir,
            "set_lib": set_lib,
            "arc_dir": arc_dir,
            "vault_dir": vault_dir,
            "val_db_path": val_db_path,
            "seeded": seeded,
            "port": port,
            "call": _call,
        }
    finally:
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=3.0)
        secret_vault.clear_all_mobile_sessions()


def test_strict_rfc8259_json_sanitizer_numpy_pandas_path_and_secret_redaction():
    sv = secret_vault.SecretValue("super_secret_api_key_999111", key_name="CARDSIGHT_API_KEY")
    dirty = {
        "py_nan": float("nan"),
        "py_inf": float("inf"),
        "py_ninf": float("-inf"),
        "py_float": 12.75,
        "np_nan": np.float64(np.nan),
        "np_inf": np.float32(np.inf),
        "np_float": np.float64(4.5),
        "np_int": np.int64(9876543210),
        "np_bool": np.bool_(True),
        "np_arr": np.array([1.25, np.nan, np.inf, -np.inf, 5.0]),
        "pd_na": pd.NA,
        "pd_nat": pd.NaT,
        "pd_ts": pd.Timestamp("2026-12-07T12:00:00Z"),
        "dec_nan": Decimal("NaN"),
        "dec_ok": Decimal("19.95"),
        "path_val": Path(r"C:\tmp\card_1000001_F.png"),
        "secret": sv,
        "secret_list": [sv],
        "dt_date": date(2026, 12, 7),
        np.int64(77): "int64_key_ok",
        Path("custom_key"): "path_key_ok",
    }
    assert hub._sanitize_json_key(sv) == "[REDACTED_SECRET]"
    clean = hub._sanitize_for_strict_json(dirty)
    encoded = json.dumps(clean, allow_nan=False)
    assert "super_secret_api_key_999111" not in encoded
    decoded = _strict_json_loads(encoded)

    assert decoded["py_nan"] is None
    assert decoded["py_inf"] is None
    assert decoded["py_ninf"] is None
    assert decoded["np_nan"] is None
    assert decoded["np_inf"] is None
    assert decoded["np_float"] == pytest.approx(4.5)
    assert decoded["np_int"] == 9876543210 and isinstance(decoded["np_int"], int)
    assert decoded["np_bool"] is True and isinstance(decoded["np_bool"], bool)
    assert decoded["np_arr"] == [1.25, None, None, None, 5.0]
    assert decoded["pd_na"] is None
    assert decoded["pd_nat"] is None
    assert decoded["dec_nan"] is None
    assert decoded["dec_ok"] == pytest.approx(19.95)
    assert "card_1000001_F.png" in decoded["path_val"]
    assert decoded["secret"] == "[REDACTED_SECRET]"
    assert decoded["secret_list"] == ["[REDACTED_SECRET]"]
    assert decoded["77"] == "int64_key_ok"
    assert decoded["custom_key"] == "path_key_ok"


def test_remote_mobile_static_shell_cookie_session_revocation_and_log_redaction(isolated_bughunt_server):
    call = isolated_bughunt_server["call"]
    base_dir = isolated_bughunt_server["base_dir"]
    remote_ip = "100.64.42.19"

    # 1. Pair device locally -> get one-time tch_mob_* token
    st_pair, _, pair_body, _ = call("POST", "/api/security/mobile-devices", {"label": "Tailscale iPhone"})
    assert st_pair == 200
    raw_tok = pair_body["token"]
    dev_id = pair_body["device_id"]

    # 2. Remote Tailscale browser loads static shell WITH `?mobile_token=...` BEFORE having Authorization header
    st_root, hdr_root, _, html_b = call("GET", f"/?mobile_token={raw_tok}", client_ip=remote_ip)
    assert st_root == 200
    assert "text/html" in hdr_root.get("content-type", "")
    assert len(html_b) > 1000

    st_idx, _, _, _ = call("GET", "/index.html", client_ip=remote_ip)
    assert st_idx == 200
    st_fav, _, _, _ = call("GET", "/favicon.ico", client_ip=remote_ip)
    assert st_fav == 204
    st_js, _, _, _ = call("GET", "/api/vendor/react.production.min.js", client_ip=remote_ip)
    assert st_js == 200

    # Non-whitelisted vendor JS, /api/*, and /static/* MUST return 401 + WWW-Authenticate without auth
    for protected_url in (
        "/api/vendor/evil.js",
        "/api/status",
        "/api/inventory",
        "/static/cards/2026_Topps_Baseball/1000001_F.png",
    ):
        st_401, h_401, b_401, _ = call("GET", protected_url, client_ip=remote_ip)
        assert st_401 == 401, f"{protected_url} did not require auth"
        assert "bearer" in h_401.get("www-authenticate", "").lower()
        assert b_401["ok"] is False

    # 3. Exchange Bearer token for HttpOnly session cookie via POST /api/security/mobile-session
    st_bad_sess, _, _, _ = call(
        "POST",
        "/api/security/mobile-session",
        {"token": "tch_mob_invalid_forged_token_123456"},
        client_ip=remote_ip,
    )
    assert st_bad_sess == 401

    st_sess, h_sess, b_sess, raw_sess_bytes = call(
        "POST",
        "/api/security/mobile-session",
        headers={"Authorization": f"Bearer {raw_tok}"},
        payload={},
        client_ip=remote_ip,
    )
    assert st_sess == 200
    assert b_sess["ok"] is True and b_sess["device_id"] == dev_id
    assert raw_tok.encode("utf-8") not in raw_sess_bytes
    set_cookie = h_sess.get("set-cookie", "")
    assert "tabulas_mob_sess=mob_sess_" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=lax" in set_cookie.lower()
    cookie_pair = set_cookie.split(";", 1)[0]

    # 4. Media `<img src>`, `<a href>`, and `/api/*` authenticate with ONLY `Cookie` (no Authorization header!)
    st_img, _, _, img_b = call(
        "GET",
        "/static/cards/2026_Topps_Baseball/1000001_F.png",
        headers={"Cookie": cookie_pair},
        client_ip=remote_ip,
    )
    assert st_img == 200 and len(img_b) > 50

    st_api, _, b_api, _ = call(
        "GET",
        "/api/valuation/policy",
        headers={"Cookie": cookie_pair},
        client_ip=remote_ip,
    )
    assert st_api == 200 and b_api["ok"] is True

    # Explicit invalid Authorization header MUST NOT fall back to ambient cookie
    st_bad_hdr, _, _, _ = call(
        "GET",
        "/api/valuation/policy",
        headers={"Authorization": "Bearer tch_mob_wrong_token_00000000", "Cookie": cookie_pair},
        client_ip=remote_ip,
    )
    assert st_bad_hdr == 401

    # 5. Revoking the device immediately returns 401 on BOTH Bearer headers AND active session cookies!
    st_rev, _, b_rev, _ = call("DELETE", f"/api/security/mobile-devices/{dev_id}")
    assert st_rev == 200 and b_rev["revoked"] is True

    st_bearer_after, _, _, _ = call(
        "GET",
        "/api/valuation/policy",
        headers={"Authorization": f"Bearer {raw_tok}"},
        client_ip=remote_ip,
    )
    assert st_bearer_after == 401

    st_cookie_after, _, _, _ = call(
        "GET",
        "/api/valuation/policy",
        headers={"Cookie": cookie_pair},
        client_ip=remote_ip,
    )
    assert st_cookie_after == 401

    # 6. DELETE /api/security/mobile-session clears cookie
    st_clr, h_clr, b_clr, _ = call(
        "DELETE",
        "/api/security/mobile-session",
        headers={"Cookie": cookie_pair},
        client_ip=remote_ip,
    )
    assert st_clr == 200 and b_clr["cleared"] is True
    assert "max-age=0" in h_clr.get("set-cookie", "").lower()

    # 7. CORS OPTIONS includes PUT, and logs contain ZERO raw mobile tokens or session tickets
    st_opt, h_opt, _, _ = call("OPTIONS", "/api/valuation/policy")
    assert st_opt == 200
    assert "put" in h_opt.get("access-control-allow-methods", "").lower()

    for log_file in (base_dir / "Logs" / "Logs").rglob("*.log"):
        log_txt = log_file.read_text(encoding="utf-8", errors="replace")
        assert raw_tok not in log_txt, f"Raw mobile token leaked into {log_file.name}"
        assert cookie_pair.split("=", 1)[1] not in log_txt, f"Session ticket leaked into {log_file.name}"


def test_label_studio_printers_pdf_png_unicode_and_multipage_stitch(isolated_bughunt_server):
    call = isolated_bughunt_server["call"]

    unicode_sample = {
        "SKU": "1000002",
        "Set": "2025 Topps Allen & Ginter’s “Chrome” — Baseball",
        "Card Number": "A&G-7",
        "Player": "Ronald Acuña Jr. / Julio Rodríguez / Édouard Julien 💎\x00",
        "Team": None,
        "Subset": "SuperFractor-Printing-Plate-Cyan-Autograph-1of1",
        "Print Run": "1",
    }

    for tpl in ("R037L", "NELKO_PL70E", "NELKO_PL70E_2X1", "HP_SMART_TANK_6001", "AVERY_5160", "AVERY_5167"):
        st_al, _, b_al, _ = call(
            "POST",
            "/api/labels/generate",
            {"mode": "alignment", "templateKey": tpl, "outputFormat": "png", "xOffsetMm": "-0.5", "yOffsetMm": "0.5"},
        )
        assert st_al == 200 and b_al["success"] is True and b_al.get("pngUrl")

        st_sm, _, b_sm, _ = call(
            "POST",
            "/api/labels/generate",
            {"mode": "sample", "templateKey": tpl, "sampleCard": unicode_sample, "outputFormat": "png"},
        )
        assert st_sm == 200 and b_sm["success"] is True and b_sm.get("pngUrl")
        st_png, _, _, png_b = call("GET", b_sm["pngUrl"])
        assert st_png == 200 and png_b[:8] == b"\x89PNG\r\n\x1a\n"

    # Multi-page `usedCellsByPage` stitcher must NOT overwrite Page 1 with Page 2 in the same second!
    st_mp, _, b_mp, _ = call(
        "POST",
        "/api/labels/generate",
        {
            "mode": "production",
            "templateKey": "NELKO_PL70E",
            "exactSkus": ["1000001", "1000002", "1000003"],
            "markPrinted": False,
            "usedCellsByPage": {"1": [], "2": [[1, 1]], "3": []},
        },
    )
    assert st_mp == 200
    assert b_mp["cardsPrinted"] == 3
    assert b_mp["pagesRendered"] == 3


def test_valuation_ai_currency_tier3b_live_single_and_sold_cards_bool_fixes(isolated_bughunt_server, monkeypatch):
    call = isolated_bughunt_server["call"]
    val_db_path = isolated_bughunt_server["val_db_path"]

    secret_vault.set_secret("GEMINI_API_KEY", "AIzaSyBugHuntTestGeminiKey8888")
    secret_vault.set_secret("CARDSIGHT_API_KEY", "cs_bughunt_test_key_7777")
    assert secret_vault.has_secret("CARDSIGHT_API_KEY") is True

    # 1. check_cardsight DevTool reports DPAPI vault configuration accurately
    st_cs, _, b_cs, _ = call("POST", "/api/devtools/action", {"action": "check_cardsight"})
    assert st_cs == 200 and b_cs["has_key"] is True and "DPAPI" in b_cs["message"]

    # 2. AI Deep-Comp handles "$55.00", "N/A" projected_psa9, and {"item_price": None, "price": "$55.00"}
    st_ai, _, b_ai, _ = call(
        "POST",
        "/api/valuation/ai-deep-comp",
        {"sku": "1000003", "model_id": "gemini-3.8-flash", "persist_csv": False},
    )
    assert st_ai == 200 and b_ai["ok"] is True
    assert b_ai["Market_Value"] == pytest.approx(55.0)
    assert b_ai["Suggested_List_Price"] == pytest.approx(74.99)

    # 3. Single-card high-value CardSight Tier 3b works when `transport is None` (live requests.get path, mocked)
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(isolated_bughunt_server["vault_dir"]))
    monkeypatch.setattr(valuation_engine, "_is_isolated_no_network_mode", lambda _tr: False)
    monkeypatch.setattr(valuation_engine, "fetch_tier1_sold_listings", lambda *_a, **_kw: [])
    res_t3 = valuation_engine.price_single_card(
        {
            "SKU": "9000001",
            "Set": "2025 Topps Chrome",
            "Subset": "Gold Refractor",
            "Card_Number": "25",
            "Player": "Bobby Witt Jr.",
            "Print_Run": "50",
        },
        force_refresh=True,
        explicit_high_value=True,
        transport=None,
        db_path=val_db_path,
    )
    assert res_t3["Comp_Source"] == "CardSightAI Verified"
    assert res_t3["Market_Value"] == pytest.approx(38.0)

    # 4. POST /api/sold-cards parses "$19.99" currency strings and string "False" on Seller_Paid_Shipping
    st_sc, _, b_sc, _ = call(
        "POST",
        "/api/sold-cards",
        {
            "SKU": "1000001",
            "Sale_Price": "$20.00",
            "Shipping_Collected": "$0.00",
            "Marketplace_Fees": "$2.00",
            "Shipping_Cost": "$4.50",
            "Seller_Paid_Shipping": "False",
            "Cost_Basis": "$1.00",
            "markInventorySold": "False",
        },
    )
    assert st_sc == 200 and b_sc["success"] is True
    assert b_sc["sale"]["Seller_Paid_Shipping"] == "False"
    # Net profit = 20.00 - 2.00 - 1.00 = 17.00 (shipping_cost NOT deducted when Seller_Paid_Shipping == "False")
    assert b_sc["sale"]["Net_Profit"] == "17.00"


def test_programmatic_100_percent_route_coverage_and_zero_500s(isolated_bughunt_server):
    call = isolated_bughunt_server["call"]
    seeded = isolated_bughunt_server["seeded"]
    b_name = seeded["batch_name"]
    inc_batch = seeded["inc_batch_name"]

    secret_vault.set_secret("GEMINI_API_KEY", "AIzaSySweepGeminiKey4444")
    secret_vault.set_secret("CARDSIGHT_API_KEY", "cs_sweep_key_3333")
    secret_vault.set_secret("EBAY_CLIENT_ID", "ebay_sweep_id_2222")

    extracted = extract_all_server_routes()
    assert len(extracted["GET"]) >= 80
    assert len(extracted["POST"]) >= 120
    assert len(extracted["PUT"]) >= 3
    assert len(extracted["DELETE"]) >= 5

    exercised: dict[str, list[str]] = {"GET": [], "POST": [], "PUT": [], "PATCH": [], "DELETE": []}
    unexpected_500s: list[tuple[str, str, int, Any]] = []

    def hit(method: str, path: str, payload: Any = None, **kw: Any) -> tuple[int, Any]:
        st, _hdrs, body, raw_b = call(method, path, payload, **kw)
        clean_p = urllib.parse.unquote(urllib.parse.urlparse(path).path)
        exercised[method.upper()].append(clean_p)
        if st >= 500:
            unexpected_500s.append((method, path, st, body or raw_b.decode("utf-8", errors="replace")[:300]))
        return st, body

    for html_route in ("/", "/index.html"):
        st_h, hdrs_h, _b_h, _raw_h = call("GET", html_route)
        assert st_h == 200
        hdrs_low = {str(k).lower(): str(v) for k, v in hdrs_h.items()}
        assert "no-store" in hdrs_low.get("cache-control", "")
        assert "no-cache" in hdrs_low.get("cache-control", "")
        assert "must-revalidate" in hdrs_low.get("cache-control", "")
        assert hdrs_low.get("pragma", "").lower() == "no-cache"
        assert hdrs_low.get("expires", "") == "0"

    # --- 1. Exercise 100% of GET routes ---
    get_calls = [
        "/",
        "/index.html",
        "/favicon.ico",
        "/api/vendor/react.production.min.js",
        "/static/dist/app.bundle.js",
        "/api/backup/sync-logs/status",
        "/static/cards/2026_Topps_Baseball/1000001_F.png",
        "/static/templates/2026_Topps_Baseball/sample_tmpl.jpg",
        "/api/templates/thumb?path=2026_Topps_Baseball/sample_tmpl.jpg&w=240",
        f"/static/batches/{b_name}/2000001_F.png",
        "/static/splitter/split_preview.jpg",
        "/api/scope-filters",
        "/api/scope-filters/options?set=2026%20Topps%20Baseball",
        "/api/scope-filters/presets",
        "/api/scope-filters/preview-count",
        "/api/scan-staging/state",
        f"/api/scan-staging/sample-image?batch={inc_batch}&side=F",
        "/api/status",
        "/api/updater/timeline",
        "/api/updater",
        "/api/updater/changelogs",
        "/api/updater/config",
        "/api/templates/card-parallels-map?set=2026%20Topps%20Baseball",
        "/api/templates/parallel-preview?set=2026%20Topps%20Baseball&subset=Base&card_number=1",
        "/api/templates/lookup?set=2026%20Topps%20Baseball&card_number=1",
        "/api/expenses",
        "/api/bookkeeping/inventory-assets",
        "/api/analytics/inventory-value",
        "/api/compute/status",
        "/api/scraper/settings",
        "/api/graded/settings",
        "/api/settings/comp-sources",
        "/api/settings/backups",
        "/api/settings/backups/export?id=current",
        "/api/settings/ui-prefs",
        "/api/values-comps/list",
        "/api/values-comps/detail?sku=1000001",
        "/api/values-comps/audit",
        "/api/scraper/proxies/status",
        "/api/rate-learner",
        "/api/dashboard/summary",
        "/api/logs/list",
        "/api/logs/digests",
        f"/api/logs/download?file={urllib.parse.quote(seeded['sample_log_rel'])}",
        "/api/assets/logos/missing_logo.png",
        "/api/grading/learning-status",
        "/api/grading/crop?targetType=inventory&sku=1000001&side=front&x=0.1&y=0.1&w=0.2&h=0.2",
        "/api/lanes",
        "/api/inventory",
        "/api/incoming-scans",
        "/api/batches",
        f"/api/batches/card-image?batch={b_name}&sku=2000001&side=F",
        "/api/batches/commit-status",
        "/api/batches/parallel-options?set=2026%20Topps%20Baseball",
        "/api/checklists/parallel-options?set=2026%20Topps%20Baseball",
        f"/api/batches/orphans?batch={inc_batch}",
        f"/api/batches/orphan-image?batch={inc_batch}&file=ORPHAN_0099_F.png",
        "/api/dev/prototypes/status",
        "/api/multifeeds/quarantined",
        "/api/multifeeds/image?id=none",
        "/api/multifeeds/quarantined-image?id=none",
        "/api/splitter/pending",
        "/api/checklists/lookup?set=2026%20Topps%20Baseball&card_number=1",
        "/api/checklists?set=2026%20Topps%20Baseball",
        "/api/completion",
        "/api/purchase-planner",
        "/api/sales/strategy-recommendations",
        "/api/sales/grading-recommendations",
        "/api/directory",
        "/api/market-data",
        "/api/sales-data",
        "/api/schedules",
        "/api/maintenance/schedule",
        "/api/maintenance/idle-status",
        "/api/maintenance/audit-inventory-names",
        "/api/maintenance/release-dates/status",
        "/api/maintenance/release-dates/options",
        "/api/maintenance/reconcile-downloads/status",
        "/api/jobs/checkpoints",
        "/api/config/tracked-sets",
        "/api/tracked-sets/health",
        "/api/health/full",
        "/api/jobs/live",
        "/api/sandbox/status",
        "/api/system/prewarm-status",
        "/api/market/active-supply?sku=1000001",
        "/api/notifications",
        "/api/cf/status",
        "/api/idle-governor/status",
        "/api/sold-cards",
        "/api/inventory/card-level",
        "/api/sales/set-blurb?set=2026%20Topps%20Baseball",
        "/api/sales/listing-image?sku=1000001&side=front&format=JPEG",
        "/api/sales/lots",
        "/api/config/set-cart",
        "/api/marketplace/overview",
        "/api/marketplace/collx/messages",
        "/api/security/secrets/status",
        "/api/valuation/policy?unit_price=2.50&card_count=3&platform=collx",
        "/api/valuation/audit?sku=1000001",
        "/api/valuation/audit/1000001",
        "/api/valuation/v2/portfolio-floor-summary?marketplace=ebay",
        "/api/valuation/v2/quotas",
        "/api/valuation/ebay-quota",
        "/api/inventory/audit-attributes/latest",
        "/api/checklists/cleanup-redundant-subsets/latest",
        "/api/valuation/ai-budget",
        "/api/valuation/active-market?sku=1000001",
        "/api/valuation/active-market/1000001",
        "/api/valuation/thesaurus/status?player=Aaron%20Judge",
        "/api/valuation/thesaurus/overrides",
        "/api/valuation/comc-feeds",
        "/api/valuation/comc-floors/summary",
        "/api/pack-odds/slabsquatch-log?limit=10",
        "/api/inventory/committed-batches",
        "/api/dev/orphan-collection-images",
        "/api/dev/inventory-audit",
        "/api/dev/checklist-cleanup/rules",
        "/api/dev/checklist-cleanup/preview",
        "/api/dev/memory-stats",
        "/api/inventory/edit-sku/preview?old_sku=1000001&new_sku=1009999",
        f"/api/review/guided/potential-matches?batch={b_name}&sku=2000001",
        f"/api/review/guided/undo-stack?batch={b_name}",
    ]
    for g_url in get_calls:
        hit("GET", g_url)

    # Generate a label so `/static/labels/<name>` is also exercised on GET
    _, lbl_b = hit("POST", "/api/labels/generate", {"mode": "sample", "templateKey": "R037L"})
    hit("GET", lbl_b["pdfUrl"])

    # --- 2. Exercise 100% of POST routes & sub-actions ---
    _, pair_d = hit("POST", "/api/security/mobile-devices", {"label": "Sweep Phone"})
    hit("POST", "/api/security/mobile-session", {"token": pair_d["token"]})
    hit("POST", "/api/security/secrets", {"provider": "CARDHEDGE_API_KEY", "value": "ch_sweep_key_5555"})

    hit("POST", "/api/scope-filters/preview-count", [{"set": "2026 Topps Baseball"}])
    hit("POST", "/api/scope-filters/presets", {"name": "SweepPreset", "scope_filters": [{"set": "2026 Topps Baseball"}]})
    hit("POST", "/api/scope-filters/presets/delete", {"name": "SweepPreset"})

    hit("POST", "/api/scan-staging/assign", {"batches": [inc_batch], "scope_filters": []})
    hit("POST", "/api/scan-staging/reorder", {"batches": [inc_batch]})
    hit("POST", "/api/scan-staging/start", {"batches": [inc_batch]})
    hit("POST", "/api/scan-staging/process", {"batches": [inc_batch]})
    hit("POST", "/api/scan-staging/pause", {})
    hit("POST", "/api/scan-staging/resume", {})
    hit("POST", "/api/scan-staging/unassign", {"batches": [inc_batch]})
    hit("POST", "/api/scan-staging/reset-queue", {})

    hit("POST", "/api/updater/action", {"action": "check"})
    hit("POST", "/api/updater/config", {"github_repo": "example/tabulas"})
    hit("POST", "/api/updater/check-github", {})
    hit("POST", "/api/updater/apply-github", {"tag": "v0.0.1"})

    for sl_act in ("sync_status", "repair_checklists", "clean_reference_library", "repair_directory", "deduplicate_tracked_sets"):
        hit("POST", "/api/set-library/action", {"action": sl_act, "dryRun": True})

    hit("POST", "/api/config/tracked-sets", ["2026 Topps Baseball"])
    hit("POST", "/api/tracked-sets/recover", {})
    hit("POST", "/api/config/set-cart", [])
    hit("POST", "/api/schedules", [])
    hit("POST", "/api/expenses", {"pricing_strategy": {"target_profit_margin_pct": 22.0}, "applyToInventory": False})

    # Inventory & Batch routes (non-destructive / dry-run / isolated temp copies)
    cur_inv = core_database.load_inventory_df().to_dict(orient="records")
    hit("POST", "/api/inventory", cur_inv)
    hit("POST", "/api/inventory/patch-batch", {"patches": [{"sku": "1000001", "updates": {"Hold_Tag": "For Sale"}}], "manual_subset_override": True})
    st_patch_ok, _ = hit("PATCH", "/api/inventory/1000001", {"updates": {"Hold_Tag": "For Sale"}, "manual_subset_override": True})
    assert st_patch_ok == 200
    st_patch_404, _ = hit("PATCH", "/api/inventory/NON_EXISTENT_SKU_999999", {"updates": {"Hold_Tag": "For Sale"}})
    assert st_patch_404 == 404
    hit("POST", "/api/inventory/delete", {"skus": ["NON_EXISTENT_SKU"], "deleteCardImages": False})
    hit("POST", "/api/inventory/backfill-stage2", {})
    hit("POST", "/api/inventory/reprocess", {"skus": ["1000001"]})
    hit("POST", "/api/inventory/rotate-image", {"sku": "1000001", "side": "front", "degrees": 90})
    hit("POST", "/api/inventory/update-images", {"sku": "1000001"})
    hit("POST", "/api/inventory/grading-info", {"sku": "1000004", "Is_Graded": "True", "Grading_Company": "PSA", "Graded_Grade": "10"})
    hit("POST", "/api/inventory/replace-images", {"sku": "1000001"})
    hit("POST", "/api/batches/replace-images", {"batchName": b_name, "sku": "2000001"})
    hit("POST", "/api/inventory/card-level/update", {"Card_Key": "2026TOPPSBASEBALL|BASE|1|AARONJUDGE", "Unit_Raw_Price": "$2.75", "Unit_Rec_Sale_Price": "$3.99"})
    hit("POST", "/api/inventory/print-label", {"print_label": "Yes", "skus": ["1000001"]})

    hit("POST", "/api/dev/prototypes/rebuild", {"incremental": True})
    st_bu, b_bu = hit(
        "POST",
        "/api/batches/bulk-update",
        {
            "batchName": b_name,
            "skus": ["2000001"],
            "fields": {"Subset_Parallel": "Base", "Print_Run": "", "clearPrintRun": True, "Needs_Review": "False"},
            "applyToStack": True,
        },
    )
    assert st_bu == 200 and b_bu.get("success") is True and int(b_bu.get("updatedCount") or 0) >= 1
    hit("POST", "/api/batches/stacks/kick-out", {"batch_name": b_name, "sku": "2000001"})
    hit("POST", "/api/batches/stacks/merge", {"batch_name": b_name, "skus": ["2000001"]})
    st_ss, b_ss = hit(
        "POST",
        "/api/batches/stack-selected",
        {"batch_name": b_name, "skus": ["2000001", "2000002"], "expand_selected_stacks": True},
    )
    assert st_ss == 200 and b_ss.get("success") is True and int(b_ss.get("stack_count") or 0) == 2
    hit("POST", "/api/batches/stacks/restack", {"batch_name": b_name})
    hit("POST", "/api/review/guided/potential-matches", {"batch": b_name, "sku": "2000001"})
    hit("POST", "/api/review/guided/apply-match", {"batch": b_name, "sku": "2000001", "rank": 1, "scope": "single"})
    hit("POST", "/api/review/guided/split", {"batch": b_name, "sku": "2000002"})
    hit("POST", "/api/review/guided/undo", {"batch": b_name})
    hit("POST", "/api/batches/cardsight-identify", {"batch_name": b_name, "skus": ["2000001"]})
    hit("POST", "/api/batches/reprocess-from-scratch", {"batch_name": b_name, "keep_manual_overrides": True})
    hit("POST", "/api/batches/deep-dive-save", {"batchName": b_name, "sku": "2000001", "updates": {"Player": "Aaron Judge"}})
    hit("POST", "/api/batches/update", {"batchName": b_name, "sku": "2000001", "updates": {"Team": "New York Yankees"}})
    hit("POST", "/api/batches/rotate-image", {"batchName": b_name, "sku": "2000001", "side": "front", "degrees": 180})
    hit("POST", "/api/batches/bulk-rotate", {"batchName": b_name, "skus": ["2000001"], "side": "front", "degrees": 180})
    hit("POST", "/api/batches/swap-fb", {"batchName": b_name, "sku": "2000001"})
    hit("POST", "/api/review/delete-multifeed", {"batchName": b_name, "sku": "NON_EXISTENT"})
    hit("POST", "/api/batches/reprocess-card", {"batchName": b_name, "sku": "2000001"})
    hit("POST", "/api/batches/redetect-parallels", {"batchName": b_name, "skus": ["2000001"]})
    hit("POST", "/api/batches/flip-orphan-side", {"batchName": inc_batch, "filename": "ORPHAN_0099_F.png"})
    hit("POST", "/api/batches/pair-orphans", {"batchName": inc_batch, "pairs": [], "front_only": []})
    hit("POST", "/api/batches/split-flatbed", {"batchName": inc_batch, "immediate": False})
    hit("POST", "/api/splitter/commit", {"stageId": ""})
    hit("POST", "/api/multifeeds/restore", {"ids": []})
    hit("POST", "/api/multifeeds/delete", {"ids": []})
    hit("POST", "/api/batches/park-cards", {"batchName": b_name, "skus": []})
    hit("POST", "/api/batches/unpark", {"batch_name": "_Parked_Unknowns", "skus": []})
    hit("POST", "/api/batches/delete-cards", {"batchName": b_name, "skus": []})
    hit("POST", "/api/batches/commit", {"batchNames": ["NonExistentBatch"]})
    hit("POST", "/api/batches/clear", {"batchName": "NonExistentBatch"})
    hit("POST", "/api/incoming-scans/refresh", {})

    # Grading studio routes
    hit("POST", "/api/grading/inspect-card", {"targetType": "inventory", "sku": "1000001"})
    hit("POST", "/api/grading/deep-dive-save", {"targetType": "inventory", "sku": "1000001", "updates": {}})
    hit("POST", "/api/grading/assisted-edge-snap", {"targetType": "inventory", "sku": "1000001", "side": "Front"})
    hit("POST", "/api/grading/revert-session", {"targetType": "inventory", "sku": "1000001"})
    hit("POST", "/api/grading/flag-error", {"targetType": "inventory", "sku": "1000001", "note": "Test flag"})
    hit("POST", "/api/grading/update-geometry", {"targetType": "inventory", "sku": "1000001", "side": "Front"})
    hit("POST", "/api/grading/auto-inner-box", {"targetType": "inventory", "sku": "1000001", "side": "Front"})
    hit("POST", "/api/grading/apply-uniform-crop", {"targetType": "inventory", "sku": "1000001", "side": "Front"})
    hit("POST", "/api/grading/revert-raw-image", {"targetType": "inventory", "sku": "1000001", "side": "Front"})
    hit("POST", "/api/grading/micro-rotate-image", {"targetType": "inventory", "sku": "1000001", "side": "Front", "angle_deg": 0.25})

    # Graded cards, values-comps, valuation, market, sales & marketplace routes
    hit("POST", "/api/graded/lookup-cert", {"company": "PSA", "cert_number": "87654321"})
    hit("POST", "/api/graded/settings", {"psa_api_token": "psa_tok_sweep"})
    hit("POST", "/api/settings/comp-sources", {"action": "reset"})
    hit("POST", "/api/settings/ui-prefs", {"skin": "midnight_chrome", "text_size": "auto"})
    _, bk_created = hit("POST", "/api/settings/backups/create", {"reason": "endpoint_sweep"})
    bk_sid = (bk_created.get("snapshot") or {}).get("snapshot_id") or "latest"
    hit("POST", "/api/settings/backups/diff", {"snapshot_id": bk_sid})
    hit("POST", "/api/settings/backups/import", {"snapshot": {"schema_version": 1, "sections": {"ui_preferences": {"skin": "midnight_chrome"}}}, "apply": False})
    hit("POST", "/api/settings/backups/restore", {"snapshot_id": bk_sid})
    hit("POST", "/api/logs/digest/run", {"dry_run": True})
    hit("POST", "/api/values-comps/refresh", {"sku": "1000001"})
    hit("POST", "/api/values-comps/flag-mismatch", {"sku": "1000001", "reason": "Sweep test"})
    hit("POST", "/api/values-comps/bind-url", {"sku": "1000001", "url": "https://ebay.com/itm/1"})
    hit("POST", "/api/values-comps/remove-match", {"sku": "1000001", "reset_value": False})
    hit("POST", "/api/values-comps/manual-value", {"sku": "1000001", "amount": 5.25})
    hit("POST", "/api/values-comps/set-comp", {"sku": "1000001", "comp_sku": "1000002", "comp_value": 10.0, "multiplier": 0.5})
    hit("POST", "/api/valuation/policy", {"preview_only": True, "policy": {"marketplace_floors": {"collx": 0.99}}})
    hit("POST", "/api/valuation/price-cards", {"skus": ["1000001"], "persist_csv": False})
    hit("POST", "/api/valuation/ai-deep-comp", {"sku": "1000002", "model_id": "gemini-4-hydrogen", "thinking_level": "high", "persist_csv": False})
    hit("POST", "/api/valuation/ai-reset-circuit", {"provider": "gemini"})
    hit("POST", "/api/valuation/clear-130point-cf", {})
    hit("POST", "/api/valuation/v2/apply-tier", {"sku": "1000001", "tier": "market_clearing_bin_obo_usd", "price": 4.99})
    hit("POST", "/api/valuation/listing-exclusion", {"sku": "1000001", "bucket": "active", "listing": {"title": "Test", "item_price": 5.0, "url": "https://www.ebay.com/itm/123456789012"}, "excluded": True})
    hit("POST", "/api/valuation/thesaurus/overrides", {"players": {"Aaron Judge": {"sport": "MLB", "position_group": "HITTER", "career_stage": "VETERAN", "liquid_anchor_usd": 10.0}}})
    hit("POST", "/api/valuation/thesaurus/refresh", {})
    _mock_comc_xml_post = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<rss version="2.0"><channel>'
        '<title>COMC Sweep Feed</title><ttl>60</ttl>'
        '<item><title>2026 Topps Baseball - [Base] #1 Aaron Judge</title>'
        '<link>https://www.comc.com/Cards/Baseball/2026/Topps_-_Base/1/Aaron_Judge/1001</link>'
        '<description>Sale Price: $1.25&lt;br/&gt;Qty: 4</description></item>'
        '</channel></rss>'
    )
    _, comc_add = hit("POST", "/api/valuation/comc-feeds", {"url": "https://www.comc.com/Cards/Baseball/2026/Topps_-_Base", "set_name": "2026 Topps Baseball"})
    comc_fid = (comc_add.get("feed") or {}).get("feed_id") or ""
    hit("POST", "/api/valuation/comc-feeds/discover", {"force": True})
    hit("POST", "/api/valuation/comc-feeds/sync", {"force": True})
    hit("POST", "/api/valuation/comc-feeds/upload", {"filename": "sweep_feed.rss", "xml": _mock_comc_xml_post})
    hit("POST", "/api/pack-odds/slabsquatch-ingest", {"raw_text": "Base Foil Filagree- ~820 ea", "set_name": "2026 Topps Baseball"})
    hit("POST", "/api/pack-odds/slabsquatch-scan", {"include_gdrive": False})
    hit("POST", "/api/pack-odds/slabsquatch-rss", {})

    for mkt_act in ("refresh_tiers", "purge_comps", "save_alert_settings"):
        hit("POST", "/api/market/action", {"action": mkt_act, "settings": {"email_enabled": False}})

    hit("POST", "/api/labels/set-print-label", {"print_label": "Yes", "skus": ["1000001"]})
    hit("POST", "/api/labels/mark-printed", {"skus": ["1000001"]})

    _, sc_add = hit("POST", "/api/sold-cards", {"SKU": "1000001", "Sale_Price": "10.00", "markInventorySold": False})
    hit("POST", "/api/sold-cards/delete", {"Sale_ID": sc_add["sale"]["Sale_ID"], "revertInventoryStatus": False})

    hit("POST", "/api/sales/set-blurb", {"set": "2026 Topps Baseball", "blurb": "Flagship release."})
    hit("POST", "/api/sales/recalculate-strategy", {})
    hit("POST", "/api/sales/action", {"action": "auto_allocate", "defaultRetainQty": "1"})
    hit("POST", "/api/sales/action", {"action": "generate_listing", "sku": "1000001", "includeBio": False, "saveDraft": True})
    hit(
        "POST",
        "/api/sales/action",
        {
            "action": "generate_lot_listing",
            "lot": {"Lot_ID": "LOT-SWEEP", "Lot_Title": "Sweep Lot", "Set": "2026 Topps Baseball", "Total_Cards": 2, "Recommended_Lot_Price_USD": 8.99},
        },
    )
    hit("POST", "/api/sales/drafts/update", {"Draft_ID": "DRF-LOT-SWEEP", "Recommended_Price": "9.49"})
    hit("POST", "/api/sales/drafts/delete", {"Draft_ID": "DRF-LOT-SWEEP"})
    hit("POST", "/api/sales/action", {"action": "export_listing_images", "sku": "1000001"})

    for pf_id in ("collx", "ebay", "card_dealer_pro"):
        st_mc, _ = hit("POST", "/api/marketplace/config", {"action": "update", "platform_id": pf_id, "enabled": True})
        assert st_mc == 200
        st_mq, b_mq = hit(
            "POST",
            "/api/marketplace/queue",
            {"action": "enqueue", "platform_id": pf_id, "sku": "1000001", "queue_action": "post", "target_price": 4.99},
        )
        assert st_mq == 200
        q_items = b_mq.get("added") or b_mq.get("items") or b_mq.get("queue") or []
        if q_items:
            q_id = q_items[-1]["id"]
            hit("POST", "/api/marketplace/queue", {"action": "approve", "item_ids": [q_id]})
            hit("POST", "/api/marketplace/queue", {"action": "simulate_dispatch", "platform_id": pf_id})
            hit("POST", "/api/marketplace/queue", {"action": "delete", "item_ids": [q_id]})
    hit("POST", "/api/marketplace/reprice-preview", {"platform_id": "collx"})

    hit("POST", "/api/marketplace/collx/messages", {"action": "save_settings", "settings": {"daily_cap": 25}})
    _, cm_state = hit("GET", "/api/marketplace/collx/messages")
    tpls = (cm_state or {}).get("templates") or []
    tpl_id = tpls[0]["id"] if tpls else ""
    _, cm_enq = hit(
        "POST",
        "/api/marketplace/collx/messages",
        {
            "action": "enqueue",
            "buyer_handle": "@sweep_buyer",
            "template_id": tpl_id,
            "custom_body": "Thanks for checking out my 2026 Topps listing!",
            "sku": "1000001",
            "force": True,
        },
    )
    if cm_enq and cm_enq.get("message"):
        m_id = cm_enq["message"]["id"]
        hit("POST", "/api/marketplace/collx/messages", {"action": "approve", "msg_ids": [m_id]})
        hit("POST", "/api/marketplace/collx/messages", {"action": "simulate_dispatch"})
        hit("POST", "/api/marketplace/collx/messages", {"action": "export_companion"})
        hit("POST", "/api/marketplace/collx/messages", {"action": "delete", "msg_ids": [m_id]})

    # Jobs, Scraper, Notifications, Maintenance, System, Compute & DevTools
    hit("POST", "/api/jobs/start", {"job_type": "process_scans"})
    hit("POST", "/api/jobs/start-batch-fanout", {"job_type": "process_scans", "batches": [inc_batch]})
    hit("POST", "/api/jobs/pause", {"lane": "slot_1"})
    hit("POST", "/api/jobs/resume", {"lane": "slot_1"})
    hit("POST", "/api/jobs/stop", {"lane": "slot_1"})
    hit("POST", "/api/jobs/resume-checkpoint", {"checkpoint_id": "missing_cp"})
    hit("POST", "/api/jobs/discard-checkpoint", {"checkpoint_id": "missing_cp"})
    hit("POST", "/api/jobs/queue/remove", {"lane": "slot_1", "index": 0})
    hit("POST", "/api/jobs/queue/clear", {"lane": "slot_1"})
    hit("POST", "/api/lanes/clear", {"lane": "slot_1"})
    hit("POST", "/api/cf/skip", {"domain": "130point.com", "cooldown_seconds": 60})
    hit("POST", "/api/activity/ping", {"source": "ui", "route": "/"})
    hit("POST", "/api/idle-governor/run-now", {"task_id": ""})

    hit("POST", "/api/scraper/plan-preview", {"mode": "checklist_only"})
    hit("POST", "/api/scraper/settings", {"scraper_proxy_pool": []})
    hit("POST", "/api/scraper/proxies/restart", {})
    hit("POST", "/api/notifications", {"Title": "Sweep", "Message": "OK"})
    hit("POST", "/api/notifications/clear", {"clearAll": True})
    hit("POST", "/api/logs/open-folder", {})
    hit("POST", "/api/logs/client-error", {"message": "test"})
    hit("POST", "/api/client-error", {"message": "test2"})

    hit("POST", "/api/maintenance/schedule", {"enabled": False})
    hit("POST", "/api/maintenance/idle-config", {"enabled": False})
    hit("POST", "/api/maintenance/idle-run-now", {"task_id": "idle_attribute_and_subset_audit", "sync": True})
    hit("POST", "/api/internal/invalidate-reference-cache", {"skip_bump": True})
    hit("POST", "/api/maintenance/release-dates/start", {"scope": "tracked"})
    hit("POST", "/api/maintenance/release-dates/stop", {})
    hit("POST", "/api/maintenance/reconcile-downloads", {"dry_run": True})
    hit("POST", "/api/maintenance/repair-inventory-names", {"skus": []})
    hit("POST", "/api/maintenance/normalize-inventory-sets", {"dry_run": True})
    hit("POST", "/api/maintenance/migrate-raw-originals", {"dry_run": True})
    hit("POST", "/api/maintenance/run-now", {"task_id": "unknown_task"})
    hit("POST", "/api/maintenance/task/cancel", {"task_id": "missing_task"})

    hit("POST", "/api/system/maintenance", {})
    hit("POST", "/api/system/restart", {"force": True})
    st_hr, b_hr = hit("POST", "/api/system/hard-refresh", {"path": "/"})
    assert st_hr == 200 and b_hr.get("success") is True and b_hr.get("mode") in ("pywebview", "client_reload")
    hit("POST", "/api/sandbox/toggle", {"enabled": False, "confirm": True})
    st_sw, b_sw = hit("POST", "/api/sandbox/switch-dev", {"target": "invalid"})
    assert st_sw == 400 and b_sw.get("ok") is False
    hit("POST", "/api/health/fix/stale_temp", {})
    st_sf, b_sf = hit("POST", "/api/health/fix/stale_temp_files", {})
    assert st_sf == 200 and b_sf.get("ok") is True
    hit("POST", "/api/market/active-supply/refresh", {"skus": ["1000001"], "limit": 1})
    hit("POST", "/api/devtools/refresh-pack-odds", {"fetch_online": False})
    hit("POST", "/api/values-comps/direct-edit", {"sku": "1000001", "market_value": 5.0, "rec_sale_price": 7.0})
    hit("POST", "/api/checklist/resolve-attributes", {"set": "2026 Topps Baseball", "card_number": "1", "subset": "Base"})
    hit("POST", "/api/inventory/audit-attributes", {"dry_run": True, "apply_fixes": False, "async_mode": False})
    hit("POST", "/api/inventory/audit-attributes/dismiss-skus", {"skus": ["1000001"], "mark_confirmed": False})
    hit("POST", "/api/checklists/cleanup-redundant-subsets", {"dry_run": True, "async_mode": False})
    hit("POST", "/api/devtools/sync-logs-now", {})
    hit("POST", "/api/dev/sync-logs", {})
    hit("POST", "/api/backup/sync-logs", {})
    sample_pdf_b64 = base64.b64encode(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n").decode("ascii")
    st_po, b_po = hit(
        "POST",
        "/api/pack-odds/upload",
        {
            "filename": "2026_Topps_Odds.pdf",
            "set_name": "2026 Topps Baseball",
            "source_type": "auto",
            "content_base64": sample_pdf_b64,
        },
    )
    assert st_po == 200 and b_po.get("success") is True
    hit("POST", "/api/compute/settings", {"compute_mode": "auto"})
    hit("POST", "/api/compute/benchmark", {})

    for dt_act in (
        "ast_audit",
        "clear_cache",
        "cleanup_drivers",
        "check_cardsight",
        "reset_rate_learner",
        "prototype_bank_stats",
        "refresh_template_cache",
        "neural_index_stats",
    ):
        st_dt, b_dt = hit("POST", "/api/devtools/action", {"action": dt_act})
        assert st_dt == 200 and b_dt["success"] is True, f"DevTool {dt_act} failed: {b_dt}"

    # Undo & Memory POST routes (safe preview/dry-run/no-op modes; mock shutdown exit_process)
    hit("POST", "/api/inventory/undo-commit/preview", {"batch_name": "MissingBatch"})
    hit("POST", "/api/inventory/undo-commit", {"batch_name": "MissingBatch"})
    hit("POST", "/api/dev/orphan-collection-images/clean", {"action": "quarantine", "files": []})
    hit("POST", "/api/dev/inventory-audit/repair", {"actions": []})
    hit("POST", "/api/dev/checklist-cleanup/rules", {"auto_clean_on_rebuild": False})
    hit("POST", "/api/dev/checklist-cleanup/apply", {"categories": []})
    hit("POST", "/api/dev/checklist-cleanup/restore", {"backup_name": "missing.csv"})
    hit("POST", "/api/dev/purge-memory", {"mode": "all"})
    hit("POST", "/api/inventory/edit-sku/preview", {"old_sku": "1000001", "new_sku": "1009998"})
    hit("POST", "/api/inventory/edit-sku", {"old_sku": "MISSING_OLD", "new_sku": "1009998"})
    hit("POST", "/api/system/shutdown", {"exit_process": False})
    hit("POST", "/api/shutdown", {"dry_run": True})

    # --- 3. Exercise 100% of PUT & DELETE routes ---
    hit("PUT", "/api/scope-filters/presets", {"name": "PutPreset", "scope_filters": [{"set": "2026 Topps Baseball"}]})
    hit("PUT", "/api/valuation/policy", {"preview_only": True, "policy": {"marketplace_floors": {"ebay": 1.29}}})

    hit("DELETE", "/api/scope-filters/presets/PutPreset")
    hit("DELETE", "/api/scope-filters/presets/delete?name=PutPreset")
    hit("DELETE", "/api/scope-filters/presets?name=PutPreset")
    hit("DELETE", "/api/security/secrets/CARDHEDGE_API_KEY")
    hit("DELETE", f"/api/security/mobile-devices/{pair_d['device_id']}")
    hit("DELETE", "/api/security/mobile-session")
    if comc_fid:
        hit("DELETE", f"/api/valuation/comc-feeds/{comc_fid}")
    else:
        hit("DELETE", "/api/valuation/comc-feeds?feed_id=missing_comc")

    assert not unexpected_500s, f"Encountered unexpected HTTP 500s: {unexpected_500s}"

    # Verify 100% programmatic route pattern coverage across GET, POST, PUT, DELETE
    def _pattern_covered(verb: str, pattern: str) -> bool:
        calls = exercised[verb]
        if pattern in calls:
            return True
        if pattern.endswith("/"):
            return any(c.startswith(pattern) for c in calls)
        return any(c == pattern or c.startswith(pattern + "/") for c in calls)

    missing_by_verb: dict[str, list[str]] = {}
    for verb, pats in extracted.items():
        uncovered = sorted(p for p in pats if not _pattern_covered(verb, p))
        if uncovered:
            missing_by_verb[verb] = uncovered

    assert not missing_by_verb, f"Uncovered server routes remain: {missing_by_verb}"


def test_phase_b_webview_detection_and_hard_refresh(isolated_bughunt_server, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Verifies Wave 2 Phase B native WebView detection and in-place hard-refresh:
      1. `_detect_frontend_process()` detects `webview_active=True` in server_context,
         `_ACTIVE_WEBVIEW_WINDOW` on `sys.modules['__main__']`, and recursive `msedgewebview2.exe`.
      2. `POST /api/system/hard-refresh` reloads `_ACTIVE_WEBVIEW_WINDOW.load_url(...)` in-place
         when active, and returns `mode='client_reload'` without calling `webbrowser.open` when unset.
    """
    import sys
    import types
    import Core.memory_manager as mm

    # 1a. server_context webview_active=True
    det_ctx = mm._detect_frontend_process(os.getpid(), server_context={"webview_active": True})
    assert det_ctx["detected"] is True and det_ctx["mode"] == "pywebview_inproc"

    # 1b. __main__._ACTIVE_WEBVIEW_WINDOW fallback
    fake_main = types.SimpleNamespace(_ACTIVE_WEBVIEW_WINDOW=object())
    monkeypatch.setitem(sys.modules, "__main__", fake_main)
    det_main = mm._detect_frontend_process(os.getpid(), server_context={})
    assert det_main["detected"] is True and det_main["mode"] == "pywebview_inproc"
    monkeypatch.delitem(sys.modules, "__main__", raising=False)

    # 1c. Recursive msedgewebview2.exe child detection
    class _FakeChild:
        def __init__(self, pid: int, name: str) -> None:
            self.pid = pid
            self._name = name

        def name(self) -> str:
            return self._name

    class _FakeProc:
        def children(self, recursive: bool = False):
            assert recursive is True
            return [_FakeChild(99911, "msedgewebview2.exe"), _FakeChild(99912, "msedgewebview2.exe")]

    monkeypatch.setattr(mm._psutil, "Process", lambda _pid: _FakeProc())
    monkeypatch.setattr(mm, "_is_pid_alive", lambda _pid: True)
    monkeypatch.setattr(mm, "_get_process_memory_mb", lambda pid: (40.0, 25.0) if pid == 99911 else (60.0, 35.0))
    det_wv = mm._detect_frontend_process(os.getpid(), server_context={})
    assert det_wv["detected"] is True
    assert det_wv["mode"] == "pywebview"
    assert det_wv["rss_mb"] == 100.0
    assert det_wv["private_mb"] == 60.0

    # 2. POST /api/system/hard-refresh never calls webbrowser.open
    browser_calls: list[Any] = []
    monkeypatch.setattr(webbrowser, "open", lambda *a, **kw: browser_calls.append((a, kw)) or True)
    base_url = f"http://127.0.0.1:{isolated_bughunt_server['port']}"

    def _post_hr():
        req = urllib.request.Request(
            f"{base_url}/api/system/hard-refresh",
            data=json.dumps({"path": "/"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    # 2a. Without active webview window -> client_reload
    monkeypatch.setattr(hub, "_ACTIVE_WEBVIEW_WINDOW", None)
    st1, body1 = _post_hr()
    assert st1 == 200 and body1["mode"] == "client_reload" and body1["reloaded"] is False
    assert browser_calls == []

    # 2b. With active webview window -> win.load_url(...)
    loaded_urls: list[str] = []
    evt = threading.Event()

    class _FakeWin:
        def load_url(self, u: str) -> None:
            loaded_urls.append(u)
            evt.set()

    monkeypatch.setattr(hub, "_ACTIVE_WEBVIEW_WINDOW", _FakeWin())
    st2, body2 = _post_hr()
    assert st2 == 200 and body2["mode"] == "pywebview" and body2["reloaded"] is True
    assert evt.wait(timeout=2.0)
    assert len(loaded_urls) == 1 and "_hard_refresh=" in loaded_urls[0]
    assert browser_calls == []
