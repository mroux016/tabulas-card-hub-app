from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

CHANGELOG_JSON_PATH = Path(__file__).resolve().parent.parent / "CHANGELOG.json"
DEFAULT_FALLBACK_VERSION = "0.29.0-beta.3"
DEFAULT_FALLBACK_DATE = "2026-12-06"
DEFAULT_FALLBACK_TITLE = (
    "DPAPI CardSightAI 1-Call Identification (Dual Legacy/API Signatures & Catalog Auto-Resolve), 3-Stage Parallel Funnel & Scanner Prototype Memory, Instant Frame-1 Guided Review & 0ms Parallel Swaps, Atomic Full-Res Rotation Sync & Active-Only Queue Progress"
)

_PRE_STAGE_RANKS = {
    "dev": 0,
    "alpha": 1,
    "a": 1,
    "beta": 2,
    "b": 2,
    "rc": 3,
    "c": 3,
    "": 4,
}


def normalize_version(ver_str: Any) -> str:
    """Normalizes a version or tag string by stripping whitespace and leading 'v'/'V'."""
    return str(ver_str or "").strip().lstrip("vV")


def parse_version_tuple(ver_str: Any) -> tuple[int, int, int, int, int]:
    """
    Parses a semantic/pre-release version string (e.g. 'v0.25.0-beta.9' or '0.26.0')
    into a comparable 5-tuple: (major, minor, patch, stage_rank, pre_num).
    """
    clean = normalize_version(ver_str)
    if not clean:
        return (0, 0, 0, 0, 0)
    m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-_.]?([a-zA-Z]+)[._-]?(\d+)?)?", clean)
    if not m:
        return (0, 0, 0, 0, 0)
    major = int(m.group(1) or 0)
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    stage = (m.group(4) or "").lower()
    stage_rank = _PRE_STAGE_RANKS.get(stage, 1 if stage else 4)
    pre_num = int(m.group(5) or 0)
    return (major, minor, patch, stage_rank, pre_num)


def compare_versions(a: Any, b: Any) -> int:
    """Compares two version strings. Returns 1 if a > b, -1 if a < b, 0 if equal."""
    ta = parse_version_tuple(a)
    tb = parse_version_tuple(b)
    if ta > tb:
        return 1
    if ta < tb:
        return -1
    return 0


def is_newer_version(candidate: Any, current: Any) -> bool:
    """Returns True if candidate version is strictly newer than current version."""
    return compare_versions(candidate, current) > 0


def _normalize_sections(raw_sections: Any) -> dict[str, list[str]]:
    """Normalizes release sections into an ordered dict[str, list[str]]."""
    out: dict[str, list[str]] = {}
    if isinstance(raw_sections, dict):
        for heading, items in raw_sections.items():
            h = str(heading or "").strip() or "Release Notes"
            if isinstance(items, list):
                cleaned = [str(it).strip() for it in items if str(it).strip()]
            elif isinstance(items, str) and items.strip():
                cleaned = [items.strip()]
            else:
                cleaned = []
            if cleaned:
                out[h] = cleaned
    elif isinstance(raw_sections, list):
        for entry in raw_sections:
            if not isinstance(entry, dict):
                continue
            h = str(entry.get("heading") or "").strip() or "Release Notes"
            items = entry.get("items") or []
            cleaned = [str(it).strip() for it in items if str(it).strip()]
            if cleaned:
                out[h] = cleaned
    return out


def format_sections_to_markdown(sections: dict[str, list[str]]) -> str:
    """Formats categorized release sections dict into clean markdown."""
    parts: list[str] = []
    for heading, items in sections.items():
        if not items:
            continue
        if heading.lower() not in ("highlights", "release notes"):
            parts.append(f"### {heading}")
        for item in items:
            parts.append(f"- {item}")
        parts.append("")
    return "\n".join(parts).strip()


def load_changelog_manifest(manifest_path: Optional[Path] = None) -> dict[str, Any]:
    """
    Loads and validates CHANGELOG.json. Returns a dict with keys:
    'schema_version', 'product', 'releases'.
    """
    path = Path(manifest_path) if manifest_path is not None else CHANGELOG_JSON_PATH
    if not path.exists():
        return {"schema_version": 1, "product": "Tabulas Card Hub", "releases": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict) and isinstance(raw.get("releases"), list):
            return raw
    except Exception:
        pass
    return {"schema_version": 1, "product": "Tabulas Card Hub", "releases": []}


def get_local_releases(manifest_path: Optional[Path] = None) -> list[dict[str, Any]]:
    """
    Returns normalized local release objects from CHANGELOG.json sorted newest-first:
    {version, date, title, summary, notes, sections, source: 'local'}.
    """
    manifest = load_changelog_manifest(manifest_path=manifest_path)
    releases: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw in manifest.get("releases") or []:
        if not isinstance(raw, dict):
            continue
        ver = normalize_version(raw.get("version"))
        if not ver or ver in seen:
            continue
        seen.add(ver)
        date_str = str(raw.get("date") or "").strip()
        title = str(raw.get("title") or f"Release v{ver}").strip()
        sections = _normalize_sections(raw.get("sections"))
        notes = str(raw.get("notes") or "").strip()
        if not notes and sections:
            notes = format_sections_to_markdown(sections)
        if not notes:
            notes = f"- {title}"
        summary = str(raw.get("summary") or "").strip()
        if not summary:
            summary = title

        releases.append({
            "version": ver,
            "date": date_str,
            "title": title,
            "summary": summary,
            "notes": notes,
            "sections": sections,
            "source": "local",
        })

    releases.sort(key=lambda r: parse_version_tuple(r.get("version", "")), reverse=True)
    return releases


def get_current_version_info(manifest_path: Optional[Path] = None) -> dict[str, Any]:
    """
    Returns metadata for the current (latest) local release from CHANGELOG.json,
    falling back to DEFAULT_FALLBACK_* if the manifest is missing or empty.
    """
    releases = get_local_releases(manifest_path=manifest_path)
    if releases:
        top = releases[0]
        return {
            "version": top["version"],
            "date": top["date"],
            "title": top["title"],
            "summary": top["summary"],
            "notes": top["notes"],
            "sections": top["sections"],
        }
    return {
        "version": DEFAULT_FALLBACK_VERSION,
        "date": DEFAULT_FALLBACK_DATE,
        "title": DEFAULT_FALLBACK_TITLE,
        "summary": DEFAULT_FALLBACK_TITLE,
        "notes": f"- {DEFAULT_FALLBACK_TITLE}",
        "sections": {},
    }


_CURRENT_INFO = get_current_version_info()
APP_VERSION: str = _CURRENT_INFO["version"]
APP_RELEASE_DATE: str = _CURRENT_INFO["date"]
APP_RELEASE_TITLE: str = _CURRENT_INFO["title"]
