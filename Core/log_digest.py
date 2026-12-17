from __future__ import annotations

"""
Core/log_digest.py — Production Daily Log Distiller & Google Drive Digest Sync.

Distills large daily master logs (`<DAILY_LOGS_ROOT>/<YYYY-MM-DD>/<YYYYMMDD>_master.log`)
into compact, high-signal, secret-redacted `.txt` digests at:
  `<DAILY_LOGS_ROOT>/Digests/<YYYYMMDD>_tabulas_digest.txt`

And optionally syncs digests + rolling `LATEST_7_DAYS_SUMMARY.md` into:
  `G:\\My Drive\\Tabulas Card Hub\\Log Digests` (when accessible).
"""

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import statistics
from typing import Any, Callable, Optional

from Core.config import atomic_write_text, interprocess_file_lock

DEFAULT_GDRIVE_MOUNT = Path(r"G:\My Drive")
DEFAULT_GDRIVE_SYNC_DIR = Path(r"G:\My Drive\Tabulas Card Hub\Log Digests")
DIGEST_STATE_FILENAME = "_digest_state.json"

TIME_RE = re.compile(r"\b(\d{2}:\d{2}:\d{2})\b")
MASTER_HEADER_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)\]\s+\[PID:[^\]]+\]\s+\[([A-Z]+)\]\s+\[([^\]]+)\]\s*(.*)$"
)
HTTP_RE = re.compile(
    r'"?(GET|POST|PUT|DELETE|PATCH)\s+([^\s"?]+)(?:\?[^\s"]*)?.*?\b([1-5]\d{2})\b'
)
MS_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*ms\b", re.IGNORECASE)
SEC_RE = re.compile(r"\b(?:total=|elapsed=|took\s+|in\s+)(\d+(?:\.\d+)?)\s*s\b", re.IGNORECASE)
CARD_TIME_RE = re.compile(r"\bid=(\d+(?:\.\d+)?)s\b.*?\bpar=(\d+(?:\.\d+)?)s\b")

# High-signal lines to ALWAYS keep in the chronological timeline
KEEP_RE = re.compile(
    r"(?i)("
    r"traceback|critical|fatal|deadlock|crash|"
    r"cloudflare|cf_clearance|hardblock|quarantine|preflight|proxy|stealth|auto-attached|"
    r"multifeed|commit|shutdown|terminated_workers|"
    r"prewarm|preload|neural\s*index|master_checklist|prototype\s*hook|stage-?2|polish|"
    r"check-github|updater|private_mb|purge|tracemalloc|"
    r"tier\s*[234]|parallel_s|t4=|b_ocr=|id=\d+\.\d+s|slot_\d+"
    r")"
)

# High-volume routine lines to collapse into per-set rollups / counters
NOISE_RE = re.compile(
    r"(?i)("
    r"\b304\b|"
    r"GET\s+/api/(?:lanes|jobs/live|batches\?batch=_Parked_Unknowns|multifeeds/quarantined|health)\b|"
    r"\[HTTP\s+GET\]\s+Subset\b|"
    r"\[Cache\s+Hit\]\s+Reusing|"
    r"\[Page\s+Stop\]|"
    r"\[Parse\]\s+0\s+card\s+rows|"
    r"\[SKIP(?:-STABLE-MISMATCH)?\]|"
    r"\[QUEUE:\s|"
    r"rows\s+extracted\.?$|"
    r"no\s+tcdb\s+image\s+available|"
    r"noback/cached\s+skipped|"
    r"already\s+exists|skipping\s+existing|cached\s+image|"
    r"Skip\((?:Exists|Renamed|NoBackOnTCDB|DeadBackCached|DeadFrontCached|NoFrontImage)\)|"
    r"\[FALLBACK:\s*count_mismatch\]"
    r")"
)

# Patterns for mandatory secret/PII sanitization before writing digests
_SANITIZE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(Authorization\s*[:=]\s*(?:Bearer|Basic|Token)\s+)[^\s,;\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(Authorization\s*[:=]\s*)[^\s,;\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9\-._~+/]+=*"), r"\1[REDACTED]"),
    (
        re.compile(
            r"(?i)\b(api_key|apikey|access_token|refresh_token|id_token|token|password|passwd|secret|client_secret)\s*([=:])\s*([^\s&;,\"']+)"
        ),
        r"\1\2[REDACTED]",
    ),
    (
        re.compile(
            r'(?i)"(api_key|apikey|access_token|refresh_token|token|password|secret|client_secret|authorization)"\s*:\s*"[^"]*"'
        ),
        r'"\1": "[REDACTED]"',
    ),
    (re.compile(r"(?i)\b((?:https?|socks5h?)://)([^/\s:@]+):([^/\s@]+)@"), r"\1[REDACTED]:[REDACTED]@"),
    (re.compile(r"(?i)\b(cf_clearance|__cf_bm|cf_bm|sessionid|PHPSESSID)\s*=\s*(?!(?:true|false)(?:[\s,;)\"']|$))[^;\s,\"')]+"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)((?:Set-)?Cookie\s*[:=]\s*)[^\r\n]+"), r"\1[REDACTED]"),
)

_SET_CONTEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"Scraping TCDB \([^)]+\) for '([^']+)'"),
    re.compile(r"Building TCDB Checklist \+ CIDs for '([^']+)'"),
    re.compile(r"Combined Card-by-Card [^:]*: '([^']+)'"),
    re.compile(r"Downloading Images Only for '([^']+)'"),
    re.compile(r"Finished '([^']+)':"),
    re.compile(r"TCDB Checklist Complete for '([^']+)'"),
    re.compile(r"Combined Card-by-Card Complete for '([^']+)'"),
    re.compile(r"\[SKIP MASTER REBUILD\] '([^']+)'"),
    re.compile(r"\[SKIP: PRE-RELEASE\] '([^']+)'"),
)


_MOJIBAKE_HINT_RE = re.compile(r"(?:ðŸ|âœ|âš|â„|â€|ï¸)")


def _repair_utf8_mojibake(text: str) -> str:
    """Repairs cp1252/latin1-garbled UTF-8 emoji/symbols (e.g. `ðŸ› ️` -> `🛠️`) without altering valid UTF-8."""
    s = str(text or "")
    if not s or not _MOJIBAKE_HINT_RE.search(s):
        return s
    for enc in ("cp1252", "latin-1"):
        try:
            return s.encode(enc).decode("utf-8")
        except Exception:
            pass
    s = s.replace("ï¸\ufffd", "\ufe0f")
    out_chars: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ord(ch) < 128:
            out_chars.append(ch)
            i += 1
            continue
        matched = False
        for span in range(min(6, n - i), 1, -1):
            chunk = s[i : i + span]
            for enc in ("cp1252", "latin-1"):
                try:
                    dec = chunk.encode(enc).decode("utf-8")
                    out_chars.append(dec)
                    i += span
                    matched = True
                    break
                except Exception:
                    continue
            if matched:
                break
        if not matched:
            out_chars.append(ch)
            i += 1
    return "".join(out_chars)


def _is_sandbox_mode_active() -> bool:
    try:
        import Core.config as _cfg

        return bool(_cfg.is_sandbox_write_redirect_active() or _cfg.get_app_mode() == "sandbox")
    except Exception:
        return str(os.environ.get("APP_MODE") or "").strip().lower() == "sandbox"


def resolve_effective_gdrive_sync_dir(gdrive_sync_dir: Optional[str | Path]) -> str:
    """Routes Google Drive digest sync into `...\\Sandbox` when Sandbox mode is active."""
    s = str(gdrive_sync_dir or "").strip()
    if not s:
        return ""
    if _is_sandbox_mode_active():
        p = Path(s)
        if p.name.lower() != "sandbox":
            return str(p / "Sandbox")
    return s


def get_default_gdrive_sync_dir() -> str:
    """Returns `G:\\My Drive\\Tabulas Card Hub\\Log Digests` (or `...\\Sandbox` in Sandbox mode) when mounted."""
    try:
        if DEFAULT_GDRIVE_MOUNT.is_dir():
            return resolve_effective_gdrive_sync_dir(DEFAULT_GDRIVE_SYNC_DIR)
    except Exception:
        pass
    return ""


def resolve_logs_root(logs_root: Optional[Path | str] = None) -> Path:
    """Resolves `DAILY_LOGS_ROOT` dynamically using `Core.master_logger`."""
    from Core.master_logger import _resolve_daily_logs_root

    return Path(_resolve_daily_logs_root(logs_root=logs_root))


def get_digests_dir(
    logs_root: Optional[Path | str] = None,
    digests_dir: Optional[Path | str] = None,
) -> Path:
    if digests_dir is not None and str(digests_dir).strip():
        return Path(digests_dir)
    return resolve_logs_root(logs_root=logs_root) / "Digests"


def _coerce_date(target_date: date | datetime | str) -> date:
    if isinstance(target_date, datetime):
        return target_date.date()
    if isinstance(target_date, date):
        return target_date
    s = str(target_date or "").strip()
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Invalid date format: {target_date!r} (expected YYYY-MM-DD or YYYYMMDD)")


def find_master_log_for_date(
    target_date: date | datetime | str,
    logs_root: Optional[Path | str] = None,
) -> Optional[Path]:
    """Locates `<YYYYMMDD>_master.log` across ISO, compact, and legacy log directories."""
    dt = _coerce_date(target_date)
    iso_d = dt.strftime("%Y-%m-%d")
    ymd = dt.strftime("%Y%m%d")
    root = resolve_logs_root(logs_root=logs_root)
    candidates = [
        root / iso_d / f"{ymd}_master.log",
        root / ymd / f"{ymd}_master.log",
        root / "Logs" / iso_d / f"{ymd}_master.log",
        root / "Logs" / ymd / f"{ymd}_master.log",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def get_digest_output_path(
    target_date: date | datetime | str,
    logs_root: Optional[Path | str] = None,
    digests_dir: Optional[Path | str] = None,
) -> Path:
    dt = _coerce_date(target_date)
    d_dir = get_digests_dir(logs_root=logs_root, digests_dir=digests_dir)
    return d_dir / f"{dt.strftime('%Y%m%d')}_tabulas_digest.txt"


def sanitize_digest_text(text: str) -> str:
    """
    Mandatory secret/PII sanitization pass before writing any digest:
    redacts `Authorization:`, `Bearer `, `api_key=`, `token=`, `password=`,
    proxy URL credentials (`http://user:pass@`), and cookie values (`cf_clearance=...`).
    """
    s = str(text or "")
    if not s:
        return s
    try:
        from Core.secret_vault import scrub_secrets_from_text

        s = scrub_secrets_from_text(s)
    except Exception:
        pass
    for pat, repl in _SANITIZE_PATTERNS:
        s = pat.sub(repl, s)
    return s


def _normalize_pattern(line: str) -> str:
    s = TIME_RE.sub("HH:MM:SS", line.strip())
    s = re.sub(r"\[PID:[^\]]+\]", "[PID:<N>]", s)
    s = re.sub(r"\b\d+\b", "<N>", s)
    s = re.sub(r"0x[0-9a-fA-F]+", "<HEX>", s)
    return s[:160]


def _extract_duration_ms(line: str) -> float:
    m = MS_RE.search(line)
    if m:
        return float(m.group(1))
    s = SEC_RE.search(line)
    if s:
        return float(s.group(1)) * 1000.0
    return 0.0


def _classify_log_line(line: str, in_traceback: bool) -> tuple[str, str, str, bool, bool, Optional[tuple[str, str, int]]]:
    """
    Returns `(level, category, body, is_error_or_warn, is_http_err, http_tuple)`.
    Enforces strict classification: routine `[INFO]`/`[DEBUG]` lines never leak into
    error/warning patterns unless they are a genuine HTTP 4xx/5xx failure or traceback.
    """
    m_hdr = MASTER_HEADER_RE.match(line)
    if m_hdr:
        level = m_hdr.group(2).upper()
        category = m_hdr.group(3).strip()
        body = m_hdr.group(4)
    else:
        level = ""
        category = ""
        body = line

    http_m = HTTP_RE.search(line)
    http_tuple: Optional[tuple[str, str, int]] = None
    is_http_err = False
    if http_m:
        method, endpoint, code_s = http_m.groups()
        code_i = int(code_s)
        http_tuple = (method, endpoint, code_i)
        if code_i >= 400:
            is_http_err = True

    if in_traceback:
        return level or "ERROR", category, body, True, is_http_err, http_tuple

    if level in ("ERROR", "CRITICAL", "FATAL", "WARN", "WARNING"):
        return level, category, body, True, is_http_err, http_tuple

    if is_http_err:
        return level or "WARN", category, body, True, True, http_tuple

    if level in ("INFO", "DEBUG", "TRACE"):
        # Routine INFO/DEBUG lines (e.g. "No TCDB image available", "Variations / Errors", "#403")
        # must NEVER be classified as errors/warnings unless explicit traceback/hardblock markers appear.
        if "Traceback (most recent call last):" in body or "[HARDBLOCK]" in body or "[CLOUDFLARE_ACTION_REQUIRED]" in body:
            return level, category, body, True, False, http_tuple
        return level, category, body, False, False, http_tuple

    # Unstructured / raw stderr lines without [LEVEL] header
    if "Traceback (most recent call last):" in line or re.search(
        r"(?i)\b(error|exception|traceback|critical|fatal|warn(?:ing)?)\b", line
    ):
        if "0 error" not in line.lower() and "no error" not in line.lower():
            return "WARN", category, body, True, False, http_tuple

    return level, category, body, False, False, http_tuple


def distill_log_file(
    input_path: Path,
    output_path: Path,
    *,
    slow_ms: float = 1000.0,
    max_timeline: int = 2200,
    since: str = "",
) -> dict[str, Any]:
    """
    Distills `input_path` into a compact, secret-redacted `.txt` digest at `output_path`
    using an atomic `.tmp` -> `os.replace` write.
    """
    input_path = Path(input_path)
    output_path = Path(output_path)

    total_lines = 0
    kept_lines: list[str] = []
    first_ts: Optional[str] = None
    last_ts: Optional[str] = None

    hourly_total: Counter[str] = Counter()
    hourly_errors: Counter[str] = Counter()
    http_status: Counter[str] = Counter()
    slow_requests: list[tuple[float, str, str]] = []
    error_patterns: Counter[str] = Counter()
    noise_patterns: Counter[str] = Counter()
    per_set_rollups: dict[str, Counter[str]] = defaultdict(Counter)
    fallback_count = 0
    error_warn_count = 0
    card_id_times: list[float] = []
    card_par_times: list[float] = []
    slow_cards: list[tuple[float, float, str]] = []

    past_since = not bool(since)
    in_traceback = False
    active_set = "General"

    with input_path.open("r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            total_lines += 1
            line = _repair_utf8_mojibake(raw.rstrip("\r\n"))
            if not line.strip():
                continue

            ts_match = TIME_RE.search(line)
            ts = ts_match.group(1) if ts_match else None

            if not past_since:
                if ts and ts >= since:
                    past_since = True
                else:
                    continue

            if ts:
                if first_ts is None:
                    first_ts = ts
                last_ts = ts
                hour = ts[:2] + ":00"
                hourly_total[hour] += 1
            else:
                hour = "no-ts"

            if "Traceback (most recent call last):" in line:
                in_traceback = True
            elif in_traceback and MASTER_HEADER_RE.match(line):
                in_traceback = False

            for sp in _SET_CONTEXT_PATTERNS:
                sm = sp.search(line)
                if sm:
                    active_set = sm.group(1).strip() or active_set
                    break

            dur_ms = _extract_duration_ms(line)
            _, _, body, is_error_or_warn, _, http_tuple = _classify_log_line(line, in_traceback)
            if http_tuple is not None:
                method, endpoint, code_i = http_tuple
                http_status[str(code_i)] += 1
                if dur_ms >= slow_ms:
                    slow_requests.append((dur_ms, ts or "", f"{method} {endpoint} ({code_i})"))

            cm = CARD_TIME_RE.search(line)
            if cm:
                id_s, par_s = float(cm.group(1)), float(cm.group(2))
                card_id_times.append(id_s)
                card_par_times.append(par_s)
                slow_cards.append((id_s, par_s, line[:180]))

            if "[FALLBACK: count_mismatch]" in line:
                fallback_count += 1
                per_set_rollups[active_set]["fallback_count_mismatch"] += 1
                if fallback_count <= 5:
                    kept_lines.append(line)
                else:
                    noise_patterns["[FALLBACK: count_mismatch]"] += 1
                continue

            if is_error_or_warn:
                error_warn_count += 1
                hourly_errors[hour] += 1
                error_patterns[_normalize_pattern(line)] += 1

            is_slow = dur_ms >= slow_ms
            is_noise = bool(NOISE_RE.search(line))
            if is_noise and not is_error_or_warn and not is_slow:
                low_ln = line.lower()
                if "[http get] subset" in low_ln:
                    per_set_rollups[active_set]["subset_pages_fetched"] += 1
                elif "[skip-stable-mismatch]" in low_ln:
                    per_set_rollups[active_set]["subsets_skipped_stable"] += 1
                elif "[skip]" in low_ln:
                    per_set_rollups[active_set]["subsets_skipped_unchanged"] += 1
                elif "[queue:" in low_ln:
                    per_set_rollups[active_set]["subsets_queued"] += 1
                elif "rows extracted" in low_ln:
                    per_set_rollups[active_set]["subsets_extracted"] += 1
                elif "no tcdb image available" in low_ln:
                    per_set_rollups[active_set]["no_tcdb_image"] += 1
                elif "skip(" in low_ln or "already exists" in low_ln:
                    per_set_rollups[active_set]["images_skipped"] += 1
                else:
                    per_set_rollups[active_set]["routine_lines"] += 1
                noise_patterns[_normalize_pattern(body or line)] += 1
                continue

            if is_error_or_warn or is_slow or KEEP_RE.search(line):
                kept_lines.append(line)
            else:
                noise_patterns[_normalize_pattern(body or line)] += 1

    timeline_note = ""
    if len(kept_lines) > max_timeline:
        pattern_seen: Counter[str] = Counter()
        compacted: list[str] = []
        dropped_repetitive = 0
        for ln in kept_lines:
            pat = _normalize_pattern(ln)
            pattern_seen[pat] += 1
            if pattern_seen[pat] <= 8 or "Traceback" in ln or "[HARDBLOCK]" in ln or "[QUARANTINE]" in ln:
                compacted.append(ln)
            else:
                dropped_repetitive += 1
        timeline_note = (
            f"(Compacted {dropped_repetitive} repetitive kept lines so timeline stays readable; "
            f"kept first 8 occurrences of each repeated pattern.)"
        )
        kept_lines = compacted

    out: list[str] = []
    out.append(f"=== TABULAS DAILY LOG DIGEST: {input_path.name} ===")
    out.append(f"Generated at        : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    out.append(f"Total lines scanned : {total_lines}")
    out.append(f"Time span           : {first_ts or 'N/A'} -> {last_ts or 'N/A'}" + (f" (filtered since {since})" if since else ""))
    out.append(f"Errors/Warns/4xx-5x : {error_warn_count}")
    out.append(f"Slow HTTP (>= {slow_ms:.0f}ms): {len(slow_requests)}")
    out.append(f"Timeline lines kept : {len(kept_lines)}")
    out.append(f"FALLBACK mismatches : {fallback_count}")
    out.append("")

    out.append("--- HOURLY ACTIVITY ---")
    for h in sorted(hourly_total.keys()):
        out.append(f"  {h} : {hourly_total[h]:6d} lines | {hourly_errors[h]:4d} error/warn/4xx/5xx")
    out.append("")

    if http_status:
        out.append("--- HTTP STATUS COUNTS ---")
        for code, cnt in sorted(http_status.items()):
            out.append(f"  HTTP {code}: {cnt}")
        out.append("")

    if slow_requests:
        out.append(f"--- TOP 25 SLOWEST REQUESTS (>= {slow_ms:.0f} ms) ---")
        for dur, ts_s, desc in sorted(slow_requests, reverse=True)[:25]:
            out.append(f"  {dur:9.1f} ms | {ts_s} | {desc}")
        out.append("")

    if card_id_times:
        out.append("--- CARD ID TIMING SUMMARY ---")
        out.append(
            f"  Cards: {len(card_id_times)} | "
            f"id median={statistics.median(card_id_times):.2f}s max={max(card_id_times):.2f}s | "
            f"par median={statistics.median(card_par_times):.2f}s max={max(card_par_times):.2f}s"
        )
        out.append("  Slowest 15 cards:")
        for id_s, par_s, sample in sorted(slow_cards, reverse=True)[:15]:
            out.append(f"    id={id_s:.2f}s par={par_s:.2f}s | {sample}")
        out.append("")

    if per_set_rollups:
        out.append("--- SCRAPER PER-SET ROLLUPS ---")
        for s_name, cnts in sorted(per_set_rollups.items(), key=lambda kv: sum(kv[1].values()), reverse=True)[:30]:
            parts = ", ".join(f"{k}={v}" for k, v in sorted(cnts.items()))
            out.append(f"  {s_name}: {parts}")
        out.append("")

    if error_patterns:
        out.append("--- TOP 25 ERROR / WARNING / 4XX-5XX PATTERNS ---")
        for pat, cnt in error_patterns.most_common(25):
            out.append(f"  [{cnt:5d}x] {pat}")
        out.append("")

    if noise_patterns:
        out.append("--- TOP 15 STRIPPED ROUTINE PATTERNS (NOT LOST, JUST COLLAPSED) ---")
        for pat, cnt in noise_patterns.most_common(15):
            out.append(f"  [{cnt:5d}x] {pat}")
        out.append("")

    out.append("--- HIGH-SIGNAL CHRONOLOGICAL TIMELINE ---")
    if timeline_note:
        out.append(timeline_note)
    out.extend(kept_lines)

    raw_digest_text = "\n".join(out) + "\n"
    clean_digest_text = sanitize_digest_text(raw_digest_text)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(output_path, clean_digest_text, encoding="utf-8")

    return {
        "ok": True,
        "input_path": str(input_path),
        "output_path": str(output_path),
        "total_lines": total_lines,
        "timeline_lines": len(kept_lines),
        "error_warn_count": error_warn_count,
        "slow_http_count": len(slow_requests),
        "fallback_count": fallback_count,
        "per_set_rollups": {k: dict(v) for k, v in per_set_rollups.items()},
        "card_id_count": len(card_id_times),
        "size_bytes": output_path.stat().st_size if output_path.exists() else len(clean_digest_text.encode("utf-8")),
    }


def _load_digest_state(digests_dir: Path) -> dict[str, Any]:
    state_p = digests_dir / DIGEST_STATE_FILENAME
    if state_p.exists():
        try:
            raw = json.loads(state_p.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                raw.setdefault("days", {})
                return raw
        except Exception:
            pass
    return {"schema_version": 1, "days": {}}


def _save_digest_state(digests_dir: Path, state: dict[str, Any]) -> None:
    state_p = digests_dir / DIGEST_STATE_FILENAME
    digests_dir.mkdir(parents=True, exist_ok=True)
    with interprocess_file_lock(state_p.with_suffix(".json.lock")):
        atomic_write_text(state_p, json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8")


def _is_gdrive_sync_dir_accessible(sync_dir: Path) -> tuple[bool, str]:
    """Checks whether `sync_dir` (e.g., `G:\\My Drive\\Tabulas Card Hub\\Log Digests`) is mounted & writable."""
    s_str = str(sync_dir or "").strip()
    if not s_str:
        return False, "Google Drive sync directory not configured"
    p = Path(s_str)
    drive_anchor = Path(p.anchor) if p.anchor else None
    if drive_anchor is not None and not drive_anchor.exists():
        return False, f"Drive {drive_anchor} is not mounted/offline"
    for parent in [p, *p.parents]:
        if parent.name.lower() == "my drive" and not parent.is_dir():
            return False, f"Google Drive root '{parent}' is not mounted/offline"
    return True, ""


def sync_digests_to_gdrive(
    digests_dir: Path,
    gdrive_sync_dir: Optional[str | Path],
    state: dict[str, Any],
    *,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Atomically copies unsynced `.txt` digests (`.tmp` -> `os.replace`) into `gdrive_sync_dir`
    and updates a rolling `LATEST_7_DAYS_SUMMARY.md` index.
    When `gdrive_sync_dir` is offline/unmounted, emits a clean `[WARN]` without failing.
    """
    def _emit(msg: str) -> None:
        if log_cb is not None:
            try:
                log_cb(msg)
            except Exception:
                pass

    sync_str = resolve_effective_gdrive_sync_dir(gdrive_sync_dir)
    if not sync_str:
        return {"synced": False, "offline": False, "copied_files": [], "message": "Google Drive sync disabled/unconfigured"}

    sync_path = Path(sync_str)
    ok_acc, reason_acc = _is_gdrive_sync_dir_accessible(sync_path)
    if not ok_acc:
        warn_msg = f"[WARN] Google Drive sync skipped (offline/unmounted): {reason_acc}"
        _emit(warn_msg)
        return {"synced": False, "offline": True, "copied_files": [], "message": warn_msg}

    try:
        sync_path.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        warn_msg = f"[WARN] Google Drive sync folder inaccessible ({sync_path}): {exc}"
        _emit(warn_msg)
        return {"synced": False, "offline": True, "copied_files": [], "message": warn_msg}

    days_map = state.setdefault("days", {})
    copied: list[str] = []
    digest_files = sorted(digests_dir.glob("*_tabulas_digest.txt"), reverse=True)
    for df in digest_files[:14]:
        ymd = df.name.split("_", 1)[0]
        dst = sync_path / df.name
        d_size = df.stat().st_size
        rec = days_map.get(ymd) or {}
        already_synced = (
            dst.exists()
            and dst.stat().st_size == d_size
            and int(rec.get("gdrive_synced_size") or -1) == int(d_size)
        )
        if already_synced:
            continue
        content = df.read_text(encoding="utf-8", errors="replace")
        atomic_write_text(dst, content, encoding="utf-8")
        copied.append(df.name)
        rec["gdrive_synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rec["gdrive_synced_size"] = int(d_size)
        days_map[ymd] = rec

    # Build rolling LATEST_7_DAYS_SUMMARY.md
    summary_lines = [
        "# Tabulas Card Hub — Latest 7 Days Log Digests",
        "",
        f"_Updated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}_",
        "",
        "| Date | Digest File | Size (KB) | Lines Scanned | Errors/Warns | Slow HTTP |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for df in digest_files[:7]:
        ymd = df.name.split("_", 1)[0]
        rec = days_map.get(ymd) or {}
        iso_lbl = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}" if len(ymd) == 8 else ymd
        kb_s = f"{df.stat().st_size / 1024.0:.1f}"
        tot_ln = int(rec.get("total_lines") or 0)
        err_ln = int(rec.get("error_warn_count") or 0)
        slow_ln = int(rec.get("slow_http_count") or 0)
        summary_lines.append(f"| {iso_lbl} | `{df.name}` | {kb_s} | {tot_ln:,} | {err_ln:,} | {slow_ln:,} |")

    summary_text = sanitize_digest_text("\n".join(summary_lines) + "\n")
    atomic_write_text(sync_path / "LATEST_7_DAYS_SUMMARY.md", summary_text, encoding="utf-8")

    return {
        "synced": True,
        "offline": False,
        "sync_dir": str(sync_path),
        "copied_files": copied,
        "summary_path": str(sync_path / "LATEST_7_DAYS_SUMMARY.md"),
        "message": f"Synced {len(copied)} digest(s) + LATEST_7_DAYS_SUMMARY.md to {sync_path}",
    }


def _needs_digest_for_day(
    ymd: str,
    raw_log: Path,
    digest_path: Path,
    state: dict[str, Any],
    *,
    force: bool = False,
) -> bool:
    if force or not digest_path.exists():
        return True
    st_rec = (state.get("days") or {}).get(ymd)
    if not isinstance(st_rec, dict):
        return True
    try:
        raw_stat = raw_log.stat()
        prev_size = int(st_rec.get("raw_log_size") or -1)
        prev_mtime = int(st_rec.get("raw_log_mtime_ns") or -1)
        if raw_stat.st_size != prev_size or raw_stat.st_mtime_ns > prev_mtime:
            return True
    except OSError:
        return True
    return False


def run_daily_log_digest(
    *,
    mode: str = "yesterday",
    target_date: Optional[date | datetime | str] = None,
    logs_root: Optional[Path | str] = None,
    digests_dir: Optional[Path | str] = None,
    sync_to_gdrive: bool = True,
    gdrive_sync_dir: Optional[str | Path] = None,
    lookback_days: int = 7,
    force: bool = False,
    now: Optional[datetime] = None,
    log_cb: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """
    Executes daily log distillation + optional Google Drive sync:
      - `mode="yesterday"`: distills yesterday's completed full-day log + 7-day catch-up.
      - `mode="today"`: distills today's live log immediately.
      - `mode="catchup"`: scans last `lookback_days` completed days for missing/grown logs.
    """
    def _emit(msg: str) -> None:
        if log_cb is not None:
            try:
                log_cb(msg)
            except Exception:
                pass

    ref_now = now if isinstance(now, datetime) else datetime.now()
    d_dir = get_digests_dir(logs_root=logs_root, digests_dir=digests_dir)
    d_dir.mkdir(parents=True, exist_ok=True)
    state = _load_digest_state(d_dir)
    days_state = state.setdefault("days", {})

    dates_to_check: list[date] = []
    if target_date is not None:
        dates_to_check.append(_coerce_date(target_date))
        force = True
    elif mode == "today":
        dates_to_check.append(ref_now.date())
        force = True
    elif mode == "catchup":
        for d_off in range(1, max(1, int(lookback_days)) + 1):
            dates_to_check.append((ref_now - timedelta(days=d_off)).date())
    else:
        # Default scheduled mode ("yesterday"): yesterday's completed log + 7-day catch-up
        for d_off in range(1, max(1, int(lookback_days)) + 1):
            dates_to_check.append((ref_now - timedelta(days=d_off)).date())

    distilled_results: list[dict[str, Any]] = []
    skipped_days: list[str] = []
    missing_raw_days: list[str] = []

    for dt_item in dates_to_check:
        ymd = dt_item.strftime("%Y%m%d")
        raw_log = find_master_log_for_date(dt_item, logs_root=logs_root)
        if raw_log is None or not raw_log.is_file():
            missing_raw_days.append(ymd)
            continue
        out_p = get_digest_output_path(dt_item, logs_root=logs_root, digests_dir=d_dir)
        is_primary = (target_date is not None) or (mode == "today") or (dt_item == (ref_now - timedelta(days=1)).date())
        if not _needs_digest_for_day(ymd, raw_log, out_p, state, force=(force and is_primary)):
            skipped_days.append(ymd)
            continue

        _emit(f"Distilling {raw_log.name} -> {out_p.name}...")
        res = distill_log_file(raw_log, out_p)
        raw_st = raw_log.stat()
        prev_rec = days_state.get(ymd) if isinstance(days_state.get(ymd), dict) else {}
        days_state[ymd] = {
            **prev_rec,
            "date": dt_item.strftime("%Y-%m-%d"),
            "raw_log_path": str(raw_log),
            "raw_log_size": int(raw_st.st_size),
            "raw_log_mtime_ns": int(raw_st.st_mtime_ns),
            "digest_path": str(out_p),
            "digest_bytes": int(res["size_bytes"]),
            "total_lines": int(res["total_lines"]),
            "error_warn_count": int(res["error_warn_count"]),
            "slow_http_count": int(res["slow_http_count"]),
            "digested_at": ref_now.strftime("%Y-%m-%d %H:%M:%S"),
        }
        res["date"] = dt_item.strftime("%Y-%m-%d")
        res["ymd"] = ymd
        distilled_results.append(res)

    drive_res: dict[str, Any] = {"synced": False, "offline": False, "copied_files": [], "message": "Sync disabled"}
    if sync_to_gdrive:
        eff_drive_dir = str(gdrive_sync_dir if gdrive_sync_dir is not None else get_default_gdrive_sync_dir()).strip()
        if eff_drive_dir:
            drive_res = sync_digests_to_gdrive(d_dir, eff_drive_dir, state, log_cb=log_cb)
        else:
            warn_msg = "[WARN] Google Drive sync skipped: G:\\My Drive not mounted and no gdrive_sync_dir configured"
            _emit(warn_msg)
            drive_res = {"synced": False, "offline": True, "copied_files": [], "message": warn_msg}

    _save_digest_state(d_dir, state)

    msg_parts = [f"Distilled {len(distilled_results)} log(s)"]
    if skipped_days:
        msg_parts.append(f"{len(skipped_days)} up-to-date")
    if sync_to_gdrive:
        if drive_res.get("synced"):
            msg_parts.append(f"Drive synced {len(drive_res.get('copied_files') or [])} file(s)")
        elif drive_res.get("offline"):
            msg_parts.append("Drive offline (queued for next sync)")
    summary_msg = "; ".join(msg_parts) + "."
    _emit(summary_msg)

    return {
        "ok": True,
        "mode": mode,
        "distilled": distilled_results,
        "skipped_days": skipped_days,
        "missing_raw_days": missing_raw_days,
        "gdrive": drive_res,
        "digests_dir": str(d_dir),
        "message": summary_msg,
    }


def list_generated_digests(
    logs_root: Optional[Path | str] = None,
    digests_dir: Optional[Path | str] = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Lists generated `.txt` digest files in `Logs/Digests`."""
    d_dir = get_digests_dir(logs_root=logs_root, digests_dir=digests_dir)
    if not d_dir.is_dir():
        return []
    state = _load_digest_state(d_dir)
    days_map = state.get("days") or {}
    out: list[dict[str, Any]] = []
    for p in sorted(d_dir.glob("*_tabulas_digest.txt"), reverse=True)[: max(1, int(limit))]:
        ymd = p.name.split("_", 1)[0]
        rec = days_map.get(ymd) or {}
        st = p.stat()
        out.append({
            "name": p.name,
            "path": str(p),
            "ymd": ymd,
            "date": rec.get("date") or (f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}" if len(ymd) == 8 else ymd),
            "size_bytes": int(st.st_size),
            "size_kb": round(st.st_size / 1024.0, 1),
            "total_lines": int(rec.get("total_lines") or 0),
            "error_warn_count": int(rec.get("error_warn_count") or 0),
            "slow_http_count": int(rec.get("slow_http_count") or 0),
            "gdrive_synced_at": str(rec.get("gdrive_synced_at") or ""),
        })
    return out
