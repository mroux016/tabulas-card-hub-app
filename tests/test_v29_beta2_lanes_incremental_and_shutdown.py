from __future__ import annotations

import concurrent.futures
import json
import os
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import cv2
import numpy as np
import pytest


def test_api_lanes_lock_free_under_25ms_with_slow_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    1. GET /api/lanes must respond in <25ms across 20 concurrent requests even while
       the background lanes probe is blocked/slow (simulated 2.5s stall).
    """
    import launch_tabulas_hub as hub

    # Seed an initial fast snapshot so RAM cache is warm, then simulate a 2.5s slow probe
    slow_started = threading.Event()
    release_slow = threading.Event()

    def _slow_probe() -> dict:
        slow_started.set()
        release_slow.wait(timeout=2.5)
        return {
            "lanes": {"slot_1": {"status": "RUNNING", "job_type": "rebuild_prototypes"}},
            "logs": {"slot_1": "rebuilding..."},
            "inline_tasks": [],
            "background_tasks": [],
            "active_processes": [],
            "resumable_checkpoints": [],
            "cloudflare_alert": {"needed": False, "ts": 0.0, "alert_id": "", "reason": "", "proxy_profile": "", "lane": ""},
            "active_queue_summary": {},
            "runLogFiles": [],
        }

    # Pre-seed atomic RAM snapshot
    seed_payload = hub._build_empty_lanes_snapshot()
    seed_payload["lanes"] = {"slot_1": {"status": "RUNNING", "job_type": "rebuild_prototypes"}}
    seed_payload["revision"] = "ln-seed-fast"
    monkeypatch.setattr(hub, "_LANES_SNAPSHOT_PAIR", ("ln-seed-fast", seed_payload))
    monkeypatch.setattr(hub, "_get_live_lanes_and_logs", _slow_probe)
    monkeypatch.setattr(hub, "_compute_lanes_revision", lambda: "ln-seed-fast")

    # Start the Hub's _QuietThreadingHTTPServer (request_queue_size=64) on an ephemeral port
    server = hub._QuietThreadingHTTPServer(("127.0.0.1", 0), hub._TabulasPythonApiAndReactHandler)
    port = int(server.server_address[1])
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        hub.wake_lanes_snapshot_refresher()
        slow_started.wait(timeout=1.5)

        import http.client

        def _hit_once(_idx: int) -> tuple[int, float, dict]:
            t0 = time.perf_counter()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
            try:
                conn.request("GET", "/api/lanes")
                resp = conn.getresponse()
                status = int(resp.status)
                body = json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return status, elapsed_ms, body

        # Warmup one request to initialize handler/socket stack
        st_w, _, _ = _hit_once(-1)
        assert st_w == 200

        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
            futs = [pool.submit(_hit_once, i) for i in range(20)]
            results = [f.result(timeout=3.0) for f in futs]

        assert len(results) == 20
        for status, elapsed_ms, body in results:
            assert status == 200
            assert "lanes" in body
            assert elapsed_ms < 25.0, f"GET /api/lanes took {elapsed_ms:.2f}ms (expected <25ms)"
    finally:
        release_slow.set()
        hub.stop_lanes_snapshot_refresher()
        server.shutdown()
        server.server_close()


def test_rebuild_prototypes_incremental_reuses_unchanged_sets_zero_decodes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    2. rebuild_prototype_composites(incremental=True) with unchanged set folders must
       reuse existing generation vectors in <500ms with 0 JPEG re-decodes (both with
       persisted fingerprints and via generation >= 1 mtime bootstrap).
    """
    import Core.prototype_composites as pc

    base_dir = tmp_path / "hub_base"
    set_lib_dir = tmp_path / "set_lib"
    ref_set_dir = set_lib_dir / "Reference_Library" / "2025 Topps Chrome"
    ref_set_dir.mkdir(parents=True, exist_ok=True)
    checklist_csv = base_dir / "Data" / "Master_Checklist.csv"
    checklist_csv.parent.mkdir(parents=True, exist_ok=True)
    checklist_csv.write_text(
        "Set,Subset_Parallel,Card_Number,Player,Team,Print_Run,Attributes\n"
        "2025 Topps Chrome,Base,1,Shohei Ohtani,Los Angeles Dodgers,,\n",
        encoding="utf-8",
    )

    # Create a valid synthetic front + back JPEG template pair using canonical naming
    from Core.config import build_template_image_filenames
    img_f = np.full((180, 128, 3), (40, 110, 210), dtype=np.uint8)
    cv2.rectangle(img_f, (12, 12), (116, 168), (240, 240, 240), 4)
    img_b = np.full((180, 128, 3), (200, 195, 185), dtype=np.uint8)
    f_name, b_name = build_template_image_filenames("2025 Topps Chrome", "Base", "1", "Shohei Ohtani", "1001")
    f_path = ref_set_dir / f_name
    b_path = ref_set_dir / b_name
    ok_f, buf_f = cv2.imencode(".jpg", img_f)
    ok_b, buf_b = cv2.imencode(".jpg", img_b)
    assert ok_f and ok_b
    f_path.write_bytes(buf_f.tobytes())
    b_path.write_bytes(buf_b.tobytes())

    pc.clear_prototype_memory_cache()
    res1 = pc.rebuild_prototype_composites(
        incremental=False,
        base_dir=base_dir,
        set_library_dir=set_lib_dir,
        checklist_path=checklist_csv,
    )
    assert res1["generation"] >= 1
    assert res1["proto_cards_count"] >= 1

    # Spy on _imread_unicode_bgr to verify 0 JPEG decodes on incremental run
    decode_calls = []
    orig_imread = pc._imread_unicode_bgr

    def _spy_imread(p: Path):
        decode_calls.append(str(p))
        return orig_imread(p)

    monkeypatch.setattr(pc, "_imread_unicode_bgr", _spy_imread)

    t0 = time.perf_counter()
    res2 = pc.rebuild_prototype_composites(
        incremental=True,
        base_dir=base_dir,
        set_library_dir=set_lib_dir,
        checklist_path=checklist_csv,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert len(decode_calls) == 0, f"Expected 0 JPEG decodes, got {len(decode_calls)}"
    assert elapsed_ms < 500.0, f"Incremental skip took {elapsed_ms:.1f}ms (expected <500ms)"
    assert res2.get("skipped_unchanged") is True
    assert res2["proto_cards_count"] == res1["proto_cards_count"]

    # Also verify mtime-bootstrap path for legacy generation: 1 without saved fingerprints
    active_p = pc.get_prototypes_dir(base_dir) / "prototypes_active.json"
    active_obj = json.loads(active_p.read_text(encoding="utf-8"))
    active_obj.pop("set_folder_fingerprints", None)
    active_p.write_text(json.dumps(active_obj, indent=2), encoding="utf-8")
    meta_p = pc.get_prototypes_dir(base_dir) / active_obj["meta_filename"]
    meta_obj = json.loads(meta_p.read_text(encoding="utf-8"))
    meta_obj.pop("set_folder_fingerprints", None)
    meta_p.write_text(json.dumps(meta_obj, indent=2), encoding="utf-8")
    pc.clear_prototype_memory_cache()

    t1 = time.perf_counter()
    res3 = pc.rebuild_prototype_composites(
        incremental=True,
        base_dir=base_dir,
        set_library_dir=set_lib_dir,
        checklist_path=checklist_csv,
    )
    elapsed_boot_ms = (time.perf_counter() - t1) * 1000.0
    assert len(decode_calls) == 0, f"Expected 0 JPEG decodes on bootstrap, got {len(decode_calls)}"
    assert elapsed_boot_ms < 500.0, f"Bootstrap incremental skip took {elapsed_boot_ms:.1f}ms"
    assert res3.get("skipped_unchanged") is True


def test_migrate_legacy_plaintext_keys_under_100ms_explicit_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    3. migrate_legacy_plaintext_keys() must complete in <100ms and strictly scan
       explicit config files (config.json, .env, Data/Settings/*.json) without
       walking Cache/ or Logs/.
    """
    import Core.secret_vault as sv

    vault_dir = tmp_path / "vault"
    vault_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))

    # Explicit config files that SHOULD be migrated
    settings_dir = tmp_path / "Data" / "Settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    settings_json = settings_dir / "keys.json"
    settings_json.write_text(json.dumps({"CARDSIGHT_API_KEY": "cs_test_mig_123"}), encoding="utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text("GEMINI_API_KEY=gem_test_mig_456\nOTHER_VAR=keep\n", encoding="utf-8")

    # Populate Cache/ with hundreds of JSON files that MUST NOT be walked
    cache_dir = tmp_path / "Cache" / "Noise"
    cache_dir.mkdir(parents=True, exist_ok=True)
    for i in range(300):
        (cache_dir / f"item_{i}.json").write_text(
            json.dumps({"EBAY_CLIENT_SECRET": f"should_not_scan_{i}"}),
            encoding="utf-8",
        )

    t0 = time.perf_counter()
    res = sv.migrate_legacy_plaintext_keys(base_dir=tmp_path)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 100.0, f"migrate_legacy_plaintext_keys took {elapsed_ms:.1f}ms (expected <100ms)"
    assert res["migrated_count"] == 2
    assert set(res["migrated_keys"]) == {"CARDSIGHT_API_KEY", "GEMINI_API_KEY"}
    assert sv.get_secret("CARDSIGHT_API_KEY").reveal() == "cs_test_mig_123"
    assert sv.get_secret("GEMINI_API_KEY").reveal() == "gem_test_mig_456"
    assert "cs_test_mig_123" not in settings_json.read_text(encoding="utf-8")
    assert "gem_test_mig_456" not in env_file.read_text(encoding="utf-8")
    # Cache/ must remain completely unscanned/unmodified
    assert "should_not_scan_0" in (cache_dir / "item_0.json").read_text(encoding="utf-8")


def test_updater_semver_downgrade_guard_rejects_v025_beta8(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    4. Updater semver guard must read Core.app_version.APP_VERSION (never 0.0.0)
       and reject applying v0.25.0-beta.8 when local version is 0.29.0-beta.2.
    """
    import updater

    monkeypatch.setattr(updater, "_resolve_live_app_version", lambda: "0.29.0-beta.2")
    assert updater.is_newer_release_version("v0.25.0-beta.8", "0.29.0-beta.2") is False
    assert updater.is_newer_release_version("v0.29.0-beta.2", "0.29.0-beta.2") is False
    assert updater.is_newer_release_version("v0.29.0-beta.3", "0.29.0-beta.2") is True

    res = updater.apply_github_release_update(
        {
            "tag_name": "v0.25.0-beta.8",
            "latest_version": "0.25.0-beta.8",
            "zip_asset_api_url": "https://example.invalid/release.zip",
            "checksum_asset_api_url": "https://example.invalid/SHA256SUMS.txt",
        },
        app_root=tmp_path,
        config={},
        busy_checker=lambda: (False, ""),
        cache_dir=tmp_path / "Cache",
        registry_path=tmp_path / "version_registry.json",
    )
    assert res["success"] is False
    assert res["aborted"] is True
    assert res["reason"] == "downgrade_blocked"
    assert res["current_version"] == "0.29.0-beta.2"
    assert res["candidate_version"] == "0.25.0-beta.8"

    # Backup helper must never produce pre_update_v0.0.0
    (tmp_path / "dummy.py").write_text("x = 1\n", encoding="utf-8")
    b_zip = updater._create_pre_update_backup_zip(tmp_path, tmp_path / "backups", "0.0.0")
    assert "pre_update_v0.29.0-beta.2_" in b_zip.name
    assert "0.0.0" not in b_zip.name
