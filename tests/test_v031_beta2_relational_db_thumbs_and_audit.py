from __future__ import annotations

import csv
import http.server
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from PIL import Image

import Core.catalog_db as catalog_db
import Core.config as core_config
import Core.database as core_database
import Core.inventory_db as inventory_db
import launch_tabulas_hub as hub


def _start_ephemeral_server(monkeypatch: pytest.MonkeyPatch, tmp_iso: Path) -> tuple[http.server.ThreadingHTTPServer, str]:
    base = tmp_iso / "Hub"
    set_lib = tmp_iso / "Set_Library"
    inv_file = base / "Data" / "Inventory_Management" / "Inventory.csv"
    val_db = base / "Cache" / "System" / "valuation_cache.sqlite3"
    ref_dir = set_lib / "Reference_Library"
    ref_dir.mkdir(parents=True, exist_ok=True)
    (base / "Cache" / "Ref_Thumbs").mkdir(parents=True, exist_ok=True)
    (base / "Cache" / "System").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(hub, "INVENTORY_FILE", inv_file, raising=False)
    monkeypatch.setattr(hub, "CACHE_SYSTEM_DIR", base / "Cache" / "System", raising=False)
    monkeypatch.setattr(hub, "REFERENCE_TEMPLATES_DIR", ref_dir, raising=False)
    monkeypatch.setattr(hub, "_DEFAULT_VALUATION_DB_PATH", val_db, raising=False)
    monkeypatch.setattr(hub, "_INV_DF_MEM_CACHE", {"path": "", "mtime": -1.0, "df": None}, raising=False)
    monkeypatch.setattr(hub, "_INV_MEM_CACHE", {"path": "", "mtime": -1.0, "rows": None}, raising=False)

    # Ensure template resolver returns isolated ref_dir
    import Core.review_api_helpers as rah

    monkeypatch.setattr(rah, "_resolve_live_reference_templates_dir", lambda: ref_dir)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


def _http_req(
    base_url: str,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def _seed_inventory_rows(rows: list[dict[str, str]]) -> Path:
    df = pd.DataFrame(rows)
    for col in core_database.EFFECTIVE_INVENTORY_COLUMNS:
        if col not in df.columns:
            df[col] = ""
    df = df[core_database.EFFECTIVE_INVENTORY_COLUMNS]
    core_database.save_inventory_df(df, allow_mass_delete=True)
    return core_database.get_live_inventory_csv_path()


def _write_large_2026_topps_checklist(chk_dir: Path, total_rows: int = 6200) -> Path:
    chk_dir.mkdir(parents=True, exist_ok=True)
    csv_p = chk_dir / "2026_Topps_Baseball.csv"
    fieldnames = ["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes", "TCDB_CID"]
    with open(csv_p, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        # First 5,500 rows are filler Base / Insert cards so target rows sit strictly AFTER row 5,500
        for i in range(1, 5501):
            w.writerow({
                "Set": "2026 Topps Baseball",
                "Subset": "Base" if i <= 350 else "Filler Insert",
                "Card Number": str(i),
                "Player": f"Player {i}",
                "Team": "Test Team",
                "Print Run": "",
                "Attributes": "",
                "TCDB_CID": f"100{i}",
            })
        # Target rows placed strictly after row 5,500 (would have been truncated by old LIMIT 5000!)
        w.writerow({
            "Set": "2026 Topps Baseball",
            "Subset": "Flagship Collection Chrome (Series Two)",
            "Card Number": "74",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "",
            "Attributes": "",
            "TCDB_CID": "990074",
        })
        w.writerow({
            "Set": "2026 Topps Baseball",
            "Subset": "Flagship Collection (Series One)",
            "Card Number": "4",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Print Run": "",
            "Attributes": "",
            "TCDB_CID": "990004",
        })
        w.writerow({
            "Set": "2026 Topps Baseball",
            "Subset": "1991 Topps Baseball 35th Anniversary (Series Two)",
            "Card Number": "91B2-5",
            "Player": "Bobby Witt Jr.",
            "Team": "Kansas City Royals",
            "Print Run": "",
            "Attributes": "",
            "TCDB_CID": "990091",
        })
        w.writerow({
            "Set": "2026 Topps Baseball",
            "Subset": "Rainbow Foil (Series One)",
            "Card Number": "12",
            "Player": "Juan Soto",
            "Team": "New York Mets",
            "Print Run": "",
            "Attributes": "",
            "TCDB_CID": "990012",
        })
        for i in range(5505, total_rows + 1):
            w.writerow({
                "Set": "2026 Topps Baseball",
                "Subset": "Tail Parallel",
                "Card Number": f"T-{i}",
                "Player": f"Tail Player {i}",
                "Team": "Test Team",
                "Print Run": "99",
                "Attributes": "SN",
                "TCDB_CID": f"200{i}",
            })
    return csv_p


def test_1_independent_wal_locks_catalog_locked_does_not_block_inventory_patch(
    _global_pytest_prod_write_firewall: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Holding BEGIN IMMEDIATE write lock on catalog.sqlite3 MUST NOT block PATCH /api/inventory/<sku>."""
    _seed_inventory_rows([
        {
            "SKU": "1019384",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Baseball",
            "Subset": "Base",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Print Run": "",
            "Raw_Price": "2.00",
            "Rec_Sale_Price": "3.00",
        }
    ])
    cat_db = catalog_db.ensure_catalog_schema()
    lock_conn = sqlite3.connect(str(cat_db), timeout=10.0, isolation_level=None)
    lock_conn.execute("PRAGMA journal_mode=WAL;")
    lock_conn.execute("PRAGMA busy_timeout=5000;")

    srv, base_url = _start_ephemeral_server(monkeypatch, _global_pytest_prod_write_firewall)
    try:
        lock_conn.execute("BEGIN IMMEDIATE")
        lock_conn.execute(
            "INSERT INTO sets(set_name, set_key, set_slug, row_count) VALUES(?,?,?,?)",
            ("Lock Test Set", "locktestset", "Lock_Test_Set", 0),
        )
        t0 = time.perf_counter()
        st, _, raw = _http_req(
            base_url,
            "PATCH",
            "/api/inventory/1019384",
            {"updates": {"Hold_Tag": "PC"}, "manual_subset_override": True},
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        body = json.loads(raw.decode("utf-8"))
        assert st == 200 and body.get("ok") is True, body
        assert body["row"]["Hold_Tag"] == "PC"
        assert elapsed_ms < 500.0, f"Inventory PATCH stalled behind catalog lock: {elapsed_ms:.1f}ms"
    finally:
        try:
            lock_conn.execute("ROLLBACK")
        except Exception:
            pass
        lock_conn.close()
        srv.shutdown()
        srv.server_close()


def test_2_stale_csv_non_clobber_after_patch_and_valuation_refresh(
    _global_pytest_prod_write_firewall: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PATCH Print Run (before 5s CSV flush), then POST /api/valuation/price-cards -> Print Run survives!"""
    inv_csv = _seed_inventory_rows([
        {
            "SKU": "1019384",
            "Status": "In Stock",
            "Hold_Tag": "For Sale",
            "Set": "2026 Topps Baseball",
            "Subset": "Gold Foil",
            "Card Number": "42",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
            "Print Run": "",
            "Raw_Price": "5.00",
            "Rec_Sale_Price": "7.00",
        }
    ])
    srv, base_url = _start_ephemeral_server(monkeypatch, _global_pytest_prod_write_firewall)
    try:
        st_p, _, raw_p = _http_req(
            base_url,
            "PATCH",
            "/api/inventory/1019384",
            {"updates": {"Print Run": "50"}, "confirm_deviation": True},
        )
        assert st_p == 200, raw_p.decode("utf-8", errors="replace")
        # Confirm stale Inventory.csv still does NOT yet have "50" (flush is debounced 5s)
        stale_df = pd.read_csv(inv_csv, dtype=str, keep_default_na=False)
        assert stale_df.loc[stale_df["SKU"] == "1019384", "Print Run"].iloc[0] == ""

        # Immediately run instant offline valuation refresh
        st_v, _, raw_v = _http_req(
            base_url,
            "POST",
            "/api/valuation/price-cards",
            {
                "skus": ["1019384"],
                "offline_only": True,
                "instant": True,
                "persist": True,
            },
        )
        body_v = json.loads(raw_v.decode("utf-8"))
        assert st_v == 200 and body_v.get("ok") is True, body_v

        # Verify Print Run "50" survived in authoritative inventory.sqlite3
        row_db = inventory_db.get_inventory_row_by_sku("1019384")
        assert row_db is not None
        assert row_db["Print Run"] == "50"

        # Force CSV flush and verify Print Run "50" persisted into Inventory.csv
        inventory_db.flush_inventory_csv_mirror(force=True, inv_path=inv_csv)
        flushed_df = pd.read_csv(inv_csv, dtype=str, keep_default_na=False)
        assert flushed_df.loc[flushed_df["SKU"] == "1019384", "Print Run"].iloc[0] == "50"
    finally:
        srv.shutdown()
        srv.server_close()


def test_3_template_thumbnails_webp_cache_etag_304_and_traversal_block(
    _global_pytest_prod_write_firewall: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/templates/thumb & ?thumb=1 serve cached <30KB WebP, 304 ETag, and block traversal."""
    iso = _global_pytest_prod_write_firewall
    ref_dir = iso / "Set_Library" / "Reference_Library" / "2026_Topps_Baseball"
    ref_dir.mkdir(parents=True, exist_ok=True)
    big_img_path = ref_dir / "sample_big.jpg"
    img = Image.new("RGB", (900, 1260), color=(35, 110, 195))
    img.save(big_img_path, format="JPEG", quality=95)

    thumbs_dir = iso / "Hub" / "Cache" / "Ref_Thumbs"
    srv, base_url = _start_ephemeral_server(monkeypatch, iso)
    try:
        st, hdrs, data = _http_req(
            base_url,
            "GET",
            "/api/templates/thumb?path=/static/templates/2026_Topps_Baseball/sample_big.jpg&w=240",
        )
        assert st == 200
        assert hdrs.get("content-type") == "image/webp"
        assert "max-age=86400" in hdrs.get("cache-control", "")
        assert hdrs.get("etag")
        assert 0 < len(data) < 30 * 1024, f"Expected <30KB WebP, got {len(data)} bytes"
        assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"

        cached_files = list(thumbs_dir.glob("*.webp"))
        assert len(cached_files) == 1

        # Matching If-None-Match returns 304
        st_304, _, data_304 = _http_req(
            base_url,
            "GET",
            "/api/templates/thumb?path=2026_Topps_Baseball/sample_big.jpg&w=240",
            headers={"If-None-Match": hdrs["etag"]},
        )
        assert st_304 == 304
        assert data_304 == b""

        # /static/templates/<rel>?thumb=1&w=240 also works
        st_alt, hdrs_alt, data_alt = _http_req(
            base_url,
            "GET",
            "/static/templates/2026_Topps_Baseball/sample_big.jpg?thumb=1&w=240",
        )
        assert st_alt == 200
        assert hdrs_alt.get("content-type") == "image/webp"
        assert data_alt == data

        # Path traversal blocked
        st_trav, _, _ = _http_req(
            base_url,
            "GET",
            "/api/templates/thumb?path=../../secret.jpg&w=240",
        )
        assert st_trav in (400, 403, 404)
    finally:
        srv.shutdown()
        srv.server_close()


def test_4_audit_over_6000_rows_zero_false_unmatched_parallel_and_series_stripped_fallback(
    _global_pytest_prod_write_firewall: Path,
) -> None:
    """Checklist with >6,000 rows MUST NOT truncate at 5,000; series_stripped_key fallback matches."""
    iso = _global_pytest_prod_write_firewall
    chk_dir = iso / "Hub" / "Data" / "Checklists_and_Resources" / "Set_Checklists"
    _write_large_2026_topps_checklist(chk_dir, total_rows=6200)

    # Confirm catalog_db returns ALL 6,200 rows with no LIMIT 5000 cap
    all_rows = catalog_db.query_checklist_rows_for_card_catalog("2026 Topps Baseball", card_number="", limit=None)
    assert len(all_rows) == 6200

    inv_rows = [
        {
            "SKU": "2000001",
            "Status": "In Stock",
            "Set": "2026 Topps Baseball",
            "Subset": "Flagship Collection Chrome (Series Two)",
            "Card Number": "74",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
        },
        {
            "SKU": "2000002",
            "Status": "In Stock",
            "Set": "2026 Topps Baseball",
            "Subset": "Flagship Collection (Series One)",
            "Card Number": "4",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
        },
        {
            "SKU": "2000003",
            "Status": "In Stock",
            "Set": "2026 Topps Baseball",
            "Subset": "1991 Topps Baseball 35th Anniversary (Series Two)",
            "Card Number": "91B2-5",
            "Player": "Bobby Witt Jr.",
            "Team": "Kansas City Royals",
        },
        {
            # Missing "(Series One)" qualifier — must match via series_stripped_subset_key fallback!
            "SKU": "2000004",
            "Status": "In Stock",
            "Set": "2026 Topps Baseball",
            "Subset": "Rainbow Foil",
            "Card Number": "12",
            "Player": "Juan Soto",
            "Team": "New York Mets",
        },
    ]
    _seed_inventory_rows(inv_rows)

    res = core_database.audit_inventory_attributes_against_checklist(apply_fixes=False)
    assert res["ok"] is True
    assert res["scanned"] == 4
    unmatched = [m for m in res["mismatches"] if m.get("unmatched_parallel")]
    assert len(unmatched) == 0, f"Unexpected false unmatched_parallel flags: {unmatched}"
    assert res["mismatch_count"] == 0


def test_5_confirm_audit_and_dismiss_skus_skip_reflagging(
    _global_pytest_prod_write_firewall: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PATCH confirm_audit=True & POST dismiss-skus stamp Audit_Confirmed_At, update cache, skip re-audit."""
    iso = _global_pytest_prod_write_firewall
    chk_dir = iso / "Hub" / "Data" / "Checklists_and_Resources" / "Set_Checklists"
    _write_large_2026_topps_checklist(chk_dir, total_rows=6200)

    _seed_inventory_rows([
        {
            "SKU": "3000001",
            "Status": "In Stock",
            "Set": "2026 Topps Baseball",
            "Subset": "Nonexistent Custom Parallel",
            "Card Number": "74",
            "Player": "Shohei Ohtani",
            "Team": "Los Angeles Dodgers",
        },
        {
            "SKU": "3000002",
            "Status": "In Stock",
            "Set": "2026 Topps Baseball",
            "Subset": "Another Custom Parallel",
            "Card Number": "4",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
        },
    ])

    aud_1 = core_database.audit_inventory_attributes_against_checklist(apply_fixes=False)
    assert aud_1["mismatch_count"] == 2
    audit_cache = iso / "Hub" / "Cache" / "System" / "last_attribute_audit.json"
    audit_cache.write_text(json.dumps(aud_1, indent=2), encoding="utf-8")

    srv, base_url = _start_ephemeral_server(monkeypatch, iso)
    try:
        # 1. Confirm SKU 3000001 via PATCH confirm_audit=True
        st_p, _, raw_p = _http_req(
            base_url,
            "PATCH",
            "/api/inventory/3000001",
            {"updates": {"Hold_Tag": "PC"}, "confirm_audit": True, "manual_subset_override": True},
        )
        body_p = json.loads(raw_p.decode("utf-8"))
        assert st_p == 200 and body_p.get("ok") is True, body_p
        assert body_p.get("audit_removed") is True
        assert body_p.get("audit_confirmed_at")
        assert body_p["row"]["Audit_Confirmed_At"] == body_p["audit_confirmed_at"]

        cache_after_1 = json.loads(audit_cache.read_text(encoding="utf-8"))
        assert cache_after_1["mismatch_count"] == 1
        assert [m["sku"] for m in cache_after_1["mismatches"]] == ["3000002"]

        # 2. Dismiss SKU 3000002 via POST /api/inventory/audit-attributes/dismiss-skus
        st_d, _, raw_d = _http_req(
            base_url,
            "POST",
            "/api/inventory/audit-attributes/dismiss-skus",
            {"skus": ["3000002"], "mark_confirmed": True},
        )
        body_d = json.loads(raw_d.decode("utf-8"))
        assert st_d == 200 and body_d.get("ok") is True, body_d
        assert body_d.get("audit_removed") is True
        assert body_d.get("audit_confirmed_at")

        cache_after_2 = json.loads(audit_cache.read_text(encoding="utf-8"))
        assert cache_after_2["mismatch_count"] == 0
        assert cache_after_2["mismatches"] == []

        # 3. Re-run audit -> both confirmed SKUs are skipped!
        aud_2 = core_database.audit_inventory_attributes_against_checklist(apply_fixes=False)
        assert aud_2["mismatch_count"] == 0
        assert aud_2["skipped_confirmed"] == 2
    finally:
        srv.shutdown()
        srv.server_close()


def test_6_prod_write_firewall_blocks_real_prod_sqlite_and_thumbs() -> None:
    """Direct writes to real Prod DBs and Ref_Thumbs MUST raise PYTEST PROD WRITE BLOCKED."""
    targets = [
        Path(r"C:\Tabulas Card Hub\Data\catalog.sqlite3"),
        Path(r"C:\Tabulas Card Hub\Data\inventory.sqlite3"),
        Path(r"C:\Tabulas Card Hub\Data\tabulas_core.sqlite3"),
        Path(r"C:\Tabulas Card Hub\Cache\Ref_Thumbs\probe_240w.webp"),
    ]
    for tgt in targets:
        with pytest.raises(RuntimeError, match="PYTEST PROD WRITE BLOCKED"):
            core_config.assert_pytest_prod_write_blocked(tgt, operation="firewall_test")

    with pytest.raises(RuntimeError, match="PYTEST PROD WRITE BLOCKED"):
        catalog_db.ensure_catalog_schema(db_path=r"C:\Tabulas Card Hub\Data\catalog.sqlite3")
    with pytest.raises(RuntimeError, match="PYTEST PROD WRITE BLOCKED"):
        inventory_db.ensure_inventory_schema(db_path=r"C:\Tabulas Card Hub\Data\inventory.sqlite3")
