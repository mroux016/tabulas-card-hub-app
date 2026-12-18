from __future__ import annotations

# ==============================================================================
# Core/secret_vault.py - DPAPI CREDENTIAL VAULT, LOG REDACTION & MOBILE BEARER AUTH
# ==============================================================================
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

import Core.config as _cfg

__version__ = "0.29.0-beta.1"

SUPPORTED_SECRET_KEYS: tuple[str, ...] = (
    "CARDSIGHT_API_KEY",
    "GEMINI_API_KEY",
    "EBAY_CLIENT_ID",
    "EBAY_CLIENT_SECRET",
    "CARDHEDGE_API_KEY",
)

OPTIONAL_SECRET_KEYS: tuple[str, ...] = (
    "EBAY_USER_TOKEN",
    "EBAY_USER_REFRESH_TOKEN",
    "GITHUB_TOKEN",
    "COMPSNIPER_API_KEY",
    "COMPSAPI_API_KEY",
)

UI_VAULT_SECRET_KEYS: tuple[str, ...] = SUPPORTED_SECRET_KEYS + (
    "COMPSNIPER_API_KEY",
    "COMPSAPI_API_KEY",
)

SECRET_PROVIDER_LABELS: dict[str, str] = {
    "CARDSIGHT_API_KEY": "CardSightAI",
    "GEMINI_API_KEY": "Gemini API (AI Deep-Comp)",
    "EBAY_CLIENT_ID": "eBay Client ID",
    "EBAY_CLIENT_SECRET": "eBay Client Secret",
    "CARDHEDGE_API_KEY": "CardHedge",
    "GITHUB_TOKEN": "GitHub Updater Token",
    "COMPSNIPER_API_KEY": "CompSniper (3yr Sold History)",
    "COMPSAPI_API_KEY": "CompsAPI (Pop/Gem Fallback)",
}

_SECRET_KEY_ALIASES: dict[str, str] = {
    "CARDSIGHT_API_KEY": "CARDSIGHT_API_KEY",
    "CARDSIGHT": "CARDSIGHT_API_KEY",
    "CARDSIGHTAI": "CARDSIGHT_API_KEY",
    "CARDSIGHT_KEY": "CARDSIGHT_API_KEY",
    "GEMINI_API_KEY": "GEMINI_API_KEY",
    "GEMINI": "GEMINI_API_KEY",
    "GEMINI_KEY": "GEMINI_API_KEY",
    "GOOGLE_API_KEY": "GEMINI_API_KEY",
    "EBAY_CLIENT_ID": "EBAY_CLIENT_ID",
    "EBAY_ID": "EBAY_CLIENT_ID",
    "EBAY_APP_ID": "EBAY_CLIENT_ID",
    "EBAY_CLIENT_SECRET": "EBAY_CLIENT_SECRET",
    "EBAY_SECRET": "EBAY_CLIENT_SECRET",
    "EBAY_CERT_ID": "EBAY_CLIENT_SECRET",
    "CARDHEDGE_API_KEY": "CARDHEDGE_API_KEY",
    "CARDHEDGE": "CARDHEDGE_API_KEY",
    "CARDHEDGE_KEY": "CARDHEDGE_API_KEY",
    "CARDHEDGER_API_KEY": "CARDHEDGE_API_KEY",
    "CARDHEDGER": "CARDHEDGE_API_KEY",
    "EBAY_USER_TOKEN": "EBAY_USER_TOKEN",
    "EBAY_OAUTH_TOKEN": "EBAY_USER_TOKEN",
    "EBAY_OAUTH_USER_TOKEN": "EBAY_USER_TOKEN",
    "EBAY_USER_OAUTH_TOKEN": "EBAY_USER_TOKEN",
    "EBAY_USER_REFRESH_TOKEN": "EBAY_USER_REFRESH_TOKEN",
    "EBAY_REFRESH_TOKEN": "EBAY_USER_REFRESH_TOKEN",
    "GITHUB_TOKEN": "GITHUB_TOKEN",
    "TABULAS_GITHUB_TOKEN": "GITHUB_TOKEN",
    "GITHUB_UPDATER_TOKEN": "GITHUB_TOKEN",
    "GH_TOKEN": "GITHUB_TOKEN",
    "COMPSNIPER_API_KEY": "COMPSNIPER_API_KEY",
    "COMPSNIPER": "COMPSNIPER_API_KEY",
    "COMPSNIPER_KEY": "COMPSNIPER_API_KEY",
    "COMPSAPI_API_KEY": "COMPSAPI_API_KEY",
    "COMPSAPI": "COMPSAPI_API_KEY",
    "COMPSAPI_KEY": "COMPSAPI_API_KEY",
}

_LEGACY_JSON_KEY_MAP: dict[str, str] = {
    "cardsight_api_key": "CARDSIGHT_API_KEY",
    "gemini_api_key": "GEMINI_API_KEY",
    "ebay_client_id": "EBAY_CLIENT_ID",
    "ebay_client_secret": "EBAY_CLIENT_SECRET",
    "cardhedge_api_key": "CARDHEDGE_API_KEY",
    "cardhedger_api_key": "CARDHEDGE_API_KEY",
}

REDACTED_PLACEHOLDER = "[REDACTED_SECRET]"

_VAULT_LOCK = threading.RLock()
_REDACTION_LOCK = threading.RLock()
_REGISTERED_SECRETS: set[str] = set()
_REDACTING_FILTER_INSTALLED = False
_ORIGINAL_LOG_RECORD_FACTORY = None

# Win32 Credential Manager constants
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonicalize_secret_key(key_name: str) -> str:
    """Normalizes a secret key name or provider alias to one of `SUPPORTED_SECRET_KEYS`."""
    raw = str(key_name or "").strip()
    if not raw:
        raise ValueError("Secret key name cannot be empty.")
    norm_key = raw.upper().replace("-", "_").replace(" ", "_")
    canon = _SECRET_KEY_ALIASES.get(norm_key)
    if not canon:
        raise ValueError(
            f"Unsupported secret key {key_name!r}. Supported keys: {', '.join(SUPPORTED_SECRET_KEYS)}"
        )
    return canon


def register_secret_for_redaction(raw_secret: str) -> None:
    """Registers an active secret string (`len >= 4`) with the process-wide log redactor."""
    if not isinstance(raw_secret, str):
        return
    cleaned = raw_secret.strip()
    if len(cleaned) < 4 or cleaned == REDACTED_PLACEHOLDER:
        return
    with _REDACTION_LOCK:
        _REGISTERED_SECRETS.add(cleaned)
        if raw_secret != cleaned and len(raw_secret) >= 4:
            _REGISTERED_SECRETS.add(raw_secret)


_TOKEN_PATTERN_RE = re.compile(r"\b(?:tch_mob|mob_sess)_[A-Za-z0-9_\-]{8,}\b")
_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"(?i)((?:^|[?&])(?:mobile_token|token|auth|authorization|cookie|api_key|apikey|secret|access_token)=)([^&#\s]*)"
)
_SENSITIVE_HEADER_RE = re.compile(
    r"(?i)\b((?:Authorization|Cookie|Set-Cookie)\s*[:=]\s*)([^\r\n;|,]+)"
)


def redact_query_string(query: str) -> str:
    """Redacts sensitive query parameters (`mobile_token`, `token`, `auth`, `cookie`, etc.) and tokens."""
    if not isinstance(query, str) or not query:
        return query
    raw_q = query.lstrip("?")
    redacted_q = _SENSITIVE_QUERY_PARAM_RE.sub(r"\1" + REDACTED_PLACEHOLDER, "?" + raw_q)
    if redacted_q.startswith("?") and not query.startswith("?"):
        redacted_q = redacted_q[1:]
    return scrub_secrets_from_text(redacted_q)


def scrub_secrets_from_text(text: str) -> str:
    """Replaces all registered secret substrings (`len >= 4`), mobile bearer tokens, and session tickets with `[REDACTED_SECRET]`."""
    if not isinstance(text, str) or not text:
        return text
    out = _TOKEN_PATTERN_RE.sub(REDACTED_PLACEHOLDER, text)
    if "mobile_token" in out.lower() or "token=" in out.lower() or "auth=" in out.lower() or "cookie=" in out.lower():
        out = _SENSITIVE_QUERY_PARAM_RE.sub(r"\1" + REDACTED_PLACEHOLDER, out)
    if "authorization" in out.lower() or "cookie" in out.lower():
        out = _SENSITIVE_HEADER_RE.sub(r"\1" + REDACTED_PLACEHOLDER, out)
    with _REDACTION_LOCK:
        if not _REGISTERED_SECRETS:
            return out
        ordered = sorted(_REGISTERED_SECRETS, key=len, reverse=True)
    for secret_str in ordered:
        if secret_str and secret_str in out:
            out = out.replace(secret_str, REDACTED_PLACEHOLDER)
    return out


def _scrub_value(val: Any) -> Any:
    """Scrubs registered secret substrings from log message arguments without breaking numeric `%d`/`%f` formats."""
    if isinstance(val, SecretValue):
        return REDACTED_PLACEHOLDER
    if isinstance(val, str):
        return scrub_secrets_from_text(val)
    if isinstance(val, tuple):
        return tuple(_scrub_value(v) for v in val)
    if isinstance(val, list):
        return [_scrub_value(v) for v in val]
    if isinstance(val, dict):
        return {_scrub_value(k): _scrub_value(v) for k, v in val.items()}
    if isinstance(val, (int, float, bool)) or val is None:
        return val
    try:
        rendered = str(val)
    except Exception:
        return val
    scrubbed = scrub_secrets_from_text(rendered)
    return scrubbed if scrubbed != rendered else val


class SecretValue:
    """
    Opaque wrapper around a sensitive API key or credential.
    `str()` and `repr()` ALWAYS return `[REDACTED_SECRET]`; use `.reveal()` ONLY inside
    outbound HTTP authentication header construction.
    """

    __slots__ = ("_raw", "key_name")

    def __init__(self, raw_secret: str, key_name: str = "") -> None:
        if not isinstance(raw_secret, str):
            raw_secret = str(raw_secret or "")
        object.__setattr__(self, "_raw", raw_secret)
        object.__setattr__(self, "key_name", str(key_name or ""))
        register_secret_for_redaction(raw_secret)

    def __repr__(self) -> str:
        return REDACTED_PLACEHOLDER

    def __str__(self) -> str:
        return REDACTED_PLACEHOLDER

    def __format__(self, format_spec: str) -> str:
        return REDACTED_PLACEHOLDER

    def __bool__(self) -> bool:
        return bool(self._raw)

    def __len__(self) -> int:
        return len(self._raw)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, SecretValue):
            return hmac.compare_digest(self._raw, other._raw)
        return False

    def reveal(self) -> str:
        """Returns the plaintext secret strictly for outbound HTTP header builders."""
        return self._raw

    def masked_hint(self) -> str:
        """Returns a safe masked hint (`••••abcd` for >=8 chars, `••••` for <8 chars, `""` if empty)."""
        if not self._raw:
            return ""
        if len(self._raw) < 8:
            return "••••"
        return f"••••{self._raw[-4:]}"


def _scrub_log_record_in_place(record: logging.LogRecord) -> logging.LogRecord:
    if isinstance(record.msg, SecretValue):
        record.msg = REDACTED_PLACEHOLDER
    elif isinstance(record.msg, str):
        record.msg = scrub_secrets_from_text(record.msg)
    elif record.msg is not None:
        record.msg = _scrub_value(record.msg)

    if record.args:
        record.args = _scrub_value(record.args)

    if record.exc_info and isinstance(record.exc_info, tuple) and len(record.exc_info) == 3:
        exc_type, exc_val, exc_tb = record.exc_info
        if exc_type is not None or exc_val is not None:
            try:
                formatted_tb = "".join(traceback.format_exception(exc_type, exc_val, exc_tb)).rstrip("\n")
                scrubbed_tb = scrub_secrets_from_text(formatted_tb)
                record.exc_text = scrubbed_tb
                if exc_val is not None:
                    val_str = str(exc_val)
                    scrubbed_val_str = scrub_secrets_from_text(val_str)
                    if scrubbed_val_str != val_str:
                        try:
                            safe_exc = exc_type(scrubbed_val_str)
                        except Exception:
                            safe_exc = RuntimeError(scrubbed_val_str)
                        record.exc_info = (type(safe_exc), safe_exc, None)
            except Exception:
                pass

    if getattr(record, "exc_text", None) and isinstance(record.exc_text, str):
        record.exc_text = scrub_secrets_from_text(record.exc_text)

    if getattr(record, "stack_info", None) and isinstance(record.stack_info, str):
        record.stack_info = scrub_secrets_from_text(record.stack_info)

    return record


class SecretRedactingFilter(logging.Filter):
    """Logging filter that scrubs all registered vault secrets from messages, args, and tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        _scrub_log_record_in_place(record)
        return True


_GLOBAL_SECRET_FILTER = SecretRedactingFilter()


def install_secret_redacting_filter() -> SecretRedactingFilter:
    """
    Attaches `SecretRedactingFilter` to Python's root logger, existing root handlers,
    and wraps `LogRecord` creation so child loggers and pytest `caplog` handlers never
    receive unredacted secret substrings.
    """
    global _REDACTING_FILTER_INSTALLED, _ORIGINAL_LOG_RECORD_FACTORY
    with _REDACTION_LOCK:
        root_logger = logging.getLogger()
        if not any(isinstance(f, SecretRedactingFilter) for f in root_logger.filters):
            root_logger.addFilter(_GLOBAL_SECRET_FILTER)
        for handler in list(root_logger.handlers):
            if not any(isinstance(f, SecretRedactingFilter) for f in handler.filters):
                handler.addFilter(_GLOBAL_SECRET_FILTER)

        if not _REDACTING_FILTER_INSTALLED:
            prev_factory = logging.getLogRecordFactory()
            _ORIGINAL_LOG_RECORD_FACTORY = prev_factory

            def _redacting_record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
                rec = prev_factory(*args, **kwargs)
                return _scrub_log_record_in_place(rec)

            logging.setLogRecordFactory(_redacting_record_factory)
            _REDACTING_FILTER_INSTALLED = True

    return _GLOBAL_SECRET_FILTER


# ==============================================================================
# Vault Storage Backends (Win32 DPAPI CredMan, Keyring, Isolated Pytest File Vault)
# ==============================================================================
class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class Win32CredBackend:
    """
    Native Windows Credential Manager (DPAPI Generic Credentials) backend via `advapi32.dll`.
    Zero external pip dependencies.
    """

    backend_name = "win32_dpapi_credman"

    def __init__(self, target_prefix: str = "TabulasCardHub:") -> None:
        if not sys.platform.startswith("win"):
            raise RuntimeError("Win32CredBackend is only supported on Windows.")
        self.target_prefix = str(target_prefix or "TabulasCardHub:")
        self._advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

        self._CredWriteW = self._advapi32.CredWriteW
        self._CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
        self._CredWriteW.restype = wintypes.BOOL

        self._CredReadW = self._advapi32.CredReadW
        self._CredReadW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
        ]
        self._CredReadW.restype = wintypes.BOOL

        self._CredDeleteW = self._advapi32.CredDeleteW
        self._CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        self._CredDeleteW.restype = wintypes.BOOL

        self._CredFree = self._advapi32.CredFree
        self._CredFree.argtypes = [ctypes.c_void_p]
        self._CredFree.restype = None

    def _target(self, key_name: str) -> str:
        return f"{self.target_prefix}{key_name}"

    def set_secret(self, key_name: str, raw_value: str) -> None:
        target = self._target(key_name)
        blob_bytes = raw_value.encode("utf-16-le")
        blob_len = len(blob_bytes)
        blob_buf = (ctypes.c_ubyte * max(blob_len, 1))()
        if blob_len > 0:
            ctypes.memmove(blob_buf, blob_bytes, blob_len)

        cred = _CREDENTIALW()
        cred.Flags = 0
        cred.Type = CRED_TYPE_GENERIC
        cred.TargetName = target
        cred.Comment = "Tabulas Card Hub Private API Vault"
        cred.CredentialBlobSize = blob_len
        cred.CredentialBlob = ctypes.cast(blob_buf, ctypes.POINTER(ctypes.c_ubyte)) if blob_len > 0 else None
        cred.Persist = CRED_PERSIST_LOCAL_MACHINE
        cred.AttributeCount = 0
        cred.Attributes = None
        cred.TargetAlias = None
        cred.UserName = key_name

        ctypes.set_last_error(0)
        ok = self._CredWriteW(ctypes.byref(cred), 0)
        if not ok:
            err = ctypes.get_last_error()
            raise OSError(err, f"CredWriteW failed for target {target!r} (WinError {err})")

    def get_secret(self, key_name: str) -> Optional[str]:
        target = self._target(key_name)
        pcred = ctypes.POINTER(_CREDENTIALW)()
        ctypes.set_last_error(0)
        ok = self._CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(pcred))
        if not ok:
            err = ctypes.get_last_error()
            if err == ERROR_NOT_FOUND:
                return None
            raise OSError(err, f"CredReadW failed for target {target!r} (WinError {err})")
        try:
            cred = pcred.contents
            size = int(cred.CredentialBlobSize or 0)
            if size <= 0 or not cred.CredentialBlob:
                return ""
            raw_bytes = ctypes.string_at(cred.CredentialBlob, size)
            if size % 2 == 0:
                try:
                    return raw_bytes.decode("utf-16-le")
                except UnicodeDecodeError:
                    pass
            return raw_bytes.decode("utf-8", errors="replace")
        finally:
            if pcred:
                self._CredFree(ctypes.cast(pcred, ctypes.c_void_p))

    def delete_secret(self, key_name: str) -> bool:
        target = self._target(key_name)
        ctypes.set_last_error(0)
        ok = self._CredDeleteW(target, CRED_TYPE_GENERIC, 0)
        if not ok:
            err = ctypes.get_last_error()
            if err == ERROR_NOT_FOUND:
                return False
            raise OSError(err, f"CredDeleteW failed for target {target!r} (WinError {err})")
        return True


class KeyringVaultBackend:
    """macOS Keychain / Linux SecretService fallback via optional `keyring` library."""

    backend_name = "system_keyring"

    def __init__(self, service_name: str = "TabulasCardHub") -> None:
        self.service_name = service_name

    def _kr(self):
        import keyring  # type: ignore
        return keyring

    def set_secret(self, key_name: str, raw_value: str) -> None:
        self._kr().set_password(self.service_name, key_name, raw_value)

    def get_secret(self, key_name: str) -> Optional[str]:
        val = self._kr().get_password(self.service_name, key_name)
        return str(val) if val is not None else None

    def delete_secret(self, key_name: str) -> bool:
        kr = self._kr()
        existing = kr.get_password(self.service_name, key_name)
        if existing is None:
            return False
        kr.delete_password(self.service_name, key_name)
        return True


class IsolatedFileVaultBackend:
    """
    Isolated test-only file vault active strictly when `TABULAS_TEST_VAULT_DIR` is set in env.
    Ensures automated pytest suites never read or mutate live OS credentials.
    """

    backend_name = "isolated_test_vault"

    def __init__(self, vault_dir: Path) -> None:
        self.vault_dir = Path(vault_dir)
        self.vault_file = self.vault_dir / "test_vault_store.json"

    def _load(self) -> dict[str, str]:
        if not self.vault_file.exists():
            return {}
        try:
            data = json.loads(self.vault_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if v is not None}
        except Exception:
            pass
        return {}

    def _save(self, store: Mapping[str, str]) -> None:
        _cfg.assert_pytest_prod_write_blocked(self.vault_file, operation="secret_vault_save")
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        _cfg.atomic_write_text(self.vault_file, json.dumps(dict(store), indent=2))

    def set_secret(self, key_name: str, raw_value: str) -> None:
        with _VAULT_LOCK:
            store = self._load()
            store[key_name] = raw_value
            self._save(store)

    def get_secret(self, key_name: str) -> Optional[str]:
        with _VAULT_LOCK:
            store = self._load()
            return store.get(key_name)

    def delete_secret(self, key_name: str) -> bool:
        with _VAULT_LOCK:
            store = self._load()
            if key_name not in store:
                return False
            del store[key_name]
            self._save(store)
            return True


_WIN32_BACKEND_SINGLETON: Optional[Win32CredBackend] = None


def get_active_vault_backend():
    """
    Resolves the active secret vault backend:
    1. `IsolatedFileVaultBackend` whenever `TABULAS_TEST_VAULT_DIR` is set in environment.
    2. `Win32CredBackend` (DPAPI Generic Credentials) on Windows.
    3. `KeyringVaultBackend` on macOS/Linux.
    """
    test_vault_env = str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip()
    if test_vault_env:
        return IsolatedFileVaultBackend(Path(test_vault_env))
    if sys.platform.startswith("win"):
        global _WIN32_BACKEND_SINGLETON
        with _VAULT_LOCK:
            if _WIN32_BACKEND_SINGLETON is None:
                _WIN32_BACKEND_SINGLETON = Win32CredBackend(target_prefix="TabulasCardHub:")
            return _WIN32_BACKEND_SINGLETON
    return KeyringVaultBackend(service_name="TabulasCardHub")


# ==============================================================================
# Public Vault CRUD & Status API
# ==============================================================================
def set_secret(key_name: str, raw_value: str) -> dict[str, Any]:
    """
    Stores a secret in the active Vault, registers it for log redaction, and returns
    safe non-secret provider metadata (`configured`, `masked_hint`, `backend`).
    """
    canon_key = canonicalize_secret_key(key_name)
    cleaned_val = str(raw_value or "").strip()
    if not cleaned_val:
        raise ValueError(f"Secret value for {canon_key} cannot be empty. Use delete_secret() to remove it.")

    register_secret_for_redaction(cleaned_val)
    backend = get_active_vault_backend()
    if str(os.environ.get("PYTEST_CURRENT_TEST") or "").strip() and getattr(backend, "backend_name", "") != "isolated_test_vault":
        raise RuntimeError(
            f"PYTEST PROD WRITE BLOCKED: secret vault mutation ({canon_key}) attempted without TABULAS_TEST_VAULT_DIR"
        )
    backend.set_secret(canon_key, cleaned_val)
    sv = SecretValue(cleaned_val, key_name=canon_key)
    return {
        "key_name": canon_key,
        "label": SECRET_PROVIDER_LABELS.get(canon_key, canon_key),
        "configured": True,
        "masked_hint": sv.masked_hint(),
        "backend": backend.backend_name,
    }


def get_secret(key_name: str) -> Optional[SecretValue]:
    """
    Loads a secret from the active Vault as an opaque `SecretValue`, or `None` if unset.
    When `TABULAS_TEST_VAULT_DIR` is NOT set and the Vault has no entry yet, checks non-empty
    process environment variable as a read-only fallback without writing plaintext anywhere.
    """
    canon_key = canonicalize_secret_key(key_name)
    backend = get_active_vault_backend()
    raw = backend.get_secret(canon_key)
    if raw is not None and str(raw).strip():
        return SecretValue(str(raw).strip(), key_name=canon_key)

    # Read-only env fallback only when not running inside an isolated test vault
    if not str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip():
        env_val = str(os.environ.get(canon_key) or "").strip()
        if not env_val and canon_key == "CARDHEDGE_API_KEY":
            env_val = str(os.environ.get("CARDHEDGER_API_KEY") or "").strip()
        if not env_val and canon_key == "GITHUB_TOKEN":
            env_val = str(os.environ.get("TABULAS_GITHUB_TOKEN") or "").strip()
        if env_val:
            return SecretValue(env_val, key_name=canon_key)
    return None


def has_secret(key_name: str) -> bool:
    """Returns True if `key_name` is configured and non-empty in the active Vault (or allowed env fallback)."""
    try:
        return bool(get_secret(key_name))
    except ValueError:
        return False


def delete_secret(key_name: str) -> bool:
    """Deletes a secret from the active Vault. Returns True if an entry existed and was deleted."""
    canon_key = canonicalize_secret_key(key_name)
    backend = get_active_vault_backend()
    if str(os.environ.get("PYTEST_CURRENT_TEST") or "").strip() and getattr(backend, "backend_name", "") != "isolated_test_vault":
        raise RuntimeError(
            f"PYTEST PROD WRITE BLOCKED: secret vault delete ({canon_key}) attempted without TABULAS_TEST_VAULT_DIR"
        )
    return backend.delete_secret(canon_key)


def get_secrets_status(include_optional_valuation: bool = True) -> dict[str, Any]:
    """
    Returns safe configuration status for all `SUPPORTED_SECRET_KEYS` (plus optional
    valuation keys `COMPSNIPER_API_KEY` and `COMPSAPI_API_KEY` when `include_optional_valuation=True`).
    NEVER includes raw secret strings anywhere in the returned dictionary.
    """
    backend = get_active_vault_backend()
    providers: dict[str, dict[str, Any]] = {}
    keys_iter = UI_VAULT_SECRET_KEYS if include_optional_valuation else SUPPORTED_SECRET_KEYS
    for key_name in keys_iter:
        sv = get_secret(key_name)
        configured = bool(sv)
        providers[key_name] = {
            "key_name": key_name,
            "label": SECRET_PROVIDER_LABELS.get(key_name, key_name),
            "configured": configured,
            "masked_hint": sv.masked_hint() if sv else "",
            "backend": backend.backend_name,
        }
    return {
        "providers": providers,
        "backend": backend.backend_name,
    }


def _scrub_legacy_json_obj(node: Any, imported: dict[str, str]) -> bool:
    """Recursively extracts plaintext API keys from JSON dicts/lists and scrubs values to `""`."""
    mutated = False
    if isinstance(node, dict):
        for k, v in list(node.items()):
            k_str = str(k).strip()
            canon: Optional[str] = None
            k_up = k_str.upper()
            if k_up in (
                "CARDSIGHT_API_KEY",
                "GEMINI_API_KEY",
                "EBAY_CLIENT_ID",
                "EBAY_CLIENT_SECRET",
                "CARDHEDGE_API_KEY",
                "CARDHEDGER_API_KEY",
            ):
                canon = "CARDHEDGE_API_KEY" if k_up == "CARDHEDGER_API_KEY" else k_up
            elif k_str.lower() in _LEGACY_JSON_KEY_MAP:
                canon = _LEGACY_JSON_KEY_MAP[k_str.lower()]

            if canon and isinstance(v, str):
                cleaned = v.strip()
                if (
                    cleaned
                    and cleaned != REDACTED_PLACEHOLDER
                    and not cleaned.startswith("••••")
                ):
                    register_secret_for_redaction(cleaned)
                    imported.setdefault(canon, cleaned)
                    node[k] = ""
                    mutated = True
            elif isinstance(v, (dict, list)):
                if _scrub_legacy_json_obj(v, imported):
                    mutated = True
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)) and _scrub_legacy_json_obj(item, imported):
                mutated = True
    return mutated


def migrate_legacy_plaintext_keys(base_dir: Optional[Path] = None) -> dict[str, Any]:
    """
    Scans legacy config JSONs under `base_dir` (`Data/`, `Cache/`, `Inventory/`), imports any
    plaintext API keys into the active Vault, scrubs plaintext values in those JSON files to `""`,
    and returns `{"migrated_keys": [...], "scrubbed_files": [...], "migrated_count": int}`.
    """
    test_vault_env = str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip()
    if base_dir is not None:
        root = Path(base_dir)
    else:
        live_root = _cfg.get_live_base_dir()
        if test_vault_env and not _cfg._is_temp_override_path(live_root):
            # Strict test isolation guard: never scan/mutate live C:\Tabulas Card Hub during pytest
            root = Path(test_vault_env)
        else:
            root = live_root

    if test_vault_env and not _cfg._is_temp_override_path(root):
        try:
            root_norm = os.path.normcase(os.path.abspath(str(root)))
            test_norm = os.path.normcase(os.path.abspath(test_vault_env))
        except Exception:
            root_norm, test_norm = str(root).lower(), test_vault_env.lower()
        if root_norm != test_norm and not root_norm.startswith(test_norm + os.sep):
            raise PermissionError(
                f"Refusing to mutate non-temp directory {root} while TABULAS_TEST_VAULT_DIR is active."
            )
    if _cfg.is_sandbox_write_redirect_active() and not _cfg._is_temp_override_path(root):
        return {"migrated_keys": [], "scrubbed_files": [], "migrated_count": 0}

    protected_filenames = {"test_vault_store.json", "mobile_devices.json"}
    candidate_files: list[Path] = []
    seen_paths: set[str] = set()

    _SKIP_SUBDIRS = {".git", "logs", "app", "app_sandbox", "system", "vendor_js", "__pycache__", "batches"}

    def _collect_json(p: Path) -> None:
        if p.name.lower() in protected_filenames or not p.is_file():
            return
        try:
            if p.stat().st_size > 1_048_576:
                return
            norm_p = os.path.normcase(os.path.abspath(str(p)))
        except Exception:
            norm_p = str(p).lower()
        if norm_p not in seen_paths:
            seen_paths.add(norm_p)
            candidate_files.append(p)

    if root.exists():
        # Strictly scan explicit config locations (`config.json`, `Data/*.json`,
        # `Data/Settings/*.json`, `Inventory/*.json`, and config/key JSONs in
        # `Cache/Sales_and_Market/`) — NEVER walk arbitrary `Cache/*` or `Logs/`.
        _collect_json(root / "config.json")
        for explicit_dir in (
            root / "Data",
            root / "Data" / "Settings",
            root / "Inventory",
        ):
            if explicit_dir.is_dir():
                for jf in sorted(explicit_dir.glob("*.json")):
                    _collect_json(jf)
        sales_mkt_dir = root / "Cache" / "Sales_and_Market"
        if sales_mkt_dir.is_dir():
            for pat in ("*cfg*.json", "*config*.json", "*settings*.json", "*key*.json", "*oauth*.json"):
                for jf in sorted(sales_mkt_dir.glob(pat)):
                    _collect_json(jf)

    migrated_keys: list[str] = []
    scrubbed_files: list[str] = []

    for jf in candidate_files:
        try:
            raw_text = jf.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except Exception:
            continue

        file_imported: dict[str, str] = {}
        if _scrub_legacy_json_obj(parsed, file_imported):
            for canon_key, secret_val in file_imported.items():
                set_secret(canon_key, secret_val)
                if canon_key not in migrated_keys:
                    migrated_keys.append(canon_key)
            _cfg.atomic_write_text(jf, json.dumps(parsed, indent=2))
            scrubbed_files.append(str(jf))

    # Also support explicit root `.env` plaintext key scrubbing
    env_file = root / ".env"
    if env_file.is_file():
        try:
            env_lines = env_file.read_text(encoding="utf-8", errors="replace").splitlines()
            new_lines: list[str] = []
            env_mutated = False
            for line in env_lines:
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in line:
                    new_lines.append(line)
                    continue
                k_raw, v_raw = line.split("=", 1)
                k_clean = k_raw.strip()
                k_up = k_clean.upper()
                if k_up in (
                    "CARDSIGHT_API_KEY",
                    "GEMINI_API_KEY",
                    "EBAY_CLIENT_ID",
                    "EBAY_CLIENT_SECRET",
                    "CARDHEDGE_API_KEY",
                    "CARDHEDGER_API_KEY",
                ):
                    canon_k = "CARDHEDGE_API_KEY" if k_up == "CARDHEDGER_API_KEY" else k_up
                else:
                    canon_k = _LEGACY_JSON_KEY_MAP.get(k_clean.lower())
                val_clean = v_raw.strip().strip('"').strip("'")
                if canon_k and val_clean and val_clean != REDACTED_PLACEHOLDER and not val_clean.startswith("••••"):
                    register_secret_for_redaction(val_clean)
                    set_secret(canon_k, val_clean)
                    if canon_k not in migrated_keys:
                        migrated_keys.append(canon_k)
                    new_lines.append(f"{k_clean}=")
                    env_mutated = True
                else:
                    new_lines.append(line)
            if env_mutated:
                _cfg.atomic_write_text(env_file, "\n".join(new_lines) + "\n")
                scrubbed_files.append(str(env_file))
        except Exception:
            pass

    return {
        "migrated_keys": migrated_keys,
        "scrubbed_files": scrubbed_files,
        "migrated_count": len(migrated_keys),
    }


# ==============================================================================
# Stateless Mobile Device Bearer Authentication (SHA-256 Hashed Tokens)
# ==============================================================================
def _get_mobile_devices_path() -> Path:
    test_vault_env = str(os.environ.get("TABULAS_TEST_VAULT_DIR") or "").strip()
    if test_vault_env:
        return Path(test_vault_env) / "mobile_devices.json"
    return _cfg.resolve_sandbox_write_path(_cfg.get_live_base_dir() / "Data" / "Settings" / "mobile_devices.json")


def _load_mobile_device_records(path: Optional[Path] = None) -> list[dict[str, Any]]:
    target = Path(path) if path is not None else _get_mobile_devices_path()
    if not target.exists():
        return []
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("devices"), list):
            return [d for d in raw["devices"] if isinstance(d, dict)]
        if isinstance(raw, list):
            return [d for d in raw if isinstance(d, dict)]
    except Exception:
        pass
    return []


def _save_mobile_device_records(records: list[dict[str, Any]], path: Optional[Path] = None) -> None:
    target = Path(path) if path is not None else _get_mobile_devices_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "updated_at": _now_iso(), "devices": records}
    _cfg.atomic_write_text(target, json.dumps(payload, indent=2))


def _public_device_metadata(rec: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "device_id": str(rec.get("device_id") or ""),
        "label": str(rec.get("label") or "Mobile Device"),
        "token_prefix": str(rec.get("token_prefix") or ""),
        "created_at": str(rec.get("created_at") or ""),
        "last_used_at": rec.get("last_used_at"),
        "revoked": bool(rec.get("revoked", False)),
    }


def _hash_bearer_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_mobile_device_token(label: str) -> dict[str, Any]:
    """
    Generates a high-entropy one-time Bearer token for a paired mobile device (e.g. Tailscale/LAN).
    Persists ONLY the SHA-256 hex digest on disk; returns the plaintext `token` once.
    """
    clean_label = str(label or "").strip() or "Mobile Device"
    device_id = f"dev_{uuid.uuid4().hex[:12]}"
    raw_token = f"tch_mob_{secrets.token_urlsafe(32)}"
    register_secret_for_redaction(raw_token)
    token_prefix = f"{raw_token[:12]}••••"
    created_at = _now_iso()

    record = {
        "device_id": device_id,
        "label": clean_label,
        "token_prefix": token_prefix,
        "token_sha256": _hash_bearer_token(raw_token),
        "created_at": created_at,
        "last_used_at": None,
        "revoked": False,
        "revoked_at": None,
    }
    with _VAULT_LOCK:
        records = _load_mobile_device_records()
        records.append(record)
        _save_mobile_device_records(records)

    return {
        "device_id": device_id,
        "label": clean_label,
        "token": raw_token,
        "token_prefix": token_prefix,
        "created_at": created_at,
    }


def list_mobile_devices() -> list[dict[str, Any]]:
    """Returns non-secret metadata for all paired mobile devices."""
    with _VAULT_LOCK:
        records = _load_mobile_device_records()
        return [_public_device_metadata(rec) for rec in records]


_MOBILE_SESSION_LOCK = threading.RLock()
_MOBILE_SESSIONS: dict[str, dict[str, Any]] = {}
_MAX_MOBILE_SESSIONS = 512
_MOBILE_SESSION_TTL_SECONDS = 30 * 24 * 3600


def revoke_mobile_sessions_for_device(device_id: str) -> int:
    """Immediately invalidates all in-memory `mob_sess_*` cookies bound to `device_id`."""
    target_id = str(device_id or "").strip()
    if not target_id:
        return 0
    removed = 0
    with _MOBILE_SESSION_LOCK:
        for ticket in [t for t, meta in _MOBILE_SESSIONS.items() if str(meta.get("device_id") or "") == target_id]:
            _MOBILE_SESSIONS.pop(ticket, None)
            removed += 1
    return removed


def clear_all_mobile_sessions() -> None:
    """Clears all in-memory mobile session tickets."""
    with _MOBILE_SESSION_LOCK:
        _MOBILE_SESSIONS.clear()


def is_mobile_device_active(device_id: str) -> Optional[dict[str, Any]]:
    """Checks `mobile_devices.json` and returns public device metadata iff `device_id` exists and is NOT revoked."""
    target_id = str(device_id or "").strip()
    if not target_id:
        return None
    with _VAULT_LOCK:
        records = _load_mobile_device_records()
        for rec in records:
            if str(rec.get("device_id") or "") == target_id:
                if bool(rec.get("revoked", False)):
                    return None
                return _public_device_metadata(rec)
    return None


def create_mobile_session_ticket(device_id: str) -> str:
    """
    Creates an opaque random in-memory session ticket (`mob_sess_<random>`) mapped strictly
    to `device_id` (NEVER storing raw `tch_mob_*` tokens).
    """
    dev_meta = is_mobile_device_active(device_id)
    if not dev_meta:
        raise ValueError(f"Cannot create mobile session for unknown or revoked device: {device_id}")
    ticket = f"mob_sess_{secrets.token_urlsafe(32)}"
    register_secret_for_redaction(ticket)
    now_mono = time.monotonic()
    with _MOBILE_SESSION_LOCK:
        expired = [
            t for t, m in _MOBILE_SESSIONS.items()
            if (now_mono - float(m.get("created_mono") or now_mono)) > _MOBILE_SESSION_TTL_SECONDS
        ]
        for t in expired:
            _MOBILE_SESSIONS.pop(t, None)
        while len(_MOBILE_SESSIONS) >= _MAX_MOBILE_SESSIONS:
            oldest_key = next(iter(_MOBILE_SESSIONS))
            _MOBILE_SESSIONS.pop(oldest_key, None)
        _MOBILE_SESSIONS[ticket] = {
            "device_id": str(dev_meta["device_id"]),
            "created_at": _now_iso(),
            "created_mono": now_mono,
        }
    return ticket


def delete_mobile_session_ticket(ticket: str) -> bool:
    """Deletes a single `mob_sess_*` session ticket from memory."""
    clean = str(ticket or "").strip()
    if not clean:
        return False
    with _MOBILE_SESSION_LOCK:
        return _MOBILE_SESSIONS.pop(clean, None) is not None


def verify_mobile_session_ticket(ticket: str) -> Optional[dict[str, Any]]:
    """
    Verifies an in-memory `mob_sess_*` cookie ticket AND re-checks `mobile_devices.json`
    on EVERY request so revoking a device immediately invalidates active session cookies.
    """
    clean = str(ticket or "").strip()
    if not clean or not clean.startswith("mob_sess_"):
        return None
    now_mono = time.monotonic()
    with _MOBILE_SESSION_LOCK:
        sess = _MOBILE_SESSIONS.get(clean)
        if not sess:
            return None
        if (now_mono - float(sess.get("created_mono") or now_mono)) > _MOBILE_SESSION_TTL_SECONDS:
            _MOBILE_SESSIONS.pop(clean, None)
            return None
        dev_id = str(sess.get("device_id") or "")
    dev_meta = is_mobile_device_active(dev_id)
    if not dev_meta:
        delete_mobile_session_ticket(clean)
        return None
    return dev_meta


def revoke_mobile_device(device_id: str) -> bool:
    """Marks a paired mobile device token as revoked immediately (and drops session cookies). Returns True if found."""
    target_id = str(device_id or "").strip()
    if not target_id:
        return False
    with _VAULT_LOCK:
        records = _load_mobile_device_records()
        found = False
        for rec in records:
            if str(rec.get("device_id") or "") == target_id:
                rec["revoked"] = True
                rec["revoked_at"] = _now_iso()
                found = True
        if found:
            _save_mobile_device_records(records)
    if found:
        revoke_mobile_sessions_for_device(target_id)
    return found


def verify_mobile_bearer_token(token: str) -> Optional[dict[str, Any]]:
    """
    Constant-time (`hmac.compare_digest`) SHA-256 verification of a Mobile Bearer token.
    Returns public device metadata (and updates `last_used_at`) if valid and unrevoked, else `None`.
    """
    raw = str(token or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    if not raw:
        return None

    candidate_digest = _hash_bearer_token(raw)
    with _VAULT_LOCK:
        records = _load_mobile_device_records()
        matched_rec: Optional[dict[str, Any]] = None
        for rec in records:
            stored_digest = str(rec.get("token_sha256") or "")
            if stored_digest and hmac.compare_digest(stored_digest, candidate_digest):
                matched_rec = rec
                break
        if matched_rec is None or bool(matched_rec.get("revoked", False)):
            return None
        matched_rec["last_used_at"] = _now_iso()
        _save_mobile_device_records(records)
        return _public_device_metadata(matched_rec)


def is_loopback_client_ip(client_ip: str) -> bool:
    """
    Returns True strictly for local loopback addresses (`127.0.0.1`, `::1`, `::ffff:127.0.0.1`, `localhost`).
    Non-loopback LAN / Tailscale addresses (`192.168.x.y`, `100.x.y.z`, etc.) return False.
    """
    raw = str(client_ip or "").strip()
    if not raw:
        return False
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1].strip()
    if "%" in raw:
        raw = raw.split("%", 1)[0].strip()
    if raw.lower() == "localhost":
        return True
    try:
        ip_obj = ipaddress.ip_address(raw)
        if ip_obj.is_loopback:
            return True
        ipv4_mapped = getattr(ip_obj, "ipv4_mapped", None)
        if ipv4_mapped is not None and ipv4_mapped.is_loopback:
            return True
        return False
    except ValueError:
        return False


# Attach log redaction automatically whenever Core.secret_vault is imported
install_secret_redacting_filter()
