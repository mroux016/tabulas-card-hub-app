from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import Core.ai_comp_analyst as ai_comp_analyst
import Core.app_version as app_version
import Core.config as core_config
import Core.database as core_database
import Core.pricing_policy as pricing_policy
import Core.secret_vault as secret_vault
import Core.valuation_engine as valuation_engine
import cli
import launch_tabulas_hub
from tools.check_or_bump_version import verify_version_sync

REPO_ROOT = Path(__file__).resolve().parent.parent


class _TestableHubHandler(launch_tabulas_hub._TabulasPythonApiAndReactHandler):
    """
    Test-only subclass that overrides `self.client_address` when the test suite supplies
    `X-Tabulas-Test-Client-IP`, exercising the real `self.client_address[0]` middleware
    over an isolated ephemeral `127.0.0.1:0` loopback socket.
    """

    def _apply_simulated_client_ip(self) -> None:
        sim_ip = str(self.headers.get("X-Tabulas-Test-Client-IP") or "").strip()
        if sim_ip:
            port = self.client_address[1] if isinstance(self.client_address, tuple) and len(self.client_address) > 1 else 55000
            self.client_address = (sim_ip, port)

    def do_GET(self):
        self._apply_simulated_client_ip()
        return super().do_GET()

    def do_POST(self):
        self._apply_simulated_client_ip()
        return super().do_POST()

    def do_DELETE(self):
        self._apply_simulated_client_ip()
        return super().do_DELETE()


@pytest.fixture()
def isolated_hub_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base_dir = tmp_path / "Tabulas_Hub_Test"
    lib_dir = tmp_path / "Tabulas_Set_Library_Test"
    arc_dir = tmp_path / "Tabulas_Archive_Test"
    vault_dir = tmp_path / "Tabulas_Vault_Test"

    data_dir = base_dir / "Data"
    settings_dir = data_dir / "Settings"
    cache_sys_dir = base_dir / "Cache" / "System"
    batches_dir = lib_dir / "Unprocessed_Cards" / "Batches"
    reviewed_dir = lib_dir / "_My_Collection"
    logs_dir = base_dir / "Logs" / "Logs"

    for d in (data_dir, settings_dir, cache_sys_dir, batches_dir, reviewed_dir, logs_dir, arc_dir, vault_dir):
        d.mkdir(parents=True, exist_ok=True)

    inv_file = data_dir / "Inventory.csv"
    db_path = cache_sys_dir / "valuation_cache.sqlite3"

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(lib_dir))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))

    monkeypatch.setattr(core_config, "BASE_DIR", base_dir)
    monkeypatch.setattr(core_config, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(core_config, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(core_config, "CACHE_SYSTEM_DIR", cache_sys_dir)
    monkeypatch.setattr(core_config, "DAILY_LOGS_ROOT", logs_dir)

    monkeypatch.setattr(core_database, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(cli, "BASE_DIR", base_dir)
    monkeypatch.setattr(cli, "BATCHES_DIR", batches_dir)

    monkeypatch.setattr(launch_tabulas_hub, "HUB_DIR", base_dir)
    monkeypatch.setattr(launch_tabulas_hub, "INVENTORY_FILE", inv_file)
    monkeypatch.setattr(launch_tabulas_hub, "BATCHES_DIR", batches_dir)
    monkeypatch.setattr(launch_tabulas_hub, "CACHE_SYSTEM_DIR", cache_sys_dir)
    monkeypatch.setattr(launch_tabulas_hub, "DAILY_LOGS_ROOT", logs_dir)
    monkeypatch.setattr(launch_tabulas_hub, "_DEFAULT_VALUATION_DB_PATH", db_path)
    monkeypatch.setattr(launch_tabulas_hub, "_DEFAULT_VALUATION_TRANSPORT", None)
    monkeypatch.setattr(launch_tabulas_hub, "_DEFAULT_AI_COMP_TRANSPORT", None)

    with launch_tabulas_hub._MEM_CACHE_LOCK:
        launch_tabulas_hub._INV_MEM_CACHE["mtime"] = -1.0
        launch_tabulas_hub._INV_MEM_CACHE["rows"] = []
        launch_tabulas_hub._INV_META_MTIME_CACHE["mtime"] = -1.0
        launch_tabulas_hub._INV_META_MTIME_CACHE["map"] = {}

    server = launch_tabulas_hub._QuietThreadingHTTPServer(("127.0.0.1", 0), _TestableHubHandler)
    port = server.server_address[1]
    assert port != 5000, "Ephemeral test server must never bind live port 5000"
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    def _http_call(
        method: str,
        path: str,
        payload: Any = None,
        *,
        headers: dict[str, str] | None = None,
        client_ip: str | None = None,
    ) -> tuple[int, dict[str, str], Any]:
        url = f"http://127.0.0.1:{port}{path}"
        req_headers = {"Accept": "application/json"}
        if headers:
            req_headers.update(headers)
        if client_ip:
            req_headers["X-Tabulas-Test-Client-IP"] = client_ip
        body_bytes = None
        if payload is not None:
            body_bytes = json.dumps(payload).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=body_bytes, headers=req_headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                hdr_map = {k.lower(): v for k, v in resp.headers.items()}
                try:
                    parsed = json.loads(raw) if raw else {}
                except Exception:
                    parsed = raw
                return resp.status, hdr_map, parsed
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace")
            hdr_map = {k.lower(): v for k, v in err.headers.items()}
            try:
                parsed = json.loads(raw) if raw else {}
            except Exception:
                parsed = raw
            return err.code, hdr_map, parsed

    try:
        yield {
            "base_dir": base_dir,
            "data_dir": data_dir,
            "settings_dir": settings_dir,
            "cache_sys_dir": cache_sys_dir,
            "batches_dir": batches_dir,
            "vault_dir": vault_dir,
            "inv_file": inv_file,
            "db_path": db_path,
            "port": port,
            "http": _http_call,
        }
    finally:
        server.shutdown()
        server.server_close()
        srv_thread.join(timeout=3.0)


def test_mobile_bearer_middleware_loopback_vs_remote_and_revocation(isolated_hub_env):
    http = isolated_hub_env["http"]
    vault_dir = isolated_hub_env["vault_dir"]

    # 0. CORS OPTIONS preflight exposes Authorization header
    st_opt, hdr_opt, _ = http("OPTIONS", "/api/security/secrets/status")
    assert st_opt == 200
    assert "authorization" in hdr_opt.get("access-control-allow-headers", "").lower()

    # 1. Loopback IPv4, IPv6, and IPv4-mapped IPv6 pass directly without token
    for loop_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        st_ok, _, body_ok = http("GET", "/api/security/secrets/status", client_ip=loop_ip)
        assert st_ok == 200
        assert body_ok["ok"] is True

    # 2. Non-loopback Tailscale (100.64.1.25) and LAN (192.168.1.50) reject without token
    for remote_ip in ("100.64.1.25", "192.168.1.50"):
        st_401, hdr_401, body_401 = http("GET", "/api/security/secrets/status", client_ip=remote_ip)
        assert st_401 == 401
        assert "bearer" in hdr_401.get("www-authenticate", "").lower()
        assert body_401["ok"] is False

        st_post_401, _, _ = http("POST", "/api/valuation/policy", {"preview_only": True}, client_ip=remote_ip)
        assert st_post_401 == 401

        st_del_401, _, _ = http("DELETE", "/api/security/mobile-devices/dev_fake", client_ip=remote_ip)
        assert st_del_401 == 401

    # 3. Pair mobile device from local desktop -> one-time Bearer token works remotely
    st_pair, _, pair_res = http("POST", "/api/security/mobile-devices", {"label": "iPhone 16 Tailscale"})
    assert st_pair == 200
    raw_token = pair_res["token"]
    dev_id = pair_res["device_id"]
    assert raw_token.startswith("tch_mob_")
    assert dev_id.startswith("dev_")

    # Disk file stores ONLY SHA-256 hash, NEVER the plaintext token
    mob_disk = (vault_dir / "mobile_devices.json").read_text(encoding="utf-8")
    assert raw_token not in mob_disk
    assert "token_sha256" in mob_disk

    # Valid Bearer token passes from Tailscale and LAN IPs
    for remote_ip in ("100.64.1.25", "192.168.1.50"):
        st_authed, _, body_authed = http(
            "GET",
            "/api/valuation/policy",
            headers={"Authorization": f"Bearer {raw_token}"},
            client_ip=remote_ip,
        )
        assert st_authed == 200
        assert body_authed["ok"] is True

    # 4. Revoke mobile device -> immediate 401 on subsequent remote calls
    st_rev, _, rev_body = http("DELETE", f"/api/security/mobile-devices/{dev_id}")
    assert st_rev == 200
    assert rev_body["revoked"] is True

    st_after, _, _ = http(
        "GET",
        "/api/valuation/policy",
        headers={"Authorization": f"Bearer {raw_token}"},
        client_ip="100.64.1.25",
    )
    assert st_after == 401


def test_write_only_secret_vault_status_migrate_and_delete(isolated_hub_env):
    http = isolated_hub_env["http"]
    data_dir = isolated_hub_env["data_dir"]

    cs_secret = "cs_live_secret_key_alpha_9988"
    gem_secret = "AIzaSyGeminiSuperSecret776655"

    # 1. Write-only POST never echoes raw secret back
    st_save, _, save_body = http(
        "POST",
        "/api/security/secrets",
        {"provider": "CARDSIGHT_API_KEY", "value": cs_secret},
    )
    assert st_save == 200
    serialized_save = json.dumps(save_body)
    assert cs_secret not in serialized_save
    assert save_body["providers"]["CARDSIGHT_API_KEY"]["configured"] is True
    assert save_body["providers"]["CARDSIGHT_API_KEY"]["masked_hint"].endswith("9988")

    # Batch dict form
    st_save2, _, save_body2 = http(
        "POST",
        "/api/security/secrets",
        {"secrets": {"GEMINI_API_KEY": gem_secret}},
    )
    assert st_save2 == 200
    assert gem_secret not in json.dumps(save_body2)

    # 2. GET /api/security/secrets/status never exposes raw secrets and includes quota meters
    st_stat, _, stat_body = http("GET", "/api/security/secrets/status")
    assert st_stat == 200
    raw_stat_json = json.dumps(stat_body)
    assert cs_secret not in raw_stat_json
    assert gem_secret not in raw_stat_json
    assert stat_body["providers"]["CARDSIGHT_API_KEY"]["configured"] is True
    assert stat_body["providers"]["GEMINI_API_KEY"]["configured"] is True
    assert stat_body["providers"]["EBAY_CLIENT_SECRET"]["configured"] is False
    assert "cardsight" in stat_body["quotas"]
    assert stat_body["quotas"]["cardsight"]["limit"] == 750
    assert "gemini_grounded_search" in stat_body["quotas"]
    assert stat_body["quotas"]["gemini_grounded_search"]["limit"] == 5000

    # 3. Legacy plaintext JSON migration imports & scrubs file on disk
    legacy_json_path = data_dir / "legacy_keys.json"
    ebay_secret = "ebay_cert_plaintext_legacy_4321"
    legacy_json_path.write_text(
        json.dumps({"ebay_client_secret": ebay_secret, "unrelated_setting": "keep_me"}),
        encoding="utf-8",
    )
    st_mig, _, mig_body = http("POST", "/api/security/secrets", {"action": "migrate_legacy"})
    assert st_mig == 200
    assert ebay_secret not in json.dumps(mig_body)
    assert "EBAY_CLIENT_SECRET" in mig_body["migration"]["migrated_keys"]
    assert mig_body["providers"]["EBAY_CLIENT_SECRET"]["configured"] is True
    scrubbed_disk = json.loads(legacy_json_path.read_text(encoding="utf-8"))
    assert scrubbed_disk["ebay_client_secret"] == ""
    assert scrubbed_disk["unrelated_setting"] == "keep_me"

    # 4. DELETE /api/security/secrets/<provider> clears secret cleanly
    st_del, _, del_body = http("DELETE", "/api/security/secrets/CARDSIGHT_API_KEY")
    assert st_del == 200
    assert del_body["deleted"] is True
    assert del_body["providers"]["CARDSIGHT_API_KEY"]["configured"] is False


def test_pricing_policy_endpoints_and_profit_shipping_grading_math(isolated_hub_env):
    http = isolated_hub_env["http"]
    settings_dir = isolated_hub_env["settings_dir"]

    st_get, _, get_body = http("GET", "/api/valuation/policy?unit_price=2.50&card_count=3&platform=collx")
    assert st_get == 200
    pol = get_body["policy"]
    assert pol["marketplace_floors"]["collx"] == pytest.approx(0.99)
    assert pol["marketplace_floors"]["ebay"] == pytest.approx(1.25)
    assert pol["intrinsic_floors"]["base_common"] == pytest.approx(0.20)
    assert pol["cache_ttl"]["hot_days"] == 3
    assert pol["cache_ttl"]["active_days"] == 7
    assert pol["cache_ttl"]["stable_days"] == 30
    # 3 cards at $2.50 = $7.50 -> 10% bundle discount -> $6.75 discounted sale -> PWE
    active_prev = get_body["preview"]["active"]
    assert active_prev["discount_pct"] == pytest.approx(10.0)
    assert active_prev["discounted_sale_price"] == pytest.approx(6.75)
    assert "PWE" in active_prev["shipping_tier"]

    # Preview-only mode does NOT write pricing_policy.json
    st_prev, _, prev_body = http(
        "POST",
        "/api/valuation/policy",
        {
            "preview_only": True,
            "policy": {"marketplace_floors": {"collx": 1.49}},
            "preview_params": {"unit_price": 65.00, "card_count": 1, "platform": "ebay"},
        },
    )
    assert st_prev == 200
    assert prev_body["preview_only"] is True
    assert "Ground Advantage" in prev_body["preview"]["active"]["shipping_tier"]
    assert not (settings_dir / "pricing_policy.json").exists()

    # Persist updated policy
    st_save, _, save_body = http(
        "POST",
        "/api/valuation/policy",
        {
            "policy": {
                "marketplace_floors": {"collx": 1.10, "ebay": 1.45},
                "cache_ttl": {"hot_days": 2},
            }
        },
    )
    assert st_save == 200
    assert (settings_dir / "pricing_policy.json").is_file()
    assert save_body["policy"]["marketplace_floors"]["collx"] == pytest.approx(1.10)
    assert save_body["policy"]["cache_ttl"]["hot_days"] == 2


def test_price_cards_stack_dedup_rip_status_audit_ai_deep_comp_and_cli_worker(isolated_hub_env, monkeypatch):
    http = isolated_hub_env["http"]
    batches_dir = isolated_hub_env["batches_dir"]
    inv_file = isolated_hub_env["inv_file"]

    # Seed Gemini API key in isolated test vault for AI Deep-Comp
    secret_vault.set_secret("GEMINI_API_KEY", "AIzaSyIsolatedTestKeyForHydrogen999")

    # Create uncommitted batch with 3-copy stack + 1 Allen & Ginter Rip Card
    batch_name = "2026_Topps_Test_Batch"
    b_dir = batches_dir / batch_name
    b_dir.mkdir(parents=True, exist_ok=True)
    man_cols = list(core_config.BATCH_MANIFEST_COLUMNS) + ["Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq"]
    batch_rows = []
    for seq_i, (sku_s, est_psa) in enumerate([("200001", "10"), ("200002", "9"), ("200003", "8")], start=1):
        rec = {c: "" for c in man_cols}
        rec.update({
            "Scan_Order": str(seq_i),
            "SKU": sku_s,
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Needs_Review": "False",
            "Set": "2026 Topps Series 1",
            "Subset_Parallel": "Base",
            "Card_Number": "1",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Est_Grade": est_psa,
            "Est_PSA": est_psa,
            "Est_BGS": "9.5" if est_psa == "10" else "9",
            "Stack_ID": "STK_OHTANI_1",
            "Stack_Role": "leader" if seq_i == 1 else "member",
            "Stack_Count": "3",
            "Stack_Seq": str(seq_i),
        })
        batch_rows.append(rec)

    rip_rec = {c: "" for c in man_cols}
    rip_rec.update({
        "Scan_Order": "4",
        "SKU": "200004",
        "Status": "In Stock",
        "Hold_Tag": "For Sale",
        "Needs_Review": "False",
        "Set": "2026 Topps Allen & Ginter",
        "Subset_Parallel": "Rip Card",
        "Card_Number": "RC-10",
        "Player": "Paul Skenes",
        "Print_Run": "99",
        "Attributes": "SN, Unripped",
        "Est_PSA": "9",
        "Stack_ID": "STK_SKENES_RIP",
        "Stack_Role": "leader",
        "Stack_Count": "1",
        "Stack_Seq": "1",
    })
    batch_rows.append(rip_rec)
    pd.DataFrame(batch_rows, columns=man_cols).to_csv(b_dir / "Batch_Inventory_Manifest.csv", index=False, encoding="utf-8-sig")

    # Create committed Inventory.csv with 2 identical copies
    inv_rows = []
    for copy_idx, sku_s in enumerate(["100001", "100002"], start=1):
        irec = {c: "" for c in core_database.EFFECTIVE_INVENTORY_COLUMNS}
        irec.update({
            "SKU": sku_s,
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Allen & Ginter",
            "Subset": "Carte de Visite Autographs",
            "Card Number": "CDV-5",
            "Player": "Bobby Witt Jr.",
            "Print Run": "10",
            "Attributes": "AU, SN",
            "Copy_Number": str(copy_idx),
            "Est_PSA": "9.5",
            "Is_Graded": "False",
        })
        inv_rows.append(irec)
    pd.DataFrame(inv_rows, columns=core_database.EFFECTIVE_INVENTORY_COLUMNS).to_csv(inv_file, index=False, encoding="utf-8-sig")

    # Mock valuation transport returning realistic sold comps + noisy listings that must be vetoed
    transport_calls: list[dict] = []

    def _mock_val_transport(req_spec: dict):
        transport_calls.append(req_spec)
        q_text = str(req_spec.get("query") or req_spec.get("url") or "")
        if "Rip Card" in q_text or "Skenes" in q_text:
            return [
                {"title": "2026 Topps Allen & Ginter Paul Skenes Rip Card #RC-10 /99 Unripped Sealed", "item_price": 145.00, "shipping_price": 5.00, "sale_date": "2026-12-01", "url": "https://ebay.example/itm/1"},
                {"title": "2026 Topps Allen & Ginter Paul Skenes Rip Card #RC-10 /99 Unripped", "item_price": 155.00, "shipping_price": 4.50, "sale_date": "2026-11-28", "url": "https://ebay.example/itm/2"},
                {"title": "2026 Topps Allen & Ginter Paul Skenes Rip Card #RC-10 /99 Ripped Opened Empty", "item_price": 28.00, "shipping_price": 4.00, "sale_date": "2026-12-02", "url": "https://ebay.example/itm/3"},
            ]
        return [
            {"title": "2026 Topps Series 1 #1 Shohei Ohtani Dodgers", "item_price": 2.50, "shipping_price": 1.00, "sale_date": "2026-12-02", "url": "https://ebay.example/itm/10"},
            {"title": "2026 Topps Series 1 #1 Shohei Ohtani", "item_price": 3.00, "shipping_price": 0.99, "sale_date": "2026-11-29", "url": "https://ebay.example/itm/11"},
            {"title": "2026 Topps Series 1 #1 Shohei Ohtani Base", "item_price": 3.50, "shipping_price": 1.10, "sale_date": "2026-11-20", "url": "https://ebay.example/itm/12"},
            # Noisy non-comps that MUST be vetoed with exact reasons:
            {"title": "2026 Topps Series 1 #1 Shohei Ohtani Pink Diamante Parallel", "item_price": 29.99, "shipping_price": 4.00, "sale_date": "2026-12-01", "url": "https://ebay.example/itm/bad1"},
            {"title": "2026 Topps Series 1 Pick Your Card Complete Your Set #1 Shohei Ohtani", "item_price": 0.99, "shipping_price": 1.00, "sale_date": "2026-12-01", "url": "https://ebay.example/itm/bad2"},
            {"title": "2026 Topps Series 1 #1 Shohei Ohtani", "item_price": 1.00, "shipping_price": 19.99, "sale_date": "2026-12-01", "url": "https://ebay.example/itm/bad3"},
        ]

    monkeypatch.setattr(launch_tabulas_hub, "_DEFAULT_VALUATION_TRANSPORT", _mock_val_transport)

    # 1. Price the 3-copy Ohtani stack -> 1 network lookup, all 3 SKUs persisted in manifest + metadata JSON
    st_p, _, p_body = http(
        "POST",
        "/api/valuation/price-cards",
        {"batch_name": batch_name, "skus": ["200001", "200002", "200003"], "instant": True},
    )
    assert st_p == 200
    assert p_body["total_cards"] == 3
    assert p_body["deduped_queries"] == 1
    assert p_body["network_lookups"] == 1
    assert set(p_body["updated_skus"]) == {"200001", "200002", "200003"}

    man_after = pd.read_csv(b_dir / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
    ohtani_rows = man_after[man_after["SKU"].isin(["200001", "200002", "200003"])]
    assert all(float(v) > 2.0 for v in ohtani_rows["Raw_Price"])
    assert all(float(v) >= float(r) for v, r in zip(ohtani_rows["Rec_Sale_Price"], ohtani_rows["Raw_Price"]))
    meta_after = json.loads((b_dir / "batch_items_metadata.json").read_text(encoding="utf-8"))
    assert "Shipping_Tier" in meta_after["200002"]
    assert meta_after["200002"]["Comp_Count"] == 3

    # Second call without force_refresh hits SQLite cache (0 network lookups)
    calls_before = len(transport_calls)
    st_cached, _, cached_body = http(
        "POST",
        "/api/valuation/price-cards",
        {"batch_name": batch_name, "skus": ["200001", "200002", "200003"], "instant": True},
    )
    assert st_cached == 200
    assert cached_body["network_lookups"] == 0
    assert len(transport_calls) == calls_before

    # force_refresh=True bypasses cache
    st_fr, _, fr_body = http(
        "POST",
        "/api/valuation/price-cards",
        {"batch_name": batch_name, "skus": ["200001"], "force_refresh": True, "instant": True},
    )
    assert st_fr == 200
    assert len(transport_calls) > calls_before

    # 2. Audit drawer endpoint on stack member #2 returns accepted comps + exact veto reasons + Grading EV
    st_aud, _, aud_body = http("GET", f"/api/valuation/audit/200002?batch_name={batch_name}")
    assert st_aud == 200
    assert len(aud_body["accepted_comps"]) == 3
    veto_reasons = [str(v.get("veto_reason") or "").lower() for v in aud_body["vetoed_comps"]]
    assert any("pink" in r or "diamante" in r for r in veto_reasons)
    assert any("pick" in r or "lot" in r or "set" in r for r in veto_reasons)
    assert any("shipping" in r for r in veto_reasons)
    assert "PSA_10_Price" in aud_body["grading_ev"]

    # 3. Rip Card Unripped vs Ripped isolation
    st_unrip, _, unrip_body = http(
        "POST",
        "/api/valuation/price-cards",
        {"batch_name": batch_name, "sku": "200004", "rip_status": "Unripped", "instant": True},
    )
    assert st_unrip == 200
    unrip_price = float(unrip_body["result"]["Raw_Price"])
    assert unrip_price >= 140.0  # $28 Ripped comp strictly vetoed!

    st_rip, _, rip_body = http(
        "POST",
        "/api/valuation/price-cards",
        {"batch_name": batch_name, "sku": "200004", "rip_status": "Ripped", "force_refresh": True, "instant": True},
    )
    assert st_rip == 200
    rip_price = float(rip_body["result"]["Raw_Price"])
    assert rip_price < 50.0  # Unripped $145/$155 comps vetoed when card is Ripped!
    assert rip_body["result"]["Rip_Status"] == "Ripped"

    # 4. AI Deep-Comp endpoint (Hydrogen) on scarce /10 Inventory card + inventory persistence
    def _mock_gemini_transport(req_spec: dict):
        assert req_spec["model_id"] == "gemini-4-hydrogen"
        return {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps({
                                    "market_value": 325.00,
                                    "suggested_list_price": 389.99,
                                    "projected_psa9": 390.00,
                                    "projected_psa10": 625.00,
                                    "confidence": "high",
                                    "direct_comps": [
                                        {"title": "2026 Allen & Ginter Bobby Witt Jr Carte de Visite Auto /10", "price": 320.00, "sale_date": "2026-11-25", "source": "130point", "url": "https://130point.example/witt"}
                                    ],
                                    "lateral_comps": [
                                        {"title": "2026 Allen & Ginter Gunnar Henderson Carte de Visite Auto /10", "price": 295.00, "sale_date": "2026-11-18", "relationship": "Same-Set Comparable Tier /10", "url": "https://130point.example/gunnar"}
                                    ],
                                    "rationale": "Anchored on Witt /10 direct sale at $320 and same-set Henderson /10 lateral sale at $295.",
                                })
                            }
                        ]
                    },
                    "groundingMetadata": {
                        "groundingChunks": [{"web": {"title": "130point Sold Archive", "uri": "https://130point.example/witt"}}]
                    },
                }
            ]
        }

    monkeypatch.setattr(launch_tabulas_hub, "_DEFAULT_AI_COMP_TRANSPORT", _mock_gemini_transport)
    st_ai, _, ai_body = http(
        "POST",
        "/api/valuation/ai-deep-comp",
        {"sku": "100001", "model_id": "gemini-4-hydrogen", "persist": True},
    )
    assert st_ai == 200
    assert ai_body["ok"] is True
    assert float(ai_body["Raw_Price"]) == pytest.approx(320.0, abs=15.0)
    assert float(ai_body["Rec_Sale_Price"]) >= 389.99
    assert len(ai_body["lateral_comps"]) == 1
    assert ai_body["quotas"]["gemini_grounded_search"]["used"] == 1

    # Verify /api/inventory hydrates extended v0.29 fields without breaking Inventory.csv schema
    st_inv, _, inv_rows_api = http("GET", "/api/inventory")
    assert st_inv == 200
    row_100001 = next(r for r in inv_rows_api if r["SKU"] == "100001")
    assert "USPS Ground Advantage" in row_100001["Shipping_Tier"]
    assert "AI Grounded Comp" in row_100001["Valuation_Source"]

    # 5. SportsCardsPro retirement & CLI parallel worker registration
    assert valuation_engine.SPORTSCARDSPRO_RETIRED is True
    st_scp, _, scp_body = http(
        "POST",
        "/api/values-comps/bind-url",
        {"sku": "100001", "url": "https://www.sportscardspro.com/game/baseball-cards-2026-topps/1"},
    )
    assert st_scp == 410
    assert scp_body["retired"] is True

    assert "price_cards" in cli.JOB_TYPE_ICON_MAP
    assert "price_cards" not in cli.TCDB_RATE_LIMITED_JOB_TYPES
    assert cli._is_tcdb_rate_limited_job("price_cards") is False

    # Verify background worker pool dispatch (`background: True` -> parallel `price_cards` job)
    captured_jobs: list[dict] = []

    def _mock_start_or_queue(job_type: str, title: str, payload: dict, lane=None, execution_mode: str = "queue"):
        captured_jobs.append({"job_type": job_type, "title": title, "payload": payload, "lane": lane})
        return {"queued": False, "started": True, "lane": "slot_2", "pid": 99999}

    monkeypatch.setattr(cli, "start_or_queue_background_job", _mock_start_or_queue)
    st_bg, _, bg_body = http(
        "POST",
        "/api/valuation/price-cards",
        {"batch_name": batch_name, "background": True, "force_refresh": True},
    )
    assert st_bg == 200
    assert bg_body["mode"] == "background"
    assert bg_body["asyncJob"] is True
    assert bg_body["lane"] == "slot_2"
    assert len(captured_jobs) == 1
    assert captured_jobs[0]["job_type"] == "price_cards"
    assert captured_jobs[0]["payload"]["force_refresh"] is True


def test_react_html_build_and_version_sync():
    ok, msg = verify_version_sync()
    assert ok is True, msg
    assert app_version.compare_versions(app_version.APP_VERSION, "0.29.0-beta.1") >= 0

    html = launch_tabulas_hub._build_tabulas_react_html_v2(REPO_ROOT / "App.jsx")
    assert "PrivateApiVaultPanel" in html
    assert "StorefrontPricingPolicyStudioCard" in html
    assert "CompAuditDrawer" in html
    assert f'const APP_VERSION = "{app_version.APP_VERSION}";' in html
