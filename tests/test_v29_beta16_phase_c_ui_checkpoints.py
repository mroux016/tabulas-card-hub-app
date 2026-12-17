from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

import cli
import Core.job_checkpoints as job_checkpoints
from tests.test_ui_boot_smoke import isolated_ui_boot_server  # noqa: F401


def _http_json(url: str, *, method: str = "GET", payload: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json"} if payload is not None else {}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        parsed = {}
        try:
            parsed = json.loads(raw) if raw else {}
        except Exception:
            parsed = {"raw": raw}
        return int(exc.code), resp_headers, parsed


def test_resume_endpoint_dismisses_matching_checkpoint(isolated_ui_boot_server: dict[str, Any]) -> None:  # noqa: F811
    base_url = str(isolated_ui_boot_server["base_url"])
    cp_id = "tcdb_scrape_slot_1_cf_test_001"
    job_checkpoints.save_job_checkpoint(
        cp_id,
        lane="slot_1",
        job_type="tcdb_scrape",
        label="TCDB Set Scraper",
        payload={"set_name": "2026 Topps"},
        progress={"done": 12, "total": 100, "current_item": "Card #12"},
        completed_keys=["1", "2"],
        reason="cloudflare_paused",
    )
    cli.write_job_state(
        status="PAUSED",
        job_type="tcdb_scrape",
        title="TCDB Set Scraper",
        current_item="CF Paused",
        lane="slot_1",
    )

    st_before, _, cp_list_before = _http_json(f"{base_url}/api/jobs/checkpoints")
    assert st_before == 200
    assert any(c.get("checkpoint_id") == cp_id for c in (cp_list_before.get("checkpoints") or []))

    st_res, _, res_body = _http_json(
        f"{base_url}/api/jobs/resume",
        method="POST",
        payload={"lane": "slot_1"},
    )
    assert st_res == 200
    assert res_body.get("ok") is True
    assert cp_id in (res_body.get("dismissed_checkpoint_ids") or [])
    assert all(c.get("checkpoint_id") != cp_id for c in (res_body.get("checkpoints") or []))
    assert all(
        c.get("checkpoint_id") != cp_id
        for c in ((res_body.get("lanes") or {}).get("resumable_checkpoints") or [])
    )

    on_disk = job_checkpoints.load_job_checkpoint(cp_id)
    assert on_disk is not None and on_disk.get("status") == "resumed"

    st_after, _, cp_list_after = _http_json(f"{base_url}/api/jobs/checkpoints")
    assert st_after == 200
    assert all(c.get("checkpoint_id") != cp_id for c in (cp_list_after.get("checkpoints") or []))

    st_lanes, _, lanes_after = _http_json(f"{base_url}/api/lanes")
    assert st_lanes == 200
    assert all(c.get("checkpoint_id") != cp_id for c in (lanes_after.get("resumable_checkpoints") or []))


def test_active_running_and_resuming_lanes_suppress_checkpoints_and_invalidate_etag(
    isolated_ui_boot_server: dict[str, Any],  # noqa: F811
) -> None:
    base_url = str(isolated_ui_boot_server["base_url"])
    cp_run = "cp_slot_1_running_001"
    cp_res = "cp_slot_2_resuming_002"
    cp_paused = "cp_slot_3_paused_003"

    for cid, lane_k, reason_v in (
        (cp_run, "slot_1", "cloudflare_paused"),
        (cp_res, "slot_2", "paused"),
        (cp_paused, "slot_3", "paused"),
    ):
        job_checkpoints.save_job_checkpoint(
            cid,
            lane=lane_k,
            job_type="tcdb_scrape",
            label=f"Job {lane_k}",
            progress={"done": 5, "total": 50},
            reason=reason_v,
        )

    cli.write_job_state(
        status="RUNNING",
        job_type="tcdb_scrape",
        title="Running Job",
        current_item="Card #6",
        lane="slot_1",
        pid=os.getpid(),
    )
    cli.write_job_state(
        status="RESUMING",
        job_type="tcdb_scrape",
        title="Resuming Job",
        current_item="Resuming...",
        lane="slot_2",
        pid=os.getpid(),
    )
    cli.write_job_state(
        status="PAUSED",
        job_type="tcdb_scrape",
        title="Paused Job",
        current_item="Paused",
        lane="slot_3",
        pid=os.getpid(),
    )

    import time
    import launch_tabulas_hub as hub

    st_cp, hdr_cp, body_cp = _http_json(f"{base_url}/api/jobs/checkpoints")
    assert st_cp == 200
    ids_cp = {c.get("checkpoint_id") for c in (body_cp.get("checkpoints") or [])}
    assert cp_run not in ids_cp
    assert cp_res not in ids_cp
    assert cp_paused in ids_cp

    live_snap = hub._get_live_lanes_and_logs()
    ids_live = {c.get("checkpoint_id") for c in (live_snap.get("resumable_checkpoints") or [])}
    assert cp_run not in ids_live
    assert cp_res not in ids_live
    assert cp_paused in ids_live

    hub._LANES_REFRESH_WAKE.set()
    ids_ln: set[str] = set()
    for _ in range(30):
        st_ln, _, body_ln = _http_json(f"{base_url}/api/lanes")
        assert st_ln == 200
        ids_ln = {c.get("checkpoint_id") for c in (body_ln.get("resumable_checkpoints") or [])}
        if cp_paused in ids_ln and cp_run not in ids_ln and cp_res not in ids_ln:
            break
        time.sleep(0.1)
    assert cp_run not in ids_ln
    assert cp_res not in ids_ln
    assert cp_paused in ids_ln

    etag_before = hdr_cp.get("etag", "")
    assert etag_before

    # Transition slot_3 from PAUSED -> RUNNING; ETag must change (no stale 304) and suppress cp_paused
    cli.write_job_state(
        status="RUNNING",
        job_type="tcdb_scrape",
        title="Paused Job Now Running",
        current_item="Card #7",
        lane="slot_3",
        pid=os.getpid(),
    )
    st_cp2, hdr_cp2, body_cp2 = _http_json(
        f"{base_url}/api/jobs/checkpoints",
        headers={"If-None-Match": etag_before},
    )
    assert st_cp2 == 200, f"Expected 200 with fresh checkpoint suppression, got {st_cp2}"
    assert hdr_cp2.get("etag", "") != etag_before
    ids_cp2 = {c.get("checkpoint_id") for c in (body_cp2.get("checkpoints") or [])}
    assert cp_paused not in ids_cp2


def test_phase_c_ui_dev_visibility_display_dropdown_and_phase_b_controls(
    isolated_ui_boot_server: dict[str, Any],  # noqa: F811
) -> None:
    playwright_sync = pytest.importorskip("playwright.sync_api")
    chrome_exe = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    edge_exe = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    browser_exe = chrome_exe if chrome_exe.exists() else (edge_exe if edge_exe.exists() else None)

    base_url = str(isolated_ui_boot_server["base_url"])
    page_errors: list[str] = []
    console_errors: list[str] = []
    digest_run_requests: list[dict[str, Any]] = []

    with playwright_sync.sync_playwright() as p:
        launch_kwargs: dict[str, Any] = {"headless": True}
        if browser_exe is not None:
            launch_kwargs["executable_path"] = str(browser_exe)
        browser = p.chromium.launch(**launch_kwargs)
        try:
            # 1) Dev/Sandbox mode checks
            context = browser.new_context(viewport={"width": 1440, "height": 900})

            def _dev_route_handler(route) -> None:
                url = route.request.url
                if url.startswith(base_url):
                    if "/api/scraper/proxies/status" in url:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "success": True,
                                "configured_pool": ["http://127.0.0.1:8881"],
                                "include_direct_in_rotation": True,
                                "healthy_proxies": ["http://127.0.0.1:8881"],
                                "all_quarantined": False,
                                "all_web_quarantined": False,
                                "all_images_quarantined": True,
                                "min_cooldown_remaining_s": 120,
                                "results": [
                                    {
                                        "proxy": "http://127.0.0.1:8881",
                                        "is_direct": False,
                                        "ok": True,
                                        "ip": "203.0.113.10",
                                        "loc": "US",
                                        "colo": "LAX",
                                        "web_ok": True,
                                        "images_ok": False,
                                        "web_quarantine_remaining_s": 0,
                                        "images_quarantine_remaining_s": 120,
                                    },
                                    {
                                        "proxy": "direct",
                                        "profile_id": "direct",
                                        "profile_name": "Direct (No Proxy)",
                                        "is_direct": True,
                                        "ok": True,
                                        "ip": "198.51.100.2",
                                        "loc": "US",
                                        "colo": "SJC",
                                        "web_ok": True,
                                        "images_ok": True,
                                        "web_quarantine_remaining_s": 0,
                                        "images_quarantine_remaining_s": 0,
                                    },
                                ],
                            }),
                        )
                        return
                    if "/api/logs/digest/run" in url and route.request.method == "POST":
                        try:
                            digest_run_requests.append(json.loads(route.request.post_data or "{}"))
                        except Exception:
                            digest_run_requests.append({})
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "success": True,
                                "ok": True,
                                "distilled": [{"output_path": "C:\\Temp\\Logs\\Digests\\20261216_tabulas_digest.txt"}],
                                "digests_dir": "C:\\Temp\\Logs\\Digests",
                                "gdrive": {"synced": True, "offline": False, "copied_files": ["20261216_tabulas_digest.txt"], "message": "Synced 1 file(s)"},
                                "message": "Distilled 1 log(s); Drive synced 1 file(s).",
                            }),
                        )
                        return
                    route.continue_()
                    return
                if "tailwindcss" in url or url.endswith(".js"):
                    route.fulfill(status=200, content_type="application/javascript; charset=utf-8", body="")
                    return
                route.fulfill(status=204, body="")

            context.route("**/*", _dev_route_handler)
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text)
                if msg.type == "error" and "Failed to load resource" not in msg.text
                else None,
            )

            page.goto(f"{base_url}/", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_function(
                """() => {
                    const root = document.getElementById('root');
                    if (!root) return false;
                    const txt = root.innerText || '';
                    return txt.includes('Tabulas') && !txt.includes('Compiling UI bundle...');
                }""",
                timeout=30000,
            )
            page.wait_for_timeout(400)

            assert page_errors == [], f"Page errors: {page_errors}"
            assert console_errors == [], f"Console errors: {console_errors}"

            # Dev button is visible in dev/sandbox mode
            assert page.locator("[data-testid='header-dev-btn']").is_visible()

            # Top-bar Display dropdown and standalone spacing toggle are both absent
            assert page.locator("[data-testid='header-display-dropdown-btn']").count() == 0
            assert page.locator("[data-testid='header-density-toggle']").count() == 0

            # Bottom-left Nav-Rail Paint Palette popover (Theme Skins + Layout Spacing + WYSIWYG Auto|XS|S|M|L|XL)
            palette_btn = page.locator("[data-testid='nav-appearance-palette-btn']")
            assert palette_btn.is_visible()
            assert palette_btn.get_attribute("title") == "Appearance: Skins, Spacing & Text Size"
            assert palette_btn.get_attribute("aria-label") == "Appearance: Skins, Spacing & Text Size"
            palette_btn.click()
            page.wait_for_timeout(150)
            pop = page.locator("[data-testid='nav-appearance-popover']")
            assert pop.is_visible()
            pop_box = pop.bounding_box()
            assert pop_box is not None
            assert pop_box["x"] >= 0 and pop_box["x"] + pop_box["width"] <= 1440
            assert pop_box["y"] >= 0 and pop_box["y"] + pop_box["height"] <= 900

            assert page.locator("[data-testid='nav-appearance-skins-group'] [data-appearance-skin-option]").count() >= 9

            spacing_grp = page.locator("[data-testid='nav-appearance-spacing-group']")
            assert spacing_grp.is_visible()
            for s_id, s_lbl in (("compact", "Compact"), ("standard", "Standard"), ("comfortable", "Comfortable")):
                btn_s = spacing_grp.locator(f"[data-appearance-spacing-option='{s_id}']")
                assert btn_s.is_visible()
                assert btn_s.inner_text().strip() == s_lbl

            spacing_grp.locator("[data-appearance-spacing-option='comfortable']").click()
            page.wait_for_timeout(120)
            assert spacing_grp.locator("[data-appearance-spacing-option='comfortable']").get_attribute("aria-pressed") == "true"
            assert page.evaluate("() => document.documentElement.dataset.uiDensity") == "comfortable"
            assert page.evaluate("() => window.localStorage.getItem('tabulas_ui_density_v1')") == "comfortable"

            assert page.locator("[data-testid='nav-appearance-text-size-group'] [data-appearance-text-size-option='auto']").inner_text().strip() == "Auto"
            fs_values = []
            heights = []
            for f_id in ("xs", "s", "m", "l", "xl"):
                loc = page.locator(f"[data-appearance-text-size-option='{f_id}']")
                assert loc.is_visible()
                metrics = loc.evaluate(
                    """(el) => ({
                        fontSize: parseFloat(getComputedStyle(el).fontSize),
                        height: el.getBoundingClientRect().height,
                        text: (el.innerText || '').trim(),
                    })"""
                )
                assert metrics["text"] == f_id.upper()
                fs_values.append(metrics["fontSize"])
                heights.append(metrics["height"])
            assert fs_values == [12.0, 13.5, 15.0, 16.5, 18.0], f"Unexpected WYSIWYG sizes: {fs_values}"
            assert max(heights) - min(heights) <= 2.0, f"Inconsistent button heights: {heights}"

            # Select Sapphire skin + XL text size, verify DOM & localStorage sync
            page.locator("[data-appearance-skin-option='sapphire_edition']").click()
            page.locator("[data-appearance-text-size-option='xl']").click()
            page.wait_for_timeout(150)
            assert page.evaluate("() => document.documentElement.dataset.textSize") == "xl"
            assert page.evaluate("() => window.localStorage.getItem('tabulas_text_size_v1')") == "xl"
            assert page.evaluate("() => window.localStorage.getItem('tabulas_skin')") == "sapphire_edition"

            # Close with Escape, re-open, and verify outside click closes cleanly
            page.keyboard.press("Escape")
            page.wait_for_timeout(120)
            assert page.locator("[data-testid='nav-appearance-popover']").count() == 0
            palette_btn.click()
            page.wait_for_timeout(120)
            assert page.locator("[data-testid='nav-appearance-popover']").is_visible()
            page.locator("header").click(position={"x": 400, "y": 15})
            page.wait_for_timeout(120)
            assert page.locator("[data-testid='nav-appearance-popover']").count() == 0

            # Reload and verify persistence + Settings -> Appearance 1:1 sync
            page.reload(wait_until="domcontentloaded", timeout=30000)
            page.wait_for_function(
                "() => (document.getElementById('root')?.innerText || '').includes('Tabulas') && !(document.getElementById('root')?.innerText || '').includes('Compiling UI bundle...')",
                timeout=30000,
            )
            page.wait_for_timeout(300)
            assert page.evaluate("() => document.documentElement.dataset.textSize") == "xl"
            assert page.evaluate("() => document.documentElement.dataset.uiDensity") == "comfortable"
            assert page.evaluate("() => window.localStorage.getItem('tabulas_skin')") == "sapphire_edition"

            page.locator("[data-testid='top-right-settings-gear']").click()
            page.wait_for_timeout(200)
            assert page.locator("[data-testid='ui-text-size-selector'] [data-text-size-option='xl']").get_attribute("aria-pressed") == "true"
            assert page.locator("[data-testid='ui-density-selector'] [data-density-option='comfortable']").get_attribute("aria-pressed") == "true"

            # Reset via Paint Palette popover restores default skin, standard spacing & auto text size
            palette_btn.click()
            page.wait_for_timeout(120)
            page.locator("[data-testid='nav-appearance-reset-btn']").click()
            page.wait_for_timeout(120)
            assert page.evaluate("() => document.documentElement.dataset.textSize") == "auto"
            assert page.evaluate("() => document.documentElement.dataset.uiDensity") == "standard"
            assert page.evaluate("() => window.localStorage.getItem('tabulas_text_size_v1')") == "auto"
            assert page.evaluate("() => window.localStorage.getItem('tabulas_ui_density_v1')") == "standard"
            assert page.evaluate("() => window.localStorage.getItem('tabulas_skin')") == "screenshot_signature_3d"
            page.keyboard.press("Escape")
            page.wait_for_timeout(120)
            assert page.locator("[data-testid='ui-text-size-selector'] [data-text-size-option='auto']").get_attribute("aria-pressed") == "true"
            assert page.locator("[data-testid='ui-density-selector'] [data-density-option='standard']").get_attribute("aria-pressed") == "true"

            # Phase B controls in Settings -> Integrations
            page.locator("[data-settings-category='integrations']").click()
            page.wait_for_timeout(300)
            assert page.locator("[data-testid='proxy-pool-card']").is_visible()
            assert page.locator("[data-testid='proxy-include-direct-toggle']").is_visible()
            assert page.locator("[data-testid='proxy-quarantine-warning']").is_visible()
            assert page.locator("[data-testid='proxy-direct-badge']").is_visible()
            assert page.locator("[data-testid='proxy-cap-web']").first.is_visible()
            assert page.locator("[data-testid='proxy-cap-images']").first.is_visible()
            assert "Cooldown" in page.locator("[data-testid='proxy-cap-images']").first.inner_text()

            digest_ctrl = page.locator("[data-testid='daily-log-digest-controls']")
            digest_ctrl.wait_for(state="visible", timeout=5000)
            assert digest_ctrl.is_visible()
            assert page.locator("[data-testid='digest-gdrive-sync-dir-input']").is_visible()
            assert page.locator("[data-testid='digest-sync-to-gdrive-toggle']").is_visible()
            page.locator("[data-testid='run-log-digest-now-btn']").click()
            page.wait_for_timeout(250)
            assert len(digest_run_requests) == 1
            assert page_errors == []
            assert console_errors == []
            context.close()

            # 2) Mocked Prod mode checks: top-bar Dev button completely absent even if tabulas_dev_mode='true'
            prod_ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            prod_ctx.add_init_script(
                """
                try {
                    window.localStorage.setItem('tabulas_dev_mode', 'true');
                    window.__TABULAS_BOOT_SANDBOX_STATUS__ = {
                        ok: true,
                        app_mode: 'prod',
                        desired_app_mode: 'prod',
                        code_env: 'prod',
                        data_mode: 'prod',
                        sandbox_active: false,
                        can_switch_dev: true,
                        can_switch_prod: false
                    };
                } catch (_) {}
                """
            )

            def _prod_route_handler(route) -> None:
                url = route.request.url
                if url.startswith(base_url):
                    if "/api/sandbox/status" in url:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "ok": True,
                                "app_mode": "prod",
                                "desired_app_mode": "prod",
                                "code_env": "prod",
                                "data_mode": "prod",
                                "sandbox_active": False,
                                "can_switch_dev": True,
                                "can_switch_prod": False,
                            }),
                        )
                        return
                    route.continue_()
                    return
                if "tailwindcss" in url or url.endswith(".js"):
                    route.fulfill(status=200, content_type="application/javascript; charset=utf-8", body="")
                    return
                route.fulfill(status=204, body="")

            prod_ctx.route("**/*", _prod_route_handler)
            prod_page = prod_ctx.new_page()
            prod_page.on("pageerror", lambda err: page_errors.append(str(err)))
            prod_page.goto(f"{base_url}/", wait_until="domcontentloaded", timeout=30000)
            prod_page.wait_for_function(
                "() => (document.getElementById('root')?.innerText || '').includes('Tabulas') && !(document.getElementById('root')?.innerText || '').includes('Compiling UI bundle...')",
                timeout=30000,
            )
            prod_page.wait_for_timeout(350)
            assert prod_page.locator("[data-testid='header-dev-btn']").count() == 0
            assert prod_page.locator("[data-testid='header-switch-dev-btn']").count() == 0
            header_dev_texts = prod_page.evaluate(
                "() => Array.from(document.querySelectorAll('header button')).map(b => (b.innerText || '').trim()).filter(t => t.includes('Dev'))"
            )
            assert header_dev_texts == [], f"Unexpected Dev button in Prod header: {header_dev_texts}"
            assert page_errors == []
            prod_ctx.close()
        finally:
            browser.close()
