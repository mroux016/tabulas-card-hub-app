#!/usr/bin/env python3
"""
Version & Changelog Enforcement CLI for Tabulas Card Hub.

Usage:
  python tools/check_or_bump_version.py                  # Verify APP_VERSION == CHANGELOG.json[0] == App.jsx
  python tools/check_or_bump_version.py --verify-staged  # Block staged .py/.jsx commits missing version+changelog bump
  python tools/check_or_bump_version.py --bump beta --title "Release title" [--summary "..."]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_VERSION_PATH = REPO_ROOT / "Core" / "app_version.py"
CHANGELOG_JSON_PATH = REPO_ROOT / "CHANGELOG.json"
APP_JSX_PATH = REPO_ROOT / "App.jsx"


def _read_changelog() -> dict:
    if not CHANGELOG_JSON_PATH.exists():
        raise FileNotFoundError(f"Missing {CHANGELOG_JSON_PATH}")
    return json.loads(CHANGELOG_JSON_PATH.read_text(encoding="utf-8-sig"))


def _read_app_version_py() -> str:
    text = APP_VERSION_PATH.read_text(encoding="utf-8")
    m = re.search(r'^DEFAULT_FALLBACK_VERSION\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not m:
        raise ValueError("Could not find DEFAULT_FALLBACK_VERSION in Core/app_version.py")
    return m.group(1).strip().lstrip("vV")


def _read_app_jsx_version() -> str:
    text = APP_JSX_PATH.read_text(encoding="utf-8")
    m = re.search(r'^const\s+APP_VERSION\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not m:
        raise ValueError("Could not find const APP_VERSION in App.jsx")
    return m.group(1).strip().lstrip("vV")


def verify_bundle_freshness() -> tuple[bool, str]:
    """Verifies frontend/dist/app.bundle.js exists and is newer than App.jsx and frontend/src/**."""
    bundle_path = REPO_ROOT / "frontend" / "dist" / "app.bundle.js"
    if not bundle_path.is_file() or bundle_path.stat().st_size == 0:
        return False, "Missing or empty frontend/dist/app.bundle.js. Run: python tools/build_frontend.py"
    bundle_mtime = bundle_path.stat().st_mtime
    sources: list[Path] = []
    if APP_JSX_PATH.is_file():
        sources.append(APP_JSX_PATH)
    src_dir = REPO_ROOT / "frontend" / "src"
    if src_dir.is_dir():
        for ext in ("*.js", "*.jsx"):
            sources.extend(src_dir.rglob(ext))
    stale = [p for p in sources if p.stat().st_mtime > bundle_mtime + 1e-6]
    if stale:
        names = ", ".join(str(p.relative_to(REPO_ROOT)).replace("\\", "/") for p in stale[:5])
        return False, f"Stale frontend bundle (older than: {names}). Run: python tools/build_frontend.py"
    return True, "Frontend bundle fresh."


def verify_version_sync(*, check_bundle: bool = True) -> tuple[bool, str]:
    """Verifies Core/app_version.py, CHANGELOG.json[0], and App.jsx APP_VERSION all match (and bundle freshness)."""
    manifest = _read_changelog()
    releases = manifest.get("releases") or []
    if not releases:
        return False, "CHANGELOG.json has no releases."
    top_ver = str(releases[0].get("version") or "").strip().lstrip("vV")
    py_ver = _read_app_version_py()
    jsx_ver = _read_app_jsx_version()

    if not top_ver:
        return False, "CHANGELOG.json releases[0].version is empty."
    if py_ver != top_ver:
        return False, f"Version mismatch: Core/app_version.py={py_ver} != CHANGELOG.json[0]={top_ver}"
    if jsx_ver != top_ver:
        return False, f"Version mismatch: App.jsx={jsx_ver} != CHANGELOG.json[0]={top_ver}"
    if check_bundle:
        b_ok, b_msg = verify_bundle_freshness()
        if not b_ok:
            return False, b_msg
        return True, f"Version sync OK: {top_ver} ({b_msg})"
    return True, f"Version sync OK: {top_ver}"


def verify_staged_commit() -> tuple[bool, str]:
    """Blocks git commits that stage .py/.jsx changes without updating Core/app_version.py + CHANGELOG.json."""
    ok, msg = verify_version_sync()
    if not ok:
        return False, msg

    proc = subprocess.run(
        ["git", "diff", "--cached", "--name-only"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return False, f"git diff --cached failed: {proc.stderr.strip()}"

    staged = [line.strip().replace("\\", "/") for line in proc.stdout.splitlines() if line.strip()]
    code_changed = [f for f in staged if f.endswith((".py", ".jsx"))]
    if not code_changed:
        return True, "No staged .py/.jsx code changes; version bump not required."

    missing = []
    if "Core/app_version.py" not in staged:
        missing.append("Core/app_version.py")
    if "CHANGELOG.json" not in staged:
        missing.append("CHANGELOG.json")
    if missing:
        return False, (
            "Staged .py/.jsx changes detected without version/changelog updates.\n"
            f"Missing staged files: {', '.join(missing)}\n"
            "Run: python tools/check_or_bump_version.py --bump beta --title \"Your change summary\""
        )
    return True, f"Staged commit verified ({len(code_changed)} code files, version + CHANGELOG.json staged)."


def _compute_next_version(current: str, bump_spec: str) -> str:
    spec = bump_spec.strip().lstrip("vV")
    if re.match(r"^\d+\.\d+\.\d+(?:-[a-zA-Z]+\.\d+)?$", spec):
        return spec

    m = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:-([a-zA-Z]+)\.(\d+))?$", current)
    if not m:
        raise ValueError(f"Cannot auto-increment non-standard version '{current}'")
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    stage, pre_num = m.group(4), int(m.group(5) or 0)

    if spec == "beta":
        if stage:
            return f"{major}.{minor}.{patch}-{stage}.{pre_num + 1}"
        return f"{major}.{minor}.{patch + 1}-beta.1"
    if spec == "patch":
        return f"{major}.{minor}.{patch + 1}"
    if spec == "minor":
        return f"{major}.{minor + 1}.0"
    if spec == "major":
        return f"{major + 1}.0.0"
    raise ValueError(f"Unsupported --bump value: {bump_spec}")


def bump_version(bump_spec: str, title: str, summary: str = "", date_str: str = "") -> str:
    manifest = _read_changelog()
    releases = manifest.setdefault("releases", [])
    current_ver = str(releases[0].get("version") if releases else _read_app_version_py()).strip().lstrip("vV")
    next_ver = _compute_next_version(current_ver, bump_spec)
    rel_date = date_str.strip() or _dt.date.today().isoformat()
    rel_title = title.strip() or f"Release v{next_ver}"
    rel_summary = summary.strip() or rel_title

    new_entry = {
        "version": next_ver,
        "date": rel_date,
        "title": rel_title,
        "summary": rel_summary,
        "sections": {
            "Features & Improvements": [rel_title],
        },
    }
    releases.insert(0, new_entry)
    CHANGELOG_JSON_PATH.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    py_text = APP_VERSION_PATH.read_text(encoding="utf-8")
    py_text = re.sub(
        r'^(DEFAULT_FALLBACK_VERSION\s*=\s*["\'])([^"\']+)(["\'])',
        rf"\g<1>{next_ver}\g<3>",
        py_text,
        count=1,
        flags=re.MULTILINE,
    )
    py_text = re.sub(
        r'^(DEFAULT_FALLBACK_DATE\s*=\s*["\'])([^"\']+)(["\'])',
        rf"\g<1>{rel_date}\g<3>",
        py_text,
        count=1,
        flags=re.MULTILINE,
    )
    py_text = re.sub(
        r'^(DEFAULT_FALLBACK_TITLE\s*=\s*\(\s*\n\s*["\'])([^"\']+)(["\']\s*\n\))',
        lambda m: f'{m.group(1)}{rel_title.replace(chr(34), chr(39))}{m.group(3)}',
        py_text,
        count=1,
        flags=re.MULTILINE,
    )
    APP_VERSION_PATH.write_text(py_text, encoding="utf-8")

    jsx_text = APP_JSX_PATH.read_text(encoding="utf-8")
    jsx_text = re.sub(
        r'^(const\s+APP_VERSION\s*=\s*["\'])([^"\']+)(["\'])',
        rf"\g<1>{next_ver}\g<3>",
        jsx_text,
        count=1,
        flags=re.MULTILINE,
    )
    APP_JSX_PATH.write_text(jsx_text, encoding="utf-8")
    return next_ver


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check or bump Tabulas Card Hub version & CHANGELOG.json")
    parser.add_argument("--verify-staged", action="store_true", help="Verify staged git files include version+changelog bump")
    parser.add_argument("--bump", type=str, default="", help="Bump version: beta | patch | minor | major | <exact>")
    parser.add_argument("--title", type=str, default="", help="Release title for --bump")
    parser.add_argument("--summary", type=str, default="", help="Release summary for --bump")
    parser.add_argument("--date", type=str, default="", help="Release date YYYY-MM-DD for --bump")
    args = parser.parse_args(argv)

    if args.bump:
        if not args.title.strip():
            print("ERROR: --title is required when using --bump", file=sys.stderr)
            return 2
        new_ver = bump_version(args.bump, args.title, args.summary, args.date)
        print(f"Bumped version to {new_ver} across Core/app_version.py, CHANGELOG.json, and App.jsx.")
        return 0

    if args.verify_staged:
        ok, msg = verify_staged_commit()
    else:
        ok, msg = verify_version_sync()

    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
