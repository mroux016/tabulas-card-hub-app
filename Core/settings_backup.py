from __future__ import annotations

"""
Core/settings_backup.py — Atomic Non-Secret Settings Snapshot Backup, Diff & Restore.

Captures the full non-secret configuration state across:
  - Compute / GPU / OpenCL / RapidOCR / DINOv2 settings
  - Scraper & Proxy Pool non-secret settings (credentials stripped from proxy URLs)
  - Storefront Pricing Policy, Pricing Strategy, Market Alert thresholds (non-secret)
  - Comp Sources registry
  - Local Maintenance Scheduler config (including Daily Log Digest / Drive sync prefs)
  - GitHub Updater non-secret config (repo, channel, auto_check; NEVER github_token)
  - Master Checklist Cleanup rules
  - Task Scheduler entries
  - UI Preferences (theme skin, text size, density, dev mode, editor prefs)
  - Settings Backup preferences & read-only paths metadata

Strictly excludes all DPAPI vault secrets, API keys, OAuth tokens, GitHub tokens,
SMTP passwords, webhook URLs, cookies, mobile bearer tokens, and proxy passwords.
"""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
from typing import Any, Callable, Mapping, Optional
from urllib.parse import urlsplit, urlunsplit

import Core.app_version as _app_ver
import Core.config as _cfg

__version__ = "0.29.0-beta.16"

SCHEMA_VERSION = 1
MAX_ROLLING_SNAPSHOTS = 20
UI_PREFS_SNAPSHOT_DEBOUNCE_SECONDS = 600
LATEST_FILENAME = "settings_backup_latest.json"
SNAPSHOT_FILE_RE = re.compile(r"^settings_backup_(\d{8}_\d{6}(?:_\d{2})?)\.json$")
BACKUP_PREFS_FILENAME = "settings_backup_prefs.json"
UI_PREFS_FILENAME = "ui_preferences.json"

DEFAULT_GDRIVE_MOUNT = Path(r"G:\My Drive")
DEFAULT_GDRIVE_SETTINGS_BACKUP_DIR = Path(r"G:\My Drive\Tabulas Card Hub\Settings Backups")

_SNAPSHOT_LOCK = threading.RLock()

_SENSITIVE_KEY_TOKENS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "cookie",
    "authorization",
    "auth_header",
    "credential",
    "bearer",
    "webhook",
    "private_key",
    "client_secret",
    "client_id",
    "ebay_client_id",
    "refresh_token",
    "access_token",
)

_SENSITIVE_VALUE_RE = re.compile(
    r"(?:^|\b)(?:tch_mob_[A-Za-z0-9_\-]+|ghp_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|AIza[0-9A-Za-z\-_]{16,}|Bearer\s+[A-Za-z0-9\-._~+/]+=*)"
)
_URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*://)([^/\s:@]+):([^/\s@]*)@")

DEFAULT_UI_PREFERENCES: dict[str, Any] = {
    "skin": "midnight_chrome",
    "text_size": "auto",
    "ui_density": "standard",
    "dev_mode": False,
    "cf_audio_muted": False,
    "deep_dive_editor_mode": "overlay",
    "deep_dive_prefs": {},
    "scan_staging_layout": {},
    "col_widths": {},
}

_UI_PREFS_ALLOWLIST = set(DEFAULT_UI_PREFERENCES.keys())

_COMPUTE_ALLOWLIST = (
    "compute_mode",
    "preferred_gpu_device_id",
    "enable_ocr_gpu",
    "enable_opencl_cv",
    "ocr_compute_mode",
    "enable_neural_embeddings",
    "enable_multiregion_neural",
    "enable_defect_ai",
    "holder_aware_inspection",
    "neural_batch_size",
    "max_concurrent_gpu_workers",
    "max_concurrent_scan_workers",
    "settings_schema_version",
)

_MARKET_ALERTS_ALLOWLIST = (
    "min_grade_net_gain",
    "min_grade_roi_pct",
    "price_spike_pct",
    "email_enabled",
    "delivery_method",
    "ntfy_topic",
    "smtp_host",
    "smtp_port",
    "smtp_user",
    "recipient_email",
)


def _is_sensitive_key(key: Any) -> bool:
    k = str(key or "").strip().lower()
    if not k:
        return False
    return any(tok in k for tok in _SENSITIVE_KEY_TOKENS)


def sanitize_proxy_url(url: Any) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
        if parsed.scheme and parsed.netloc and "@" in parsed.netloc:
            host_part = parsed.netloc.rsplit("@", 1)[1]
            return urlunsplit((parsed.scheme, host_part, parsed.path, parsed.query, parsed.fragment))
    except Exception:
        pass
    return _URL_CREDS_RE.sub(r"\1", raw)


def sanitize_settings_payload(obj: Any) -> Any:
    """Recursively strips secret keys, proxy credentials, and token-shaped strings."""
    if isinstance(obj, Mapping):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if _is_sensitive_key(k):
                continue
            out[str(k)] = sanitize_settings_payload(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [sanitize_settings_payload(item) for item in obj]
    if isinstance(obj, str):
        cleaned = _URL_CREDS_RE.sub(r"\1", obj)
        if _SENSITIVE_VALUE_RE.search(cleaned):
            return ""
        try:
            import Core.secret_vault as _sv
            scrubbed = _sv.scrub_secrets_from_text(cleaned)
            if _sv.REDACTED_PLACEHOLDER in scrubbed:
                return ""
        except Exception:
            pass
        return cleaned
    return obj


def _resolve_data_dir() -> Path:
    data_dir = getattr(_cfg, "DATA_DIR", None)
    if data_dir is not None:
        return Path(data_dir)
    return Path(getattr(_cfg, "BASE_DIR", Path.cwd())) / "Data"


def _resolve_backup_dir(backup_dir: Optional[Path | str] = None) -> Path:
    if backup_dir is not None:
        return Path(backup_dir)
    data_dir = _resolve_data_dir()
    default_initial = Path(getattr(_cfg, "_INITIAL_BASE_DIR", data_dir.parent)) / "Data" / "Backups" / "Settings"
    cfg_dir = getattr(_cfg, "SETTINGS_BACKUP_DIR", None)
    if cfg_dir is not None and Path(cfg_dir) != default_initial:
        target = Path(cfg_dir)
    else:
        target = data_dir / "Backups" / "Settings"
    return _cfg.resolve_sandbox_write_path(target)


def _resolve_settings_dir() -> Path:
    data_dir = _resolve_data_dir()
    default_initial = Path(getattr(_cfg, "_INITIAL_BASE_DIR", data_dir.parent)) / "Data" / "Settings"
    cfg_dir = getattr(_cfg, "SETTINGS_DIR", None)
    if cfg_dir is not None and Path(cfg_dir) != default_initial:
        target = Path(cfg_dir)
    else:
        target = data_dir / "Settings"
    return _cfg.resolve_sandbox_write_path(target)


def _resolve_ui_prefs_path(path: Optional[Path | str] = None) -> Path:
    if path is not None:
        return Path(path)
    return _resolve_settings_dir() / UI_PREFS_FILENAME


def _resolve_backup_prefs_path(backup_dir: Optional[Path | str] = None) -> Path:
    if backup_dir is not None:
        return Path(backup_dir) / BACKUP_PREFS_FILENAME
    return _resolve_settings_dir() / BACKUP_PREFS_FILENAME


def _is_sandbox_mode_active() -> bool:
    try:
        return bool(_cfg.is_sandbox_write_redirect_active() or _cfg.get_app_mode() == "sandbox")
    except Exception:
        return str(os.environ.get("APP_MODE") or "").strip().lower() == "sandbox"


def resolve_effective_gdrive_backup_dir(gdrive_dir: Optional[Path | str]) -> str:
    """Routes Google Drive settings backup mirror into `...\\Sandbox` when Sandbox mode is active."""
    s = str(gdrive_dir or "").strip()
    if not s:
        return ""
    if _is_sandbox_mode_active():
        p = Path(s)
        if p.name.lower() != "sandbox":
            return str(p / "Sandbox")
    return s


def get_default_gdrive_backup_dir() -> str:
    """Returns G:\\My Drive\\Tabulas Card Hub\\Settings Backups (or ...\\Sandbox in Sandbox mode) when Drive is mounted."""
    try:
        if os.environ.get("TABULAS_TEST_VAULT_DIR") or _cfg._is_temp_override_path(_resolve_data_dir()):
            return ""
        if DEFAULT_GDRIVE_MOUNT.is_dir():
            return resolve_effective_gdrive_backup_dir(DEFAULT_GDRIVE_SETTINGS_BACKUP_DIR)
    except Exception:
        pass
    return ""


def _is_gdrive_target_writable(gdrive_dir: Optional[Path | str]) -> bool:
    s = str(gdrive_dir or "").strip()
    if not s:
        return False
    p = Path(s)
    try:
        drive_anchor = p.anchor
        if drive_anchor and not Path(drive_anchor).exists():
            return False
        if DEFAULT_GDRIVE_MOUNT in p.parents or p == DEFAULT_GDRIVE_MOUNT:
            return DEFAULT_GDRIVE_MOUNT.is_dir()
        for parent in (p, *p.parents):
            if parent.exists():
                return parent.is_dir()
    except Exception:
        return False
    return False


def load_backup_prefs(backup_dir: Optional[Path | str] = None) -> dict[str, Any]:
    default_dir = get_default_gdrive_backup_dir()
    prefs: dict[str, Any] = {
        "sync_to_gdrive": bool(default_dir),
        "gdrive_backup_dir": default_dir,
    }
    p = _resolve_backup_prefs_path(backup_dir)
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                if "sync_to_gdrive" in raw:
                    prefs["sync_to_gdrive"] = bool(raw["sync_to_gdrive"])
                if "gdrive_backup_dir" in raw:
                    prefs["gdrive_backup_dir"] = str(raw["gdrive_backup_dir"] or "").strip()
        except Exception:
            pass
    return prefs


def save_backup_prefs(updates: Mapping[str, Any], backup_dir: Optional[Path | str] = None) -> dict[str, Any]:
    curr = load_backup_prefs(backup_dir=backup_dir)
    if isinstance(updates, Mapping):
        if "sync_to_gdrive" in updates:
            curr["sync_to_gdrive"] = bool(updates["sync_to_gdrive"])
        if "gdrive_backup_dir" in updates:
            curr["gdrive_backup_dir"] = str(updates["gdrive_backup_dir"] or "").strip()
    p = _resolve_backup_prefs_path(backup_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _cfg.interprocess_file_lock(p.with_suffix(".lock")):
        _cfg.atomic_write_text(p, json.dumps(curr, indent=2), encoding="utf-8")
    return curr


def load_ui_preferences(path: Optional[Path | str] = None) -> dict[str, Any]:
    out = dict(DEFAULT_UI_PREFERENCES)
    p = _resolve_ui_prefs_path(path)
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                cleaned = sanitize_settings_payload(raw)
                for k in _UI_PREFS_ALLOWLIST:
                    if k in cleaned:
                        out[k] = cleaned[k]
        except Exception:
            pass
    out["dev_mode"] = bool(out.get("dev_mode", False))
    out["cf_audio_muted"] = bool(out.get("cf_audio_muted", False))
    return out


def save_ui_preferences(updates: Mapping[str, Any], path: Optional[Path | str] = None) -> dict[str, Any]:
    p = _resolve_ui_prefs_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _cfg.interprocess_file_lock(p.with_suffix(".lock")):
        curr = load_ui_preferences(path=p)
        if isinstance(updates, Mapping):
            cleaned = sanitize_settings_payload(dict(updates))
            for k in _UI_PREFS_ALLOWLIST:
                if k in cleaned:
                    curr[k] = cleaned[k]
        curr["dev_mode"] = bool(curr.get("dev_mode", False))
        curr["cf_audio_muted"] = bool(curr.get("cf_audio_muted", False))
        _cfg.atomic_write_text(p, json.dumps(curr, indent=2), encoding="utf-8")
    return curr


def _load_schedules_list() -> list[dict[str, Any]]:
    sched_path = getattr(_cfg, "SCHEDULES_FILE", None)
    if sched_path is None:
        sched_path = getattr(_cfg, "CACHE_SYSTEM_DIR", Path(_cfg.LOGS_DIR)) / "schedules.json"
    p = _cfg.resolve_sandbox_read_path(sched_path)
    if not Path(p).is_file():
        return []
    try:
        raw = json.loads(Path(p).read_text(encoding="utf-8-sig"))
        if isinstance(raw, list):
            out = []
            for row in raw:
                if not isinstance(row, dict):
                    continue
                out.append({
                    k: v for k, v in row.items()
                    if k != "OS_Status" and not _is_sensitive_key(k)
                })
            return out
    except Exception:
        pass
    return []


def collect_current_settings(*, backup_dir: Optional[Path | str] = None) -> dict[str, Any]:
    """Collects all non-secret settings into a canonical deterministic dictionary."""
    sections: dict[str, Any] = {}

    # 1. Compute / GPU / Vision
    try:
        from Core.compute_backend import load_compute_settings
        c_raw = load_compute_settings(probe_vram=False) or {}
        sections["compute"] = {k: c_raw.get(k) for k in _COMPUTE_ALLOWLIST if k in c_raw}
    except Exception:
        sections["compute"] = {}

    # 2. Scraper & Proxy Pool (credentials stripped)
    try:
        from Core.proxy_manager import load_proxy_rotation_settings
        s_raw = load_proxy_rotation_settings() or {}
        pool = [sanitize_proxy_url(u) for u in (s_raw.get("scraper_proxy_pool") or []) if str(u or "").strip()]
        sections["scraper"] = {
            "scraper_proxy_pool": [u for u in pool if u],
            "include_direct_in_rotation": bool(s_raw.get("include_direct_in_rotation", True)),
        }
    except Exception:
        sections["scraper"] = {"scraper_proxy_pool": [], "include_direct_in_rotation": True}

    # 3. Storefront Pricing Policy
    try:
        from Core.pricing_policy import load_pricing_policy
        sections["pricing_policy"] = load_pricing_policy() or {}
    except Exception:
        sections["pricing_policy"] = {}

    # 4. Legacy Expenses & Pricing Strategy JSON (if present)
    try:
        ep_path = _cfg.resolve_sandbox_read_path(_cfg.EXPENSES_PRICING_CONFIG_FILE)
        if Path(ep_path).is_file():
            sections["pricing_strategy"] = json.loads(Path(ep_path).read_text(encoding="utf-8-sig"))
        else:
            sections["pricing_strategy"] = {}
    except Exception:
        sections["pricing_strategy"] = {}

    # 5. Market Alert Thresholds (strictly non-secret; excludes smtp_app_password & webhook_url)
    try:
        from Core.market_engine import load_market_alert_settings
        ma_raw = load_market_alert_settings() or {}
        sections["market_alerts"] = {k: ma_raw[k] for k in _MARKET_ALERTS_ALLOWLIST if k in ma_raw}
    except Exception:
        sections["market_alerts"] = {}

    # 6. Comp Sources
    try:
        from Core.comp_sources import load_comp_sources
        sections["comp_sources"] = load_comp_sources() or []
    except Exception:
        sections["comp_sources"] = []

    # 7. Maintenance Schedule (config only, excluding transient last_run/last_status telemetry)
    try:
        from Core.maintenance_scheduler import load_maintenance_schedule
        ms_raw = load_maintenance_schedule() or {}
        tasks_cfg: dict[str, Any] = {}
        for tid, t_obj in sorted((ms_raw.get("tasks") or {}).items()):
            if not isinstance(t_obj, dict):
                continue
            entry: dict[str, Any] = {
                "enabled": bool(t_obj.get("enabled", False)),
                "cron_or_interval": str(t_obj.get("cron_or_interval") or "daily"),
                "time_of_day": str(t_obj.get("time_of_day") or "03:00"),
            }
            if tid == "daily_log_digest":
                entry["sync_to_gdrive"] = bool(t_obj.get("sync_to_gdrive", True))
                entry["gdrive_sync_dir"] = str(t_obj.get("gdrive_sync_dir") or "")
            tasks_cfg[tid] = entry
        sections["maintenance_schedule"] = {"tasks": tasks_cfg}
    except Exception:
        sections["maintenance_schedule"] = {"tasks": {}}

    # 8. GitHub Updater (non-secret repo/channel/auto_check only — NEVER github_token)
    try:
        import updater as _upd
        uc_raw = _upd.load_updater_config() or {}
        u_owner = str(uc_raw.get("github_owner") or "").strip()
        u_repo = str(uc_raw.get("github_repo") or "").strip()
        u_slug = str(uc_raw.get("repo") or "").strip()
        if not u_slug:
            u_slug = f"{u_owner}/{u_repo}" if (u_owner and u_repo) else (u_owner or u_repo)
        sections["updater"] = {
            "repo": u_slug,
            "channel": str(uc_raw.get("channel") or "beta"),
            "auto_check": bool(uc_raw.get("auto_check", True)),
        }
    except Exception:
        sections["updater"] = {}

    # 9. Checklist Cleanup Rules
    try:
        from Core.checklist_cleaner import load_checklist_cleanup_rules
        sections["checklist_cleanup_rules"] = load_checklist_cleanup_rules() or {}
    except Exception:
        sections["checklist_cleanup_rules"] = {}

    # 10. Windows Task Schedules
    sections["schedules"] = _load_schedules_list()

    # 11. UI Preferences
    sections["ui_preferences"] = load_ui_preferences()

    # 12. Settings Backup Preferences
    sections["backup_prefs"] = load_backup_prefs(backup_dir=backup_dir)

    # 13. Read-Only Paths Metadata (for diagnostic visibility; never applied on restore)
    sections["paths_metadata"] = {
        "cards_base_dir": str(getattr(_cfg, "BASE_DIR", "")),
        "set_library_dir": str(getattr(_cfg, "SET_LIBRARY_ROOT", getattr(_cfg, "SET_LIB_ROOT", ""))),
        "archive_dir": str(getattr(_cfg, "ARCHIVE_DIR", "")),
    }

    # 14. Player Thesaurus Overrides (v0.30.0-beta.1)
    try:
        from Core.player_thesaurus import load_player_thesaurus_overrides
        sections["player_thesaurus_overrides"] = load_player_thesaurus_overrides() or {"players": {}}
    except Exception:
        sections["player_thesaurus_overrides"] = {"players": {}}

    # 15. COMC RSS Feeds Registry (v0.30.0-beta.4, non-secret public feed URLs only)
    try:
        from Core.comc_rss_engine import list_comc_rss_feeds
        raw_feeds = list_comc_rss_feeds() or []
        sections["comc_rss_feeds"] = [
            {
                "feed_id": str(f.get("feed_id") or ""),
                "set_name": str(f.get("set_name") or ""),
                "subset_hint": str(f.get("subset_hint") or ""),
                "feed_url": str(f.get("feed_url") or ""),
                "source_url": str(f.get("source_url") or ""),
                "ttl_minutes": int(f.get("ttl_minutes") or 60),
                "enabled": bool(f.get("enabled", True)),
            }
            for f in sorted(raw_feeds, key=lambda x: str(x.get("feed_id") or ""))
        ]
    except Exception:
        sections["comc_rss_feeds"] = []

    return sanitize_settings_payload(sections)


def compute_settings_hash(sections: Mapping[str, Any]) -> str:
    hashable = {k: v for k, v in sections.items() if k != "paths_metadata"}
    canonical = json.dumps(hashable, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _build_snapshot_envelope(
    sections: Mapping[str, Any],
    *,
    reason: str = "manual",
    snapshot_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    clean_sections = sanitize_settings_payload(dict(sections))
    now_dt = now if isinstance(now, datetime) else datetime.now()
    sid = snapshot_id or now_dt.strftime("%Y%m%d_%H%M%S")
    return {
        "schema_version": SCHEMA_VERSION,
        "snapshot_id": sid,
        "created_at": now_dt.isoformat(timespec="seconds"),
        "reason": str(reason or "manual"),
        "app_version": str(getattr(_app_ver, "APP_VERSION", "0.29.0-beta.16")),
        "app_mode": str(_cfg.get_app_mode() if hasattr(_cfg, "get_app_mode") else "prod"),
        "content_hash": compute_settings_hash(clean_sections),
        "secrets_excluded": True,
        "sections": clean_sections,
    }


def _prune_rolling_snapshots(folder: Path, max_keep: int = MAX_ROLLING_SNAPSHOTS) -> list[str]:
    snaps: list[Path] = []
    if not folder.is_dir():
        return []
    for p in folder.iterdir():
        if p.is_file() and SNAPSHOT_FILE_RE.match(p.name):
            snaps.append(p)
    snaps.sort(key=lambda x: x.name, reverse=True)
    removed: list[str] = []
    for old in snaps[max(1, int(max_keep)):]:
        try:
            old.unlink()
            removed.append(old.name)
        except Exception:
            pass
    return removed


def _unique_snapshot_id(folder: Path, base_ts: str) -> str:
    if not (folder / f"settings_backup_{base_ts}.json").exists():
        return base_ts
    for idx in range(1, 100):
        cand = f"{base_ts}_{idx:02d}"
        if not (folder / f"settings_backup_{cand}.json").exists():
            return cand
    return f"{base_ts}_{int(datetime.now().timestamp()) % 100}"


def _mirror_to_gdrive(
    envelope: dict[str, Any],
    filename: Optional[str],
    gdrive_dir: Optional[Path | str],
    sync_enabled: bool,
) -> tuple[bool, str, str]:
    if not sync_enabled:
        return False, "", "Google Drive mirror disabled"
    target_str = resolve_effective_gdrive_backup_dir(gdrive_dir)
    if not target_str:
        return False, "", "Google Drive not mounted or folder not configured"
    if not _is_gdrive_target_writable(target_str):
        return False, target_str, "Google Drive folder unreachable"
    try:
        gdir = Path(target_str)
        gdir.mkdir(parents=True, exist_ok=True)
        payload_txt = json.dumps(envelope, indent=2, ensure_ascii=False)
        if filename:
            _cfg.atomic_write_text(gdir / filename, payload_txt, encoding="utf-8")
        _cfg.atomic_write_text(gdir / LATEST_FILENAME, payload_txt, encoding="utf-8")
        _prune_rolling_snapshots(gdir, MAX_ROLLING_SNAPSHOTS)
        return True, str(gdir / (filename or LATEST_FILENAME)), ""
    except Exception as e:
        return False, target_str, str(e)


def _latest_timestamped_snapshot_age_seconds(
    bdir: Path,
    *,
    reason: str,
    now_dt: datetime,
) -> Optional[float]:
    if not bdir.is_dir():
        return None
    files = sorted(
        (p for p in bdir.iterdir() if p.is_file() and SNAPSHOT_FILE_RE.match(p.name)),
        key=lambda x: x.name,
        reverse=True,
    )
    for p in files:
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        if str(raw.get("reason") or "") != str(reason):
            continue
        snap_dt: Optional[datetime] = None
        created_str = str(raw.get("created_at") or "").strip()
        if created_str:
            try:
                snap_dt = datetime.fromisoformat(created_str)
            except Exception:
                snap_dt = None
        if snap_dt is None:
            try:
                snap_dt = datetime.fromtimestamp(p.stat().st_mtime)
            except OSError:
                continue
        return max(0.0, (now_dt - snap_dt).total_seconds())
    return None


def create_snapshot(
    *,
    reason: str = "manual",
    backup_dir: Optional[Path | str] = None,
    gdrive_dir: Optional[Path | str] = None,
    sync_to_gdrive: Optional[bool] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    with _SNAPSHOT_LOCK:
        bdir = _resolve_backup_dir(backup_dir)
        bdir.mkdir(parents=True, exist_ok=True)
        prefs = load_backup_prefs(backup_dir=backup_dir)
        eff_sync = prefs["sync_to_gdrive"] if sync_to_gdrive is None else bool(sync_to_gdrive)
        eff_gdrive = prefs["gdrive_backup_dir"] if gdrive_dir is None else str(gdrive_dir or "").strip()

        now_dt = now if isinstance(now, datetime) else datetime.now()
        sections = collect_current_settings(backup_dir=backup_dir)
        base_ts = now_dt.strftime("%Y%m%d_%H%M%S")
        sid = _unique_snapshot_id(bdir, base_ts)
        filename = f"settings_backup_{sid}.json"
        envelope = _build_snapshot_envelope(sections, reason=reason, snapshot_id=sid, now=now_dt)
        payload_txt = json.dumps(envelope, indent=2, ensure_ascii=False)

        snap_path = bdir / filename
        latest_path = bdir / LATEST_FILENAME
        lock_path = bdir / ".settings_backup.lock"
        with _cfg.interprocess_file_lock(lock_path):
            _cfg.atomic_write_text(snap_path, payload_txt, encoding="utf-8")
            _cfg.atomic_write_text(latest_path, payload_txt, encoding="utf-8")
            pruned = _prune_rolling_snapshots(bdir, MAX_ROLLING_SNAPSHOTS)

        gd_ok, gd_path, gd_err = _mirror_to_gdrive(envelope, filename, eff_gdrive, eff_sync)
        return {
            "created": True,
            "snapshot_id": sid,
            "filename": filename,
            "path": str(snap_path),
            "latest_path": str(latest_path),
            "created_at": envelope["created_at"],
            "reason": envelope["reason"],
            "app_version": envelope["app_version"],
            "content_hash": envelope["content_hash"],
            "pruned": pruned,
            "gdrive_synced": gd_ok,
            "gdrive_path": gd_path,
            "gdrive_error": gd_err,
        }


def create_snapshot_if_changed(
    *,
    reason: str = "startup",
    backup_dir: Optional[Path | str] = None,
    now: Optional[datetime] = None,
    debounce_seconds: Optional[float] = None,
) -> dict[str, Any]:
    with _SNAPSHOT_LOCK:
        bdir = _resolve_backup_dir(backup_dir)
        latest_path = bdir / LATEST_FILENAME
        sections = collect_current_settings(backup_dir=backup_dir)
        cur_hash = compute_settings_hash(sections)
        if latest_path.is_file():
            try:
                raw = json.loads(latest_path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict) and raw.get("content_hash") == cur_hash:
                    return {
                        "created": False,
                        "reason": "unchanged",
                        "content_hash": cur_hash,
                        "latest_path": str(latest_path),
                        "created_at": raw.get("created_at", ""),
                        "snapshot_id": raw.get("snapshot_id", ""),
                    }
            except Exception:
                pass

        now_dt = now if isinstance(now, datetime) else datetime.now()
        if str(reason or "") == "ui_prefs_saved":
            eff_debounce = (
                float(UI_PREFS_SNAPSHOT_DEBOUNCE_SECONDS)
                if debounce_seconds is None
                else max(0.0, float(debounce_seconds))
            )
            age_s = _latest_timestamped_snapshot_age_seconds(bdir, reason="ui_prefs_saved", now_dt=now_dt)
            if age_s is not None and age_s < eff_debounce:
                bdir.mkdir(parents=True, exist_ok=True)
                prefs = load_backup_prefs(backup_dir=backup_dir)
                envelope = _build_snapshot_envelope(sections, reason=reason, now=now_dt)
                payload_txt = json.dumps(envelope, indent=2, ensure_ascii=False)
                lock_path = bdir / ".settings_backup.lock"
                with _cfg.interprocess_file_lock(lock_path):
                    _cfg.atomic_write_text(latest_path, payload_txt, encoding="utf-8")
                gd_ok, gd_path, gd_err = _mirror_to_gdrive(
                    envelope,
                    None,
                    prefs["gdrive_backup_dir"],
                    prefs["sync_to_gdrive"],
                )
                return {
                    "created": False,
                    "debounced": True,
                    "latest_updated": True,
                    "snapshot_id": envelope["snapshot_id"],
                    "latest_path": str(latest_path),
                    "created_at": envelope["created_at"],
                    "reason": envelope["reason"],
                    "app_version": envelope["app_version"],
                    "content_hash": cur_hash,
                    "gdrive_synced": gd_ok,
                    "gdrive_path": gd_path,
                    "gdrive_error": gd_err,
                }

        return create_snapshot(reason=reason, backup_dir=backup_dir, now=now_dt)


def trigger_auto_snapshot(reason: str = "settings_saved") -> dict[str, Any]:
    try:
        return create_snapshot_if_changed(reason=reason)
    except Exception as e:
        return {"created": False, "error": str(e)}


def list_snapshots(*, backup_dir: Optional[Path | str] = None) -> dict[str, Any]:
    bdir = _resolve_backup_dir(backup_dir)
    prefs = load_backup_prefs(backup_dir=backup_dir)
    snapshots: list[dict[str, Any]] = []
    if bdir.is_dir():
        files = sorted(
            (p for p in bdir.iterdir() if p.is_file() and SNAPSHOT_FILE_RE.match(p.name)),
            key=lambda x: x.name,
            reverse=True,
        )
        for p in files:
            m = SNAPSHOT_FILE_RE.match(p.name)
            sid = m.group(1) if m else p.stem
            meta: dict[str, Any] = {
                "snapshot_id": sid,
                "filename": p.name,
                "created_at": "",
                "reason": "",
                "app_version": "",
                "content_hash": "",
                "size_bytes": p.stat().st_size,
            }
            try:
                raw = json.loads(p.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    meta["created_at"] = str(raw.get("created_at") or "")
                    meta["reason"] = str(raw.get("reason") or "")
                    meta["app_version"] = str(raw.get("app_version") or "")
                    meta["content_hash"] = str(raw.get("content_hash") or "")
            except Exception:
                pass
            snapshots.append(meta)

    latest_meta: Optional[dict[str, Any]] = None
    latest_path = bdir / LATEST_FILENAME
    if latest_path.is_file():
        try:
            raw_l = json.loads(latest_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw_l, dict):
                latest_meta = {
                    "snapshot_id": str(raw_l.get("snapshot_id") or ""),
                    "filename": LATEST_FILENAME,
                    "created_at": str(raw_l.get("created_at") or ""),
                    "reason": str(raw_l.get("reason") or ""),
                    "app_version": str(raw_l.get("app_version") or ""),
                    "content_hash": str(raw_l.get("content_hash") or ""),
                }
        except Exception:
            latest_meta = None

    return {
        "backup_dir": str(bdir),
        "latest": latest_meta,
        "snapshots": snapshots,
        "count": len(snapshots),
        "max_keep": MAX_ROLLING_SNAPSHOTS,
        "backup_prefs": prefs,
        "gdrive_available": bool(DEFAULT_GDRIVE_MOUNT.is_dir()) if not os.environ.get("TABULAS_TEST_VAULT_DIR") else False,
    }


def load_snapshot(snapshot_id: str, *, backup_dir: Optional[Path | str] = None) -> dict[str, Any]:
    bdir = _resolve_backup_dir(backup_dir)
    sid = str(snapshot_id or "").strip()
    if sid in ("latest", LATEST_FILENAME):
        target = bdir / LATEST_FILENAME
    else:
        if sid.endswith(".json") and SNAPSHOT_FILE_RE.match(sid):
            target = bdir / sid
        elif re.fullmatch(r"\d{8}_\d{6}(?:_\d{2})?", sid):
            target = bdir / f"settings_backup_{sid}.json"
        else:
            raise ValueError(f"Invalid snapshot_id: {snapshot_id!r}")
    if not target.is_file():
        raise FileNotFoundError(f"Snapshot not found: {target.name}")
    raw = json.loads(target.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict) or not isinstance(raw.get("sections"), dict):
        raise ValueError("Invalid snapshot format: missing 'sections' object")
    raw["sections"] = sanitize_settings_payload(raw["sections"])
    return raw


def _flatten_for_diff(obj: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(obj, Mapping):
        if not obj and prefix:
            out[prefix] = {}
            return out
        for k in sorted(obj.keys(), key=str):
            nxt = f"{prefix}.{k}" if prefix else str(k)
            out.update(_flatten_for_diff(obj[k], nxt))
        return out
    out[prefix] = obj
    return out


def diff_settings(
    current_sections: Mapping[str, Any],
    target_sections: Mapping[str, Any],
    *,
    include_paths_metadata: bool = False,
) -> list[dict[str, Any]]:
    cur_f = _flatten_for_diff(current_sections)
    tgt_f = _flatten_for_diff(target_sections)
    all_keys = sorted(set(cur_f.keys()) | set(tgt_f.keys()))
    changes: list[dict[str, Any]] = []
    for key in all_keys:
        section = key.split(".", 1)[0]
        if not include_paths_metadata and section == "paths_metadata":
            continue
        in_cur = key in cur_f
        in_tgt = key in tgt_f
        v_cur = cur_f.get(key)
        v_tgt = tgt_f.get(key)
        if in_cur and in_tgt and v_cur == v_tgt:
            continue
        if not in_cur:
            ctype = "added"
        elif not in_tgt:
            ctype = "removed"
        else:
            ctype = "changed"
        changes.append({
            "path": key,
            "section": section,
            "current": v_cur,
            "snapshot": v_tgt,
            "change_type": ctype,
        })
    return changes


def _validate_snapshot_envelope(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Snapshot payload must be a JSON object")
    sections = payload.get("sections")
    if not isinstance(sections, dict):
        raise ValueError("Snapshot payload missing required 'sections' dictionary")
    cleaned = dict(payload)
    cleaned["sections"] = sanitize_settings_payload(sections)
    return cleaned


def restore_snapshot(
    snapshot_id_or_payload: str | Mapping[str, Any],
    *,
    backup_dir: Optional[Path | str] = None,
    create_pre_restore_backup: bool = True,
    sections_filter: Optional[list[str]] = None,
) -> dict[str, Any]:
    with _SNAPSHOT_LOCK:
        if isinstance(snapshot_id_or_payload, str):
            snap = load_snapshot(snapshot_id_or_payload, backup_dir=backup_dir)
        else:
            snap = _validate_snapshot_envelope(dict(snapshot_id_or_payload))

        target_sections = sanitize_settings_payload(snap.get("sections") or {})
        current_sections = collect_current_settings(backup_dir=backup_dir)
        planned_diff = diff_settings(current_sections, target_sections)

        pre_snap: Optional[dict[str, Any]] = None
        if create_pre_restore_backup:
            pre_snap = create_snapshot(reason="pre_restore", backup_dir=backup_dir)

        allowed_sections = set(sections_filter) if sections_filter else None
        restored: list[str] = []

        def _want(sec: str) -> bool:
            return sec in target_sections and (allowed_sections is None or sec in allowed_sections)

        # 1. Compute (with Guardrail #2: promote ocr_compute_mode="manual_gpu" when GPU OCR/OpenCL is True)
        if _want("compute") and isinstance(target_sections.get("compute"), dict):
            from Core.compute_backend import save_compute_settings
            comp_patch = {
                k: v for k, v in target_sections["compute"].items()
                if k in _COMPUTE_ALLOWLIST
            }
            comp_mode = str(comp_patch.get("compute_mode") or "auto").strip().lower()
            want_ocr_gpu = bool(comp_patch.get("enable_ocr_gpu", False))
            want_opencl = bool(comp_patch.get("enable_opencl_cv", False))
            if (want_ocr_gpu or want_opencl) and comp_mode != "cpu":
                comp_patch["ocr_compute_mode"] = "manual_gpu"
                comp_patch["settings_schema_version"] = "v2"
            else:
                comp_patch["ocr_compute_mode"] = "cpu"
                comp_patch["settings_schema_version"] = "v2"
            save_compute_settings(comp_patch)
            restored.append("compute")

        # 2. Scraper & Proxy Pool
        if _want("scraper") and isinstance(target_sections.get("scraper"), dict):
            from Core.proxy_manager import save_proxy_rotation_settings
            sc_patch = dict(target_sections["scraper"])
            pool = [sanitize_proxy_url(u) for u in (sc_patch.get("scraper_proxy_pool") or [])]
            save_proxy_rotation_settings({
                "scraper_proxy_pool": [u for u in pool if u],
                "include_direct_in_rotation": bool(sc_patch.get("include_direct_in_rotation", True)),
            })
            restored.append("scraper")

        # 3. Pricing Policy
        if _want("pricing_policy") and isinstance(target_sections.get("pricing_policy"), dict) and target_sections["pricing_policy"]:
            from Core.pricing_policy import save_pricing_policy
            save_pricing_policy(target_sections["pricing_policy"])
            restored.append("pricing_policy")

        # 4. Pricing Strategy
        if _want("pricing_strategy") and isinstance(target_sections.get("pricing_strategy"), dict) and target_sections["pricing_strategy"]:
            ep_target = _cfg.resolve_sandbox_write_path(_cfg.EXPENSES_PRICING_CONFIG_FILE)
            Path(ep_target).parent.mkdir(parents=True, exist_ok=True)
            _cfg.atomic_write_text(ep_target, json.dumps(target_sections["pricing_strategy"], indent=2), encoding="utf-8")
            restored.append("pricing_strategy")

        # 5. Market Alert Settings (preserves existing smtp_app_password / webhook_url on disk)
        if _want("market_alerts") and isinstance(target_sections.get("market_alerts"), dict):
            from Core.market_engine import save_market_alert_settings
            ma_patch = {
                k: v for k, v in target_sections["market_alerts"].items()
                if k in _MARKET_ALERTS_ALLOWLIST
            }
            if ma_patch:
                save_market_alert_settings(ma_patch)
                restored.append("market_alerts")

        # 6. Comp Sources
        if _want("comp_sources") and isinstance(target_sections.get("comp_sources"), list):
            from Core.comp_sources import save_comp_sources
            save_comp_sources(target_sections["comp_sources"])
            restored.append("comp_sources")

        # 7. Maintenance Schedule (merges config fields while preserving runtime last_run/last_status)
        if _want("maintenance_schedule") and isinstance(target_sections.get("maintenance_schedule"), dict):
            from Core.maintenance_scheduler import update_maintenance_schedule
            tasks_in = target_sections["maintenance_schedule"].get("tasks")
            if isinstance(tasks_in, dict):
                update_maintenance_schedule({"tasks": tasks_in})
                restored.append("maintenance_schedule")

        # 8. GitHub Updater (preserves existing github_token on disk)
        if _want("updater") and isinstance(target_sections.get("updater"), dict):
            import updater as _upd
            u_in = target_sections["updater"]
            existing_u = _upd.load_updater_config() or {}
            u_payload = {
                "repo": str(u_in.get("repo") or ""),
                "channel": str(u_in.get("channel") or "beta"),
                "auto_check": bool(u_in.get("auto_check", True)),
                "github_token": str(existing_u.get("github_token") or ""),
            }
            _upd.save_updater_config(u_payload)
            restored.append("updater")

        # 9. Checklist Cleanup Rules
        if _want("checklist_cleanup_rules") and isinstance(target_sections.get("checklist_cleanup_rules"), dict):
            from Core.checklist_cleaner import save_checklist_cleanup_rules
            save_checklist_cleanup_rules(target_sections["checklist_cleanup_rules"])
            restored.append("checklist_cleanup_rules")

        # 10. Task Schedules
        if _want("schedules") and isinstance(target_sections.get("schedules"), list):
            sched_path = getattr(_cfg, "SCHEDULES_FILE", None)
            if sched_path is None:
                sched_path = getattr(_cfg, "CACHE_SYSTEM_DIR", Path(_cfg.LOGS_DIR)) / "schedules.json"
            target_sched = _cfg.resolve_sandbox_write_path(sched_path)
            Path(target_sched).parent.mkdir(parents=True, exist_ok=True)
            _cfg.atomic_write_text(target_sched, json.dumps(target_sections["schedules"], indent=2), encoding="utf-8")
            restored.append("schedules")

        # 11. UI Preferences
        if _want("ui_preferences") and isinstance(target_sections.get("ui_preferences"), dict):
            save_ui_preferences(target_sections["ui_preferences"])
            restored.append("ui_preferences")

        # 12. Backup Prefs
        if _want("backup_prefs") and isinstance(target_sections.get("backup_prefs"), dict):
            save_backup_prefs(target_sections["backup_prefs"], backup_dir=backup_dir)
            restored.append("backup_prefs")

        # 14. Player Thesaurus Overrides
        if _want("player_thesaurus_overrides") and isinstance(target_sections.get("player_thesaurus_overrides"), dict):
            from Core.player_thesaurus import save_player_thesaurus_overrides
            save_player_thesaurus_overrides(target_sections["player_thesaurus_overrides"])
            restored.append("player_thesaurus_overrides")

        # 15. COMC RSS Feeds Registry
        if _want("comc_rss_feeds") and isinstance(target_sections.get("comc_rss_feeds"), list):
            from Core.comc_rss_engine import replace_comc_rss_feeds_registry
            replace_comc_rss_feeds_registry(target_sections["comc_rss_feeds"])
            restored.append("comc_rss_feeds")

        post_snap = create_snapshot(reason="post_restore", backup_dir=backup_dir)
        return {
            "success": True,
            "restored_sections": restored,
            "diff_applied": planned_diff,
            "changed_count": len(planned_diff),
            "pre_restore_snapshot": pre_snap,
            "post_restore_snapshot": post_snap,
            "ui_preferences": load_ui_preferences(),
        }


def export_snapshot(snapshot_id: str = "current", *, backup_dir: Optional[Path | str] = None) -> dict[str, Any]:
    sid = str(snapshot_id or "current").strip()
    if not sid or sid == "current":
        sections = collect_current_settings(backup_dir=backup_dir)
        return _build_snapshot_envelope(sections, reason="export")
    return load_snapshot(sid, backup_dir=backup_dir)


def import_snapshot(
    raw_payload: Mapping[str, Any],
    *,
    apply: bool = False,
    backup_dir: Optional[Path | str] = None,
) -> dict[str, Any]:
    validated = _validate_snapshot_envelope(raw_payload)
    current = collect_current_settings(backup_dir=backup_dir)
    diff = diff_settings(current, validated["sections"])
    if not apply:
        return {
            "success": True,
            "applied": False,
            "diff": diff,
            "changed_count": len(diff),
            "snapshot_meta": {
                "snapshot_id": validated.get("snapshot_id", ""),
                "created_at": validated.get("created_at", ""),
                "app_version": validated.get("app_version", ""),
                "reason": validated.get("reason", "import"),
            },
        }
    res = restore_snapshot(validated, backup_dir=backup_dir, create_pre_restore_backup=True)
    res["applied"] = True
    res["diff"] = diff
    return res


# ==============================================================================
# Instant Daily Log Snapshot & rclone Sync to Google Drive (v0.30.0-beta.9)
# ==============================================================================
_LOG_SYNC_LOCK = threading.Lock()
_LAST_LOG_SYNC_STATE: dict[str, Any] = {}
_LOG_SYNC_ALLOWED_EXTS: frozenset[str] = frozenset({".log", ".json", ".txt", ".md"})


def locate_rclone_binary() -> Optional[Path]:
    """Finds `rclone.exe` on PATH or standard WinGet install locations."""
    found = shutil.which("rclone")
    if found and Path(found).is_file():
        return Path(found)
    local_app = str(os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        winget_link = Path(local_app) / "Microsoft" / "WinGet" / "Links" / "rclone.exe"
        if winget_link.is_file():
            return winget_link
        pkgs_dir = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if pkgs_dir.is_dir():
            for p in pkgs_dir.glob("Rclone.Rclone*"):
                for exe in p.rglob("rclone.exe"):
                    if exe.is_file():
                        return exe
    return None


def locate_rclone_config() -> Optional[Path]:
    """Finds `rclone.conf` via `RCLONE_CONFIG` or `%APPDATA%\\rclone\\rclone.conf`."""
    env_conf = str(os.environ.get("RCLONE_CONFIG") or "").strip()
    if env_conf and Path(env_conf).is_file():
        return Path(env_conf)
    appdata = str(os.environ.get("APPDATA") or "").strip()
    if appdata:
        cand = Path(appdata) / "rclone" / "rclone.conf"
        if cand.is_file():
            return cand
    return None


def get_last_log_sync_state() -> dict[str, Any]:
    """Returns a copy of the last daily log sync status (timestamp, file count, remote dest)."""
    return dict(_LAST_LOG_SYNC_STATE)


def sync_daily_logs_to_gdrive(
    *,
    date_str: Optional[str] = None,
    sandbox_mode: Optional[bool] = None,
    logs_root: Optional[Path | str] = None,
    stage_root: Optional[Path | str] = None,
    rclone_bin: Optional[Path | str] = None,
    rclone_conf: Optional[Path | str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """
    Snapshots new/changed daily logs into `%TEMP%/tabulas_log_sync_stage/<date_str>`
    via pure-Python file copy (preventing MD5/active-write errors on live worker logs),
    then runs `rclone copy <stage_dir> gdrive:Tabulas Card Hub/Log Digests/[Sandbox/]<date_str>`.
    """
    import subprocess
    import tempfile
    import time
    from datetime import datetime as _dt, timezone as _tz

    if not _LOG_SYNC_LOCK.acquire(blocking=False):
        return {
            "ok": False,
            "success": False,
            "already_running": True,
            "status_code": 409,
            "error": "Log sync is already running.",
            "message": "Log sync is already running.",
        }

    t0 = time.perf_counter()
    try:
        eff_date = str(date_str or _dt.now().strftime("%Y-%m-%d")).strip()
        is_sb = _is_sandbox_mode_active() if sandbox_mode is None else bool(sandbox_mode)

        if logs_root is not None:
            src_day_dir = Path(logs_root) / eff_date
            if not src_day_dir.is_dir() and Path(logs_root).name == eff_date:
                src_day_dir = Path(logs_root)
        else:
            from Core.master_logger import get_daily_log_dir

            src_day_dir = get_daily_log_dir(dt=_dt.strptime(eff_date, "%Y-%m-%d")) if re.match(r"^\d{4}-\d{2}-\d{2}$", eff_date) else get_daily_log_dir()

        # Always regenerate eff_date's YYYYMMDD_tabulas_digest.txt from live YYYYMMDD_master.log BEFORE staging
        digest_regenerated = False
        digest_path_str = ""
        try:
            eff_logs_root = Path(logs_root) if logs_root is not None else src_day_dir.parent
            if eff_logs_root.name == eff_date:
                eff_logs_root = eff_logs_root.parent
            ymd_eff = eff_date.replace("-", "")
            if src_day_dir.is_dir():
                target_digest_p = src_day_dir / f"{ymd_eff}_tabulas_digest.txt"
                _cfg.assert_pytest_prod_write_blocked(target_digest_p, operation="sync_daily_logs_digest_regen")
                _cfg.assert_sandbox_write_allowed(target_digest_p)
                from Core.log_digest import find_master_log_for_date, run_daily_log_digest

                master_log_p = find_master_log_for_date(eff_date, logs_root=eff_logs_root)
                if master_log_p is not None and master_log_p.is_file():
                    dig_res = run_daily_log_digest(
                        target_date=eff_date,
                        logs_root=eff_logs_root,
                        digests_dir=src_day_dir,
                        sync_to_gdrive=False,
                        force=True,
                    )
                    if dig_res.get("ok") and target_digest_p.is_file():
                        digest_regenerated = True
                        digest_path_str = str(target_digest_p)
        except Exception as _dig_exc:
            if "PYTEST PROD WRITE BLOCKED" in str(_dig_exc):
                raise
            logging.getLogger(__name__).warning("Digest regeneration before log sync failed: %s", _dig_exc)

        base_stage = Path(stage_root) if stage_root is not None else (Path(tempfile.gettempdir()) / "tabulas_log_sync_stage")
        stage_dir = (base_stage / "sandbox" / eff_date) if is_sb else (base_stage / eff_date)
        stage_dir.mkdir(parents=True, exist_ok=True)

        manifest_p = stage_dir / ".sync_manifest.json"
        prev_manifest: dict[str, list[int]] = {}
        if manifest_p.is_file():
            try:
                loaded_m = json.loads(manifest_p.read_text(encoding="utf-8-sig"))
                if isinstance(loaded_m, dict):
                    prev_manifest = loaded_m
            except Exception:
                prev_manifest = {}

        synced_files = 0
        total_files = 0
        new_manifest: dict[str, list[int]] = dict(prev_manifest)

        if src_day_dir.is_dir():
            for entry in sorted(src_day_dir.iterdir()):
                if not entry.is_file() or entry.suffix.lower() not in _LOG_SYNC_ALLOWED_EXTS:
                    continue
                total_files += 1
                try:
                    st = entry.stat()
                    sig = [int(st.st_size), int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))]
                except Exception:
                    continue
                dst_file = stage_dir / entry.name
                if prev_manifest.get(entry.name) == sig and dst_file.is_file():
                    continue
                tmp_dst = stage_dir / f".{entry.name}.tmp_{os.getpid()}"
                try:
                    with open(entry, "rb") as fh_in, open(tmp_dst, "wb") as fh_out:
                        shutil.copyfileobj(fh_in, fh_out, length=65536)
                    os.replace(tmp_dst, dst_file)
                    new_manifest[entry.name] = sig
                    synced_files += 1
                except Exception:
                    try:
                        if tmp_dst.exists():
                            tmp_dst.unlink()
                    except Exception:
                        pass

        _cfg.atomic_write_text(manifest_p, json.dumps(new_manifest, indent=2), encoding="utf-8")

        remote_dest = (
            f"gdrive:Tabulas Card Hub/Log Digests/Sandbox/{eff_date}"
            if is_sb
            else f"gdrive:Tabulas Card Hub/Log Digests/{eff_date}"
        )

        # Offline pytest guard: never invoke live rclone subprocess during isolated tests unless runner is mocked
        if runner is None and str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip():
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
            last_utc = _dt.now(_tz.utc).isoformat(timespec="seconds")
            res_skip = {
                "ok": True,
                "success": True,
                "skipped_live_rclone": True,
                "synced_files": synced_files,
                "total_files": total_files,
                "stage_dir": str(stage_dir),
                "remote_dest": remote_dest,
                "sandbox_mode": is_sb,
                "elapsed_ms": elapsed_ms,
                "last_synced_at_utc": last_utc,
                "digest_regenerated": digest_regenerated,
                "digest_path": digest_path_str,
                "message": f"Staged {synced_files}/{total_files} log file(s) (live rclone skipped in isolated test).",
            }
            _LAST_LOG_SYNC_STATE.update(res_skip)
            return res_skip

        exe_p = Path(rclone_bin) if rclone_bin is not None else locate_rclone_binary()
        if exe_p is None or (runner is None and not exe_p.is_file()):
            return {
                "ok": False,
                "success": False,
                "error": "rclone_not_found",
                "message": "rclone.exe not found on PATH or WinGet Links. Install rclone (`winget install Rclone.Rclone`) and configure the `gdrive:` remote.",
                "synced_files": synced_files,
                "total_files": total_files,
                "remote_dest": remote_dest,
            }

        conf_p = Path(rclone_conf) if rclone_conf is not None else locate_rclone_config()
        if conf_p is not None and (runner is not None or conf_p.is_file()):
            pass
        elif runner is None:
            return {
                "ok": False,
                "success": False,
                "error": "rclone_config_missing",
                "message": "rclone.conf not found in %APPDATA%\\rclone\\rclone.conf. Run `rclone config` to set up the `gdrive:` remote.",
                "synced_files": synced_files,
                "total_files": total_files,
                "remote_dest": remote_dest,
            }

        cmd = [
            str(exe_p),
            "copy",
            str(stage_dir),
            remote_dest,
            "--fast-list",
            "--transfers",
            "4",
            "--checkers",
            "8",
            "--exclude",
            ".sync_manifest.json",
            "--exclude",
            ".*.tmp_*",
        ]
        if conf_p is not None:
            cmd.extend(["--config", str(conf_p)])

        exec_fn = runner if runner is not None else subprocess.run
        proc = exec_fn(cmd, capture_output=True, text=True, timeout=120)
        rc = int(getattr(proc, "returncode", 0) or 0)
        if rc != 0:
            err_txt = str(getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or f"rclone exited with code {rc}").strip()
            return {
                "ok": False,
                "success": False,
                "error": "rclone_failed",
                "message": f"rclone sync failed (exit {rc}): {err_txt[:300]}",
                "synced_files": synced_files,
                "total_files": total_files,
                "remote_dest": remote_dest,
                "sandbox_mode": is_sb,
            }

        elapsed_ms = int(round((time.perf_counter() - t0) * 1000))
        last_utc = _dt.now(_tz.utc).isoformat(timespec="seconds")
        res = {
            "ok": True,
            "success": True,
            "synced_files": synced_files,
            "total_files": total_files,
            "stage_dir": str(stage_dir),
            "remote_dest": remote_dest,
            "sandbox_mode": is_sb,
            "elapsed_ms": elapsed_ms,
            "last_synced_at_utc": last_utc,
            "digest_regenerated": digest_regenerated,
            "digest_path": digest_path_str,
            "message": f"Synced {synced_files} changed ({total_files} total) log file(s) to {remote_dest} in {elapsed_ms}ms.",
        }
        _LAST_LOG_SYNC_STATE.update(res)
        return res
    finally:
        _LOG_SYNC_LOCK.release()
