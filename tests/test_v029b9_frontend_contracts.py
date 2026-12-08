from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import launch_tabulas_hub

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JSX_PATH = REPO_ROOT / "App.jsx"


def test_v029b9_topbar_health_sandbox_and_live_monitor_contracts():
    jsx = APP_JSX_PATH.read_text(encoding="utf-8")

    # Zero top-level ES module import/export syntax
    es_lines = [ln.strip() for ln in re.findall(r"^\s*(?:import|export)\s+.*$", jsx, re.MULTILINE)]
    assert es_lines == []

    # Sandbox ribbon & restart_required notice
    assert "SANDBOX MODE — ISOLATED DATA &amp; MOCKED MARKETPLACE WRITES" in jsx
    assert 'data-testid="sandbox-mode-ribbon"' in jsx
    assert "sandboxStatus?.restart_required" in jsx

    # Top-left health status light + Health Diagnostics Modal (single status light, clean Refresh)
    assert 'data-testid="top-health-status-btn"' in jsx
    assert 'data-testid="health-diagnostics-modal"' in jsx
    assert 'data-testid="health-refresh-btn"' in jsx
    assert "API Disconnected" not in jsx
    assert "Refresh (?force=1)" not in jsx
    assert "System Healthy" in jsx
    assert "useAutoFitColumns" in jsx
    assert 'data-testid="unified-inventory-stacks-table"' in jsx
    assert "${NODE_API_BASE}/health/full" in jsx
    assert "${NODE_API_BASE}/health/full?force=1" in jsx
    assert "${NODE_API_BASE}/health/fix/${encodeURIComponent(checkId)}" in jsx
    for cat in ("apis_vault", "storage_data", "models_indexes", "network_system"):
        assert cat in jsx
    assert "chk.latency_ms" in jsx
    assert "chk.fixable" in jsx

    # Top-center Live Monitor Pill + Verbose Live Log Drawer
    assert 'data-testid="top-live-monitor-pill"' in jsx
    assert 'data-testid="live-log-drawer"' in jsx
    assert "${NODE_API_BASE}/jobs/live" in jsx
    assert "${NODE_API_BASE}/jobs/pause" in jsx
    assert "${NODE_API_BASE}/jobs/resume" in jsx
    assert "job_id: jobObj.job_id" in jsx
    assert "syncLiveJobInState(res.job)" in jsx
    assert "drawerLiveJob?.recent_logs" in jsx

    # Top-right Global Gear Icon
    assert 'data-testid="top-right-settings-gear"' in jsx
    assert "setActivePage('general_settings')" in jsx


def test_v029b9_navigation_settings_and_debug_prune_contracts():
    jsx = APP_JSX_PATH.read_text(encoding="utf-8")

    # NAV_CATEGORIES Settings entry is a single static link (no nested dev_tools/about/notification_history)
    m_nav = re.search(r"const\s+NAV_CATEGORIES\s*=\s*\[(.*?)\];", jsx, re.DOTALL)
    assert m_nav is not None
    nav_src = m_nav.group(1)
    m_settings_cat = re.search(r"\{\s*id:\s*'settings'[\s\S]*?\}\s*,?\s*$", nav_src)
    assert m_settings_cat is not None
    settings_cat_src = m_settings_cat.group(0)
    assert "directPage: 'general_settings'" in settings_cat_src
    assert "'dev_tools'" not in settings_cat_src
    assert "'about'" not in settings_cat_src
    assert "'notification_history'" not in settings_cat_src

    # Two-column Settings categories + pinned Check for Updates
    assert 'data-testid="settings-category-rail"' in jsx
    assert 'data-testid="settings-check-updates-btn"' in jsx
    assert "${NODE_API_BASE}/updater/check-github" in jsx
    assert "${NODE_API_BASE}/updater" in jsx
    for label in (
        "General",
        "Paths & Storage",
        "API Keys & Vault",
        "Pricing Rules",
        "Scanner & Vision",
        "Integrations",
        "Updates & Backup",
    ):
        assert label in jsx

    # Debug menu Sandbox Mode toggle + HTTP 409 requires_confirm handling
    assert 'data-testid="devtools-sandbox-card"' in jsx
    assert 'data-testid="sandbox-toggle-btn"' in jsx
    assert "${NODE_API_BASE}/sandbox/status" in jsx
    assert "${NODE_API_BASE}/sandbox/toggle" in jsx
    assert "res?.requires_confirm" in jsx
    assert "sandboxConfirmPending" in jsx

    # Pruned redundant duplicate buttons & stale Logs\Logs labels
    m_mem = re.search(r"function\s+DevToolsMemoryAndShutdownPanel[\s\S]*?\n\}\n", jsx)
    assert m_mem is not None
    assert "onRunDevAction('clear_cache'" not in m_mem.group(0)
    assert "onRunDevAction('refresh_template_cache'" not in m_mem.group(0)

    m_orp = re.search(r"function\s+DevToolsOrphanAndPrototypeCleanupPanel[\s\S]*?\n\}\n", jsx)
    assert m_orp is not None
    assert "onRunDevAction('prototype_bank_stats'" not in m_orp.group(0)

    assert "Logs\\\\Logs" not in jsx
    assert "Logs/Logs" not in jsx


def test_v029b9_guided_review_potential_matches_split_and_undo_contracts():
    jsx = APP_JSX_PATH.read_text(encoding="utf-8")

    assert "${NODE_API_BASE}/review/guided/potential-matches" in jsx
    assert "${NODE_API_BASE}/review/guided/apply-match" in jsx
    assert "${NODE_API_BASE}/review/guided/split" in jsx
    assert "${NODE_API_BASE}/review/guided/undo" in jsx
    assert "${NODE_API_BASE}/review/guided/undo-stack" in jsx

    assert 'data-testid="potential-matches-modal"' in jsx
    assert 'data-testid="potential-matches-grid"' in jsx
    assert 'data-testid="potential-matches-apply-btn"' in jsx
    assert "grid-cols-1 sm:grid-cols-2" in jsx
    assert 'name="potential_match_rank"' in jsx
    assert 'name="potential_match_scope"' in jsx
    assert "cand.front_image_url" in jsx
    assert "cand.pre_cluster_hint" in jsx
    assert "card?.stack_discrepancy" in jsx
    assert "Split / Bump" in jsx
    assert "Undo (Ctrl+Z)" in jsx
    assert "if (activePage !== 'guided_batch_review') return undefined;" in jsx


def test_v029b9_headless_ui_flows_e2e(tmp_path: Path):
    """
    Renders the full compiled App.jsx in headless Chromium with mocked backend APIs
    (zero port 5000, zero live files) and verifies:
      1. Sandbox ribbon + Top-left Health status light -> Health Diagnostics Modal -> 1-Click Fix
      2. Top-center Live Monitor Pill -> Pause / Resume ({job_id, lane}) -> Verbose Live Log Drawer
      3. Top-right Gear icon -> Two-column Settings -> Check for Updates
      4. Guided Review -> Potential Matches 2x2 modal, radio + Apply to Stack, stack_discrepancy Split/Bump, Undo
    """
    playwright_sync = pytest.importorskip("playwright.sync_api")
    chrome_exe = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    edge_exe = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    browser_exe = chrome_exe if chrome_exe.exists() else (edge_exe if edge_exe.exists() else None)
    if browser_exe is None:
        pytest.skip("Local Chrome/Edge executable not available for headless UI check")

    vendor_scripts = ["react.production.min.js", "react-dom.production.min.js", "babel.min.js"]
    vendor_payloads: dict[str, bytes] = {}
    for vname in vendor_scripts:
        vp = launch_tabulas_hub._find_cached_vendor_script(vname)
        if vp is None or not vp.exists():
            pytest.skip(f"Cached vendor script {vname} not present locally")
        vendor_payloads[vname] = vp.read_bytes()

    html_shell = launch_tabulas_hub._build_tabulas_react_html_v2(APP_JSX_PATH)
    page_errors: list[str] = []
    console_errors: list[str] = []
    recorded_calls: list[tuple[str, dict]] = []

    job_state = {
        "job_id": "slot_1:scan_ingest:1733612345",
        "task_type": "scan_ingest",
        "title": "Scan Ingest — Batch Alpha",
        "lane": "slot_1",
        "stage": "Embedding fronts 12/40",
        "completed": 12,
        "total": 40,
        "percent": 30.0,
        "status": "running",
        "started_at": "2026-12-07T15:00:00",
        "updated_at": "2026-12-07T15:01:00",
        "recent_logs": ["[15:00:01] Starting Batch Alpha", "[15:00:12] Embedded 12/40 fronts"],
    }

    batch_cards = [
        {
            "SKU": "100001",
            "Set": "2026 Topps Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": "#1",
            "Player": "Shohei Ohtani",
            "Team": "Dodgers",
            "Print_Run": "",
            "Needs_Review": "True",
            "OCR_Confidence": "195",
            "OCR_Signals": "T2_Visual",
            "Template_Similarity": "0.84",
            "Stack_ID": "stk_1",
            "Stack_Count": 2,
            "stack_discrepancy": True,
            "stack_discrepancy_score": 0.512,
        },
        {
            "SKU": "100002",
            "Set": "2026 Topps Baseball",
            "Subset_Parallel": "Base",
            "Card_Number": "#1",
            "Player": "Shohei Ohtani",
            "Team": "Dodgers",
            "Print_Run": "",
            "Needs_Review": "True",
            "OCR_Confidence": "194",
            "OCR_Signals": "T2_Visual",
            "Template_Similarity": "0.93",
            "Stack_ID": "stk_1",
            "Stack_Count": 2,
            "stack_discrepancy": False,
        },
    ]

    with playwright_sync.sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=str(browser_exe))
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 900})

            def _mock_handler(route):
                url = route.request.url
                method = route.request.method
                if url in ("http://127.0.0.1:55556/", "http://127.0.0.1:55556/index.html"):
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html_shell)
                    return
                for vname, vbytes in vendor_payloads.items():
                    if f"/api/vendor/{vname}" in url:
                        route.fulfill(status=200, content_type="application/javascript; charset=utf-8", body=vbytes)
                        return
                body_obj = {}
                if method == "POST" and route.request.post_data:
                    try:
                        body_obj = json.loads(route.request.post_data)
                    except Exception:
                        body_obj = {}

                if "/api/sandbox/status" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "ok": True,
                            "app_mode": "sandbox",
                            "sandbox_active": True,
                            "desired_app_mode": "sandbox",
                            "sandbox_root": "C:/Temp/Sandbox_Data",
                            "seeded": True,
                            "prod_job_running": False,
                            "restart_required": False,
                        }),
                    )
                    return
                if "/api/health/full" in url:
                    if "force=1" in url:
                        recorded_calls.append(("health_force_refresh", {}))
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "ok": True,
                            "overall": "yellow",
                            "app_mode": "sandbox",
                            "generated_at": "2026-12-07T15:00:00",
                            "summary": {"green": 3, "yellow": 1, "red": 0, "disabled": 0},
                            "categories": ["apis_vault", "storage_data", "models_indexes", "network_system"],
                            "checks": [
                                {"id": "ebay_oauth", "category": "apis_vault", "name": "eBay OAuth", "status": "green", "latency_ms": 18, "message": "Token ready", "fixable": False},
                                {"id": "inventory_csv", "category": "storage_data", "name": "Inventory CSV", "status": "green", "latency_ms": 4, "message": "OK", "fixable": False},
                                {"id": "model_dinov2", "category": "models_indexes", "name": "DINOv2 ONNX", "status": "green", "latency_ms": 9, "message": "Ready", "fixable": False},
                                {"id": "stale_temp_files", "category": "network_system", "name": "Stale Temp Files", "status": "yellow", "latency_ms": 7, "message": "3 stale files", "fixable": True, "fix_label": "Clean Temp"},
                            ],
                        }),
                    )
                    return
                if "/api/health/fix/stale_temp_files" in url:
                    recorded_calls.append(("health_fix", body_obj))
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "ok": True,
                            "check_id": "stale_temp_files",
                            "message": "Removed 3 stale files",
                            "check": {"id": "stale_temp_files", "category": "network_system", "name": "Stale Temp Files", "status": "green", "latency_ms": 2, "message": "Clean (0 stale)", "fixable": True, "fix_label": "Clean Temp"},
                        }),
                    )
                    return
                if "/api/jobs/live" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"ok": True, "revision": 1, "active_job_id": job_state["job_id"], "jobs": [job_state]}),
                    )
                    return
                if "/api/jobs/pause" in url:
                    recorded_calls.append(("jobs_pause", body_obj))
                    job_state["status"] = "paused"
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "success": True, "job": job_state, "lanes": {"lanes": {}}}))
                    return
                if "/api/jobs/resume" in url:
                    recorded_calls.append(("jobs_resume", body_obj))
                    job_state["status"] = "running"
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "success": True, "job": job_state, "lanes": {"lanes": {}}}))
                    return
                if "/api/updater/check-github" in url:
                    recorded_calls.append(("updater_check", body_obj))
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"ok": True, "success": True, "current_version": "0.29.0-beta.8", "latest_version": "0.29.0-beta.9", "update_available": True, "channel": "beta", "releases": []}),
                    )
                    return
                if "/api/updater" in url:
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "success": True, "current_version": "0.29.0-beta.8", "latest_version": "0.29.0-beta.8", "update_available": False, "releases": []}))
                    return
                if "/api/batches" in url:
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps([{"batchName": "Batch_Alpha", "cardCount": 2, "needsReviewCount": 2, "cards": batch_cards}]),
                    )
                    return
                if "/api/review/guided/potential-matches" in url:
                    recorded_calls.append(("potential_matches", {}))
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "ok": True,
                            "batch": "Batch_Alpha",
                            "sku": "100001",
                            "stack_id": "stk_1",
                            "stack_size": 2,
                            "pre_cluster_id": "pc_1",
                            "active": {"rank": 1, "set_name": "2026 Topps Baseball", "subset_parallel": "Base", "card_number": "1", "player": "Shohei Ohtani", "confidence_score": 0.91},
                            "candidates": [
                                {"rank": 2, "front_image_url": None, "set_name": "2026 Topps Baseball", "subset_parallel": "Gold", "card_number": "1", "player": "Shohei Ohtani", "confidence_score": 0.88, "pre_cluster_hint": True},
                                {"rank": 3, "front_image_url": None, "set_name": "2026 Topps Baseball", "subset_parallel": "Rainbow Foil", "card_number": "1", "player": "Shohei Ohtani", "confidence_score": 0.83},
                                {"rank": 4, "front_image_url": None, "set_name": "2026 Topps Baseball", "subset_parallel": "Royal Blue", "card_number": "1", "player": "Shohei Ohtani", "confidence_score": 0.79},
                                {"rank": 5, "front_image_url": None, "set_name": "2026 Topps Baseball", "subset_parallel": "Silver Crackle", "card_number": "1", "player": "Shohei Ohtani", "confidence_score": 0.74},
                            ],
                        }),
                    )
                    return
                if "/api/review/guided/apply-match" in url:
                    recorded_calls.append(("apply_match", body_obj))
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "batch": "Batch_Alpha", "sku": "100001", "scope": body_obj.get("scope"), "undo_token": "u1", "applied": {"subset_parallel": "Gold", "card_number": "1", "player": "Shohei Ohtani"}, "bumped": [], "discrepancies": []}))
                    return
                if "/api/review/guided/split" in url:
                    recorded_calls.append(("guided_split", body_obj))
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "undo_token": "u2", "bumped": [{"sku": "100001"}]}))
                    return
                if "/api/review/guided/undo-stack" in url:
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "depth": 1, "entries": [{"undo_token": "u1", "action": "apply_match", "batch": "Batch_Alpha", "skus": ["100001"]}]}))
                    return
                if "/api/review/guided/undo" in url:
                    recorded_calls.append(("guided_undo", body_obj))
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "undone": {"undo_token": "u1", "action": "apply_match", "batch": "Batch_Alpha", "skus": ["100001"]}, "remaining": 0}))
                    return
                if "/api/status" in url:
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "app_mode": "sandbox", "sandbox_active": True, "modules": []}))
                    return
                if any(ep in url for ep in ("/api/inventory", "/api/directory", "/api/schedules", "/api/config/")):
                    route.fulfill(status=200, content_type="application/json", body="[]")
                    return
                if "/api/" in url:
                    route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "success": True, "lanes": {}, "rows": [], "lots": []}))
                    return
                route.fulfill(status=204, body="")

            context.route("**/*", _mock_handler)
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" and "Failed to load resource" not in msg.text else None)

            page.goto("http://127.0.0.1:55556/", wait_until="domcontentloaded", timeout=30000)
            page.locator('[data-testid="sandbox-mode-ribbon"]').wait_for(state="visible", timeout=20000)
            assert "SANDBOX MODE" in page.locator('[data-testid="sandbox-mode-ribbon"]').inner_text()

            # 1. Health status light -> Diagnostics modal -> Refresh (?force=1) -> 1-Click Fix
            status_btn = page.locator('[data-testid="top-health-status-btn"]')
            assert "1 Warning" in status_btn.inner_text()
            assert "API Disconnected" not in page.locator("header").first.inner_text()
            status_btn.click()
            modal_h = page.locator('[data-testid="health-diagnostics-modal"]')
            modal_h.wait_for(state="visible", timeout=5000)
            refresh_btn = modal_h.locator('[data-testid="health-refresh-btn"]')
            assert "Refresh" in refresh_btn.inner_text() and "(?force=1)" not in refresh_btn.inner_text()
            refresh_btn.click()
            page.wait_for_timeout(200)
            assert any(k == "health_force_refresh" for k, _ in recorded_calls)
            assert "APIs & Private Vault" in modal_h.inner_text()
            modal_h.locator("button:has-text('Clean Temp')").click()
            page.wait_for_timeout(300)
            assert any(k == "health_fix" for k, _ in recorded_calls)
            assert "Clean (0 stale)" in modal_h.inner_text()
            modal_h.locator("button:has-text('✖')").click()

            # 2. Top-center Live Monitor Pill -> Pause -> Resume -> Logs drawer
            pill = page.locator('[data-testid="top-live-monitor-pill"]')
            pill.wait_for(state="visible", timeout=5000)
            assert "12/40" in pill.inner_text()
            pill.locator("button:has-text('Pause')").click()
            pill.locator("button:has-text('Resume')").wait_for(state="visible", timeout=5000)
            pill.locator("button:has-text('Resume')").click()
            pill.locator("button:has-text('Pause')").wait_for(state="visible", timeout=5000)
            assert ("jobs_pause", {"job_id": "slot_1:scan_ingest:1733612345", "lane": "slot_1"}) in recorded_calls
            assert ("jobs_resume", {"job_id": "slot_1:scan_ingest:1733612345", "lane": "slot_1"}) in recorded_calls
            pill.locator("button:has-text('Logs')").click()
            drawer = page.locator('[data-testid="live-log-drawer"]')
            drawer.wait_for(state="visible", timeout=5000)
            assert "Embedded 12/40 fronts" in drawer.inner_text()

            # 3. Top-right Gear icon -> Two-column Settings -> Check for Updates
            page.locator('[data-testid="top-right-settings-gear"]').click()
            rail = page.locator('[data-testid="settings-category-rail"]')
            rail.wait_for(state="visible", timeout=5000)
            for cat_lbl in ("General", "Paths & Storage", "API Keys & Vault", "Pricing Rules", "Scanner & Vision", "Integrations", "Updates & Backup"):
                assert cat_lbl in rail.inner_text()
            page.locator('[data-testid="settings-check-updates-btn"]').click()
            page.wait_for_timeout(300)
            assert any(k == "updater_check" for k, _ in recorded_calls)

            # 4. Guided Review -> Potential Matches 2x2 modal, Split/Bump, Undo
            page.locator("aside").first.hover()
            page.locator("button:has-text('Inventory Management')").click()
            page.locator("button:has-text('Batch Scan Processor')").click()
            page.locator("button:has-text('Guided Review')").first.wait_for(state="visible", timeout=5000)
            page.locator("button:has-text('Guided Review')").first.click()
            page.locator("button:has-text('Potential Matches')").first.wait_for(state="visible", timeout=5000)
            page.locator("button:has-text('Potential Matches')").first.click()
            pm_modal = page.locator('[data-testid="potential-matches-modal"]')
            pm_modal.wait_for(state="visible", timeout=5000)
            page.locator('[data-testid="potential-matches-grid"]').wait_for(state="visible", timeout=5000)
            assert "Pre-Cluster Match" in pm_modal.inner_text()
            pm_modal.locator("input[name='potential_match_rank'][value='3']").check()
            pm_modal.locator("input[name='potential_match_scope'][value='stack']").check()
            pm_modal.locator('[data-testid="potential-matches-apply-btn"]').click()
            page.wait_for_timeout(300)
            assert ("apply_match", {"batch": "Batch_Alpha", "sku": "100001", "rank": 3, "scope": "stack"}) in recorded_calls

            page.locator("button:has-text('Split / Bump')").first.click()
            page.wait_for_timeout(300)
            assert ("guided_split", {"batch": "Batch_Alpha", "sku": "100001"}) in recorded_calls

            page.locator("button:has-text('Undo (Ctrl+Z)')").click()
            page.wait_for_timeout(300)
            assert ("guided_undo", {"batch": "Batch_Alpha"}) in recorded_calls

            assert page_errors == [], f"Uncaught page errors: {page_errors}"
            assert console_errors == [], f"Console errors: {console_errors}"
        finally:
            browser.close()
