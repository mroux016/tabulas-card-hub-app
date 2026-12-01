# Tabulas Card Hub — Versioning & Changelog Rule

1. **Single Source of Truth (`CHANGELOG.json` + `Core/app_version.py`)**
   - `CHANGELOG.json` at the repository root is the canonical source of truth for `APP_VERSION`, `APP_RELEASE_DATE`, `APP_RELEASE_TITLE`, and structured release notes.
   - `Core/app_version.py` reads `CHANGELOG.json` dynamically; `updater.py`, `launch_tabulas_hub.py`, and `App.jsx` must consume `APP_VERSION` / `get_current_version_info()` rather than hardcoding stale version strings.

2. **Mandatory Version Bump Policy**
   - Every user-facing feature, UI/workflow change, or bugfix commit/PR **MUST** bump `APP_VERSION` by adding a new top entry in `CHANGELOG.json` (newest-first, semantic/beta version strictly greater than the previous top entry).
   - Each release entry in `CHANGELOG.json` must include:
     - `version` (without leading `v`, e.g. `"0.25.0-beta.9"`)
     - `date` (`YYYY-MM-DD`)
     - `title` (concise release summary)
     - `summary` (1-2 sentence overview)
     - `sections` categorized into `Features & Improvements`, `UI & Workflow`, and/or `Bug Fixes`

3. **Verification**
   - Run `python -m py_compile Core/app_version.py updater.py` and `pytest tests/test_updater_versioning.py tests/test_github_updater.py tests/test_changelog_and_restart.py -q` (with isolated `%TEMP%` env vars) after any versioning or updater change.
