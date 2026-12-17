from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import webbrowser
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent

import pandas as pd
import pytest

import cli
import Core.app_version as app_version
import Core.config as core_config
import Core.database as core_database
import Core.health_checks as health_checks
import Core.label_engine as label_engine
import Core.pack_odds_engine as pack_odds_engine
import Core.sales_engine as sales_engine
import Core.scraper_engine as scraper_engine
import Core.secret_vault as secret_vault
import Core.valuation_engine as valuation_engine
import Core.valuation_store as valuation_store
import launch_tabulas_hub as hub


class _MockHttpResp:
    def __init__(self, status_code: int = 200, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self.ok = 200 <= status_code < 400
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")
        self.content = self.text.encode("utf-8")
        self.headers = {"Content-Type": "application/json"}

    def json(self) -> Any:
        if self._payload is not None:
            return self._payload
        return json.loads(self.text or "{}")


def _seed_isolated_ui_smoke_dataset(base_dir: Path, set_lib: Path) -> dict[str, Path]:
    inv_dir = base_dir / "Data" / "Inventory_Management"
    chk_dir = base_dir / "Data" / "Checklists_and_Resources"
    set_chk_dir = chk_dir / "Set_Checklists"
    bk_dir = base_dir / "Data" / "Bookkeeping"
    sales_dir = base_dir / "Data" / "Sales_Hub"
    col_dir = base_dir / "Data" / "Collection"
    settings_dir = base_dir / "Data" / "Settings"
    cache_sys = base_dir / "Cache" / "System"
    cache_chk = base_dir / "Cache" / "Checklists"
    cache_sales = base_dir / "Cache" / "Sales_and_Market"
    logs_dir = base_dir / "Logs" / "Logs"
    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"
    batch_dir = batches_dir / "Smoke_Batch_001"
    incoming_dir = set_lib / "Unprocessed_Cards" / "Incoming_Scans"
    raw_dir = set_lib / "Unprocessed_Cards" / "Raw_Scans"
    splitter_dir = set_lib / "Unprocessed_Cards" / "Splitter_Staging"
    reviewed_dir = set_lib / "_My_Collection"
    ref_dir = set_lib / "Reference_Library"

    for d in (
        inv_dir,
        chk_dir,
        set_chk_dir,
        bk_dir,
        sales_dir,
        col_dir,
        settings_dir,
        cache_sys,
        cache_chk,
        cache_sales,
        logs_dir,
        batch_dir,
        incoming_dir,
        raw_dir,
        splitter_dir,
        reviewed_dir,
        ref_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    inv_file = inv_dir / "Inventory.csv"
    pd.DataFrame(
        [
            {
                "SKU": "100001",
                "Set": "2026 Topps Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "1",
                "Player": "Aaron Judge",
                "Team": "New York Yankees",
                "Attributes": "",
                "Print_Run": "",
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
                "Market_Value": "2.50",
            }
        ]
    ).to_csv(inv_file, index=False, encoding="utf-8-sig")

    chk_file = chk_dir / "Master_Checklist.csv"
    pd.DataFrame(
        [
            {
                "Set": "2026 Topps Baseball",
                "Year": "2026",
                "Sport": "Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": "1",
                "Player": "Aaron Judge",
                "Team": "New York Yankees",
                "Attributes": "",
                "Print_Run": "",
                "CID": "1001",
                "SID": "400001",
            }
        ]
    ).to_csv(chk_file, index=False, encoding="utf-8-sig")

    dir_file = chk_dir / "TCDB_Set_Directory.csv"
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

    exp_file = bk_dir / "Expenses.csv"
    pd.DataFrame(columns=["ID", "Date", "Category", "Vendor", "Description", "Set Scope", "Cost"]).to_csv(
        exp_file, index=False, encoding="utf-8-sig"
    )

    sold_file = sales_dir / "Sold_Cards.csv"
    pd.DataFrame(columns=core_config.SOLD_CARDS_CSV_COLUMNS).to_csv(
        sold_file, index=False, encoding="utf-8-sig"
    )

    (cache_chk / "tracked_sets.json").write_text("[]", encoding="utf-8")
    (cache_chk / "tcdb_set_cart.json").write_text("[]", encoding="utf-8")

    man_cols = list(core_config.BATCH_MANIFEST_COLUMNS) + ["Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq"]
    from PIL import Image

    batch_rows = []
    batch_meta = {}
    sample_players = [
        ("1", "Aaron Judge", "New York Yankees"),
        ("2", "Shohei Ohtani", "Los Angeles Dodgers"),
        ("3", "Mookie Betts", "Los Angeles Dodgers"),
        ("4", "Juan Soto", "New York Mets"),
        ("5", "Bobby Witt Jr.", "Kansas City Royals"),
        ("6", "Gunnar Henderson", "Baltimore Orioles"),
        ("7", "Elly De La Cruz", "Cincinnati Reds"),
        ("8", "Paul Skenes", "Pittsburgh Pirates"),
    ]
    base_front = batch_dir / "2000001_F.png"
    base_back = batch_dir / "2000001_B.png"
    Image.new("RGB", (200, 280), (40, 120, 200)).save(base_front, format="PNG")
    Image.new("RGB", (200, 280), (60, 130, 190)).save(base_back, format="PNG")

    for idx, (cnum, player, team) in enumerate(sample_players, start=1):
        sku = f"200000{idx}"
        f_name = f"{sku}_F.png"
        b_name = f"{sku}_B.png"
        if idx > 1:
            shutil.copy2(base_front, batch_dir / f_name)
            shutil.copy2(base_back, batch_dir / b_name)
        b_row = {c: "" for c in man_cols}
        b_row.update(
            {
                "Scan_Order": str(idx),
                "SKU": sku,
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
                "Needs_Review": "False",
                "Set": "2026 Topps Baseball",
                "Subset_Parallel": "Base",
                "Card_Number": cnum,
                "Player": player,
                "Team": team,
                "Front_File": f_name,
                "Back_File": b_name,
                "Stack_ID": f"STK_SMOKE_{idx}",
                "Stack_Role": "leader",
                "Stack_Count": "1",
                "Stack_Seq": "1",
            }
        )
        batch_rows.append(b_row)
        batch_meta[sku] = {"sku": sku, "batch_name": "Smoke_Batch_001", "queue_order": idx}

    pd.DataFrame(batch_rows).to_csv(batch_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")
    (batch_dir / "batch_items_metadata.json").write_text(
        json.dumps(batch_meta),
        encoding="utf-8",
    )

    return {
        "inv_file": inv_file,
        "chk_file": chk_file,
        "dir_file": dir_file,
        "exp_file": exp_file,
        "sold_file": sold_file,
    }


@pytest.fixture()
def isolated_ui_boot_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base_dir = tmp_path / "Base"
    set_lib = tmp_path / "SetLib"
    arc_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "Vault"
    sandbox_dir = tmp_path / "SandboxData"
    vendor_dest = base_dir / "Cache" / "System" / "vendor_js"
    for d in (
        base_dir,
        set_lib,
        arc_dir,
        vault_dir,
        sandbox_dir,
        vendor_dest,
        base_dir / "Downloads",
        base_dir / "Cache" / "Checklists" / "Checkpoints",
        arc_dir / "Raw_Scans",
        arc_dir / "Committed_Batches",
    ):
        d.mkdir(parents=True, exist_ok=True)

    # Copy local cached React/ReactDOM/Babel vendor scripts BEFORE monkeypatching path constants
    for vname in ("react.production.min.js", "react-dom.production.min.js", "babel.min.js"):
        vp = hub._find_cached_vendor_script(vname)
        if vp is None or not vp.is_file():
            pytest.skip(f"Cached vendor script {vname} not present locally")
        shutil.copy2(vp, vendor_dest / vname)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")
    monkeypatch.setenv("TABULAS_DISABLE_HEALTH_NET_PROBES", "1")

    seeded = _seed_isolated_ui_smoke_dataset(base_dir, set_lib)
    secret_vault.clear_all_mobile_sessions()
    pack_odds_engine.clear_pack_odds_cache()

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

    import requests

    def _mock_http_dispatch(*_args: Any, **_kwargs: Any) -> _MockHttpResp:
        return _MockHttpResp(200, {"ok": True})

    monkeypatch.setattr(requests, "get", _mock_http_dispatch)
    monkeypatch.setattr(requests, "post", _mock_http_dispatch)
    monkeypatch.setattr(requests.Session, "request", _mock_http_dispatch)
    monkeypatch.setattr(webbrowser, "open", lambda *_a, **_kw: True)
    monkeypatch.setattr(os, "_exit", lambda _code=0: None)
    monkeypatch.setattr(
        cli,
        "start_or_queue_background_job",
        lambda **kw: {
            "queued": False,
            "started": True,
            "lane": kw.get("lane") or "slot_1",
            "job_id": "mock_ui_boot_smoke",
            "job_type": kw.get("job_type", "mock"),
        },
    )

    class _DummyPopen:
        pid = 88889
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

    def _clear_caches() -> None:
        with hub._MEM_CACHE_LOCK:
            hub._INV_MEM_CACHE["mtime"] = -1.0
            hub._INV_MEM_CACHE["rows"] = []
            hub._INV_META_MTIME_CACHE["mtime"] = -1.0
            hub._INV_META_MTIME_CACHE["map"] = {}
            hub._DIR_MEM_CACHE["mtime"] = -1.0
            hub._CHK_MASTER_CACHE["mtime"] = -1.0
            hub._CHK_SET_CACHE.clear()
        pack_odds_engine.clear_pack_odds_cache()
        secret_vault.clear_all_mobile_sessions()

    _clear_caches()
    server = hub._QuietThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = int(server.server_address[1])
    assert port != 5000, "UI boot smoke test must never bind live port 5000"
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        yield {"base_url": f"http://127.0.0.1:{port}", "port": port}
    finally:
        server.shutdown()
        server.server_close()
        _clear_caches()


def test_ui_boot_smoke_renders_cleanly_without_errors(isolated_ui_boot_server: dict[str, Any]) -> None:
    """
    Loads `/` from an isolated ephemeral-port Hub server in headless Chromium, compiles App.jsx via
    live @babel/standalone, and asserts zero uncaught page errors, zero React Root Render Errors,
    and clean UI shell mount with the expected version marker (`0.29.0-beta.11`).
    """
    playwright_sync = pytest.importorskip("playwright.sync_api")
    chrome_exe = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    edge_exe = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    browser_exe = chrome_exe if chrome_exe.exists() else (edge_exe if edge_exe.exists() else None)

    base_url = str(isolated_ui_boot_server["base_url"])
    expected_version = str(app_version.DEFAULT_FALLBACK_VERSION).strip()
    assert str(app_version.APP_VERSION).strip() == expected_version

    page_errors: list[str] = []
    console_errors: list[str] = []
    client_error_reports: list[str] = []
    cleanup_preview_requests: list[str] = []

    with playwright_sync.sync_playwright() as p:
        launch_kwargs: dict[str, Any] = {"headless": True}
        if browser_exe is not None:
            launch_kwargs["executable_path"] = str(browser_exe)
        browser = p.chromium.launch(**launch_kwargs)
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            context.add_init_script("try { window.localStorage.setItem('tabulas_dev_mode', 'true'); } catch (_) {}")

            def _route_handler(route) -> None:
                url = route.request.url
                if url.startswith(base_url):
                    if "/api/dev/checklist-cleanup/preview" in url:
                        cleanup_preview_requests.append(url)
                    route.continue_()
                    return
                if "tailwindcss" in url or url.endswith(".js"):
                    route.fulfill(status=200, content_type="application/javascript; charset=utf-8", body="")
                    return
                route.fulfill(status=204, body="")

            context.route("**/*", _route_handler)
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error" and "Failed to load resource" not in msg.text
                else None,
            )
            page.on(
                "request",
                lambda req: client_error_reports.append(req.post_data or req.url)
                if req.method == "POST" and "/api/client-error" in req.url
                else None,
            )

            page.goto(f"{base_url}/", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_function(
                """() => {
                    const root = document.getElementById('root');
                    if (!root) return false;
                    const txt = root.innerText || '';
                    if (txt.includes('React Root Render Error') || document.getElementById('tabulas-fatal-diag')) return true;
                    return txt.includes('Tabulas') && !txt.includes('Compiling UI bundle...');
                }""",
                timeout=30000,
            )
            page.wait_for_timeout(500)

            root_text = page.evaluate("() => (document.getElementById('root')?.innerText || '')")
            assert "React Root Render Error" not in root_text, f"React Root Render Error shown:\n{root_text[:800]}"
            assert not page.evaluate("() => Boolean(document.getElementById('tabulas-fatal-diag'))")
            assert page_errors == [], f"Uncaught page errors: {page_errors}"
            assert console_errors == [], f"Console errors: {console_errors}"
            assert client_error_reports == [], f"Client error reports sent: {client_error_reports}"
            assert "Tabulas" in root_text
            assert expected_version in root_text
            boot_sb = page.evaluate("() => window.__TABULAS_BOOT_SANDBOX_STATUS__")
            assert isinstance(boot_sb, dict) and "data_mode" in boot_sb and "app_mode" in boot_sb
            if boot_sb.get("data_mode") == "sandbox":
                assert page.locator("[data-testid='sandbox-mode-ribbon']").is_visible()

            # Verify Settings -> Text Size & UI Density live updates
            settings_gear = page.locator("[data-testid='top-right-settings-gear']")
            assert settings_gear.count() > 0 and settings_gear.is_visible()
            settings_gear.click()
            page.wait_for_timeout(300)
            assert page.locator("[data-testid='ui-text-size-selector']").is_visible()
            assert page.locator("[data-testid='ui-density-selector']").is_visible()

            page.locator("[data-text-size-option='xs']").click()
            page.wait_for_timeout(120)
            assert page.evaluate("() => document.documentElement.dataset.textSize") == "xs"
            assert page.evaluate("() => getComputedStyle(document.documentElement).fontSize") == "12px"

            page.locator("[data-text-size-option='xl']").click()
            page.wait_for_timeout(120)
            assert page.evaluate("() => document.documentElement.dataset.textSize") == "xl"
            assert page.evaluate("() => getComputedStyle(document.documentElement).fontSize") == "18px"

            page.locator("[data-text-size-option='auto']").click()
            page.wait_for_timeout(100)
            assert page.evaluate("() => document.documentElement.dataset.textSize") == "auto"

            page.locator("[data-density-option='comfortable']").click()
            page.wait_for_timeout(100)
            assert page.evaluate("() => document.documentElement.dataset.uiDensity") == "comfortable"
            assert page.evaluate("() => window.localStorage.getItem('tabulas_ui_density_v1')") == "comfortable"

            page.locator("[data-density-option='compact']").click()
            page.wait_for_timeout(100)
            assert page.evaluate("() => document.documentElement.dataset.uiDensity") == "compact"
            assert page.evaluate("() => window.localStorage.getItem('tabulas_ui_density_v1')") == "compact"

            # Smoke-navigate into Batch Scan Processor (exercises Step1BToolbar + Uncommitted Batch Review),
            # Checklist Builder (exercises Tracked Sets health & handlers),
            # Live Monitor, and Developer Tools (asserting zero auto-scan preview on mount).
            for nav_label in ("Batch Scan Processor", "Checklist Builder", "Live Monitor", "🧪 Dev"):
                btn = page.locator(f"button:has-text('{nav_label}')").first
                if btn.count() > 0 and btn.is_visible():
                    btn.click()
                    page.wait_for_timeout(350)
                    nav_root_text = page.evaluate("() => (document.getElementById('root')?.innerText || '')")
                    assert "React Root Render Error" not in nav_root_text, (
                        f"React Root Render Error after clicking {nav_label}:\n{nav_root_text[:800]}"
                    )
                    if nav_label == "Batch Scan Processor":
                        assert page.locator("[data-testid='batch-compact-summary-bar']").is_visible()
                        toolbar_toggle = page.locator("[data-testid='toggle-batch-toolbar-btn']")
                        assert toolbar_toggle.is_visible()
                        # Expand toolbar to verify Stack Selected Cards button, then collapse back for compact viewport test
                        toolbar_toggle.click()
                        page.wait_for_timeout(150)
                        assert page.locator("[data-testid='stack-selected-cards-btn']").count() > 0
                        toolbar_toggle.click()
                        page.wait_for_timeout(150)

                        def _count_visible_batch_rows() -> int:
                            return int(
                                page.evaluate(
                                    """() => {
                                        const sec = document.querySelector('[data-testid="uncommitted-batches-section"]');
                                        if (!sec) return 0;
                                        const scrollBox = sec.querySelector('.tabulas-table-scroll') || sec;
                                        const boxRect = scrollBox.getBoundingClientRect();
                                        const maxBottom = Math.min(window.innerHeight, boxRect.bottom) + 1;
                                        const minTop = Math.max(0, boxRect.top) - 1;
                                        let count = 0;
                                        sec.querySelectorAll('tbody tr').forEach((tr) => {
                                            const r = tr.getBoundingClientRect();
                                            if (r.height > 0 && r.top >= minTop && r.bottom <= maxBottom) count += 1;
                                        });
                                        return count;
                                    }"""
                                )
                            )

                        for vp_w, vp_h in ((1920, 1080), (1280, 720)):
                            page.set_viewport_size({"width": vp_w, "height": vp_h})
                            page.wait_for_timeout(200)
                            vis_rows = _count_visible_batch_rows()
                            assert vis_rows >= 3, f"Expected >= 3 visible batch rows at {vp_w}x{vp_h}, got {vis_rows}"

                            # Verify docked/pinned nav shifts main content without overlap & floating nav sits ABOVE main/sticky headers
                            rail_box = page.locator("[data-testid='left-nav-rail']").bounding_box()
                            center_box = page.locator(".tabulas-center-col").bounding_box()
                            assert rail_box is not None and center_box is not None
                            assert rail_box["x"] + rail_box["width"] <= center_box["x"] + 1.5, (
                                f"Nav rail overlaps center workspace at {vp_w}x{vp_h}: rail={rail_box}, center={center_box}"
                            )
                            # Hover nav rail to trigger floating overlay (unpinned) or expanded state and check elementFromPoint
                            page.mouse.move(rail_box["x"] + 24, rail_box["y"] + 140)
                            page.wait_for_timeout(280)
                            aside_box = page.locator("[data-testid='left-nav-aside']").bounding_box()
                            assert aside_box is not None and aside_box["width"] >= 200, (
                                f"Expected expanded nav aside >=200px on hover at {vp_w}x{vp_h}, got {aside_box}"
                            )
                            top_hit_ok = page.evaluate(
                                """() => {
                                    const aside = document.querySelector('[data-testid="left-nav-aside"]');
                                    if (!aside) return false;
                                    const r = aside.getBoundingClientRect();
                                    const el = document.elementFromPoint(r.left + Math.min(160, r.width - 16), r.top + 120);
                                    return Boolean(el && aside.contains(el));
                                }"""
                            )
                            assert top_hit_ok, f"Expanded nav aside was obscured by main content/sticky header at {vp_w}x{vp_h}"

                            # Pin nav rail and verify main content shifts right with zero overlap
                            pin_btn = page.locator("[data-testid='left-nav-pin-btn']")
                            if pin_btn.count() > 0 and pin_btn.is_visible():
                                pin_btn.click()
                                page.wait_for_timeout(260)
                                pinned_rail = page.locator("[data-testid='left-nav-rail']").bounding_box()
                                pinned_center = page.locator(".tabulas-center-col").bounding_box()
                                assert pinned_rail is not None and pinned_center is not None
                                assert pinned_rail["width"] >= 200
                                assert pinned_rail["x"] + pinned_rail["width"] <= pinned_center["x"] + 1.5, (
                                    f"Pinned nav overlaps center content at {vp_w}x{vp_h}: rail={pinned_rail}, center={pinned_center}"
                                )
                                # Unpin back to collapsed rail
                                page.locator("[data-testid='left-nav-pin-btn']").click()
                                page.wait_for_timeout(260)
                            page.mouse.move(vp_w - 40, vp_h - 40)
                            page.wait_for_timeout(200)

                        # Verify Layout Density changes computed padding & row height independently of pinned Text Size ('m')
                        page.locator("[data-testid='top-right-settings-gear']").click()
                        page.wait_for_timeout(200)
                        page.locator("[data-text-size-option='m']").click()
                        page.wait_for_timeout(120)
                        page.locator("button:has-text('Batch Scan Processor')").first.click()
                        page.wait_for_timeout(250)

                        def _measure_batch_density_metrics() -> dict[str, Any]:
                            return page.evaluate(
                                """() => {
                                    const rootFs = getComputedStyle(document.documentElement).fontSize;
                                    const td = document.querySelector('[data-testid="uncommitted-batches-section"] tbody td');
                                    const tr = document.querySelector('[data-testid="uncommitted-batches-section"] tbody tr');
                                    const mainEl = document.querySelector('.tabulas-main');
                                    return {
                                        rootFs,
                                        tdPadTop: td ? parseFloat(getComputedStyle(td).paddingTop) : 0,
                                        trHeight: tr ? tr.getBoundingClientRect().height : 0,
                                        mainPadTop: mainEl ? parseFloat(getComputedStyle(mainEl).paddingTop) : 0,
                                    };
                                }"""
                            )

                        assert page.locator("[data-testid='header-density-toggle']").count() == 0

                        def _click_popover_spacing(opt_id: str) -> None:
                            palette_btn = page.locator("[data-testid='nav-appearance-palette-btn']")
                            assert palette_btn.is_visible()
                            palette_btn.click()
                            page.wait_for_timeout(120)
                            pop = page.locator("[data-testid='nav-appearance-popover']")
                            assert pop.is_visible()
                            assert pop.locator("[data-testid='nav-appearance-skins-group']").is_visible()
                            spacing_grp = pop.locator("[data-testid='nav-appearance-spacing-group']")
                            assert spacing_grp.is_visible()
                            assert pop.locator("[data-testid='nav-appearance-text-size-group']").is_visible()
                            spacing_grp.locator(f"[data-appearance-spacing-option='{opt_id}']").click()
                            page.wait_for_timeout(150)
                            page.keyboard.press("Escape")
                            page.wait_for_timeout(80)

                        _click_popover_spacing("compact")
                        m_compact = _measure_batch_density_metrics()

                        _click_popover_spacing("comfortable")
                        m_comf = _measure_batch_density_metrics()

                        assert m_compact["rootFs"] == "15px" and m_comf["rootFs"] == "15px", (
                            f"Pinned Text Size 'm' drifted across density switch: {m_compact} vs {m_comf}"
                        )
                        assert m_comf["tdPadTop"] > m_compact["tdPadTop"], (
                            f"Expected comfortable td paddingTop > compact: {m_comf} vs {m_compact}"
                        )
                        assert m_comf["trHeight"] > m_compact["trHeight"], (
                            f"Expected comfortable row height > compact: {m_comf} vs {m_compact}"
                        )
                        assert m_comf["mainPadTop"] > m_compact["mainPadTop"], (
                            f"Expected comfortable main paddingTop > compact: {m_comf} vs {m_compact}"
                        )

                        # Also verify Settings ui-density-selector switches cleanly while text size stays pinned
                        page.locator("[data-testid='top-right-settings-gear']").click()
                        page.wait_for_timeout(180)
                        page.locator("[data-testid='ui-density-selector'] [data-density-option='compact']").click()
                        page.wait_for_timeout(120)
                        assert page.evaluate("() => document.documentElement.dataset.uiDensity") == "compact"
                        assert page.evaluate("() => getComputedStyle(document.documentElement).fontSize") == "15px"
                        page.locator("[data-testid='ui-density-selector'] [data-density-option='comfortable']").click()
                        page.wait_for_timeout(120)
                        assert page.evaluate("() => document.documentElement.dataset.uiDensity") == "comfortable"
                        assert page.evaluate("() => getComputedStyle(document.documentElement).fontSize") == "15px"

                        # Restore compact + auto text size
                        _click_popover_spacing("compact")
                        page.set_viewport_size({"width": 1440, "height": 900})

                        # Phase D Settings Audit & Snapshot Backup/Restore UI checks
                        page.locator("[data-testid='top-right-settings-gear']").click()
                        page.wait_for_timeout(150)

                        # 1. Updates & Backup: Settings Snapshot card visible, duplicate scheduler absent
                        page.locator("[data-settings-category='updates_backup']").click()
                        page.wait_for_timeout(200)
                        assert page.locator("[data-testid='settings-backup-card']").is_visible()
                        assert page.locator("[data-testid='settings-backup-now-btn']").is_visible()
                        assert page.locator("[data-testid='settings-backup-compare-btn']").is_visible()
                        assert page.locator("[data-testid='settings-backup-export-btn']").is_visible()
                        assert page.locator("[data-testid='settings-backup-import-btn']").is_visible()
                        ub_text = page.locator("#root").inner_text()
                        assert "Local Maintenance Scheduler" not in ub_text
                        page.locator("[data-testid='settings-backup-now-btn']").click()
                        page.wait_for_timeout(250)

                        # 2. Scanner & Vision: zero Win # / Phase A codenames; renamed toggles + tooltips present
                        page.locator("[data-settings-category='scanner_vision']").click()
                        page.wait_for_timeout(200)
                        sv_text = page.locator("#root").inner_text()
                        assert "Win #" not in sv_text
                        assert "Phase A" not in sv_text
                        assert "RapidOCR GPU Acceleration" in sv_text
                        assert "OpenCL 600 DPI Image Filters" in sv_text
                        assert page.locator("[data-testid='toggle-rapidocr-gpu']").is_visible()
                        assert page.locator("[data-testid='toggle-opencl-600dpi']").is_visible()

                        # 3. Integrations: duplicate Storage Architecture absent, Proxy Pool + Digest intact
                        page.locator("[data-settings-category='integrations']").click()
                        page.wait_for_timeout(200)
                        int_text = page.locator("#root").inner_text()
                        assert "Storage Architecture & Utilities" not in int_text
                        assert page.locator("[data-testid='proxy-pool-card']").is_visible()
                        assert page.locator("[data-testid='daily-log-digest-controls']").is_visible()
                    if nav_label == "🧪 Dev":
                        assert "Loaded Caches Summary" in nav_root_text
                        assert "Worker Subprocesses" in nav_root_text
                        assert cleanup_preview_requests == [], (
                            f"DevToolsChecklistCleanupPanel auto-scanned on mount: {cleanup_preview_requests}"
                        )
                    assert page_errors == [], f"Uncaught page errors after {nav_label}: {page_errors}"
                    assert console_errors == [], f"Console errors after {nav_label}: {console_errors}"
                    assert client_error_reports == [], f"Client errors after {nav_label}: {client_error_reports}"
        finally:
            browser.close()
