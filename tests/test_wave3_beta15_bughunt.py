from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd
import pytest

import Core.app_version as app_version
import Core.commit_pipeline as commit_pipeline
import Core.config as config
import Core.database as database
import Core.health_checks as health_checks
import Core.image_deskew as image_deskew
import Core.vision_grader as vision_grader
import cli
import launch_tabulas_hub as hub
import updater


def _activate_sandbox_overlay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base = tmp_path / "Hub"
    sb = base / "Sandbox_Data"
    sl = tmp_path / "SetLib"
    arc = tmp_path / "Archive"
    vault = tmp_path / "Vault"
    for p in (
        base / "Data" / "Checklists_and_Resources" / "Set_Checklists",
        base / "Cache" / "System",
        base / "Cache" / "Library",
        base / "Updates",
        sl / "Reference_Library",
        arc,
        sb / "Cache",
        sb / "Updates",
        vault,
    ):
        p.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("CARDS_BASE_DIR", str(base))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(sl))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(arc))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault))
    monkeypatch.setenv("TABULAS_DISABLE_HEALTH_NET_PROBES", "1")
    monkeypatch.setenv("TABULAS_DISABLE_NETWORK_PROBES", "1")

    saved = {}
    attrs = (
        "BASE_DIR",
        "DATA_DIR",
        "CACHE_DIR",
        "CACHE_LIBRARY_DIR",
        "SET_LIBRARY_CACHE_DIR",
        "CACHE_CATALOGS_DIR",
        "NEURAL_MODELS_DIR",
        "DEAD_BACKS_CACHE_PATH",
        "DEAD_FRONTS_CACHE_PATH",
        "APP_MODE_FILE",
        "SANDBOX_DATA_DIR",
        "SET_LIB_ROOT",
        "SET_LIBRARY_ROOT",
        "ARCHIVE_DIR",
        "REFERENCE_TEMPLATES_DIR",
        "CHECKLIST_PATH",
        "SET_CHECKLISTS_DIR",
        "MASTER_DIRECTORY_CSV_FILE",
        "BATCHES_DIR",
        "INVENTORY_FILE",
    )
    for k in attrs:
        saved[k] = getattr(config, k, None)

    config.BASE_DIR = base
    config.DATA_DIR = base / "Data"
    config.CACHE_DIR = base / "Cache"
    config.CACHE_LIBRARY_DIR = base / "Cache" / "Library"
    config.SET_LIBRARY_CACHE_DIR = base / "Cache" / "Library" / "Set_Library_Cache.json"
    config.CACHE_CATALOGS_DIR = base / "Cache" / "Catalogs"
    config.NEURAL_MODELS_DIR = base / "Cache" / "Models"
    config.DEAD_BACKS_CACHE_PATH = base / "Cache" / "Checklists" / "dead_backs_cache.json"
    config.DEAD_FRONTS_CACHE_PATH = base / "Cache" / "Checklists" / "dead_fronts_cache.json"
    config.APP_MODE_FILE = base / "Cache" / "System" / "app_mode.json"
    config.SANDBOX_DATA_DIR = sb
    config.SET_LIB_ROOT = sl
    config.SET_LIBRARY_ROOT = sl
    config.ARCHIVE_DIR = arc
    config.REFERENCE_TEMPLATES_DIR = sl / "Reference_Library"
    config.CHECKLIST_PATH = base / "Data" / "Checklists_and_Resources" / "Master_Checklist.csv"
    config.SET_CHECKLISTS_DIR = base / "Data" / "Checklists_and_Resources" / "Set_Checklists"
    config.MASTER_DIRECTORY_CSV_FILE = base / "Data" / "Checklists_and_Resources" / "TCDB_Set_Directory.csv"
    config.BATCHES_DIR = sb / "Unprocessed_Cards" / "Batches"
    config.INVENTORY_FILE = sb / "Data" / "Inventory_Management" / "Inventory.csv"

    monkeypatch.setenv("APP_MODE", "sandbox")

    def _restore():
        for k, v in saved.items():
            setattr(config, k, v)

    return base, sb, sl, _restore


def test_s1_01_sandbox_root_map_and_write_guard_blocks_prod(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, sb, sl, restore = _activate_sandbox_overlay(tmp_path, monkeypatch)
    try:
        assert config.is_sandbox_write_redirect_active() is True
        for name in (
            "CACHE_LIBRARY_DIR",
            "SET_LIBRARY_CACHE_DIR",
            "CACHE_CATALOGS_DIR",
            "NEURAL_MODELS_DIR",
            "DEAD_BACKS_CACHE_PATH",
            "DEAD_FRONTS_CACHE_PATH",
        ):
            assert name in config._SANDBOX_EXCLUDED_NAMES

        assert config.resolve_sandbox_write_path(base / "Updates" / "version_registry.json") == (
            sb / "Updates" / "version_registry.json"
        )
        assert config.resolve_sandbox_write_path(base / "Cache" / "Library" / "test.json") == (
            sb / "Cache" / "Library" / "test.json"
        )
        assert config.resolve_sandbox_write_path(sl / "Reference_Library" / "SetA") == (
            sb / "Reference_Library" / "SetA"
        )

        for prod_target in (
            base / "Updates" / "version_registry.json",
            base / "Cache" / "System" / "test.json",
            base / "Data" / "Inventory_Management" / "Inventory.csv",
            sl / "Reference_Library" / "SetA" / "card.jpg",
        ):
            with pytest.raises(PermissionError):
                config.assert_sandbox_write_allowed(prod_target)
    finally:
        restore()


def test_s1_02_image_deskew_session_undo_root_uses_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _base, sb, _sl, restore = _activate_sandbox_overlay(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(image_deskew, "CACHE_SESSION_SNAPSHOTS_DIR", None, raising=False)
        undo_root = image_deskew._get_session_undo_root()
        assert Path(undo_root).is_relative_to(sb)
    finally:
        restore()


def test_s1_03_commit_pipeline_and_prototype_bank_route_to_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, sb, _sl, restore = _activate_sandbox_overlay(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(commit_pipeline, "_cfg", config, raising=False)
        rpaths = commit_pipeline._resolve_runtime_paths()
        assert Path(rpaths["cache_dir"]).is_relative_to(sb)
        assert Path(rpaths["cache_system_dir"]).is_relative_to(sb)
        assert hasattr(database, "_cfg")
    finally:
        restore()


def test_s1_04_startup_maintenance_skips_prod_in_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, sb, _sl, restore = _activate_sandbox_overlay(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(cli, "_cfg", config, raising=False)
        prod_sentinel = base / "Updates" / ".snapshots" / "prod_keep.txt"
        prod_sentinel.parent.mkdir(parents=True, exist_ok=True)
        prod_sentinel.write_text("keep", encoding="utf-8")
        res = cli.run_startup_maintenance()
        assert isinstance(res, dict)
        assert prod_sentinel.exists()
    finally:
        restore()


def test_s1_05_checklist_overlay_merges_without_touching_prod(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, sb, _sl, restore = _activate_sandbox_overlay(tmp_path, monkeypatch)
    try:
        monkeypatch.setenv("TABULAS_DEV_SANDBOX", "1")
        monkeypatch.setattr(database, "CHECKLIST_PATH", config.CHECKLIST_PATH)
        pd.DataFrame(
            [{"Set": "Prod Set", "Subset": "Base", "Card Number": "1", "Player": "Prod Player"}]
        ).to_csv(config.CHECKLIST_PATH, index=False)

        ov_p = config.get_sandbox_checklist_overlay_path()
        assert Path(ov_p).is_relative_to(sb)
        Path(ov_p).parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame(
            [{"Set": "Sandbox Test Set", "Subset": "Base", "Card Number": "99", "Player": "Sandbox Player"}]
        ).to_csv(ov_p, index=False)

        merged, *_ = database.load_master_checklist(checklist_path=config.CHECKLIST_PATH, force_reload=True)
        sets = set(merged["Set"].astype(str).tolist())
        assert "Prod Set" in sets
        assert "Sandbox Test Set" in sets
        assert "Prod Set" in config.CHECKLIST_PATH.read_text(encoding="utf-8")
        assert "Sandbox Test Set" not in config.CHECKLIST_PATH.read_text(encoding="utf-8")
    finally:
        restore()


def test_s1_06_s2_01_updater_and_sandbox_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    base, sb, _sl, restore = _activate_sandbox_overlay(tmp_path, monkeypatch)
    try:
        prod_reg = base / "Updates" / "version_registry.json"
        prod_reg.write_text(json.dumps({"current_release_version": app_version.APP_VERSION, "files": {}}), encoding="utf-8")
        monkeypatch.setattr(updater, "_cfg_u", config, raising=False)
        monkeypatch.setattr(updater, "BASE_DIR", base)
        monkeypatch.setattr(updater, "UPDATES_DIR", base / "Updates")
        monkeypatch.setattr(updater, "SNAPSHOTS_DIR", base / "Updates" / ".snapshots")
        monkeypatch.setattr(updater, "REGISTRY_FILE", prod_reg)
        monkeypatch.setattr(updater, "VERIFIED_BACKUPS_DIR", tmp_path / "App" / "Core" / ".verified_backups")

        reg = updater.load_version_registry()
        assert isinstance(reg, dict)
        reg["bughunt_marker"] = "sandbox_only"
        updater.save_version_registry(reg)
        sb_reg = sb / "Updates" / "version_registry.json"
        assert sb_reg.exists()
        assert "bughunt_marker" in sb_reg.read_text(encoding="utf-8")
        assert "bughunt_marker" not in prod_reg.read_text(encoding="utf-8")

        st = health_checks.sandbox_status()
        for k in ("incoming_scans_dir", "batches_dir", "inventory_file"):
            assert k in st and str(st[k]).strip()
    finally:
        restore()


def test_s2_02_boot_html_embeds_sandbox_status():
    jsx_path = Path(hub.__file__).resolve().parent / "App.jsx"
    html = hub._build_tabulas_react_html_v2(jsx_path)
    assert "__TABULAS_BOOT_SANDBOX_STATUS__" in html


def test_s2_04_resolve_batch_images_deferred_and_glob_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _base, sb, _sl, restore = _activate_sandbox_overlay(tmp_path, monkeypatch)
    try:
        bname = "Test_Batch_FastID"
        bdir = config.BATCHES_DIR / bname
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "[2026_Topps]_[Base]_[#1]_[Test_Player]_[9000999]_F.png").write_bytes(b"PNG")
        (bdir / "[2026_Topps]_[Base]_[#1]_[Test_Player]_[9000999]_B.png").write_bytes(b"PNG")
        pd.DataFrame(
            [
                {
                    "SKU": "9000999",
                    "Front_File": "9000999_F.png",
                    "Back_File": "9000999_B.png",
                    "Set": "2026 Topps",
                    "Player": "Test Player",
                }
            ]
        ).to_csv(bdir / "Batch_Inventory_Manifest.csv", index=False)

        monkeypatch.setattr(vision_grader, "BATCHES_DIR", config.BATCHES_DIR)
        res = vision_grader.resolve_card_row_and_images("batch", "9000999", batch_name=bname)
        assert res["success"] is True
        assert res["front_path"] is not None and res["front_path"].exists()
        assert res["back_path"] is not None and res["back_path"].exists()
    finally:
        restore()
