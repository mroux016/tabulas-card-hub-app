from __future__ import annotations

import json
from pathlib import Path

import pytest

from Core import app_version
import updater


class _MockResponse:
    def __init__(self, status_code: int = 200, json_data=None, text: str = ""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text

    def json(self):
        return self._json_data


class _MockSession:
    def __init__(self, routes: dict[str, _MockResponse] | None = None, raise_exc: Exception | None = None):
        self.routes = routes or {}
        self.raise_exc = raise_exc
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, headers=None, timeout=None):
        self.calls.append((url, dict(headers or {})))
        if self.raise_exc is not None:
            raise self.raise_exc
        if url not in self.routes:
            return _MockResponse(status_code=404, text="Not Found")
        return self.routes[url]


def test_app_version_single_source_of_truth_from_changelog_json():
    manifest = app_version.load_changelog_manifest()
    assert isinstance(manifest, dict)
    releases = app_version.get_local_releases()
    assert len(releases) >= 14

    versions = [r["version"] for r in releases]
    assert "0.27.0-beta.12" in versions
    assert "0.27.0-beta.11" in versions
    assert "0.27.0-beta.10" in versions
    assert "0.27.0-beta.9" in versions
    assert "0.27.0-beta.8" in versions
    assert "0.27.0-beta.7" in versions
    assert "0.27.0-beta.6" in versions
    assert "0.27.0-beta.5" in versions
    assert "0.27.0-beta.4" in versions
    assert "0.27.0-beta.3" in versions
    assert "0.27.0-beta.2" in versions
    assert "0.27.0-beta.1" in versions
    assert "0.25.0-beta.10" in versions
    assert "0.25.0-beta.9" in versions
    assert "0.25.0-beta.8" in versions
    assert "0.24.0-beta.45" in versions
    assert versions[0] == app_version.APP_VERSION

    info = app_version.get_current_version_info()
    assert info["version"] == app_version.APP_VERSION == "0.27.0-beta.12"
    assert info["date"] == app_version.APP_RELEASE_DATE == "2026-12-03"
    assert updater.__version__ == app_version.APP_VERSION
    assert "Core/comp_provenance.py" in updater.TRACKED_APP_FILES
    assert "Core/inventory_analytics.py" in updater.TRACKED_APP_FILES
    assert "Core/marketplace_hub.py" in updater.TRACKED_APP_FILES
    assert "Core/collx_messaging.py" in updater.TRACKED_APP_FILES
    assert "Features & Improvements" in info["sections"]
    assert "UI & Workflow" in info["sections"]
    assert "Bug Fixes" in info["sections"]

    # Confirm App.jsx APP_VERSION stays synced with CHANGELOG.json / Core/app_version.py
    app_jsx_text = (Path(__file__).resolve().parent.parent / "App.jsx").read_text(encoding="utf-8-sig")
    assert f"const APP_VERSION = '{app_version.APP_VERSION}';" in app_jsx_text


def test_version_027_beats_legacy_026_beta3_no_false_update_prompt(tmp_path: Path):
    assert app_version.compare_versions("0.27.0-beta.1", "v0.26.0-beta.3") == 1
    assert app_version.compare_versions("v0.26.0-beta.3", "0.27.0-beta.1") == -1
    assert updater.is_newer_version("v0.26.0-beta.3", "0.27.0-beta.1") is False
    assert updater.is_newer_version("0.27.0-beta.1", "v0.26.0-beta.3") is True

    manifest = tmp_path / "CHANGELOG.json"
    manifest.write_text(
        json.dumps({
            "schema_version": 1,
            "releases": [
                {
                    "version": "0.27.0-beta.1",
                    "date": "2026-12-01",
                    "title": "Sprint 2",
                    "sections": {"Features & Improvements": ["Graded cards"]},
                }
            ],
        }),
        encoding="utf-8",
    )
    timeline = updater.build_unified_updater_timeline(
        cfg={"channel": "beta"},
        manifest_path=manifest,
        github_releases=[
            {
                "tag_name": "v0.26.0-beta.3",
                "name": "v0.26.0-beta.3",
                "prerelease": True,
                "draft": False,
                "published_at": "2025-11-24T12:00:00Z",
                "body": "Legacy beta",
                "html_url": "https://github.com/org/repo/releases/tag/v0.26.0-beta.3",
                "assets": [{"name": "tabulas-hub-v0.26.0-beta.3.zip", "url": "https://api.github.com/assets/26"}],
            }
        ],
    )
    assert timeline["update_available"] is False
    assert timeline["latest_version"] == "0.27.0-beta.1"


def test_semver_ordering_and_comparison():
    assert app_version.compare_versions("0.25.0-beta.9", "0.25.0-beta.8") == 1
    assert app_version.compare_versions("0.25.0-beta.8", "0.25.0-beta.9") == -1
    assert app_version.compare_versions("v0.25.0-beta.9", "0.25.0-beta.9") == 0
    assert app_version.compare_versions("0.25.0", "0.25.0-rc.1") == 1
    assert app_version.compare_versions("0.25.0-rc.1", "0.25.0-beta.9") == 1
    assert app_version.compare_versions("0.25.0-beta.1", "0.25.0-alpha.9") == 1
    assert app_version.compare_versions("0.25.0-alpha.1", "0.25.0-dev.5") == 1
    assert app_version.is_newer_version("0.26.0", "0.25.0-beta.9") is True
    assert app_version.is_newer_version("0.25.0-beta.9", "0.25.0-beta.9") is False


def test_custom_manifest_and_fallback(tmp_path: Path):
    custom_manifest = tmp_path / "CHANGELOG.json"
    custom_manifest.write_text(
        json.dumps({
            "schema_version": 1,
            "releases": [
                {
                    "version": "v1.0.0-beta.1",
                    "date": "2026-12-01",
                    "title": "Beta 1",
                    "sections": {"Features & Improvements": ["Item A"]},
                },
                {
                    "version": "1.0.0",
                    "date": "2026-12-02",
                    "title": "GA Release",
                    "sections": {"Features & Improvements": ["Item B"]},
                },
            ],
        }),
        encoding="utf-8",
    )
    releases = app_version.get_local_releases(manifest_path=custom_manifest)
    assert [r["version"] for r in releases] == ["1.0.0", "1.0.0-beta.1"]
    assert all(r["source"] == "local" for r in releases)
    cur = app_version.get_current_version_info(manifest_path=custom_manifest)
    assert cur["version"] == "1.0.0"

    missing_info = app_version.get_current_version_info(manifest_path=tmp_path / "missing.json")
    assert missing_info["version"] == app_version.DEFAULT_FALLBACK_VERSION


def test_unified_timeline_offline_and_deduplicated_github_merge(tmp_path: Path):
    manifest = tmp_path / "CHANGELOG.json"
    manifest.write_text(
        json.dumps({
            "schema_version": 1,
            "releases": [
                {
                    "version": "0.25.0-beta.9",
                    "date": "2026-12-01",
                    "title": "Local Beta 9",
                    "summary": "Local summary",
                    "sections": {"Features & Improvements": ["Local feature 9"]},
                },
                {
                    "version": "0.25.0-beta.8",
                    "date": "2026-11-23",
                    "title": "Local Beta 8",
                    "sections": {"Bug Fixes": ["Local fix 8"]},
                },
            ],
        }),
        encoding="utf-8",
    )

    # 1. Offline mode (include_remote=False)
    offline = updater.build_unified_updater_timeline(manifest_path=manifest, include_remote=False)
    assert offline["current_version"] == "0.25.0-beta.9"
    assert offline["update_available"] is False
    assert offline["github_error"] is None
    assert [r["version"] for r in offline["releases"]] == ["0.25.0-beta.9", "0.25.0-beta.8"]
    assert offline["releases"][0]["is_current"] is True
    assert offline["releases"][0]["source"] == "local"

    # 2. With mocked GitHub releases (1 overlapping + 1 newer)
    gh_releases = [
        {
            "tag_name": "v0.25.0-beta.10",
            "name": "Beta 10",
            "draft": False,
            "prerelease": True,
            "published_at": "2026-12-05T10:00:00Z",
            "body": "### Features & Improvements\n- Remote feature 10",
            "html_url": "https://github.com/org/repo/releases/tag/v0.25.0-beta.10",
            "assets": [
                {"name": "tabulas-hub-v0.25.0-beta.10.zip", "url": "https://api.github.com/assets/10"},
                {"name": "SHA256SUMS.txt", "url": "https://api.github.com/assets/11"},
            ],
        },
        {
            "tag_name": "v0.25.0-beta.9",
            "name": "Remote Beta 9",
            "draft": False,
            "prerelease": True,
            "published_at": "2026-12-01T10:00:00Z",
            "body": "### Features & Improvements\n- Local feature 9",
            "html_url": "https://github.com/org/repo/releases/tag/v0.25.0-beta.9",
            "assets": [],
        },
    ]

    merged = updater.build_unified_updater_timeline(
        cfg={"channel": "beta"},
        manifest_path=manifest,
        github_releases=gh_releases,
    )
    assert merged["update_available"] is True
    assert merged["latest_version"] == "0.25.0-beta.10"
    assert merged["latest_release"]["source"] == "github"
    assert [r["version"] for r in merged["releases"]] == ["0.25.0-beta.10", "0.25.0-beta.9", "0.25.0-beta.8"]

    b9 = next(r for r in merged["releases"] if r["version"] == "0.25.0-beta.9")
    assert b9["source"] == "github+local"
    assert b9["is_current"] is True
    assert b9["html_url"].endswith("/v0.25.0-beta.9")


def test_unified_timeline_channel_filtering_and_error_fallback(tmp_path: Path):
    manifest = tmp_path / "CHANGELOG.json"
    manifest.write_text(
        json.dumps({
            "schema_version": 1,
            "releases": [
                {
                    "version": "0.25.0-beta.9",
                    "date": "2026-12-01",
                    "title": "Beta 9",
                    "sections": {"Features & Improvements": ["Feature 9"]},
                }
            ],
        }),
        encoding="utf-8",
    )

    # Stable channel ignores prerelease v0.25.0-beta.10
    stable_session = _MockSession({
        "https://api.github.com/repos/org/repo/releases?per_page=20": _MockResponse(
            200,
            json_data=[
                {
                    "tag_name": "v0.25.0-beta.10",
                    "name": "Beta 10",
                    "draft": False,
                    "prerelease": True,
                    "published_at": "2026-12-05T10:00:00Z",
                    "body": "- Beta only",
                    "assets": [],
                }
            ],
        )
    })
    stable_res = updater.build_unified_updater_timeline(
        cfg={"github_owner": "org", "github_repo": "repo", "channel": "stable"},
        include_remote=True,
        manifest_path=manifest,
        session=stable_session,
    )
    assert stable_res["update_available"] is False
    assert stable_res["github_error"] is None
    assert [r["version"] for r in stable_res["releases"]] == ["0.25.0-beta.9"]

    # Network error degrades gracefully to local history with github_error populated
    err_session = _MockSession(raise_exc=ConnectionError("offline"))
    err_res = updater.build_unified_updater_timeline(
        cfg={"github_owner": "org", "github_repo": "repo", "channel": "beta"},
        include_remote=True,
        manifest_path=manifest,
        session=err_session,
    )
    assert err_res["update_available"] is False
    assert "offline" in (err_res["github_error"] or "")
    assert [r["version"] for r in err_res["releases"]] == ["0.25.0-beta.9"]


def test_get_unified_changelog_history_uses_changelog_json_primary(tmp_path: Path):
    reg_file = tmp_path / "version_registry.json"
    reg_file.write_text(
        json.dumps({"current_release_version": app_version.APP_VERSION, "version_history": []}),
        encoding="utf-8",
    )
    history = updater.get_unified_changelog_history(registry_path=reg_file)
    assert len(history) >= 13
    assert history[0]["version"] == app_version.APP_VERSION
    assert history[0]["is_current"] is True
    assert history[0]["source"] == "changelog_json"
    assert any(s["heading"] == "Features & Improvements" for s in history[0]["sections"])


def test_stale_version_registry_026_beta3_reconciled_to_live_app_version(tmp_path: Path, monkeypatch):
    updates_dir = tmp_path / "Updates"
    snaps_dir = updates_dir / ".snapshots"
    reg_file = updates_dir / "version_registry.json"
    updates_dir.mkdir(parents=True, exist_ok=True)
    reg_file.write_text(
        json.dumps({
            "current_release_version": "0.26.0-beta.3",
            "applied_packages": [],
            "version_history": [],
            "files": {},
        }),
        encoding="utf-8",
    )

    monkeypatch.setattr(updater, "UPDATES_DIR", updates_dir)
    monkeypatch.setattr(updater, "SNAPSHOTS_DIR", snaps_dir)
    monkeypatch.setattr(updater, "REGISTRY_FILE", reg_file)
    monkeypatch.setattr(updater, "VERIFIED_BACKUPS_DIR", tmp_path / ".verified_backups")

    reg = updater.load_version_registry()
    assert reg["current_release_version"] == app_version.APP_VERSION == "0.27.0-beta.12"

    res = updater.check_and_apply_pending_updates(auto_apply=True)
    assert res["status"] == "UP_TO_DATE"
    assert res["current_version"] == app_version.APP_VERSION
    assert app_version.APP_VERSION in res["message"]
    assert "0.26.0-beta.3" not in res["message"]
