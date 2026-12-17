from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

import Core.config as cfg
import Core.pack_odds_engine as pack_odds_engine
import Core.pricing_policy as pricing_policy
import Core.secret_vault as sv
import Core.valuation_ai_pipeline as valuation_ai_pipeline
import Core.valuation_store as vs
import Core.vision_grader as vision_grader
import launch_tabulas_hub as hub


def test_sandbox_readonly_gdrive_scan_does_not_mutate_pending_stubs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sandbox_base = tmp_path / "Sandbox_Data"
    local_imports = sandbox_base / "Data" / "Checklists_and_Resources" / "SlabSquatch_Imports"
    local_imports.mkdir(parents=True, exist_ok=True)
    gdrive_dir = tmp_path / "Mock_GDrive_SlabSquatch"
    gdrive_dir.mkdir(parents=True, exist_ok=True)
    store_path = sandbox_base / "Data" / "Checklists_and_Resources" / "Set_Pack_Odds.json"
    db_path = sandbox_base / "Cache" / "Sales_and_Market" / "valuation_cache.sqlite3"
    notif_csv = sandbox_base / "Logs" / "Notifications_History.csv"

    # 1. Pytest isolation (TABULAS_TEST_VAULT_DIR) still blocks auto-resolved GDrive
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("APP_MODE", "sandbox")
    assert pack_odds_engine.get_slabsquatch_gdrive_dir() is None

    # 2. In APP_MODE=sandbox without TABULAS_TEST_VAULT_DIR, load_pricing_policy watched_gdrive_dir is allowed
    monkeypatch.delenv("TABULAS_TEST_VAULT_DIR", raising=False)
    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", sandbox_base, raising=False)
    monkeypatch.setattr(
        pricing_policy,
        "load_pricing_policy",
        lambda: {"slabsquatch_automation": {"watched_gdrive_dir": str(gdrive_dir)}},
    )
    resolved_gd = pack_odds_engine.get_slabsquatch_gdrive_dir()
    assert resolved_gd == gdrive_dir

    # 3. Seed a matching breakdown + matching pending stub + >48h pending stub inside GDrive
    txt_file = gdrive_dir / "20261209_2026_Topps_Chrome_Update_Early_Access_Production_N.txt"
    txt_file.write_text("Base production: ~145,000 ea\nGold /50\n", encoding="utf-8")

    now_dt = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    old_ts = (now_dt - timedelta(hours=60)).isoformat(timespec="seconds")

    matched_stub = gdrive_dir / "pending_2026_topps_chrome_update_baseball.json"
    matched_stub_raw = json.dumps(
        {
            "set_name": "2026 Topps Chrome Update Baseball",
            "post_title": "2026 Topps Chrome Update Print Runs",
            "post_url": "https://slabsquatch.substack.com/p/2026-topps-chrome-update",
            "received_at": old_ts,
            "has_spreadsheet": False,
        }
    )
    matched_stub.write_text(matched_stub_raw, encoding="utf-8")

    stale_stub = gdrive_dir / "pending_2026_bowman_draft.json"
    stale_stub_raw = json.dumps(
        {
            "set_name": "2026 Bowman Draft",
            "post_title": "2026 Bowman Draft Print Runs",
            "post_url": "https://slabsquatch.substack.com/p/2026-bowman-draft",
            "received_at": old_ts,
            "has_spreadsheet": False,
        }
    )
    stale_stub.write_text(stale_stub_raw, encoding="utf-8")

    # Set checklist so filename normalizes to "2026 Topps Chrome Update Baseball"
    chk_dir = sandbox_base / "Data" / "Checklists_and_Resources" / "Set_Checklists"
    chk_dir.mkdir(parents=True, exist_ok=True)
    (chk_dir / "2026_Topps_Chrome_Update_Baseball.csv").write_text(
        "Set,Subset,Card_Number,Player\n2026 Topps Chrome Update Baseball,Base,1,Test Player\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg, "SET_CHECKLISTS_DIR", chk_dir, raising=False)
    monkeypatch.setattr(cfg, "get_set_checklists_read_dirs", lambda: [chk_dir])

    scan_res = pack_odds_engine.scan_and_ingest_slabsquatch_folder(
        imports_dir=local_imports,
        gdrive_dir=gdrive_dir,
        store_path=store_path,
        db_path=db_path,
        notifications_csv=notif_csv,
        now=now_dt,
    )

    assert scan_res["success"] is True
    assert scan_res["gdrive_scanned"] is True
    assert scan_res["gdrive_read_only"] is True
    assert scan_res["files_ingested"] == 1

    # GDrive stubs must NOT be moved, deleted, or rewritten in sandbox mode
    assert matched_stub.is_file()
    assert stale_stub.is_file()
    assert matched_stub.read_text(encoding="utf-8") == matched_stub_raw
    assert stale_stub.read_text(encoding="utf-8") == stale_stub_raw
    assert not (gdrive_dir / "resolved").exists()

    # Ingested set stored in isolated Sandbox store
    store = pack_odds_engine.load_pack_odds_store(store_path=store_path)
    assert "2026 topps chrome update baseball" in store["sets"]


def test_slabsquatch_filename_normalization_and_admin_skip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(tmp_path / "vault"))
    known_sets = [
        "2026 Topps Chrome Update Baseball",
        "2025-26 Stadium Club Basketball",
        "2026-27 Topps Chrome Formula 1 Racing",
    ]

    assert (
        pack_odds_engine._infer_canonical_set_name_from_slabsquatch_source(
            "20261209_2026_Topps_Chrome_Update_Early_Access_Production_N.txt",
            known_sets=known_sets,
        )
        == "2026 Topps Chrome Update Baseball"
    )
    assert (
        pack_odds_engine._infer_canonical_set_name_from_slabsquatch_source(
            "20261128_2025_26_Stadium_Club_NBA_Deep_Dive.txt",
            known_sets=known_sets,
        )
        == "2025-26 Stadium Club Basketball"
    )
    # Fallback when no local checklist exists yet
    assert (
        pack_odds_engine._infer_canonical_set_name_from_slabsquatch_source(
            "20261128_2025_26_Stadium_Club_NBA_Deep_Dive.txt",
            known_sets=[],
        )
        == "2025-26 Stadium Club Basketball"
    )
    assert (
        pack_odds_engine._infer_canonical_set_name_from_slabsquatch_source(
            "20261209_2026_27_Topps_Chrome_F1_Print_Runs.txt",
            known_sets=[],
        )
        == "2026-27 Topps Chrome Formula 1 Racing"
    )

    # Admin files skipped during folder scan and never pollute Set_Pack_Odds.json
    imports_dir = tmp_path / "SlabSquatch_Imports"
    imports_dir.mkdir(parents=True, exist_ok=True)
    store_path = tmp_path / "Set_Pack_Odds.json"
    db_path = tmp_path / "val.sqlite3"

    (imports_dir / "20261201_Substack_verification_code.txt").write_text(
        "Your Substack verification code is 123456.\n", encoding="utf-8"
    )
    (imports_dir / "20261202_Substack_payment_receipt.txt").write_text(
        "Payment receipt for your subscription.\n", encoding="utf-8"
    )
    (imports_dir / "20261203_Sign_in_to_Substack.txt").write_text(
        "Click to sign in to Substack.\n", encoding="utf-8"
    )
    (imports_dir / "20261128_2025_26_Stadium_Club_NBA_Deep_Dive.txt").write_text(
        "Base production: ~95,000 ea\n", encoding="utf-8"
    )

    scan = pack_odds_engine.scan_and_ingest_slabsquatch_folder(
        imports_dir=imports_dir,
        include_gdrive=False,
        store_path=store_path,
        db_path=db_path,
    )
    assert scan["success"] is True
    assert scan["files_scanned"] == 4
    assert scan["files_ingested"] == 1
    assert scan["files_skipped_admin"] == 3

    store = pack_odds_engine.load_pack_odds_store(store_path=store_path)
    assert list(store["sets"].keys()) == ["2025-26 stadium club basketball"]


def test_gemini_pricing_rates_402_surfacing_and_reset_circuit_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Verify updated Gemini 4 pricing rates
    h_rates = valuation_ai_pipeline._MODEL_PRICING_PER_M_TOKENS["gemini-4-hydrogen"]
    n_rates = valuation_ai_pipeline._MODEL_PRICING_PER_M_TOKENS["gemini-4-neon"]
    assert h_rates["input"] == 1.50
    assert h_rates["cached_input"] == 0.075
    assert h_rates["output"] == 7.50
    assert h_rates["thought"] == 7.50
    assert n_rates["input"] == 3.00
    assert n_rates["cached_input"] == 0.15
    assert n_rates["output"] == 15.00
    assert n_rates["thought"] == 15.00

    # 2. Isolated HTTP server verifying 402 surfacing & POST /api/valuation/ai-reset-circuit
    base = tmp_path / "hub_402"
    (base / "Data" / "Inventory_Management").mkdir(parents=True, exist_ok=True)
    (base / "Data" / "Settings").mkdir(parents=True, exist_ok=True)
    (base / "Cache" / "Sales_and_Market").mkdir(parents=True, exist_ok=True)
    (base / "Logs" / "Logs").mkdir(parents=True, exist_ok=True)
    inv_file = base / "Data" / "Inventory_Management" / "Inventory.csv"
    pd.DataFrame(
        [
            {
                "SKU": "4020001",
                "Set": "2026 Topps Baseball",
                "Subset": "Base",
                "Card_Number": "1",
                "Player": "Aaron Judge",
                "Raw_Price": "5.00",
                "Rec_Sale_Price": "7.99",
            }
        ]
    ).to_csv(inv_file, index=False, encoding="utf-8-sig")

    val_db = base / "Cache" / "Sales_and_Market" / "valuation_cache.sqlite3"
    vault_dir = tmp_path / "vault_402"
    vault_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("APP_MODE", "sandbox")
    monkeypatch.setattr(cfg, "SANDBOX_DATA_DIR", base, raising=False)
    monkeypatch.setattr(cfg, "INVENTORY_FILE", inv_file, raising=False)
    monkeypatch.setattr(hub, "INVENTORY_FILE", inv_file, raising=False)
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", val_db, raising=False)
    monkeypatch.setattr(hub, "_DEFAULT_AI_COMP_TRANSPORT", lambda _req: {"status_code": 402}, raising=False)
    monkeypatch.setattr(pricing_policy, "POLICY_FILE", base / "Data" / "Settings" / "pricing_policy.json", raising=False)

    sv.set_secret("GEMINI_API_KEY", "AIzaMockGemini402TestKey")
    vision_grader.reset_billing_circuit(None)

    server = ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    def _req(method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as he:
            return he.code, json.loads(he.read().decode("utf-8"))

    try:
        st_402, res_402 = _req(
            "POST",
            "/api/valuation/ai-deep-comp",
            {"sku": "4020001", "model_id": "gemini-4-hydrogen", "thinking_level": "high", "persist": False},
        )
        assert st_402 == 402
        assert res_402["ok"] is False
        assert res_402["billing_circuit_open"] is True
        assert "402" in res_402["billing_circuit_reason"]

        st_bud, res_bud = _req("GET", "/api/valuation/ai-budget")
        assert st_bud == 200
        assert res_bud["billing_circuit_open"] is True
        assert res_bud["billing_circuit_reason"]

        st_q, res_q = _req("GET", "/api/valuation/v2/quotas")
        assert st_q == 200
        assert res_q["billing_circuit_open"] is True
        assert res_q["ai_budget"]["billing_circuit_open"] is True

        st_rst, res_rst = _req("POST", "/api/valuation/ai-reset-circuit", {"provider": "gemini"})
        assert st_rst == 200
        assert res_rst["ok"] is True
        assert res_rst["billing_circuit_open"] is False

        st_bud2, res_bud2 = _req("GET", "/api/valuation/ai-budget")
        assert st_bud2 == 200
        assert res_bud2["billing_circuit_open"] is False
        assert res_bud2["billing_circuit_reason"] == ""
    finally:
        vision_grader.reset_billing_circuit(None)
        server.shutdown()
        server.server_close()
