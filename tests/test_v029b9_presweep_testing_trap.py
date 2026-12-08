from __future__ import annotations

import csv
import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image


def _save_card_img(path: Path, color: tuple[int, int, int], pattern: str = "solid") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = np.zeros((120, 86, 3), dtype=np.uint8)
    arr[:, :] = color
    if pattern == "stripe":
        arr[20:40, :] = (250, 250, 250)
        arr[70:90, :] = (10, 10, 10)
    elif pattern == "checker":
        arr[::12, :] = (240, 240, 240)
        arr[:, ::12] = (20, 20, 20)
    Image.fromarray(arr, mode="RGB").save(path, format="PNG")


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    vault = tmp_path / "vault"
    set_lib = vault / "Set_Library"
    incoming = set_lib / "Unprocessed_Cards" / "Incoming_Scans"
    batches = set_lib / "Unprocessed_Cards" / "Batches"
    archive = vault / "Archive"
    for d in (vault / "Data", vault / "Cache" / "System", incoming, batches, archive):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault))
    monkeypatch.setenv("CARDS_BASE_DIR", str(vault))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive))
    monkeypatch.setenv("APP_MODE", "prod")
    monkeypatch.delenv("TABULAS_DEBUG_MODE", raising=False)

    import Core.config as cfg

    monkeypatch.setattr(cfg, "BASE_DIR", vault, raising=False)
    monkeypatch.setattr(cfg, "APP_MODE_FILE", vault / "Cache" / "System" / "app_mode.json", raising=False)
    monkeypatch.setattr(cfg, "INPUT_PATH", incoming, raising=False)
    monkeypatch.setattr(cfg, "BATCHES_DIR", batches, raising=False)

    return {
        "vault": vault,
        "incoming": incoming,
        "batches": batches,
    }


def test_testing_batch_trap_prod_vs_debug_vs_sandbox(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.batch_processor as bp
    import Core.review_api_helpers as rah

    incoming = isolated_env["incoming"]
    batches = isolated_env["batches"]

    norm_dir = incoming / "2026_Topps_Normal"
    test_dir = incoming / "2026_Topps___Testing"
    test_ci_dir = incoming / "2026_Bowman___testing_ci"
    for d in (norm_dir, test_dir, test_ci_dir):
        _save_card_img(d / "card_001_F.png", (30, 80, 200))
        _save_card_img(d / "card_001_B.png", (200, 200, 200))

    # 1. Production mode: `___Testing` folders are skipped, never deleted/altered
    import Core.config as cfg
    import Core.scope_staging as ss
    import launch_tabulas_hub as hub

    monkeypatch.setenv("APP_MODE", "prod")
    monkeypatch.delenv("TABULAS_DEBUG_MODE", raising=False)
    assert cfg.is_incoming_batch_visible("2026_Topps_Normal") is True
    assert cfg.is_incoming_batch_visible("2026_Topps___Testing") is False
    assert cfg.is_incoming_batch_visible("2026_Bowman___testing_ci") is False
    found_prod = [b.batch_name for b in bp.discover_incoming_scan_batches(scan_roots=[incoming])]
    assert found_prod == ["2026_Topps_Normal"]
    found_ss_prod = [b["batchName"] for b in ss.discover_incoming_scans_cached(force_refresh=True, scan_roots=[incoming])]
    assert found_ss_prod == ["2026_Topps_Normal"]
    found_hub_prod = [b["batchName"] for b in hub._discover_incoming_scans(force_refresh=True)]
    assert found_hub_prod == ["2026_Topps_Normal"]
    assert test_dir.is_dir() and test_ci_dir.is_dir()

    # Processed-batch helpers also respect the trap in prod mode
    for bn in ("2026_Topps_Normal", "2026_Topps___Testing"):
        bd = batches / bn
        _write_csv(
            bd / "Batch_Inventory_Manifest.csv",
            ["SKU", "Scan_Order", "Set", "Subset_Parallel", "Card_Number", "Player", "Stack_ID", "Stack_Role", "Stack_Count", "Stack_Seq"],
            [{"SKU": "0001", "Scan_Order": "1", "Set": "2026 Topps", "Subset_Parallel": "Base", "Card_Number": "#1", "Player": "Judge", "Stack_ID": "S1", "Stack_Role": "leader", "Stack_Count": "1", "Stack_Seq": "1"}],
        )
        (bd / ".guided_undo_stack.json").write_text(
            json.dumps({"entries": [{"undo_token": f"t_{bn}", "action": "split", "batch": bn, "skus": ["0001"], "created_ts": 1.0}]}),
            encoding="utf-8",
        )
    _, restack_prod = rah.restack_batch_skus(batches, "__ALL__")
    assert restack_prod["batches_processed"] == ["2026_Topps_Normal"]
    _, undo_prod = rah.guided_undo_stack_listing(batches)
    assert [e["batch"] for e in undo_prod["entries"]] == ["2026_Topps_Normal"]

    # 2. Debug mode: `___Testing` folders become visible
    monkeypatch.setenv("TABULAS_DEBUG_MODE", "1")
    found_dbg = sorted(b.batch_name for b in bp.discover_incoming_scan_batches(scan_roots=[incoming]))
    assert found_dbg == ["2026_Bowman___testing_ci", "2026_Topps_Normal", "2026_Topps___Testing"]
    found_ss_dbg = sorted(b["batchName"] for b in ss.discover_incoming_scans_cached(force_refresh=True, scan_roots=[incoming]))
    assert found_ss_dbg == ["2026_Bowman___testing_ci", "2026_Topps_Normal", "2026_Topps___Testing"]
    _, restack_dbg = rah.restack_batch_skus(batches, "__ALL__")
    assert sorted(restack_dbg["batches_processed"]) == ["2026_Topps_Normal", "2026_Topps___Testing"]
    _, undo_dbg = rah.guided_undo_stack_listing(batches)
    assert sorted(e["batch"] for e in undo_dbg["entries"]) == ["2026_Topps_Normal", "2026_Topps___Testing"]

    # 3. Sandbox mode (without debug): `___Testing` folders also become visible
    monkeypatch.delenv("TABULAS_DEBUG_MODE", raising=False)
    monkeypatch.setenv("APP_MODE", "sandbox")
    found_sbx = sorted(b.batch_name for b in bp.discover_incoming_scan_batches(scan_roots=[incoming]))
    assert found_sbx == ["2026_Bowman___testing_ci", "2026_Topps_Normal", "2026_Topps___Testing"]
    found_ss_sbx = sorted(b["batchName"] for b in ss.discover_incoming_scans_cached(force_refresh=True, scan_roots=[incoming]))
    assert found_ss_sbx == ["2026_Bowman___testing_ci", "2026_Topps_Normal", "2026_Topps___Testing"]


def test_front_presweep_clustering_preserves_order_and_logs(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.batch_processor as bp

    monkeypatch.setenv("TABULAS_FORCE_FRONT_PRESWEEP", "1")
    src = isolated_env["incoming"] / "Presweep_Batch"
    out_dir = isolated_env["batches"] / "Presweep_Batch"

    # Create 5 cards in physical scan order:
    # idx 1 & idx 3 = pattern A, idx 2 & idx 5 = pattern B, idx 4 = singleton pattern C
    _save_card_img(src / "scan_001_F.png", (20, 70, 210), pattern="stripe")
    _save_card_img(src / "scan_001_B.png", (180, 180, 180))
    _save_card_img(src / "scan_002_F.png", (220, 170, 30), pattern="checker")
    _save_card_img(src / "scan_002_B.png", (180, 180, 180))
    _save_card_img(src / "scan_003_F.png", (20, 70, 210), pattern="stripe")
    _save_card_img(src / "scan_003_B.png", (180, 180, 180))
    _save_card_img(src / "scan_004_F.png", (40, 190, 70), pattern="solid")
    _save_card_img(src / "scan_004_B.png", (180, 180, 180))
    _save_card_img(src / "scan_005_F.png", (220, 170, 30), pattern="checker")
    _save_card_img(src / "scan_005_B.png", (180, 180, 180))

    units, orphans = bp.pair_scan_folder_inputs(src)
    assert not orphans
    expected_keys = [
        "scan_001_f.png+scan_001_b.png",
        "scan_002_f.png+scan_002_b.png",
        "scan_003_f.png+scan_003_b.png",
        "scan_004_f.png+scan_004_b.png",
        "scan_005_f.png+scan_005_b.png",
    ]
    assert [u.source_key.lower() for u in units] == expected_keys
    original_keys = [u.source_key for u in units]

    logs: list[str] = []

    def _mock_embed(imgs):
        vecs = []
        for idx, _im in enumerate(imgs):
            # Map by unit order in this single chunk
            if idx in (0, 2):
                vecs.append(np.array([1.0, 0.0, 0.0], dtype=np.float32))
            elif idx in (1, 4):
                vecs.append(np.array([0.0, 1.0, 0.0], dtype=np.float32))
            else:
                vecs.append(np.array([0.0, 0.0, 1.0], dtype=np.float32))
        return vecs, "mock_dino"

    res = bp.run_front_presweep(
        units,
        out_dir=out_dir,
        log_cb=logs.append,
        embed_fn=_mock_embed,
        min_cosine=0.94,
    )

    # Scan order preserved
    assert [u.source_key for u in units] == original_keys
    k1, k2, k3, k4, k5 = expected_keys
    assert res[k1] is not None and res[k1] == res[k3]
    assert res[k2] is not None and res[k2] == res[k5]
    assert res[k1] != res[k2]
    assert res[k4] is None  # singleton

    joined_logs = "\n".join(logs)
    assert "Embedding fronts 0/5" in joined_logs
    assert "Embedding fronts 5/5" in joined_logs
    assert "Formed 2 tentative clusters" in joined_logs

    sidecar = bp.load_front_presweep_sidecar(out_dir)
    assert sidecar.get("cluster_count") == 2
    assert bp.lookup_pre_cluster_id(sidecar, source_key=k3) == res[k1]
    assert bp.lookup_pre_cluster_id(sidecar, front_path=str(src / "scan_005_F.png")) == res[k2]

    # Idempotency: ensure_front_presweep_for_batch reuses sidecar without re-running
    cached = bp.ensure_front_presweep_for_batch(out_dir, units=units)
    assert cached.get("by_source_key") == sidecar.get("by_source_key")

    # Fail-safe on error & stop request
    assert bp.run_front_presweep(units, embed_fn=lambda _imgs: (_ for _ in ()).throw(RuntimeError("boom"))) == {}
    assert bp.run_front_presweep(units, should_stop_cb=lambda: True) == {}


def test_front_presweep_real_phash_fallback(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
):
    import Core.batch_processor as bp
    import Core.neural_vision as nv

    monkeypatch.setenv("TABULAS_FORCE_FRONT_PRESWEEP", "1")
    src = isolated_env["incoming"] / "Presweep_Phash"
    _save_card_img(src / "u1_F.png", (30, 80, 210), pattern="stripe")
    _save_card_img(src / "u1_B.png", (180, 180, 180))
    _save_card_img(src / "u2_F.png", (230, 190, 40), pattern="checker")
    _save_card_img(src / "u2_B.png", (180, 180, 180))
    _save_card_img(src / "u3_F.png", (30, 80, 210), pattern="stripe")
    _save_card_img(src / "u3_B.png", (180, 180, 180))
    units, _ = bp.pair_scan_folder_inputs(src)

    res = bp.run_front_presweep(
        units,
        embed_fn=lambda imgs: nv.embed_front_images_fast(imgs, allow_neural=False),
        min_cosine=0.94,
    )
    k1, k2, k3 = [u.source_key.lower() for u in units]
    assert res[k1] is not None and res[k1] == res[k3]
    assert res[k2] is None
