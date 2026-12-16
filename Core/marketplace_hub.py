from __future__ import annotations

# ==============================================================================
# Core/marketplace_hub.py - MULTI-MARKETPLACE CONNECTORS, QUEUE & REPRICING HUB
# ==============================================================================
import abc
import json
import math
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

import Core.config as _cfg
from Core.bookkeeping_assets import (
    INACTIVE_INVENTORY_STATUSES,
    resolve_current_state_card_value,
)
from Core.valuation_store import load_valuation_overrides

__version__ = "0.25.0-sprint5"

# ==============================================================================
# CONSTANTS & DEFAULTS
# ==============================================================================

VALID_INTEGRATION_MODES: tuple[str, ...] = (
    "official_api",
    "csv_selenium",
    "companion_queue",
    "custom",
)

VALID_PLATFORM_STATUSES: tuple[str, ...] = (
    "not_configured",
    "sandbox_ready",
    "connected",
)

VALID_QUEUE_ACTIONS: tuple[str, ...] = (
    "post",
    "refresh",
    "reprice",
    "delist",
)

VALID_APPROVAL_STATUSES: tuple[str, ...] = (
    "pending_approval",
    "approved",
)

VALID_EXECUTION_STATUSES: tuple[str, ...] = (
    "queued",
    "scheduled",
    "paused",
    "cancelled",
    "simulated_done",
    "failed",
)

CAPABILITY_KEYS: tuple[str, ...] = (
    "auto_post",
    "auto_refresh",
    "schedule_post",
    "auto_reprice",
    "messaging",
)

BUILTIN_PLATFORM_IDS: tuple[str, ...] = (
    "ebay",
    "card_dealer_pro",
    "collx",
)

DEFAULT_AUTOMATION_RULES: dict[str, Any] = {
    "refresh_interval_days": 7,
    "markup_pct": 10.0,
    "min_floor_price": 1.0,
    "min_reprice_delta_pct": 5.0,
    "max_daily_posts": 25,
}

_LISTING_PRICE_FIELDS: tuple[str, ...] = (
    "Listing_Price",
    "List_Price",
    "Current_List_Price",
    "Target_Price",
    "Asking_Price",
    "Price",
)

_PLATFORM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_MAX_ACTIVITY_LOG_ENTRIES = 500


# ==============================================================================
# INTERNAL HELPERS
# ==============================================================================

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s.lower() in ("nan", "none", "<na>", "null"):
        return ""
    return s


def _to_float_or_none(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    s = _clean_str(val).replace("$", "").replace(",", "")
    if not s:
        return None
    try:
        num = float(s)
    except (TypeError, ValueError):
        return None
    if math.isnan(num) or math.isinf(num):
        return None
    return round(num, 2)


def _to_int_or_none(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(str(val).strip().replace(",", ""))
        if not math.isfinite(f):
            return None
        return int(f)
    except (TypeError, ValueError, OverflowError):
        return None


def _to_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    s = _clean_str(val).lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    return default


def _slugify_platform_id(raw: Any) -> str:
    s = _clean_str(raw).lower()
    s = re.sub(r"[^a-z0-9_-]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_-")
    return s


def _parse_iso_dt(value: Any) -> datetime:
    s = _clean_str(value)
    if not s:
        raise ValueError("ISO timestamp must be a non-empty string")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_live_data_dir() -> Path:
    init_base = getattr(_cfg, "_INITIAL_BASE_DIR", None)
    init_data = (Path(init_base) / "Data") if init_base is not None else None
    cfg_data = getattr(_cfg, "DATA_DIR", None)
    if cfg_data is not None and init_data is not None and Path(cfg_data) != init_data:
        return Path(cfg_data)
    return _cfg.resolve_sandbox_write_path(_cfg.get_live_base_dir() / "Data")


def _default_config_path() -> Path:
    return _resolve_live_data_dir() / "marketplace_config.json"


def _default_queue_path() -> Path:
    return _resolve_live_data_dir() / "marketplace_queue.json"


def _resolve_config_path(path: Optional[Path | str] = None) -> Path:
    return Path(path) if path is not None else _default_config_path()


def _resolve_queue_path(path: Optional[Path | str] = None) -> Path:
    return Path(path) if path is not None else _default_queue_path()


def _read_json_dict(target_path: Path) -> dict[str, Any]:
    if not target_path.exists():
        return {}
    try:
        raw = target_path.read_text(encoding="utf-8")
        if not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_dict(target_path: Path, data: dict[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    _cfg.atomic_write_text(target_path, json.dumps(data, indent=2, ensure_ascii=False))


def _records_to_list(records: Optional[Any]) -> list[Mapping[str, Any]]:
    if records is None:
        return []
    if hasattr(records, "to_dict") and callable(records.to_dict):
        try:
            converted = records.to_dict(orient="records")
            if isinstance(converted, list):
                return [r for r in converted if isinstance(r, Mapping)]
        except Exception:
            pass
    if isinstance(records, Iterable) and not isinstance(records, (str, bytes, Mapping)):
        return [r for r in records if isinstance(r, Mapping)]
    return []


def _get_first(record: Mapping[str, Any], keys: tuple[str, ...], default: str = "") -> str:
    for k in keys:
        if k in record:
            val = _clean_str(record.get(k))
            if val:
                return val
    return default


# ==============================================================================
# CREDENTIAL MASKING & SECRET PRESERVATION
# ==============================================================================

def is_masked_secret(value: Any) -> bool:
    """Returns True if `value` is a masked secret placeholder (e.g., `••••1234` or `••••••••`)."""
    s = _clean_str(value)
    if not s:
        return False
    if s.startswith("••••") or s.startswith("****"):
        return True
    if all(ch in ("•", "*") for ch in s):
        return True
    return False


def mask_secret_value(value: Any) -> str:
    """Masks a single secret string, preserving at most the last 4 chars when long enough."""
    s = _clean_str(value)
    if not s:
        return ""
    if is_masked_secret(s):
        return s
    if len(s) > 4:
        return f"••••{s[-4:]}"
    return "••••••••"


def mask_credentials(credentials: Optional[Mapping[str, Any]]) -> dict[str, str]:
    """Returns a copy of `credentials` with every non-empty value masked."""
    if not isinstance(credentials, Mapping):
        return {}
    masked: dict[str, str] = {}
    for k, v in credentials.items():
        key = _clean_str(k)
        if not key:
            continue
        masked[key] = mask_secret_value(v)
    return masked


def _merge_credentials(
    existing: Optional[Mapping[str, Any]],
    incoming: Optional[Mapping[str, Any]],
) -> dict[str, str]:
    """
    Merges `incoming` credential updates into `existing` stored credentials.
    Masked placeholders in `incoming` preserve the existing raw secret rather than
    overwriting it with bullet characters.
    """
    merged: dict[str, str] = {}
    if isinstance(existing, Mapping):
        for k, v in existing.items():
            key = _clean_str(k)
            if key:
                merged[key] = _clean_str(v)
    if not isinstance(incoming, Mapping):
        return merged

    for k, v in incoming.items():
        key = _clean_str(k)
        if not key:
            continue
        val_str = _clean_str(v)
        if not val_str:
            merged[key] = ""
        elif is_masked_secret(val_str):
            # Preserve previously stored secret; never persist mask bullets
            merged[key] = merged.get(key, "")
        else:
            merged[key] = val_str
    return merged


# ==============================================================================
# EXTENSIBLE CONNECTOR CONTRACT & SANDBOX IMPLEMENTATIONS
# ==============================================================================

class BaseMarketplaceConnector(abc.ABC):
    """
    Abstract connector contract for marketplace integrations.
    All foundation connectors default to Sandbox / Dry-Run mode and NEVER perform
    live outbound HTTP requests.
    """

    platform_id: str = "custom"
    display_name: str = "Custom Marketplace"
    integration_mode: str = "custom"
    default_capabilities: dict[str, bool] = {
        "auto_post": True,
        "auto_refresh": True,
        "schedule_post": True,
        "auto_reprice": True,
        "messaging": False,
    }
    required_credential_keys: tuple[str, ...] = ()

    def __init__(self, config: Optional[Mapping[str, Any]] = None) -> None:
        self.config: dict[str, Any] = dict(config) if isinstance(config, Mapping) else {}

    @property
    def capabilities(self) -> dict[str, bool]:
        caps = dict(self.default_capabilities)
        cfg_caps = self.config.get("capabilities")
        if isinstance(cfg_caps, Mapping):
            for key in CAPABILITY_KEYS:
                if key in cfg_caps:
                    caps[key] = _to_bool(cfg_caps[key], caps.get(key, False))
        return caps

    def _effective_config(self, config: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        merged = dict(self.config)
        if isinstance(config, Mapping):
            merged.update(config)
        return merged

    def _is_sandbox(self, config: Optional[Mapping[str, Any]] = None) -> bool:
        eff = self._effective_config(config)
        return _to_bool(eff.get("sandbox_mode"), default=True)

    def _build_simulation_response(
        self,
        action: str,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
        extra_preview: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        eff = self._effective_config(config)
        pid = _clean_str(eff.get("id")) or self.platform_id
        mode = _clean_str(eff.get("integration_mode")) or self.integration_mode
        sku = _clean_str(item.get("sku") or item.get("SKU"))
        title = _clean_str(item.get("card_title") or item.get("title")) or sku or "Untitled Card"
        current_price = _to_float_or_none(item.get("current_price"))
        target_price = _to_float_or_none(item.get("target_price"))
        ts = _now_iso()

        if not self._is_sandbox(eff):
            return {
                "ok": False,
                "simulated": False,
                "sandbox_mode": False,
                "live_executed": False,
                "platform_id": pid,
                "integration_mode": mode,
                "action": action,
                "sku": sku,
                "card_title": title,
                "previous_price": current_price,
                "target_price": target_price,
                "error": "live_adapter_not_wired",
                "message": (
                    f"Live {self.display_name} adapter is not yet wired and requires "
                    "production credentials. No outbound HTTP call was made."
                ),
                "timestamp": ts,
            }

        sku_slug = re.sub(r"[^a-zA-Z0-9_-]+", "", sku) or "item"
        preview: dict[str, Any] = {
            "platform_id": pid,
            "integration_mode": mode,
            "action": action,
            "sku": sku,
            "card_title": title,
            "current_price": current_price,
            "target_price": target_price,
        }
        if isinstance(extra_preview, Mapping):
            preview.update(extra_preview)

        return {
            "ok": True,
            "simulated": True,
            "sandbox_mode": True,
            "live_executed": False,
            "platform_id": pid,
            "integration_mode": mode,
            "action": action,
            "sku": sku,
            "card_title": title,
            "previous_price": current_price,
            "target_price": target_price,
            "external_listing_id": f"sim-{pid}-{sku_slug}",
            "message": f"[SANDBOX] Simulated {action} on {self.display_name} for {sku or title}.",
            "payload_preview": preview,
            "timestamp": ts,
        }

    def validate_config(self, config: Mapping[str, Any]) -> dict[str, Any]:
        errors: list[str] = []
        warnings: list[str] = []
        if not isinstance(config, Mapping):
            return {
                "valid": False,
                "errors": ["Config must be a mapping."],
                "warnings": [],
                "status": "not_configured",
            }

        mode = _clean_str(config.get("integration_mode")) or self.integration_mode
        if mode not in VALID_INTEGRATION_MODES:
            errors.append(f"Unsupported integration_mode: {mode!r}")

        sandbox = _to_bool(config.get("sandbox_mode"), default=True)
        creds = config.get("credentials") if isinstance(config.get("credentials"), Mapping) else {}
        missing_keys = [k for k in self.required_credential_keys if not _clean_str(creds.get(k))]

        if sandbox:
            if missing_keys:
                warnings.append(
                    f"Sandbox mode active; live credentials not set: {', '.join(missing_keys)}"
                )
            status = "sandbox_ready"
        else:
            if missing_keys:
                errors.append(
                    f"Missing required credentials for live mode: {', '.join(missing_keys)}"
                )
                status = "not_configured"
            else:
                warnings.append("Live transport adapter is not wired yet; operations remain offline.")
                status = "connected"

        return {
            "valid": len(errors) == 0,
            "errors": errors,
            "warnings": warnings,
            "status": status,
        }

    @abc.abstractmethod
    def post_listing(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Creates/publishes a listing on the target marketplace."""

    @abc.abstractmethod
    def refresh_listing(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Refreshes/relists an existing listing to boost freshness."""

    @abc.abstractmethod
    def update_price(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Updates the asking/buy-it-now price of an existing listing."""

    @abc.abstractmethod
    def delist(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """Ends/removes an active listing from the target marketplace."""


class EbayConnector(BaseMarketplaceConnector):
    platform_id = "ebay"
    display_name = "eBay"
    integration_mode = "official_api"
    default_capabilities = {
        "auto_post": True,
        "auto_refresh": True,
        "schedule_post": True,
        "auto_reprice": True,
        "messaging": True,
    }
    required_credential_keys = ("client_id", "client_secret", "refresh_token")

    def post_listing(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "post",
            item,
            config,
            extra_preview={"api_endpoint": "sell/inventory/v1/offer/publish", "format": "FIXED_PRICE"},
        )

    def refresh_listing(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "refresh",
            item,
            config,
            extra_preview={"api_endpoint": "sell/inventory/v1/offer/relist", "strategy": "end_and_relist"},
        )

    def update_price(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "reprice",
            item,
            config,
            extra_preview={"api_endpoint": "sell/inventory/v1/bulk_update_price_quantity"},
        )

    def delist(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "delist",
            item,
            config,
            extra_preview={"api_endpoint": "sell/inventory/v1/offer/withdraw"},
        )


class CardDealerProConnector(BaseMarketplaceConnector):
    platform_id = "card_dealer_pro"
    display_name = "Card Dealer Pro"
    integration_mode = "csv_selenium"
    default_capabilities = {
        "auto_post": True,
        "auto_refresh": True,
        "schedule_post": True,
        "auto_reprice": True,
        "messaging": False,
    }
    required_credential_keys = ("account_email", "api_key")

    def post_listing(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "post",
            item,
            config,
            extra_preview={"transport": "csv_batch_export", "sync_channel": "cdp_inventory_push"},
        )

    def refresh_listing(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "refresh",
            item,
            config,
            extra_preview={"transport": "selenium_sync_queue", "sync_channel": "cdp_relist"},
        )

    def update_price(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "reprice",
            item,
            config,
            extra_preview={"transport": "csv_price_patch", "sync_channel": "cdp_reprice"},
        )

    def delist(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "delist",
            item,
            config,
            extra_preview={"transport": "csv_status_patch", "sync_channel": "cdp_delist"},
        )


class CollxConnector(BaseMarketplaceConnector):
    platform_id = "collx"
    display_name = "CollX"
    integration_mode = "companion_queue"
    default_capabilities = {
        "auto_post": False,
        "auto_refresh": False,
        "schedule_post": True,
        "auto_reprice": True,
        "messaging": False,
    }
    required_credential_keys = ("username",)

    def post_listing(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "post",
            item,
            config,
            extra_preview={"delivery": "companion_queue_handoff", "manual_confirm_required": True},
        )

    def refresh_listing(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "refresh",
            item,
            config,
            extra_preview={"delivery": "companion_queue_handoff", "action_hint": "bump_listing"},
        )

    def update_price(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "reprice",
            item,
            config,
            extra_preview={"delivery": "companion_queue_handoff", "action_hint": "update_asking_price"},
        )

    def delist(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "delist",
            item,
            config,
            extra_preview={"delivery": "companion_queue_handoff", "action_hint": "mark_unavailable"},
        )


class CustomMarketplaceConnector(BaseMarketplaceConnector):
    platform_id = "custom"
    display_name = "Custom Marketplace"
    integration_mode = "custom"
    default_capabilities = {
        "auto_post": True,
        "auto_refresh": True,
        "schedule_post": True,
        "auto_reprice": True,
        "messaging": False,
    }
    required_credential_keys = ()

    def __init__(
        self,
        platform_id: str = "custom",
        config: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(config=config)
        clean_pid = _slugify_platform_id(platform_id) or "custom"
        self.platform_id = clean_pid
        cfg_name = _clean_str(self.config.get("name"))
        self.display_name = cfg_name or clean_pid.replace("_", " ").title()
        cfg_mode = _clean_str(self.config.get("integration_mode"))
        if cfg_mode in VALID_INTEGRATION_MODES:
            self.integration_mode = cfg_mode

    def post_listing(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "post",
            item,
            config,
            extra_preview={"adapter": "custom_connector"},
        )

    def refresh_listing(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "refresh",
            item,
            config,
            extra_preview={"adapter": "custom_connector"},
        )

    def update_price(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "reprice",
            item,
            config,
            extra_preview={"adapter": "custom_connector"},
        )

    def delist(
        self,
        item: Mapping[str, Any],
        config: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        return self._build_simulation_response(
            "delist",
            item,
            config,
            extra_preview={"adapter": "custom_connector"},
        )


CONNECTOR_REGISTRY: dict[str, type[BaseMarketplaceConnector]] = {
    "ebay": EbayConnector,
    "card_dealer_pro": CardDealerProConnector,
    "collx": CollxConnector,
    "custom": CustomMarketplaceConnector,
}


def get_connector(
    platform_id: str,
    config: Optional[Mapping[str, Any]] = None,
) -> BaseMarketplaceConnector:
    """
    Returns an instantiated connector for `platform_id`.
    Built-in IDs resolve to their dedicated connector classes; unknown/custom IDs
    resolve cleanly to `CustomMarketplaceConnector`.
    """
    pid = _slugify_platform_id(platform_id)
    if not pid:
        raise ValueError("platform_id must be a non-empty string")
    cls = CONNECTOR_REGISTRY.get(pid)
    if cls is None:
        return CustomMarketplaceConnector(platform_id=pid, config=config)
    if cls is CustomMarketplaceConnector:
        return CustomMarketplaceConnector(platform_id=pid, config=config)
    return cls(config=config)


# ==============================================================================
# PLATFORM CONFIGURATION STORE (marketplace_config.json)
# ==============================================================================

def _default_builtin_platforms() -> list[dict[str, Any]]:
    return [
        {
            "id": "ebay",
            "name": "eBay",
            "is_builtin": True,
            "integration_mode": "official_api",
            "enabled": False,
            "sandbox_mode": True,
            "require_manual_approval": True,
            "status": "sandbox_ready",
            "credentials": {
                "client_id": "",
                "client_secret": "",
                "refresh_token": "",
                "marketplace_id": "EBAY_US",
            },
            "capabilities": dict(EbayConnector.default_capabilities),
            "automation_rules": dict(DEFAULT_AUTOMATION_RULES),
        },
        {
            "id": "card_dealer_pro",
            "name": "Card Dealer Pro",
            "is_builtin": True,
            "integration_mode": "csv_selenium",
            "enabled": False,
            "sandbox_mode": True,
            "require_manual_approval": True,
            "status": "sandbox_ready",
            "credentials": {
                "account_email": "",
                "api_key": "",
                "export_profile": "default",
            },
            "capabilities": dict(CardDealerProConnector.default_capabilities),
            "automation_rules": dict(DEFAULT_AUTOMATION_RULES),
        },
        {
            "id": "collx",
            "name": "CollX",
            "is_builtin": True,
            "integration_mode": "companion_queue",
            "enabled": False,
            "sandbox_mode": True,
            "require_manual_approval": True,
            "status": "sandbox_ready",
            "credentials": {
                "username": "",
                "partner_token": "",
            },
            "capabilities": dict(CollxConnector.default_capabilities),
            "automation_rules": dict(DEFAULT_AUTOMATION_RULES),
        },
    ]


def _validate_and_normalize_rules(
    raw_rules: Optional[Mapping[str, Any]],
    base_rules: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    rules = dict(DEFAULT_AUTOMATION_RULES)
    if isinstance(base_rules, Mapping):
        rules.update(base_rules)
    if not isinstance(raw_rules, Mapping):
        return rules

    if "refresh_interval_days" in raw_rules:
        val = _to_int_or_none(raw_rules.get("refresh_interval_days"))
        if val is None or val < 1:
            raise ValueError("automation_rules.refresh_interval_days must be an integer >= 1")
        rules["refresh_interval_days"] = val

    if "markup_pct" in raw_rules:
        val = _to_float_or_none(raw_rules.get("markup_pct"))
        if val is None or val < -95.0:
            raise ValueError("automation_rules.markup_pct must be a number >= -95.0")
        rules["markup_pct"] = val

    if "min_floor_price" in raw_rules:
        val = _to_float_or_none(raw_rules.get("min_floor_price"))
        if val is None or val < 0.0:
            raise ValueError("automation_rules.min_floor_price must be a non-negative number")
        rules["min_floor_price"] = val

    if "min_reprice_delta_pct" in raw_rules:
        val = _to_float_or_none(raw_rules.get("min_reprice_delta_pct"))
        if val is None or val < 0.0:
            raise ValueError("automation_rules.min_reprice_delta_pct must be a non-negative number")
        rules["min_reprice_delta_pct"] = val

    if "max_daily_posts" in raw_rules:
        val = _to_int_or_none(raw_rules.get("max_daily_posts"))
        if val is None or val < 1:
            raise ValueError("automation_rules.max_daily_posts must be an integer >= 1")
        rules["max_daily_posts"] = val

    return rules


def _normalize_capabilities(
    raw_caps: Optional[Mapping[str, Any]],
    default_caps: Optional[Mapping[str, bool]] = None,
) -> dict[str, bool]:
    base = {k: False for k in CAPABILITY_KEYS}
    if isinstance(default_caps, Mapping):
        for k in CAPABILITY_KEYS:
            if k in default_caps:
                base[k] = _to_bool(default_caps[k], False)
    if isinstance(raw_caps, Mapping):
        for k in CAPABILITY_KEYS:
            if k in raw_caps:
                base[k] = _to_bool(raw_caps[k], base[k])
    return base


def _derive_platform_status(platform: Mapping[str, Any]) -> str:
    sandbox = _to_bool(platform.get("sandbox_mode"), default=True)
    if sandbox:
        return "sandbox_ready"
    creds = platform.get("credentials") if isinstance(platform.get("credentials"), Mapping) else {}
    has_any_cred = any(bool(_clean_str(v)) for v in creds.values())
    return "connected" if has_any_cred else "not_configured"


def _normalize_platform_entry(
    raw: Mapping[str, Any],
    *,
    builtin_seed: Optional[Mapping[str, Any]] = None,
    existing_entry: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    seed = dict(builtin_seed) if isinstance(builtin_seed, Mapping) else {}
    prev = dict(existing_entry) if isinstance(existing_entry, Mapping) else {}

    pid = _slugify_platform_id(raw.get("id") or prev.get("id") or seed.get("id"))
    if not pid or not _PLATFORM_ID_RE.match(pid):
        raise ValueError(f"Invalid platform id: {raw.get('id')!r}")

    is_builtin = bool(seed.get("is_builtin", False)) or pid in BUILTIN_PLATFORM_IDS
    name = _clean_str(raw.get("name")) or _clean_str(prev.get("name")) or _clean_str(seed.get("name"))
    if not name:
        raise ValueError("Platform name must be a non-empty string")

    mode = (
        _clean_str(raw.get("integration_mode"))
        or _clean_str(prev.get("integration_mode"))
        or _clean_str(seed.get("integration_mode"))
        or "custom"
    )
    if mode not in VALID_INTEGRATION_MODES:
        raise ValueError(
            f"Invalid integration_mode {mode!r}; expected one of {VALID_INTEGRATION_MODES}"
        )

    enabled = _to_bool(
        raw.get("enabled") if "enabled" in raw else prev.get("enabled", seed.get("enabled", False)),
        default=False,
    )
    sandbox_mode = _to_bool(
        raw.get("sandbox_mode")
        if "sandbox_mode" in raw
        else prev.get("sandbox_mode", seed.get("sandbox_mode", True)),
        default=True,
    )
    require_manual_approval = _to_bool(
        raw.get("require_manual_approval")
        if "require_manual_approval" in raw
        else prev.get("require_manual_approval", seed.get("require_manual_approval", True)),
        default=True,
    )

    base_creds = prev.get("credentials") if isinstance(prev.get("credentials"), Mapping) else seed.get("credentials")
    credentials = _merge_credentials(base_creds, raw.get("credentials") if "credentials" in raw else None)

    default_caps = prev.get("capabilities") or seed.get("capabilities") or CustomMarketplaceConnector.default_capabilities
    capabilities = _normalize_capabilities(raw.get("capabilities"), default_caps=default_caps)

    base_rules = prev.get("automation_rules") or seed.get("automation_rules") or DEFAULT_AUTOMATION_RULES
    automation_rules = _validate_and_normalize_rules(raw.get("automation_rules"), base_rules=base_rules)

    entry: dict[str, Any] = {
        "id": pid,
        "name": name,
        "is_builtin": is_builtin,
        "integration_mode": mode,
        "enabled": enabled,
        "sandbox_mode": sandbox_mode,
        "require_manual_approval": require_manual_approval,
        "credentials": credentials,
        "capabilities": capabilities,
        "automation_rules": automation_rules,
    }

    if "status" in raw and _clean_str(raw.get("status")):
        status_val = _clean_str(raw.get("status"))
        if status_val not in VALID_PLATFORM_STATUSES:
            raise ValueError(
                f"Invalid status {status_val!r}; expected one of {VALID_PLATFORM_STATUSES}"
            )
        entry["status"] = status_val
    else:
        entry["status"] = _derive_platform_status(entry)

    return entry


def _normalize_config_store(
    raw: Optional[Mapping[str, Any]],
    existing_store: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    raw_dict = raw if isinstance(raw, Mapping) else {}
    existing_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(existing_store, Mapping) and isinstance(existing_store.get("platforms"), list):
        for p in existing_store["platforms"]:
            if isinstance(p, Mapping) and _clean_str(p.get("id")):
                existing_by_id[_slugify_platform_id(p["id"])] = dict(p)

    builtin_seeds = {p["id"]: p for p in _default_builtin_platforms()}
    incoming_by_id: dict[str, Mapping[str, Any]] = {}
    incoming_order: list[str] = []

    raw_platforms = raw_dict.get("platforms")
    if isinstance(raw_platforms, list):
        for p in raw_platforms:
            if not isinstance(p, Mapping):
                continue
            pid = _slugify_platform_id(p.get("id"))
            if not pid:
                continue
            incoming_by_id[pid] = p
            if pid not in incoming_order:
                incoming_order.append(pid)

    normalized_platforms: list[dict[str, Any]] = []
    seen: set[str] = set()

    # Always seed built-ins first in canonical order
    for bid in BUILTIN_PLATFORM_IDS:
        seed = builtin_seeds[bid]
        inc = incoming_by_id.get(bid, {})
        prev = existing_by_id.get(bid)
        normalized_platforms.append(
            _normalize_platform_entry(inc, builtin_seed=seed, existing_entry=prev)
        )
        seen.add(bid)

    # Append custom platforms
    for pid in incoming_order:
        if pid in seen:
            continue
        normalized_platforms.append(
            _normalize_platform_entry(
                incoming_by_id[pid],
                builtin_seed=None,
                existing_entry=existing_by_id.get(pid),
            )
        )
        seen.add(pid)

    return {
        "version": int(raw_dict.get("version", 1) or 1),
        "updated_at": _clean_str(raw_dict.get("updated_at")) or _now_iso(),
        "platforms": normalized_platforms,
    }


def _mask_platform_dict(platform: Mapping[str, Any], mask_secrets: bool = True) -> dict[str, Any]:
    out = dict(platform)
    out["credentials"] = (
        mask_credentials(platform.get("credentials"))
        if mask_secrets
        else dict(platform.get("credentials") or {})
    )
    out["capabilities"] = dict(platform.get("capabilities") or {})
    out["automation_rules"] = dict(platform.get("automation_rules") or {})
    return out


def _mask_config_store(store: Mapping[str, Any], mask_secrets: bool = True) -> dict[str, Any]:
    return {
        "version": int(store.get("version", 1) or 1),
        "updated_at": _clean_str(store.get("updated_at")) or _now_iso(),
        "platforms": [
            _mask_platform_dict(p, mask_secrets=mask_secrets)
            for p in (store.get("platforms") or [])
            if isinstance(p, Mapping)
        ],
    }


def load_marketplace_config(
    path: Optional[Path | str] = None,
    mask_secrets: bool = True,
) -> dict[str, Any]:
    """
    Loads `marketplace_config.json` (or custom `path`), seeded with built-in platforms.
    Masks credential secrets by default (`mask_secrets=True`).
    """
    target = _resolve_config_path(path)
    raw = _read_json_dict(target)
    store = _normalize_config_store(raw)
    return _mask_config_store(store, mask_secrets=mask_secrets)


def save_marketplace_config(
    config_data: Mapping[str, Any],
    path: Optional[Path | str] = None,
    mask_secrets: bool = True,
) -> dict[str, Any]:
    """
    Validates and atomically persists `marketplace_config.json`, preserving stored
    credentials whenever incoming values contain masked placeholders.
    """
    if not isinstance(config_data, Mapping):
        raise ValueError("config_data must be a mapping")
    target = _resolve_config_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        existing = _normalize_config_store(_read_json_dict(target))
        merged = _normalize_config_store(config_data, existing_store=existing)
        merged["updated_at"] = _now_iso()
        _write_json_dict(target, merged)
    return _mask_config_store(merged, mask_secrets=mask_secrets)


def get_marketplace_platform(
    platform_id: str,
    path: Optional[Path | str] = None,
    mask_secrets: bool = True,
) -> Optional[dict[str, Any]]:
    """Returns a single platform config dict by `platform_id`, or `None` if not found."""
    pid = _slugify_platform_id(platform_id)
    if not pid:
        return None
    store = load_marketplace_config(path=path, mask_secrets=mask_secrets)
    for p in store["platforms"]:
        if p["id"] == pid:
            return dict(p)
    return None


def add_custom_marketplace(
    payload: Mapping[str, Any],
    path: Optional[Path | str] = None,
    mask_secrets: bool = True,
) -> dict[str, Any]:
    """Adds a new custom marketplace platform to `marketplace_config.json`."""
    if not isinstance(payload, Mapping):
        raise ValueError("payload must be a mapping")

    name = _clean_str(payload.get("name"))
    if not name:
        raise ValueError("Custom marketplace 'name' is required")

    raw_id = payload.get("id") if _clean_str(payload.get("id")) else name
    pid = _slugify_platform_id(raw_id)
    if not pid or not _PLATFORM_ID_RE.match(pid):
        raise ValueError(f"Invalid platform id {raw_id!r}; use lowercase letters, digits, '-' or '_'")
    if pid in BUILTIN_PLATFORM_IDS:
        raise ValueError(f"Cannot create custom marketplace with reserved built-in id {pid!r}")

    candidate_raw = dict(payload)
    candidate_raw["id"] = pid
    candidate_raw["name"] = name
    candidate_raw["is_builtin"] = False
    candidate_raw.setdefault("integration_mode", "custom")
    candidate_raw.setdefault("enabled", False)
    candidate_raw.setdefault("sandbox_mode", True)
    candidate_raw.setdefault("require_manual_approval", True)

    target = _resolve_config_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_config_store(_read_json_dict(target))
        if any(p["id"] == pid for p in store["platforms"]):
            raise ValueError(f"Marketplace platform {pid!r} already exists")
        created = _normalize_platform_entry(candidate_raw)
        created["is_builtin"] = False
        store["platforms"].append(created)
        store["updated_at"] = _now_iso()
        _write_json_dict(target, store)

    return _mask_platform_dict(created, mask_secrets=mask_secrets)


def update_marketplace_config(
    platform_id: str,
    patch: Mapping[str, Any],
    path: Optional[Path | str] = None,
    mask_secrets: bool = True,
) -> dict[str, Any]:
    """
    Applies a partial update (`patch`) to an existing marketplace platform.
    Preserves stored credentials when `patch["credentials"]` contains masked placeholders.
    """
    pid = _slugify_platform_id(platform_id)
    if not pid:
        raise ValueError("platform_id must be a non-empty string")
    if not isinstance(patch, Mapping):
        raise ValueError("patch must be a mapping")

    target = _resolve_config_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_config_store(_read_json_dict(target))
        idx = next((i for i, p in enumerate(store["platforms"]) if p["id"] == pid), -1)
        if idx < 0:
            raise ValueError(f"Marketplace platform {pid!r} not found")

        existing = store["platforms"][idx]
        patch_clean = dict(patch)
        patch_clean["id"] = pid
        patch_clean["is_builtin"] = existing["is_builtin"]
        if "status" not in patch_clean:
            # Allow status to re-derive when sandbox_mode/credentials change
            patch_clean.pop("status", None)

        builtin_seed = next((b for b in _default_builtin_platforms() if b["id"] == pid), None)
        updated = _normalize_platform_entry(
            patch_clean,
            builtin_seed=builtin_seed,
            existing_entry=existing,
        )
        store["platforms"][idx] = updated
        store["updated_at"] = _now_iso()
        _write_json_dict(target, store)

    return _mask_platform_dict(updated, mask_secrets=mask_secrets)


def delete_custom_marketplace(
    platform_id: str,
    path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Deletes a custom marketplace platform. Built-in platforms cannot be deleted."""
    pid = _slugify_platform_id(platform_id)
    if not pid:
        raise ValueError("platform_id must be a non-empty string")
    if pid in BUILTIN_PLATFORM_IDS:
        raise ValueError(f"Cannot delete built-in marketplace platform {pid!r}")

    target = _resolve_config_path(path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_config_store(_read_json_dict(target))
        idx = next((i for i, p in enumerate(store["platforms"]) if p["id"] == pid), -1)
        if idx < 0:
            raise ValueError(f"Marketplace platform {pid!r} not found")
        if store["platforms"][idx].get("is_builtin"):
            raise ValueError(f"Cannot delete built-in marketplace platform {pid!r}")
        removed = store["platforms"].pop(idx)
        store["updated_at"] = _now_iso()
        _write_json_dict(target, store)

    return {"deleted": True, "platform_id": pid, "name": removed.get("name", pid)}


# ==============================================================================
# UNIFIED ACTION QUEUE (marketplace_queue.json)
# ==============================================================================

def _normalize_queue_store(raw: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    raw_dict = raw if isinstance(raw, Mapping) else {}
    raw_items = raw_dict.get("items") if isinstance(raw_dict.get("items"), list) else []
    raw_log = raw_dict.get("activity_log") if isinstance(raw_dict.get("activity_log"), list) else []
    return {
        "version": int(raw_dict.get("version", 1) or 1),
        "updated_at": _clean_str(raw_dict.get("updated_at")) or _now_iso(),
        "items": [dict(it) for it in raw_items if isinstance(it, Mapping)],
        "activity_log": [dict(entry) for entry in raw_log if isinstance(entry, Mapping)][-_MAX_ACTIVITY_LOG_ENTRIES:],
    }


def load_marketplace_queue(path: Optional[Path | str] = None) -> dict[str, Any]:
    """Loads `marketplace_queue.json` (or custom `path`), returning normalized queue store."""
    target = _resolve_queue_path(path)
    return _normalize_queue_store(_read_json_dict(target))


def _coerce_id_list(item_ids: str | Iterable[str]) -> list[str]:
    if isinstance(item_ids, str):
        cid = _clean_str(item_ids)
        return [cid] if cid else []
    if isinstance(item_ids, Iterable):
        out: list[str] = []
        for x in item_ids:
            cid = _clean_str(x)
            if cid and cid not in out:
                out.append(cid)
        return out
    return []


def enqueue_marketplace_actions(
    items: list[dict[str, Any]],
    config_path: Optional[Path | str] = None,
    queue_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Enqueues one or more marketplace actions (`post`, `refresh`, `reprice`, `delist`)
    into `marketplace_queue.json`, applying each platform's `require_manual_approval`
    and `scheduled_for` status rules.
    """
    if not isinstance(items, list):
        raise ValueError("items must be a list of action dicts")

    cfg_store = load_marketplace_config(path=config_path, mask_secrets=True)
    platforms_by_id = {p["id"]: p for p in cfg_store["platforms"]}

    now_str = _now_iso()
    created: list[dict[str, Any]] = []

    for idx, raw_item in enumerate(items):
        if not isinstance(raw_item, Mapping):
            raise ValueError(f"Queue item at index {idx} must be a dict")

        action = _clean_str(raw_item.get("action")).lower()
        if action not in VALID_QUEUE_ACTIONS:
            raise ValueError(
                f"Invalid action {action!r} at index {idx}; expected one of {VALID_QUEUE_ACTIONS}"
            )

        pid = _slugify_platform_id(raw_item.get("platform_id"))
        if not pid or pid not in platforms_by_id:
            raise ValueError(f"Unknown platform_id {raw_item.get('platform_id')!r} at index {idx}")
        plat = platforms_by_id[pid]

        sku = _clean_str(raw_item.get("sku") or raw_item.get("SKU"))
        if not sku:
            raise ValueError(f"Queue item at index {idx} requires a non-empty 'sku'")

        card_title = _clean_str(raw_item.get("card_title")) or sku

        current_price = _to_float_or_none(raw_item.get("current_price"))
        if current_price is not None and current_price < 0:
            raise ValueError(f"current_price must be non-negative at index {idx}")

        target_price = _to_float_or_none(raw_item.get("target_price"))
        if target_price is not None and target_price < 0:
            raise ValueError(f"target_price must be non-negative at index {idx}")
        if action == "reprice" and target_price is None:
            raise ValueError(f"reprice action at index {idx} requires 'target_price'")

        scheduled_raw = _clean_str(raw_item.get("scheduled_for"))
        scheduled_for: Optional[str] = None
        if scheduled_raw:
            dt = _parse_iso_dt(scheduled_raw)
            scheduled_for = dt.isoformat(timespec="seconds")

        require_approval = bool(plat.get("require_manual_approval", True))
        approval_status = "pending_approval" if require_approval else "approved"
        execution_status = "scheduled" if scheduled_for else "queued"

        entry: dict[str, Any] = {
            "id": f"mq_{uuid.uuid4().hex[:12]}",
            "action": action,
            "platform_id": pid,
            "platform_name": plat.get("name", pid),
            "sku": sku,
            "card_title": card_title,
            "current_price": current_price,
            "target_price": target_price,
            "scheduled_for": scheduled_for,
            "notes": _clean_str(raw_item.get("notes")),
            "approval_status": approval_status,
            "execution_status": execution_status,
            "created_at": now_str,
            "updated_at": now_str,
            "approved_at": None if require_approval else now_str,
            "simulated_at": None,
            "last_result": None,
        }
        created.append(entry)

    target = _resolve_queue_path(queue_path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_queue_store(_read_json_dict(target))
        store["items"].extend(created)
        for c in created:
            store["activity_log"].append(
                {
                    "id": f"act_{uuid.uuid4().hex[:12]}",
                    "timestamp": now_str,
                    "event": "enqueued",
                    "queue_item_id": c["id"],
                    "platform_id": c["platform_id"],
                    "action": c["action"],
                    "sku": c["sku"],
                    "card_title": c["card_title"],
                    "status": c["execution_status"],
                    "approval_status": c["approval_status"],
                    "simulated": False,
                    "message": f"Enqueued {c['action']} for {c['sku']} on {c['platform_name']}.",
                }
            )
        store["activity_log"] = store["activity_log"][-_MAX_ACTIVITY_LOG_ENTRIES:]
        store["updated_at"] = now_str
        _write_json_dict(target, store)

    return {
        "enqueued_count": len(created),
        "enqueued_items": created,
        "queue": store["items"],
    }


def _mutate_queue_items(
    item_ids: str | Iterable[str],
    *,
    mode: str,
    queue_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    ids = _coerce_id_list(item_ids)
    id_set = set(ids)
    now_str = _now_iso()

    target = _resolve_queue_path(queue_path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    updated_ids: list[str] = []
    deleted_ids: list[str] = []
    found_ids: set[str] = set()

    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_queue_store(_read_json_dict(target))
        remaining: list[dict[str, Any]] = []

        for item in store["items"]:
            iid = _clean_str(item.get("id"))
            if iid not in id_set:
                remaining.append(item)
                continue
            found_ids.add(iid)

            if mode == "delete":
                deleted_ids.append(iid)
                store["activity_log"].append(
                    {
                        "id": f"act_{uuid.uuid4().hex[:12]}",
                        "timestamp": now_str,
                        "event": "deleted",
                        "queue_item_id": iid,
                        "platform_id": item.get("platform_id", ""),
                        "action": item.get("action", ""),
                        "sku": item.get("sku", ""),
                        "card_title": item.get("card_title", ""),
                        "status": "deleted",
                        "simulated": False,
                        "message": f"Deleted queue item {iid} ({item.get('sku', '')}).",
                    }
                )
                continue

            cur_exec = _clean_str(item.get("execution_status"))
            if mode == "approve":
                if cur_exec not in ("cancelled", "simulated_done"):
                    item["approval_status"] = "approved"
                    item["approved_at"] = now_str
                    item["updated_at"] = now_str
                    updated_ids.append(iid)
                    store["activity_log"].append(
                        {
                            "id": f"act_{uuid.uuid4().hex[:12]}",
                            "timestamp": now_str,
                            "event": "approved",
                            "queue_item_id": iid,
                            "platform_id": item.get("platform_id", ""),
                            "action": item.get("action", ""),
                            "sku": item.get("sku", ""),
                            "card_title": item.get("card_title", ""),
                            "status": item.get("execution_status", ""),
                            "simulated": False,
                            "message": f"Approved {item.get('action', '')} for {item.get('sku', '')}.",
                        }
                    )
            elif mode == "pause":
                if cur_exec not in ("cancelled", "simulated_done"):
                    item["execution_status"] = "paused"
                    item["updated_at"] = now_str
                    updated_ids.append(iid)
                    store["activity_log"].append(
                        {
                            "id": f"act_{uuid.uuid4().hex[:12]}",
                            "timestamp": now_str,
                            "event": "paused",
                            "queue_item_id": iid,
                            "platform_id": item.get("platform_id", ""),
                            "action": item.get("action", ""),
                            "sku": item.get("sku", ""),
                            "card_title": item.get("card_title", ""),
                            "status": "paused",
                            "simulated": False,
                            "message": f"Paused {item.get('action', '')} for {item.get('sku', '')}.",
                        }
                    )
            elif mode == "cancel":
                if cur_exec != "simulated_done":
                    item["execution_status"] = "cancelled"
                    item["updated_at"] = now_str
                    updated_ids.append(iid)
                    store["activity_log"].append(
                        {
                            "id": f"act_{uuid.uuid4().hex[:12]}",
                            "timestamp": now_str,
                            "event": "cancelled",
                            "queue_item_id": iid,
                            "platform_id": item.get("platform_id", ""),
                            "action": item.get("action", ""),
                            "sku": item.get("sku", ""),
                            "card_title": item.get("card_title", ""),
                            "status": "cancelled",
                            "simulated": False,
                            "message": f"Cancelled {item.get('action', '')} for {item.get('sku', '')}.",
                        }
                    )

            remaining.append(item)

        store["items"] = remaining
        store["activity_log"] = store["activity_log"][-_MAX_ACTIVITY_LOG_ENTRIES:]
        store["updated_at"] = now_str
        _write_json_dict(target, store)

    not_found_ids = [i for i in ids if i not in found_ids]
    if mode == "delete":
        return {
            "deleted_count": len(deleted_ids),
            "deleted_ids": deleted_ids,
            "not_found_ids": not_found_ids,
            "queue": store["items"],
        }
    return {
        "updated_count": len(updated_ids),
        "updated_ids": updated_ids,
        "not_found_ids": not_found_ids,
        "queue": store["items"],
    }


def approve_queue_items(
    item_ids: str | Iterable[str],
    queue_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Marks matching queue items as `approved`."""
    return _mutate_queue_items(item_ids, mode="approve", queue_path=queue_path)


def pause_queue_items(
    item_ids: str | Iterable[str],
    queue_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Marks matching queue items as `paused`."""
    return _mutate_queue_items(item_ids, mode="pause", queue_path=queue_path)


def cancel_queue_items(
    item_ids: str | Iterable[str],
    queue_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Marks matching queue items as `cancelled`."""
    return _mutate_queue_items(item_ids, mode="cancel", queue_path=queue_path)


def delete_queue_items(
    item_ids: str | Iterable[str],
    queue_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Removes matching queue items from `marketplace_queue.json`."""
    return _mutate_queue_items(item_ids, mode="delete", queue_path=queue_path)


def run_dry_run_dispatch(
    platform_id: Optional[str] = None,
    now_iso: Optional[str] = None,
    config_path: Optional[Path | str] = None,
    queue_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Safely simulates eligible queue items in Sandbox / Dry-Run mode.
    Eligible items must have:
      - `approval_status == "approved"`
      - `execution_status in ("queued", "scheduled")`
      - `scheduled_for` is None or `<= now_iso` (UTC)
    Unapproved, paused, cancelled, already done, and future-scheduled items are untouched.
    """
    pid_filter = _slugify_platform_id(platform_id) if platform_id is not None and _clean_str(platform_id) else None
    now_dt = _parse_iso_dt(now_iso) if now_iso is not None else datetime.now(timezone.utc)
    now_str = now_dt.isoformat(timespec="seconds")

    cfg_store = load_marketplace_config(path=config_path, mask_secrets=True)
    platforms_by_id = {p["id"]: p for p in cfg_store["platforms"]}

    dispatched_items: list[dict[str, Any]] = []
    skipped_unapproved = 0
    skipped_future_scheduled = 0
    skipped_paused = 0
    skipped_other = 0

    target = _resolve_queue_path(queue_path)
    lock_path = target.with_suffix(target.suffix + ".lock")
    with _cfg.interprocess_file_lock(lock_path):
        store = _normalize_queue_store(_read_json_dict(target))

        for item in store["items"]:
            item_pid = _slugify_platform_id(item.get("platform_id"))
            if pid_filter and item_pid != pid_filter:
                skipped_other += 1
                continue

            exec_status = _clean_str(item.get("execution_status"))
            if exec_status == "paused":
                skipped_paused += 1
                continue
            if exec_status not in ("queued", "scheduled"):
                skipped_other += 1
                continue

            approval_status = _clean_str(item.get("approval_status"))
            if approval_status != "approved":
                skipped_unapproved += 1
                continue

            sched_raw = _clean_str(item.get("scheduled_for"))
            if sched_raw:
                try:
                    sched_dt = _parse_iso_dt(sched_raw)
                except ValueError:
                    skipped_other += 1
                    continue
                if sched_dt > now_dt:
                    skipped_future_scheduled += 1
                    continue

            plat_cfg = dict(platforms_by_id.get(item_pid, {"id": item_pid, "name": item_pid}))
            # Dry-run dispatch ALWAYS forces sandbox_mode=True
            plat_cfg["sandbox_mode"] = True
            connector = get_connector(item_pid, config=plat_cfg)

            action = _clean_str(item.get("action")).lower()
            if action == "post":
                result = connector.post_listing(item, plat_cfg)
            elif action == "refresh":
                result = connector.refresh_listing(item, plat_cfg)
            elif action == "reprice":
                result = connector.update_price(item, plat_cfg)
            elif action == "delist":
                result = connector.delist(item, plat_cfg)
            else:
                skipped_other += 1
                continue

            item["execution_status"] = "simulated_done"
            item["simulated_at"] = now_str
            item["updated_at"] = now_str
            item["last_result"] = result
            dispatched_items.append(dict(item))

            store["activity_log"].append(
                {
                    "id": f"act_{uuid.uuid4().hex[:12]}",
                    "timestamp": now_str,
                    "event": "dry_run_dispatch",
                    "queue_item_id": item["id"],
                    "platform_id": item_pid,
                    "action": action,
                    "sku": item.get("sku", ""),
                    "card_title": item.get("card_title", ""),
                    "status": "simulated_done",
                    "simulated": True,
                    "message": result.get("message", ""),
                    "result": result,
                }
            )

        store["activity_log"] = store["activity_log"][-_MAX_ACTIVITY_LOG_ENTRIES:]
        store["updated_at"] = now_str
        _write_json_dict(target, store)

    return {
        "platform_id": pid_filter,
        "dispatched_at": now_str,
        "dispatched_count": len(dispatched_items),
        "dispatched_items": dispatched_items,
        "skipped_unapproved": skipped_unapproved,
        "skipped_future_scheduled": skipped_future_scheduled,
        "skipped_paused": skipped_paused,
        "skipped_other": skipped_other,
        "queue": store["items"],
        "activity_log": store["activity_log"],
    }


# ==============================================================================
# AUTO-REPRICING ENGINE
# ==============================================================================

def _build_card_title(record: Mapping[str, Any], grade_label: str = "") -> str:
    explicit = _get_first(record, ("Card_Title", "card_title", "Title", "title"))
    if explicit:
        return explicit

    parts: list[str] = []
    set_name = _get_first(record, ("Set", "set_name", "set"))
    subset = _get_first(record, ("Subset", "Subset_Parallel", "subset"))
    card_num = _get_first(record, ("Card Number", "Card_Number", "card_number", "card_num"))
    player = _get_first(record, ("Player", "player"))
    parallel = _get_first(record, ("Parallel", "parallel"))

    if set_name:
        parts.append(set_name)
    if subset and subset.lower() not in ("base", "base set"):
        parts.append(subset)
    if card_num:
        parts.append(f"#{card_num.lstrip('#')}")
    if player:
        parts.append(player)
    if parallel and parallel.lower() != "base":
        parts.append(parallel)
    title = " ".join(parts).strip()
    if grade_label:
        title = f"{title} ({grade_label})".strip() if title else grade_label
    return title or _get_first(record, ("SKU", "sku")) or "Untitled Card"


def _extract_current_list_price(record: Mapping[str, Any]) -> Optional[float]:
    for col in _LISTING_PRICE_FIELDS:
        if col in record:
            val = _to_float_or_none(record.get(col))
            if val is not None and val > 0:
                return val
    return None


def evaluate_reprice_candidates(
    inventory_records: Any,
    overrides: Optional[Mapping[str, Any]] = None,
    platform_id: str = "ebay",
    rules_override: Optional[Mapping[str, Any]] = None,
    config_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Evaluates active inventory records against current-state market valuations and
    platform automation rules (`markup_pct`, `min_floor_price`, `min_reprice_delta_pct`)
    without mutating inventory records.
    """
    pid = _slugify_platform_id(platform_id) or "ebay"
    plat = get_marketplace_platform(pid, path=config_path, mask_secrets=True)
    base_rules = plat["automation_rules"] if plat else dict(DEFAULT_AUTOMATION_RULES)
    effective_rules = _validate_and_normalize_rules(rules_override, base_rules=base_rules)

    markup_pct = float(effective_rules["markup_pct"])
    min_floor_price = float(effective_rules["min_floor_price"])
    min_reprice_delta_pct = float(effective_rules["min_reprice_delta_pct"])

    resolved_overrides = overrides if overrides is not None else load_valuation_overrides()
    records = _records_to_list(inventory_records)

    evaluated_count = 0
    skipped_count = 0
    candidates: list[dict[str, Any]] = []

    for rec in records:
        status_l = _get_first(rec, ("Status", "status")).lower()
        if status_l in INACTIVE_INVENTORY_STATUSES:
            skipped_count += 1
            continue

        evaluated_count += 1
        val_info = resolve_current_state_card_value(rec, overrides=resolved_overrides)
        market_value = float(val_info.get("value") or 0.0)
        if not val_info.get("valued") or market_value <= 0.0:
            skipped_count += 1
            continue

        current_list_price = _extract_current_list_price(rec)
        raw_proposed = round(market_value * (1.0 + markup_pct / 100.0), 2)
        floor_applied = raw_proposed < min_floor_price
        proposed_price = round(max(raw_proposed, min_floor_price), 2)

        if current_list_price is not None and current_list_price > 0:
            delta_usd: Optional[float] = round(proposed_price - current_list_price, 2)
            delta_pct: Optional[float] = round((delta_usd / current_list_price) * 100.0, 2)
            if abs(delta_pct) < min_reprice_delta_pct:
                skipped_count += 1
                continue
            direction = "Increase" if delta_usd > 0 else "Decrease"
            reason = (
                f"{direction} by {abs(delta_pct):.1f}% to match {val_info['source']} "
                f"(${market_value:.2f} + {markup_pct:+.1f}% markup)"
            )
            if floor_applied:
                reason += f"; floor ${min_floor_price:.2f} applied"
        else:
            delta_usd = None
            delta_pct = None
            reason = (
                f"Initial list price from {val_info['source']} "
                f"(${market_value:.2f} + {markup_pct:+.1f}% markup)"
            )
            if floor_applied:
                reason += f"; floor ${min_floor_price:.2f} applied"

        sku = _get_first(rec, ("SKU", "sku"))
        grade_label = _clean_str(val_info.get("grade_label"))
        candidates.append(
            {
                "sku": sku,
                "card_title": _build_card_title(rec, grade_label=grade_label),
                "state": val_info["state"],
                "grade_label": grade_label,
                "market_value": round(market_value, 2),
                "market_source": _clean_str(val_info.get("source")),
                "current_list_price": current_list_price,
                "proposed_price": proposed_price,
                "delta_usd": delta_usd,
                "delta_pct": delta_pct,
                "floor_applied": floor_applied,
                "reason": reason,
            }
        )

    candidates.sort(
        key=lambda c: (
            -(abs(c["delta_usd"]) if c["delta_usd"] is not None else c["proposed_price"]),
            c["sku"],
        )
    )

    return {
        "platform_id": pid,
        "rules": effective_rules,
        "evaluated_count": evaluated_count,
        "candidate_count": len(candidates),
        "skipped_count": skipped_count,
        "candidates": candidates,
    }


# ==============================================================================
# OVERVIEW AGGREGATOR
# ==============================================================================

def build_marketplace_overview(
    inventory_records: Optional[Any] = None,
    overrides: Optional[Mapping[str, Any]] = None,
    config_path: Optional[Path | str] = None,
    queue_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """
    Aggregates masked platform configs, queue metrics, scheduled drops, and recent
    activity into a single overview payload for the Marketplace Hub UI.
    """
    cfg_store = load_marketplace_config(path=config_path, mask_secrets=True)
    queue_store = load_marketplace_queue(path=queue_path)

    platforms = cfg_store["platforms"]
    queue_items = queue_store["items"]
    activity_log = queue_store["activity_log"]

    by_execution_status = {status: 0 for status in VALID_EXECUTION_STATUSES}
    by_approval_status = {status: 0 for status in VALID_APPROVAL_STATUSES}
    pending_approval_count = 0

    for item in queue_items:
        es = _clean_str(item.get("execution_status"))
        if es in by_execution_status:
            by_execution_status[es] += 1
        ap = _clean_str(item.get("approval_status"))
        if ap in by_approval_status:
            by_approval_status[ap] += 1
        if ap == "pending_approval" and es not in ("cancelled", "simulated_done"):
            pending_approval_count += 1

    scheduled_drops = [
        dict(item)
        for item in queue_items
        if _clean_str(item.get("scheduled_for"))
        and _clean_str(item.get("execution_status")) == "scheduled"
    ]
    scheduled_drops.sort(key=lambda it: _clean_str(it.get("scheduled_for")))

    recent_activity = list(reversed(activity_log))[:50]

    summary: dict[str, Any] = {
        "total_platforms": len(platforms),
        "builtin_platforms": sum(1 for p in platforms if p.get("is_builtin")),
        "custom_platforms": sum(1 for p in platforms if not p.get("is_builtin")),
        "enabled_platforms": sum(1 for p in platforms if p.get("enabled")),
        "sandbox_platforms": sum(1 for p in platforms if p.get("sandbox_mode")),
        "total_queue_items": len(queue_items),
        "by_execution_status": by_execution_status,
        "by_approval_status": by_approval_status,
        "pending_approval_count": pending_approval_count,
        "scheduled_drops_count": len(scheduled_drops),
        "activity_count": len(activity_log),
    }

    if inventory_records is not None:
        records = _records_to_list(inventory_records)
        active_records = [
            r for r in records
            if _get_first(r, ("Status", "status")).lower() not in INACTIVE_INVENTORY_STATUSES
        ]
        summary["active_inventory_count"] = len(active_records)

    return {
        "platforms": platforms,
        "summary": summary,
        "queue": queue_items,
        "scheduled_drops": scheduled_drops,
        "recent_activity": recent_activity,
    }
