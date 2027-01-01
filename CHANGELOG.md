# Changelog — Tabulas Card Hub

All notable user-facing changes, workflow improvements, and bug fixes for Tabulas Card Hub are documented in this file.

## [v0.31.0-beta.5] — 2027-01-01 — Deep-Dive Centering-Only Isolation, Working-Image Safety, Sync Quarter-Turn Rotation, SQLite Atomic Saves & Pre-Warm Deduplication

### Deep-Dive Centering Isolation & Working-Image Safety
- **Centering-Only Save Invariant (`Core/review_api_helpers.py`, `Core/vision_grader.py`, `App.jsx`)**: Removed `corners_warped_or_changed` from triggering image rewrites or `async_regrade_queued`. Centering, corner-drag, and `defect_overrides` edits persist geometry, grades, and `<sku>.json` in-place while leaving `_F.png`, `_B.png`, `_C.jpg`, and `source_images.*_mtime`/`*_size` untouched unless explicit crop/rotation/render transforms are requested. Frontend only busts image cache URLs when `frontCacheBust`/`backCacheBust` are non-zero.
- **Working-Image Coordinate-Space Guard (`Core/image_deskew.py`)**: Defaulted `render_non_destructive_card_transform(..., use_raw_original=False)` and added `should_use_raw_original_for_transform_state()` so working inventory images never silently pull landscape `_Raw_Originals` unless explicitly requested (`Revert to Raw Scan` or verified `source_space == "raw_original"` session).
- **Synchronous Quarter-Turn Rotation (`Core/review_api_helpers.py`, `App.jsx`)**: Applies lossless `rotate_90` quarter-turns synchronously on the working image, rotates normalized boxes/corners consistently, updates `front_mtime` + `front_size` before returning HTTP 200, and switches `handleStudioRotate` to relative `rotate_90` deltas.

### Concurrency, SQLite Persistence & Diagnostics Cache
- **Per-SKU Monotonic Generation Counter (`Core/review_api_helpers.py`, `Core/vision_grader.py`)**: Added `_DEEP_DIVE_SKU_GEN` under `_DEEP_DIVE_TASKS_GUARD`, incremented on every save/revert so superseded async workers bail out before mutating `<sku>.json` or DB state.
- **Direct Atomic `inventory.sqlite3` Upserts & `mtime` Sync (`Core/review_api_helpers.py`, `Core/vision_grader.py`)**: Replaced legacy `_write_inventory_csv_fast()` / `save_inventory_df()` full-CSV rewrites in Deep-Dive paths with direct `upsert_inventory_rows()` + `schedule_inventory_csv_mirror_flush()` + in-place cache patching, and synced `front_mtime`/`back_mtime` after legitimate image writes.

### Fast Crop Lookup, Disconnect Guard & Pre-Warm Deduplication
- **Single-SKU `GET /api/grading/crop` & `WinError 10053` Guard (`Core/vision_grader.py`, `launch_tabulas_hub.py`)**: `resolve_card_row_and_images()` now uses `get_inventory_row_by_sku()` (`include_df=False` default) instead of `load_inventory_df()`, and `GET /api/grading/crop` suppresses benign `ConnectionAbortedError(10053)` disconnects before HTTP 500 handling.
- **Unified Startup Pre-Warm Inventory Cache (`launch_tabulas_hub.py`)**: Unified `_INV_MEM_CACHE` and `_INV_DF_MEM_CACHE` under `_INV_LOAD_LOCK` via `_load_unified_inventory_cache()`, switched `/api/sales/strategy-recommendations` and `/api/sales/grading-recommendations` to the shared cache, and inserted 50 ms GIL yields between pre-warm phases.

### Tests & Verification
- **v0.31.0-beta.5 Verification Suite (`tests/test_v031_beta5_deep_dive_centering_and_prewarm.py`)**: Isolated offline tests for centering-only isolation, `_Raw_Originals` safety, synchronous `rotate_90=270`, `_DEEP_DIVE_SKU_GEN` stale-worker cancellation, fast `/api/grading/crop` + `10053` guard, and pre-warm/sales cache deduplication.

## [v0.31.0-beta.4] — 2026-12-31 — SKU Label Engine 74% Vertical Safe-Zone Compaction, Split Borders, Charcoal #/SN Pills & Offline POS QR v4

### Label Engine & Visual Layout
- **74% Vertical Safe-Zone Compaction (`Core/label_engine.py`)**: Compacted the outer rounded border frame to 74% of cell height (~26.64 pt centered in 36 pt R037L cells), leaving ~4.68 pt (~1.65 mm) blank white anti-skew safe zones at both top and bottom with no per-column rotational skew offsets. Tightened left-column vector QR v4 (20.13 pt) with `SKU • LEAGUE` (4.6 pt bold) tucked 0.80 pt underneath, and tuned 4-line and 5-line typography strictly inside the frame.
- **Shared 6-Stage Progressive Abbreviation Engine & Line 1 Card-Number Lock (`Core/label_engine.py`)**: Added `abbreviate_card_text_progressive()` shared across label and QR fitting (on-demand only on overflow). Preserves `Rookie` through Stages 0–4 (`Auto`/`B&W` at Stage 3; `RC` only at Stage 5), preserves flagship `Topps` and `Topps Update`, and reserves exact card-number width so `#N43-10`, `#N34-15`, and `#90CB-11` never clip.
- **4-Tier Classification & Split Half-Dotted / Half-Solid Borders (`Core/label_engine.py`)**: Added `classify_card_label_tier()` handling color/metal insert names (`Topps Black Gold`, `Chrome All Etch`, `Chrome Highlight Reels`, `Chrome Rivals Away`, `1990 Topps Baseball 35th Anniversary`) as Pure Inserts (dotted `#0F766E` / `#5C3A21`) and insert parallels (`1989 Topps Baseball 35th Anniversary Blue #/150`, `Mini - Black Border`, `Mini - A&G Back`) with split Bezier L-path borders (Top+Left dashed Teal, Bottom+Right solid parallel color).
- **Connected Single 2-Line Pill & Charcoal Dynamic `#/SN` Pills (`Core/label_engine.py`)**: Wraps overflowing subset labels across 2 tight lines inside ONE continuous rounded rectangle (no disconnected double pills). Renders `1/1` gold-on-black (`#FBBF24` on `#09090B`) and all other `#/SN` pills on `#1E293B` charcoal with WCAG >= 4.5:1 named-color tints or scarcity-tier colors (dark parallels fall through to scarcity tiers).

### Offline POS QR v4 & Hub Scan Parsing
- **Uniform Fixed Version 4 (`33x33`, <= 114 Chars, No Grade) Vector QR (`Core/label_engine.py`)**: Implemented `build_pos_qr_payload()`, `parse_pos_qr_payload()`, `extract_sku_from_scan()`, and `_draw_vector_qr()` using ISO/IEC 18004 Alphanumeric encoding with tight `+` (`ALLEN+GINTER`), no grade data, and uniform `version=4, fit=False` vector output.
- **Backward-Compatible QR Scan Parsing (`App.jsx`, `launch_tabulas_hub.py`)**: Wired full QR payload extraction seamlessly alongside bare SKUs in Label Hub, Unified Inventory, Inventory Editor, Sales Hub (Sold Cards auto-fill, Marketplace Automation), and backend API routes.

### Tests & Verification
- **v0.31.0-beta.4 Verification Suite (`tests/test_v031_beta4_compact_labels_split_border_and_pos_qr.py`)**: Added isolated offline tests for Line 1 lock, 6-stage abbreviations, 4-tier split borders, connected 2-line pills, 74% safe zones, charcoal `#/SN` pill colors, POS QR v4 payload/matrix/decode, and sample PDF/PNG rendering.

## [v0.31.0-beta.3] — 2026-12-22 — Unified CF Clearance, Idle Resource Governor, Lock/Stall Fixes, Pricing Settings #310 & Live Alerts

### Performance, Locks & Concurrency
- **Eliminated 283s–534s Backend Stalls (`Core/config.py`, `Core/catalog_db.py`, `Core/scraper_engine.py`, `launch_tabulas_hub.py`)**: Memoized `ensure_directories()`, moved checklist CSV parsing outside `_CATALOG_WRITE_LOCK` with background ingest + `get_catalog_set_summary_map()`, added persistent `plan_preview_cache.json` fast-path to `build_scraper_execution_plan()`, switched `GET /api/values-comps/detail` to cached inventory with single-pass `build_values_comps_detail()`, keyed `GET /api/values-comps/list` by WAL-aware signature without caching empty prewarm payloads, and cached `build_canonical_set_name_lookup()`.
- **Eliminated Stranded `/api/scan-staging/state` Pollers (`App.jsx`)**: Guarded monitor staging polling strictly to visible Live Monitor (5s interval) and added `AbortController` + `inFlight` guards on staging pollers plus immediate pending UI feedback on plan preview and job start.

### Unified Cloudflare Clearance & Idle Resource Governor
- **Unified App-Wide Cloudflare Clearance (`Core/cf_clearance_manager.py`, `Core/valuation_engine.py`, `Core/scraper_engine.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Serialized cross-process clearance across `tcdb.com` and `130point.com`, persisted domain-scoped `cf_cookies_<slug>.json`, reused fresh cookies across waiting workers, added `GET /api/cf/status` and `POST /api/cf/skip`, and added a unified CF banner with `Skip <domain> for this session`.
- **True Idle-Only Resource Governor & OS Priority (`Core/idle_governor.py`, `Core/maintenance_scheduler.py`, `cli.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Enforced 15-minute startup AND 15-minute user-inactivity cooldowns, interruptible resumable micro-chunks, `BELOW_NORMAL_PRIORITY_CLASS` (foreground) vs `IDLE_PRIORITY_CLASS` (idle micro-tasks), `POST /api/activity/ping`, `GET /api/idle-governor/status`, `POST /api/idle-governor/run-now`, throttled UI activity pings, and Live Monitor governor status pill with `Run Now`.

### Bug Fixes & UI Polish
- **eBay OAuth Auto-Refresh & Clear User Token Status (`Core/market_engine.py`, `Core/health_checks.py`, `launch_tabulas_hub.py`)**: Added non-blocking startup warm-up, optional User refresh token support, and clear `Browse API ready` / `not linked (optional — only needed for eBay Selling)` diagnostics.
- **Pricing Settings `#310` Crash & Error Boundary Hardening (`PricingSettingsPanel.jsx`, `register_modules.js`, `App.jsx`)**: Extracted `StorefrontPricingPolicyStudioCard` with all hooks hoisted unconditionally above `if (!policy)` and included `settingsCategory` in `TabulasErrorBoundary` `resetKey` / recovery reset.
- **Live Urgent Alerts (Removed `250` Freeze) (`Core/inventory_db.py`, `Core/valuation_store.py`, `Core/market_engine.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Computed live `GRADING_OPPORTUNITY`, `NEEDS_REVALUE`, and `PRICING_ANOMALY` alerts from current inventory with no 250 cap and displayed breakdown subtext on Home Dashboard.
- **Values & Comps First-Load Fix (`App.jsx`)**: Initialized `loadingList` to `true`, added `AbortController` + monotonic sequence refs, and added one-shot hydration/transient failure retries.
- **Checklist & Image Worker Fixes (`Core/scraper_engine.py`, `cli.py`)**: Fixed `dirty_sets_cb` -> `dirty_sets`, downgraded missing Reference Library Prototype Hook logs to `INFO`, and removed inline post-download DINOv2/prototype rebuilds (enqueuing only newly downloaded sets to Idle Governor).
- **Notification Bell Unread Dot Filtering (`Core/config.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Restricted unread bell badge strictly to `error`, `warning`, `high`, `urgent`, or `high_importance` notifications.

## [v0.31.0-beta.2] — 2026-12-18 — Normalized 3-Database Relational SQLite Architecture, Progressive WebP Reference Thumbnails, Audit Queue & Unmatched Parallel Fix, Authoritative Valuation Pricing, and Multi-Hop Nav Fix

### Database & Concurrency
- **Normalized 3-DB Relational SQLite Split (`Core/catalog_db.py`, `Core/inventory_db.py`, `Core/sqlite_store.py`, `Core/config.py`)**: Split `tabulas_core.sqlite3` into independent WAL-mode `Data/catalog.sqlite3` (`sets`, `set_subsets`, `catalog_cards`, `catalog_assets`, `store_meta`) and `Data/inventory.sqlite3` (`inventory_cards`, `inventory_grading`, `inventory_files`, `inventory_pricing`, `store_meta`) alongside `valuation_cache.sqlite3`, with `Core/sqlite_store.py` preserved as a thin compatibility facade.
- **Authoritative SQLite Valuation Pricing (`Core/inventory_db.py`, `Core/database.py`, `cli.py`, `launch_tabulas_hub.py`)**: Made `inventory.sqlite3` authoritative for `load_inventory_df()` and `execute_valuation_pricing_workflow()`, updating pricing via scoped `upsert_inventory_pricing_rows()` so refreshing comps never clobbers recent edits from a stale pre-flush `Inventory.csv`.

### Progressive Reference Thumbnails
- **Cached WebP Thumbnail API & `RefCardImage` (`launch_tabulas_hub.py`, `frontend/src/components/RefCardImage.jsx`, `App.jsx`)**: Added `GET /api/templates/thumb?path=<rel_or_url>&w=240` (and `?thumb=1&w=240` on `/static/templates/<rel>`) caching `quality=72` WebP thumbnails in `Cache/Ref_Thumbs` with ETag/304 and traversal protection, wired into `SideBySideCardComparison` and `QuickPickParallelPillButton`.

### Attribute Audit, Editor & Navigation Fixes
- **Fixed 227 False `Unmatched Parallel` Flags (`Core/catalog_db.py`, `Core/database.py`, `Core/config.py`)**: Removed the 5,000-row cap on full-set catalog checklist queries (`2026 Topps Baseball` has 75,470 rows) and added `series_stripped_subset_key()` fallback plus `Audit_Confirmed_At` skip logic.
- **Audit Queue Walkthrough & Auto-Remove (`launch_tabulas_hub.py`, `AttributeAuditWorkspace.jsx`, `App.jsx`)**: Enabled checkboxes on all rows including `Unmatched Parallel`, added `📝 Review Selected / Filtered`, made `📝 Review` primary, added Individual Editor Audit Queue Mode, added `confirm_audit` and `POST /api/inventory/audit-attributes/dismiss-skus`, and immediately removes confirmed SKUs from `last_attribute_audit.json` and React state.
- **Multi-Hop Nav Fix, Default Card # Filter, Fast Comp Audit Prefill & Shutdown Toast (`useNavHistory.js`, `CardIdentityEditor.jsx`, `App.jsx`)**: Fixed React 18 batching in `navigateBack()` via `historyStackRef`, defaulted Individual Editor checklist search to the active `Card Number` with a `✕ Clear # filter` toggle, prefetched `/api/batches/parallel-options` on `CompAuditDrawer` open, and made `'🔌 Clean Shutdown Initiated'` a 2.5s transient toast (`toastOnly: true`, `durationMs: 2500`).

## [v0.31.0-beta.1] — 2026-12-18 — SQLite WAL Live Runtime Store, Pre-Compiled esbuild Frontend, Instant Parallel Attribute Sync, Inline Deep-Dive & Comp Audit Editing, App-Wide Nav History, Non-Reverting Attribute Auditor, and Shutdown Log Sync

### Architecture & Performance
- **SQLite WAL Live Runtime Store (`Core/sqlite_store.py`, `Core/database.py`, `launch_tabulas_hub.py`)**: Added `Data/tabulas_core.sqlite3` with indexed `inventory_skus` and `checklist_rows` tables, WAL pragmas, `?mode=ro` readers, and Prod/Sandbox write firewalls. Single-SKU `PATCH /api/inventory/<sku>` and `POST /api/inventory/patch-batch` update SQLite + mem caches in-place with zero synchronous full-CSV rewrite, coalescing 5s debounced `Inventory.csv` mirror flushes (preserving the 50% catastrophic shrink guard) and async scoped `_Cards` file renames.
- **Pre-Compiled Modular `esbuild` Frontend (`frontend/`, `tools/build_frontend.py`, `launch_tabulas_hub.py`, `tools/check_or_bump_version.py`)**: Added standalone native `esbuild` build compiling modular components (`CardIdentityEditor.jsx`, `AttributeAuditWorkspace.jsx`, `RedundantSubsetsWorkspace.jsx`, `useNavHistory.js`) and `App.jsx` into `frontend/dist/app.bundle.js` (+ `.map`) in ~141ms. Served directly on `GET /` without runtime `babel.min.js` transpilation (retaining safe fallback) and added bundle freshness enforcement in `tools/check_or_bump_version.py`.

### Editor, Deep-Dive & Audit Workflows
- **Instant Attribute Auto-Sync & Enriched `parallel-options` (`Core/review_api_helpers.py`, `CardIdentityEditor.jsx`, `App.jsx`)**: Backed lookup/parallel endpoints by SQLite WAL and enriched every option with `print_run`, `attributes` / `attributes_text`, `is_auto`, `auto_type`, `is_relic`, `relic_type`, and `is_rookie` for immediate live attribute sync on parallel/insert selection or Quick Base click.
- **Inline Deep-Dive & Comp Audit Drawer Editing (`App.jsx`, `CardIdentityEditor.jsx`)**: Embedded `CardIdentityEditor` inside `GradingDeepDiveStudio` and inside `CompAuditDrawer` (opened by clicking any Card Number in Values & Comps) with `Save` and `Save & Refresh Comps`.
- **App-Wide `useNavHistory` Back Stack (`useNavHistory.js`, `App.jsx`)**: Replaced hardcoded Back buttons with a 50-entry stack preserving `{page, params, filterState, scrollTop}` and dynamic labels across multi-hop navigation.
- **Non-Reverting Attribute Auditor (`Core/database.py`, `AttributeAuditWorkspace.jsx`)**: NEVER proposes reverting an assigned non-empty parallel/subset to `Base`; emits informational `unmatched_parallel` rows excluded from bulk apply and adds an `Unmatched Parallel` filter chip.

### Settings, Log Sync & Clean Shutdown
- **Settings → Updates & Backup Log Sync & Detached Shutdown Sync (`Core/settings_backup.py`, `Core/maintenance_scheduler.py`, `Core/memory_manager.py`, `Core/undo_memory_routes.py`, `cli.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Moved `☁️ Sync Logs Now` to Settings → Updates & Backup (`POST /api/backup/sync-logs`), always regenerating `YYYYMMDD_tabulas_digest.txt` from live `master.log` before staging/`rclone`. Added `POST /api/shutdown` alias, synchronous SQLite CSV mirror flush on exit, and detached windowless `cli.py --bg-shutdown-log-sync` helper (auto-disabled in pytest/sandbox).

## [v0.30.0-beta.13] — 2026-12-18 — Single-SKU PATCH & Scoped Lock-Free File Sync, Variation-Suffix Matching & Zero Silent Subset Overwrites, Cached/Paginated Values & Comps, and Memoized UI Polling

### Performance & Concurrency
- **Single-SKU `PATCH /api/inventory/<sku>` & `POST /api/inventory/patch-batch` (`launch_tabulas_hub.py`, `App.jsx`)**: Added targeted patch endpoints updating only the modified SKU(s), refreshing in-memory caches immediately, and returning compact `~2 KB` payloads instead of `36.15 MB` full-inventory round-trips.
- **Scoped Lock-Free File Sync (`Core/database.py`, `launch_tabulas_hub.py`)**: Always passes `scoped_skus` into `sync_inventory_copy_numbers_and_files(...)` and executes `rename_scoped_inventory_card_files()` strictly outside `Inventory.csv.lock` with zero full-collection `rglob("*")` scans.
- **Cached & Paginated `GET /api/values-comps/list` & Non-Blocking Reads (`Core/valuation_store.py`, `Core/health_checks.py`, `Core/maintenance_scheduler.py`, `cli.py`, `launch_tabulas_hub.py`)**: Skipped `10.72 MB` `valuation_history.json` reads on list summary builds, added mtime+generation memoization and optional `page`/`page_size` pagination, switched read-only SQLite connects to WAL `mode=ro` with 2s `busy_timeout`, added single-flight locks for cold RAM checklist indexes + warm CSV fast-path, added stale-while-revalidate on `/api/health/full`, lock-free mtime caching on `load_maintenance_schedule()`, cached lanes snapshot checks, and bounded `slot_dispatch.lock` timeout (5s).

### Bug Fixes & Checklist Accuracy
- **Variation-Suffix Card-Number Matching (`Core/database.py`, `Core/review_api_helpers.py`)**: Added shared `base_card_number_key()` / `expand_card_number_variants()` so plain numbers (`90AS-8`) match variation siblings (`90AS-8a`/`90AS-8b`) with exact matches prioritized across checklist attribute resolution, parallel options, quick base, guided subset options, and card parallels map.
- **Zero Silent Subset Overwrites & Quick Base Insert Wiring (`Core/database.py`, `App.jsx`)**: Prevented `sync_card_attributes_with_checklist()` from overwriting missing/custom/base subsets with unrelated parallels, preserving user choice with a non-blocking `subset_warning`; wired `InventoryGuidedCardItem` to use `quick_base_target`, `quick_base_label` (`Base Insert`), and `subset_options`.

### UI Responsiveness & Polling
- **In-Place State Patching, Memoized Flat Rows & Off-Page Poll Pausing (`App.jsx`)**: Patched single-SKU updates in-place, memoized `UnifiedInventoryFlatRow`, paused `/api/scan-staging/state` polling off `scan_ingestion`, and restricted monitor staging polls to visible Live Monitor views.

## [v0.30.0-beta.12] — 2026-12-17 — Fast O(1) Inventory Save & Async Audit/Cleanup Workspaces, eBay Browse Quota & Tier-1 403 Hardening, Inventory Column Layout Fix, and Valuation Job Queueing

### Performance & Reliability
- **POST /api/inventory Freeze & Diff Storm Fix (`Core/database.py`, `launch_tabulas_hub.py`)**: Added `_normalize_field_for_diff()` treating `None`/`""`/`"False"`/`"0"`/`False` identically for boolean columns and normalizing text/Set/Card Number/Print Run fields, replaced `iterrows()` with dict-based row scanning, stopped false-positive `Needs_Revalue=True` & stack cache invalidation on untouched rows, and collapsed bulk saves >20 SKUs into 1 concise `ui_actions.log` summary line.
- **Fast O(1) Async Attribute Audit & Redundant Subset Cleanup (`Core/database.py`, `Core/maintenance_scheduler.py`, `launch_tabulas_hub.py`)**: Refactored `audit_inventory_attributes_against_checklist()` to build a single O(1) dictionary index per referenced set with pre-run targeting filters, verbose per-set `progress_cb`, cooperative `cancel_event`, singleton HTTP `409` deduplication, `POST /api/maintenance/task/cancel`, and persisted `/latest` preview caches.

### Valuation & Market Engine
- **eBay Browse Active Quota Awareness & Diagnostics (`Core/market_engine.py`, `Core/valuation_engine.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Validated `sort` strictly against eBay's allowed enum, added automatic HTTP `400` negative-quote strip retry with local `pick a card` filtering, surfaced exact HTTP status & reason (`401`/`400`/`429`) in `Sites & Search Terms Used`, added 5-minute cached `GET /api/valuation/ebay-quota` with a 150-call background safety reserve, and stopped relaxation retries immediately on `429`/`401`.
- **Tier-1 403 Hardening & Valuation History Dedup (`Core/valuation_engine.py`, `Core/valuation_store.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Defaulted Tier-1 comp fetches to Direct residential IP first, logged active `curl_cffi` vs `requests` transport, added `cf_clearance` cookie reuse + `POST /api/valuation/clear-130point-cf`, added 3-strike 10-minute per-batch 403 circuit breakers, and deduplicated identical `(raw_price, active_price, source)` history rows written within 60 seconds.
- **130point & eBay Cross-Check Links (`Core/valuation_engine.py`, `App.jsx`)**: Pointed 130point to `https://130point.com/sales/` with click-to-copy `cross_check_query` toast + `Copy Query` button, and upgraded eBay Sold/Active URLs with `_sacat=212`, `rt=nc`, `_sop=13`/`15`, multi-variation/lot exclusions, and Base-card parallel/graded exclusions.

### UI, Workspaces & Queueing
- **Unified Inventory Column Layout & Pill Overlap Fix (`App.jsx`)**: Raised minimum/default widths across Card Stacks and Flat SKUs, enabled `ResizableTh` & `Reset Widths` on both views, bumped `localStorage` width keys, and wrapped `Pricing & Valuation` pills cleanly so badges never collide or clip `Deep-Dive`.
- **Dedicated Full-Page Review Workspaces & Global Portal Guard (`App.jsx`)**: Replaced blocking modals with dedicated `AttributeAuditWorkspace` and `RedundantSubsetsWorkspace` pages featuring pre-run scope, client-side filters, `Keep as Manual Override`, clickable completion toasts, entry badges, Monitor/top-bar `Stop / Cancel` buttons, and `ReactDOM.createPortal` (`z-[9999]`) for `Confirm Deviation from Checklist`.
- **Non-Blocking Audits & Valuation Job Queueing (`cli.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Ensured dry-run audits never block `refresh_market_valuations`, and queued distinct valuation modes into Batting Order & Pipeline with `Cancel / Remove` controls while keeping HTTP `409` for identical mode/scope duplicates.

---

## [v0.30.0-beta.11] — 2026-12-17 — Ironclad Pytest Prod-Write Firewall, Catastrophic Inventory Shrink Guard & Rolling Auto-Backup, and Top-Bar Monitor Pills Dismissal Fix

### Security & Data Protection
- **Ironclad Pytest Prod-Write Firewall (`Core/config.py`, `Core/secret_vault.py`, `Core/master_logger.py`, `launch_tabulas_hub.py`, `tests/conftest.py`, `tests/test_v030_beta9_valuation_audit_and_checklist_attrs.py`)**: Froze `_IMMUTABLE_PROD_ROOTS` at import time and enforced `assert_pytest_prod_write_blocked()` across `atomic_write_bytes()`, `assert_sandbox_write_allowed()`, `save_inventory_df()`, `set_secret()`/`delete_secret()`, `master_logger._append_text_with_retry()`, and `_log_ui_action_to_file()`, raising `RuntimeError("PYTEST PROD WRITE BLOCKED: ...")` on any write to live Prod paths even under `APP_MODE=prod TABULAS_DEV_SANDBOX=0`, backed by an `autouse` global isolation fixture in `tests/conftest.py`.
- **Catastrophic Inventory Shrink Guard & Rolling Auto-Backup (`Core/database.py`, `Core/config.py`)**: Fixed `get_live_inventory_csv_path()` and `get_live_inventory_file()` to honor monkeypatches on either `Core.database.INVENTORY_FILE` or `Core.config.INVENTORY_FILE`; blocked `save_inventory_df()` from overwriting a `>= 50`-row `Inventory.csv` with `< 50%` row count unless `allow_mass_delete=True`; and added rate-limited (30-min) rolling `Data/Backups/Inventory_auto_*.csv` snapshots keeping the last 10 backups.

### Bug Fixes
- **Top-Bar Monitor Pills Stuck After Completion (`Core/maintenance_scheduler.py`, `Core/health_checks.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Separated active tasks (`RUNNING`, `STARTING`, `QUEUED`, `PAUSED`) in `background_tasks` / `inline_tasks` from 30-minute completed history in `recent_background_tasks` for the Live Monitor drawer, filtered `App.jsx` top-bar pills strictly to active statuses, and added `×` manual dismissal on non-running top-bar pills.

---

## [v0.30.0-beta.10] — 2026-12-17 — Redundant Set-Prefix Subset Cleanup, Zero-Cost Idle-Time Maintenance Engine, Post-Download Visual DB & Reference Cache Sync, and Unified Verbose Live Monitor Logging

### Features & Improvements
- **Checklist Builder Redundant Set-Prefix Cleanup (`Core/config.py`, `Core/scraper_engine.py`, `Core/database.py`, `Core/valuation_engine.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Added canonical `strip_redundant_set_prefix(set_name, subset_name)` (protecting retro insert years and never returning empty or bare sport words), wired it into `clean_tcdb_subset_title()` at scrape time, and added `POST /api/checklists/cleanup-redundant-subsets` + the Checklist Builder `🧹 Clean Redundant Subsets` Preview Diff Modal with collision guards and atomic cascade to `Set_Checklists/`, `Master_Checklist.csv`, `Inventory.csv` (`Needs_Revalue=True`), uncommitted batches, and `Reference_Library/`.
- **Zero-Cost Idle-Time Maintenance Engine (`Core/maintenance_scheduler.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Added interactive activity tracking (ignoring polling routes), `is_app_idle()`, and 6 sequential, zero-AI, zero-Cloudflare idle tasks (`idle_visual_index_sync`, `idle_valuation_refresh`, `idle_tcdb_image_recon` building `tcdb_recon_queue.json`, `idle_release_calendar_and_comc`, `idle_attribute_and_subset_audit`, `idle_log_sync`) with auto-yield on user return, `GET /api/maintenance/idle-status`, `POST /api/maintenance/idle-config`, `POST /api/maintenance/idle-run-now`, and a Settings Idle-Time Maintenance panel with 1-click **Launch Queued TCDB Download**.
- **Automatic Visual DB & Reference Image Cache Sync (`Core/review_api_helpers.py`, `Core/neural_vision.py`, `Core/scraper_engine.py`, `Core/commit_pipeline.py`, `cli.py`, `launch_tabulas_hub.py`)**: Added `reference_cache_generation.json` cross-process invalidation, `POST /api/internal/invalidate-reference-cache`, `run_incremental_visual_db_sync()` (set-scoped incremental DINOv2 + prototype rebuild even after partial/Cloudflare-paused downloads), and Card-Number fallback mismatch hints.
- **Unified Verbose Live Monitor Logging (`Core/maintenance_scheduler.py`, `cli.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Added `begin_monitored_operation()` streaming verbose progress to the Live Monitor, daily worker logs, and `master.log` for Revalue, Attribute Audit, Subset Cleanup, Instant Log Sync, Visual Sync, and `[IDLE]` tasks, with 30-minute recent task retention and `[IDLE]` highlighting.

---

## [v0.30.0-beta.9] — 2026-12-17 — Force Revalue All & Direct Comp Editing, Tier-1 `curl_cffi` 403 & Tier-2 Veto Fixes, Full Valuation Provenance, Card-Number-First Checklist Attributes & Instant Log Sync

### Features & Improvements
- **Force Revalue All & Direct Values & Comps Editing (`cli.py`, `Core/valuation_engine.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Added `mode: "revalue_all"` (`force_refresh=True`, `unvalued_only=False`, `include_all_inventory=True`, `bypass_ttl_cache=True`) prioritizing `Needs_Revalue=True` stacks first with verbose Live Monitor progress, plus `POST /api/values-comps/direct-edit` and inline Values & Comps editing for `Market_Value`, `Rec_Sale_Price`, `Manual_Price_Override`, Tiers A/B/C, and verified manual comps with immediate Grading EV recalculation.
- **Full Valuation Provenance, Timestamps & Cross-Check Links (`Core/valuation_engine.py`, `Core/valuation_store.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Persisted `priced_at_utc`, `search_provenance` (`sites_queried` with exact queries, HTTP/hit status, raw/accepted/vetoed counts), and deterministic `cross_check_links` (`130point`, `eBay Sold`, `eBay Active`, `COMC`, `Card Ladder`, `SportsCardsPro`); added local Date & Time + UTC tooltips across all values, sources, and history entries; and enabled one-click `Include Override` (`from_vetoed=true`) on vetoed listings.
- **Card-Number-First Checklist Attributes, Deviation Trap, Field-Diff Logging & Bulk Audit (`Core/config.py`, `Core/database.py`, `Core/review_api_helpers.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Added `resolve_checklist_attributes()`, `sync_card_attributes_with_checklist()`, `audit_inventory_attributes_against_checklist()`, `POST /api/checklist/resolve-attributes`, and `POST /api/inventory/audit-attributes`; auto-synced attributes on Set/Card Number/Subset changes; added the Confirm Deviation from Checklist modal (`Manual_Attr_Override`); logged exact field diffs to `ui_actions.log`; and flagged `Needs_Revalue=True` with stack cache invalidation on identity/attribute edits.
- **Instant Dev Tools Log Sync & Contextual Tooltips (`Core/settings_backup.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Added `sync_daily_logs_to_gdrive()` and `POST /api/devtools/sync-logs-now` (409 lock guard, `%TEMP%` incremental snapshot staging, Prod vs Sandbox `gdrive:` targets) with a top-header `Sync Logs Now` button in Dev Tools, plus plain-English contextual tooltips on all TTL, status, and valuation badges.

### Bug Fixes
- **Tier-1 403 Bot-Blocking, Tier-2 25/25 Over-Vetoing & Subset Prefix Duplication (`Core/valuation_engine.py`, `Core/market_engine.py`)**: Routed live Tier-1 130point & eBay Sold requests through `curl_cffi` Chrome TLS impersonation with cookie warmup and proxy/direct fallback on 403; added `deduplicate_subset_prefix()` and `_strip_trailing_sport()` to eliminate duplicated year/set prefixes; triggered progressive query relaxation whenever `accepted == 0`; and fixed `#RP-10` reprint false vetoes, pure-alpha `#` hashtag vetoes, team-word color vetoes, and `sort="price"` `$0.99 You Pick` saturation.
- **Card ID Auto / Serial / Relic Compatibility Guard & Training Label Capture (`Core/vision_grader.py`, `Core/batch_processor.py`)**: Added `validate_serial_stamp_token()` (rejecting dates like `5/23/2025` and game scores like `7-5`), `enforce_checklist_attribute_compatibility()` (preventing OCR from stamping phantom `/N`, `Is_Auto`, or `Is_Relic` onto non-matching checklist cards while preserving `ocr_signal_conflict`), and opt-in `record_attribute_training_label()` (`Cache/Training_Data/attribute_labels.jsonl`).

---

## [v0.30.0-beta.8] — 2026-12-17 — SQLite WAL Lock Elimination, In-Flight Duplicate-Job Guard & Instant Click-Lock, Deterministic dGPU Pinning & COMC Sync Toast Clarity

### Bug Fixes
- **SQLite WAL Concurrency & Lock Elimination (`Core/valuation_store.py`, `Core/valuation_engine.py`, `Core/comc_rss_engine.py`, `Core/player_thesaurus.py`, `Core/valuation_ai_pipeline.py`, `launch_tabulas_hub.py`)**: Executed `PRAGMA busy_timeout=15000;` first on every connection (`timeout=30.0`), cached initialized DB paths in `_INITIALIZED_VALUATION_DBS` (`_DB_INIT_LOCK` + `(st_dev, st_ino)` tracking) so WAL mode and schema DDL run once per DB path per process, added jittered exponential-backoff `_run_sqlite_write_with_retry()` around all write paths, and switched read-only queries to `PRAGMA query_only=ON;`.
- **In-Flight Duplicate-Job Guard, `STARTING` State & Click-Lock (`cli.py`, `Core/job_checkpoints.py`, `Core/health_checks.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Added `SINGLETON_JOB_TYPES`, `build_job_target_signature()`, and `find_inflight_duplicate_job()` returning HTTP `409` (`already_running: true`) across all background spawn routes; wrote `STARTING` lane state before `subprocess.Popen` with `<5ms` `_fast_lanes_payload_after_dispatch()`; added synchronous `pendingActionKeysRef` click-locks (`⏳ Starting...`) in `App.jsx`; and deduplicated completion toasts per `(job_id, status)`.
- **Stealth Browser & Deterministic dGPU Pinning (`Core/scraper_engine.py`, `Core/compute_backend.py`, `Core/card_geometry.py`, `Core/parallel_inference.py`, `App.jsx`)**: Added `--disable-gpu,--disable-gpu-compositing` and explicit driver teardown to `launch_stealth_browser()`, saved `preferred_gpu_name` to survive DXGI index flips without falling back onto a `<2 GB` iGPU, and added `process_gpu_diagnostics` to `GET /api/compute/status`.

### Features & Improvements
- **COMC Sync Toast Clarity (`Core/comc_rss_engine.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Distinguished 60-minute TTL cooldown skips (`fresh/TTL skipped`) from failures in `sync_all_comc_rss_feeds()` and the UI sync toast.

---

## [v0.30.0-beta.7] — 2026-12-17 — Prod/Sandbox Boot & Shutdown Hardening, Clickable Active Listing Exclusions, v2 Valuations Sources/History Integration & `_Parked_Unknowns` Unparking

### Bug Fixes
- **Prod/Sandbox Boot Guard & Clean Shutdown/Handoff (`Core/config.py`, `Core/undo_memory_routes.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Prevented Prod (`App/`) from inheriting a stale `app_mode.json` `"sandbox"` flag without explicit `--sandbox`/`--dev-sandbox` or `APP_MODE=sandbox`, fixed `persist_app_mode("prod")` `.tmp` write-guard handling in Sandbox mode, hardened the `App.jsx` environment banner condition, and added bounded `srv.shutdown()` + `srv.server_close()`, `pywebview` `closing`/`closed` hooks, and `2.0s` exit watchdogs so Quit, Window Close, and Switch Environment release port `5000` cleanly.
- **`_Parked_Unknowns` Unparking, Readiness & Blocker Tooltips (`Core/review_api_helpers.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Auto-cleared `Unknown_Card`/`Parked_At`/`Parked_Note` across all save paths when valid `Set` + `Card_Number` + `Player` are confirmed, added `POST /api/batches/unpark` + `✅ Unpark / Mark Ready (N)` toolbar button, computed `_Parked_Unknowns` readiness from actual per-SKU blockers (`blockersBySku`), and surfaced blocker tooltips on the Commit pill.

### Features & Improvements
- **Clickable Listing Links & Persistent Include/Exclude Controls (`Core/valuation_store.py`, `Core/pricing_policy.py`, `Core/valuation_engine.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Added `valuation_listing_exclusions` SQLite table, `make_listing_fingerprint()`, `POST /api/valuation/listing-exclusion`, and `recalculate_card_valuation_from_audit()` for instant 0-network local recalculation of Range 1 sold comps and Range 2 active listings (`eBay BIN`, `COMC Floor`, `COMC Ask`), with clickable external links and `Include`/`Exclude` toggles in `CompAuditDrawer` and `ValuesCompsView`.
- **v2 Valuations / Sources & History Integration (`Core/valuation_store.py`, `cli.py`, `launch_tabulas_hub.py`, `App.jsx`)**: Populated `v2_source_rows` (`130point / eBay Sold`, `eBay Browse Active`, `COMC RSS Floor`, `COMC Ask Ladder`, `COMC Cross-Ratio`, `Player Thesaurus`, `Gemini 4 AI Deep-Comp`, `IVal v2`) and deduplicated `valuation_history.json` snapshots in the bottom Valuations / Sources list across `Values & Comps` and `CompAuditDrawer`.

---

## [v0.30.0-beta.6] — 2026-12-17 — Tier-1 Proxy Unwrap, COMC Sandbox Read-Through, #/150 Print-Run Parsing, Progressive Query Relaxation, AI Grounding & CSV Hygiene

### Bug Fixes
- **Tier-1 Comp Proxy Dict Unwrap (`Core/valuation_engine.py`)**: Updated `_select_proxy_dict()` to unwrap `selected_proxy` from the dict returned by `select_best_available_proxy()` (returning `None` for Direct or unselected results), fixing `InvalidURL` on 130point & eBay Sold requests.
- **COMC Sandbox Read-Through (`Core/config.py`, `Core/scraper_engine.py`, `Core/comc_rss_engine.py`)**: Enabled read-only Prod fallback for `tracked_sets.json`, `Set_Checklists/`, and `Master_Checklist.csv` in Sandbox mode while keeping all SQLite writes in `Sandbox_Data/`, and added diagnostic counts (`tracked_sets_scanned`, `active`, `awaiting_checklist`, `awaiting_comc`, `manual_review`, `errors`) to `/api/valuation/comc-feeds/discover`.
- **`#/150` Print Run Parsing & Unnumbered Parallel Classification (`Core/config.py`, `Core/pricing_policy.py`, `Core/valuation_engine.py`, `Core/valuation_ai_pipeline.py`)**: Parsed `#/150`, `/150`, `12/150`, and `1/1` denominators accurately, classified unnumbered `2500` parallels as `parallel_default` instead of `serial_numbered`, added print run to `build_stack_cache_key()`, and prevented AI reconciliation from persisting synthetic `2500` defaults onto `Print_Run`.
- **Progressive Query Relaxation & AI Grounding/Token Hygiene (`Core/valuation_engine.py`, `Core/valuation_ai_pipeline.py`)**: Retries up to 3 progressively relaxed queries when Tier-1/Tier-2 strict queries return `raw=0` (with strict `filter_and_trim_comps()` gating), counts `google_search_call` steps, logs `VALUATION_AI` diagnostics, and trims image/tool context bloat.
- **`Inventory.csv` Column Hygiene & Field Preservation (`Core/database.py`, `cli.py`, `launch_tabulas_hub.py`)**: Consolidated duplicate lowercase v2 columns to Title_Case, stripped `ai_deep_comp`/nested dicts from `Inventory.csv`, enforced UTC `+00:00` `Last_Priced_At`, and preserved `Shipping_Tier`, `Cache_TTL_Tier`, and manual tier overrides across AI Deep-Comp runs.
- **Startup Polling, `_C.jpg` 404 Guard & Grading Fee Transparency (`launch_tabulas_hub.py`, `Core/review_api_helpers.py`, `Core/pricing_policy.py`, `App.jsx`)**: Made `/api/jobs/live` and per-set checklist reads non-blocking during startup pre-warm, prevented broken `_C.jpg` requests after deferred renames when no corner sheet exists, and honored `pricing_policy.json` grading fees by default with transparent fee-source labels in `CompAuditDrawer`.

---

## [v0.30.0-beta.1] — 2026-12-16 — Valuation Engine v2 (Phases 1–4): Multi-Source Comps, SlabSquatch ETL & Watcher, Position-Locked Player Thesaurus, Gemini 4 Hydrogen/Neon Pipeline, REST API, Settings Backup, Classic-Runtime React UI & Edge-Case Benchmark Suite

### Features & Improvements
- **SQLite v2 Schema & Idempotent Migration (`Core/valuation_store.py`, `Core/valuation_engine.py`)**: Added `player_thesaurus_clusters`, `player_benchmark_medians`, `ai_token_budget_ledger`, and `slab_squatch_ingest_log` under WAL mode, plus additive v2 columns on `card_valuation_audit`.
- **5-Factor Calibrated IVal, Dual Ranges, 3-Tier List Prices & Dynamic Portfolio Floor (`Core/pricing_policy.py`)**: Implemented `compute_calibrated_ival()`, separate `completed_sales_range` and `current_listings_range`, `str_pct` & `liquidity_tier`, 3-tier list prices with 0% STR stale-comp bridging, GYR pop-dilution risk, `< 7.0` pre-grade EV guard, tiered eBay `$0.30/$0.40` fees, Goldin/Fanatics/Heritage/PSA APR BP normalization, and `compute_portfolio_balanced_floors()`.
- **Multi-Source Comps, Negative Filters, Hybrid SlabSquatch Watcher & Position-Locked Thesaurus (`Core/pack_odds_engine.py`, `Core/valuation_engine.py`, `Core/player_thesaurus.py`, `Core/maintenance_scheduler.py`)**: Added `build_negative_keywords()`, proxy rotation, `psacard.com` + DPAPI-gated CompSniper/CompsAPI `100/mo` fallbacks, dual-folder SlabSquatch scanning + 48h `pending_<slug>.json` reminders + `.txt` newsletter parsing, and strict 3-tier position-locked cross-player thesaurus.
- **Gemini 4 Hydrogen & Neon GA Interactions API Pipeline (`Core/valuation_ai_pipeline.py`, `Core/ai_comp_analyst.py`, `cli.py`)**: Added `/v1/interactions` client with `>= 4,096`-token static prefix, `thinking_level` (`medium`/`high`/`xhigh`), `max_output_tokens = 65536`, `Core/safe_image_io.py` multimodal attachments, post-fee `$5.00` `< 7.0` escalation gate, budget soft caps, HTTP 402 circuit breaker, and parallel CLI worker registration (`slab_squatch_etl`, `thesaurus_refresh`, `ai_disambiguate_batch`).

### UI & Workflow
- **REST API, Non-Secret Settings Backup & Classic-Runtime React UI (`launch_tabulas_hub.py`, `Core/settings_backup.py`, `App.jsx`)**: Exposed all Valuation v2, Thesaurus, SlabSquatch, AI Budget, and Quota routes; added `player_thesaurus_overrides` & `slabsquatch_automation` backup/restore with strict secret exclusion; and upgraded `App.jsx` with `CardValuationSummaryStrip`, `CompAuditDrawer` (Dual Ranges + 3-Tier Selector + IVal/GYR + Gemini 4 controls), Policy Studio, Vault (`COMPSNIPER_API_KEY`/`COMPSAPI_API_KEY`), and SlabSquatch/Thesaurus DevTools.

### Tests
- **Full v0.30.0-beta.1 Regression & Benchmark Gate**: Verified across `test_v030_phase4_valuation_benchmarks.py` (8 real-world hobby edge-case benchmarks), `test_v030_valuation_math_and_etl.py`, `test_v030_thesaurus_and_ai_pipeline.py`, `test_v030_api_and_backup.py`, and all 7 core valuation/scheduler/backup/endpoint suites.

---

## [v0.29.0-beta.9] — 2026-12-07 — Guided Review Top-5 & Stack Undo, Front Pre-Sweep, Unified Health & Live Monitor, Sandbox Mode, eBay Active Pricing & Two-Column Settings

### Features & Improvements
- **Guided Review Top-5 Matches, Stack Re-Validation, Auto-Bump & 1-Click Undo**: Persists structured top-5 match candidates anchored on TCDB CID/SKU ID, auto-bumps/merges diverging single-card overrides while preserving `Scan_Order`, runs fast DINOv2 + HSV/LAB visual verification on apply-to-stack (`stack_discrepancy`), and adds a bounded atomic per-batch undo stack (`/api/review/guided/*`).
- **Front-Only Pre-Sweep & `___Testing` Batch Trap**: Runs a lightweight front-only DINOv2/perceptual-hash pre-sweep at batch init (cosine >= 0.94 -> `pre_cluster_id`) without altering `scan_order_index`, and hides `___Testing` batch folders unless debug or sandbox mode is active.
- **Unified Startup Health & 1-Click Fix API**: Adds `GET /api/health/full` (20 categorized checks) and `POST /api/health/fix/{check_id}` with master-log auditing, clean TTY pre-flight table, `Logs/startup.log` warning redirection, and automatic startup cleanup of stale `*.tmp` and `pyautogui.lock`.
- **Runtime Sandbox Mode, Flattened ISO Logging & Long-Path OpenCV I/O**: Adds toggleable `APP_MODE=sandbox` isolation into `Sandbox_Data/` with sample seeding and mocked marketplace writes, unifies daily logs to `Logs/YYYY-MM-DD` (reading legacy `Logs/Logs` read-only), and adds `Core/safe_image_io.py` (`\\?\` >240-char path safe).
- **eBay Browse API & Active-vs-Sold Pricing Blend**: Wires eBay client-credentials OAuth2 + `FIXED_PRICE` Browse API supply into `valuation_cache.sqlite3` (24-72h TTL, 5,000/day budget) with trimmed active stats, `Overpriced vs. Live Supply` guardrail, and `Low Supply / Price Maker` scarcity premium.

### UI & Workflow
- **Global Top Bar & Sandbox Ribbon**: Adds Top-Left Health Status Light + Diagnostics Modal with 1-Click Fix, Top-Center Live Monitor Pill with Pause/Resume and expandable Verbose Live Log Drawer, Top-Right Settings Gear icon, and persistent Sandbox Mode banner.
- **Navigation, Two-Column Settings & Debug Prune**: Replaces the Settings nav accordion with a single static `Settings` link, refactors Settings into a two-column layout with a pinned **Check for Updates** button, adds the Sandbox Mode toggle in Developer Tools, and prunes duplicate debug controls.
- **Guided Review 2x2 Potential Matches Modal & Undo**: Adds the 2x2 Potential Matches modal (radio selection + Single Card / Apply to Stack), `stack_discrepancy` Split/Bump buttons, and scoped `Ctrl+Z` Undo.

### Bug Fixes
- **Live Monitor Pause/Resume Stall**: Unified background jobs under `GET /api/jobs/live`, preserved monotonic `completed`/`total` progress and `job_id` across pause/resume while clearing stale paused flags, and enforced atomic writes on state JSONs.

---

## [v0.25.0-beta.8] — 2026-11-23 — Collapsible Updates Page, Spacious Changelog Reader, Click-to-Reboot & Actionable Notifications

### Features & Improvements
- **Full Historical Changelog (`CHANGELOG.md`)**: Backfilled user-facing release notes covering all historical releases from `v0.24.0-beta.45` through `v0.25.0-beta.8`, organized by Features & Improvements, UI & Workflow, and Bug Fixes.
- **GitHub Releases Pull-Through**: Release checks and OTA installations now parse, format, and store structured user-facing release notes in `version_registry.json`, with automatic fallback to `CHANGELOG.md` when release notes are minimal.
- **One-Click Server Restart (`POST /api/system/restart`)**: Added a clean self-restart endpoint that respects active worker pool locks (`slot_1`–`slot_8`) before shutting down and relaunching the local server.

### UI & Workflow
- **Collapsible Updates / About Sections**: Added expand/collapse toggles (with persisted state) for GitHub Releases OTA configuration, Installed Module Registry, and Changelogs & Release Notes.
- **Spacious Changelog Reader**: Added an expandable, readable release notes viewer with section badges, formatted bullet lists, search filtering, and Expand All / Collapse All controls.
- **Click-to-Reboot in Update Notifications**: Added a **Restart App** action button directly in update toasts, notification rows, and post-update banners with live reconnection polling.
- **Actionable Notifications & Copy Button**: Added a **Copy** button with visual confirmation (`Copied`) to every notification row and made notifications clickable to jump directly to the relevant workspace page.

### Bug Fixes
- Prevented cramped scrolling on the Updates / About page when multiple panels are open simultaneously.
- Ensured notification Copy and Clear buttons stop event propagation so clicking them does not trigger row navigation.

---

## [v0.25.0-beta.7] — 2026-11-23 — GitHub Releases OTA Updater, Release Packaging Workflow & SHA-256 Verification

### Features & Improvements
- **GitHub Releases OTA Updater (`updater.py`)**: Added remote release discovery and installation supporting `stable` and `beta` channels, optional GitHub token authentication, and `TABULAS_GITHUB_TOKEN` environment variable fallback.
- **Cryptographic & Path Safety**: Added mandatory `SHA256SUMS.txt` verification, zip-slip path traversal rejection, protected directory guards (`Data/`, `Cache/`, `Logs/`, `Set Library/`, `Archive/`, `.git/`, `.agents/`, `.env`), and automatic pre-update backup zips (retaining the 5 most recent backups).
- **Automated Release Packaging (`.github/workflows/release.yml`)**: Added tag-triggered (`v*`) GitHub Actions workflow to build clean release archives and `SHA256SUMS.txt`.

### UI & Workflow
- **Remote OTA Controls in Updates Page**: Added repository (`owner/repo`), channel selector, masked token storage, release preview, and one-click Download & Install actions.
- **Dependency & Restart Alerts**: Automatically detects changes to `requirements.txt` during OTA updates and notifies the user when a server restart is required.

### Bug Fixes
- Blocked OTA updates from running while any background worker slot (`slot_1`–`slot_8`) is active to prevent partial writes mid-job.

---

## [v0.25.0-beta.6] — 2026-11-23 — Clean Theme Skins, Local Maintenance Scheduler & Changelog-Only Updates

### Features & Improvements
- **Local-First Maintenance Scheduler (`Core/maintenance_scheduler.py`)**: Added atomic, lock-safe scheduling (`Data/maintenance_schedule.json`) for Neural Embedding Cache & Visual Index Rebuild, Master Checklist & Template Rollup, Learned Set Priors Refresh, and Housekeeping & Hygiene.
- **Worker Idle-Guard Deferral**: Scheduled and manual maintenance jobs automatically defer whenever any worker slot (`slot_1`–`slot_8`) or stop-signal is active.
- **Changelog-Only Update Packages (`updater.py`)**: Added `PACKAGE_TYPE: CHANGELOG_ONLY` support so historical release records can be validated and recorded without modifying code files.

### UI & Workflow
- **Clean Theme Skin Names**: Removed leading numeric prefixes from all 9 Chrome-Pulse 3D skin display names while preserving `LEGACY_SKIN_KEY_MAP` compatibility.
- **Manual Maintenance Controls**: Added **Run Now** triggers and schedule configuration controls inside General Settings.

### Bug Fixes
- Backfilled 9 historical `Updates/*.txt` changelog packages so the in-app updater displays complete version history.

---

## [v0.25.0-beta.5] — 2026-11-22 — Concurrency Hardening, Geometry Precision & Learned Set/Mini Priors

### Features & Improvements
- **Learned Set & Mini Priors (`Core/vision_grader.py`)**: Added `learned_set_priors.json` with a 3-tier hierarchy `(set, subset, side)` -> `(set, side)` -> `(card_format, side)` and `rebuild_learned_set_priors()` from `grading_feedback_log.jsonl`.
- **PID-Safe Concurrency & Atomic Writes**: Added PID-safe file locks, atomic `Inventory.csv` and `Master_Checklist.csv` writes, a TCDB queue gate, and tracked browser driver cleanup.
- **Deskew Coordinate Consistency**: Unified deskew coordinate transforms and added a back-emblem `ink_spot` guard to reduce false surface defect flags on card backs.

### UI & Workflow
- **Fine Geometry Controls**: Added `0.1°` rotation step controls in the Grading Deep-Dive inspector for precise border alignment.
- **Fetch Hygiene**: Hardened client-side API fetch error handling and state synchronization across `App.jsx`.

### Bug Fixes
- Fixed coordinate drift between preview overlays and deskewed crop regions during manual geometry adjustments.
- Resolved race conditions when multiple worker slots accessed shared checklist or inventory files concurrently.

---

## [v0.25.0-beta.4] — 2026-11-22 — Track 2C: Deep-Dive Grading UI, Virtual Centering Gauge, CV Calibration & TCDB 403 Breaker

### Features & Improvements
- **Multi-Format Card Detection**: Added center-out edge detection, NMS clustering, drop-shadow edge detection, guarded 3-edge solver, and support for both Standard and Allen & Ginter Mini card formats.
- **Defect Recall & Precision Calibration**: Tuned pinstripe, margin-bleed, bio-text `ink_spot`, Stadium Club back recovery, and foil-tear calibration with PSA/BGS sub-grade ceilings.
- **TCDB 403 Circuit Breaker**: Added automated 403 circuit breaker and backoff protections to TCDB scraping pipelines to prevent IP rate-limit lockouts.

### UI & Workflow
- **Viewport-Locked Grading Deep-Dive**: Built a zero-scrollbar Deep-Dive Grading workspace with `10x` corner loupes, zoom/pan controls, PSA/BGS slab labels, and a Flag Error feedback loop.
- **Legends-Style Virtual Centering Gauge**: Added interactive centering geometry editing, virtual deskew, and **Apply Gauge & Re-Evaluate** workflow.

### Bug Fixes
- Prevented scanner streaks and sleeve glare from blinding edge detection and triggering false surface-crease penalties.

---

## [v0.25.0-beta.3] — 2026-11-21 — Tracks 2A, 2B & 3: DirectML DINOv2 Vision, Through-Sleeve Surface Defects & Market Comps

### Features & Improvements
- **DirectML DINOv2 Neural Vision (`Core/neural_vision.py`)**: Added micro-batched DirectML DINOv2 neural vision embeddings with multi-region spatial patches and color/foil parallel matching.
- **Through-Sleeve Surface Defect Engine (`Core/surface_defect_engine.py`)**: Introduced GPU-accelerated surface defect and sleeve-artifact discrimination.
- **Exact-Card Market Comps & Pricing (`Core/market_engine.py`, `Core/sales_engine.py`)**: Added exact-card trimmed median comps, `Valuation_Source` tracking, and auto-recalculating Sales Strategy pricing.

### UI & Workflow
- **Valuation Source Visibility**: Surfaced `Valuation_Source` and trimmed median comp breakdowns in inventory and sales strategy views.

### Bug Fixes
- Improved parallel matching accuracy on foil and refractor cards where global color histograms previously caused false matches.

---

## [v0.25.0-beta.2] — 2026-11-21 — Track 1: Incremental TCDB Checkpointing, Tier Hints & Instant Plan Preview

### Features & Improvements
- **Incremental TCDB Checkpointing (`Core/scraper_engine.py`)**: Implemented per-set checkpointing, tier hints, smart image sync, and pre-run plan previews.
- **Single-Pass Plan Preview & Cache Invalidation**: Added single-pass multi-mode plan preview and file modification-time (`mtime`) checklist cache invalidation.

### UI & Workflow
- **Instant Set Scraper Tab Switching**: Eliminated redundant reloads when switching tabs in the Set Scraper & Set Library workspace.

### Bug Fixes
- Prevented interrupted TCDB set scrapes from re-downloading already verified checklist rows and reference images.

---

## [v0.25.0-beta.1] — 2026-11-21 — Home Dashboard, Logo Navigation & Configurable Sandbox Port

### Features & Improvements
- **Dashboard Aggregation API (`/api/dashboard/summary`)**: Added backend summary aggregation for inventory, batches, valuations, and worker status.
- **Configurable Port & Dynamic Origin**: Added `--port` CLI support in `launch_tabulas_hub.py` and dynamic `API_ORIGIN` resolution (with `http://localhost:5000` fallback) in `App.jsx` for isolated sandbox testing.

### UI & Workflow
- **Home Dashboard & Logo Navigation**: Added the Home Dashboard overview page and clickable top-left logo navigation back to Home.

### Bug Fixes
- Fixed hardcoded origin assumptions so running the hub on alternate ports routes API and asset requests cleanly.

---

## [v0.24.0-beta.48] — 2026-11-21 — Atomic Persistence, Cross-Process Locking, UI Polish & Audit Fixes

### Features & Improvements
- **Atomic Persistence & Thread Safety**: Added atomic file writes, cross-process file locking, `RLock` protection for neural embedding caches, and worker race-condition hardening.
- **Atomic Checklist Writes**: Ensured Master Checklist and per-set checklist updates write atomically without partial-file corruption.

### UI & Workflow
- **Guided Review Bulk Auto-Clear**: Added bulk auto-clear support in Guided Batch Review alongside improved loading states and error banners.
- **Codebase Cleanup**: Removed dead code and unified error handling across `App.jsx` and `launch_tabulas_hub.py`.

### Bug Fixes
- Fixed a GPU slot leak during compute benchmarks that could leave a worker slot appearing busy.

---

## [v0.24.0-beta.47] — 2026-11-21 — REST API Guards, Comps Cache & Listing Writer Fixes

### Features & Improvements
- **REST API & Static Path Security**: Fixed REST API route handling, added static path traversal guards, exposed daily logs endpoints, and hardened safe `Sale_ID` generation.
- **Inventory & Comps Cache Restoration**: Restored Inventory Replace Scans and Comps Cache workflows.

### UI & Workflow
- **Listing Writer & Client Stability**: Fixed Listing Writer saves and stabilized client-side ID generation.

### Bug Fixes
- Resolved stale closure bugs in background status pollers that could display outdated job progress.

---

## [v0.24.0-beta.46] — 2026-11-21 — Stability Fixes, 3-Drive Scheduler Standardization & GPU Decoupling

### Features & Improvements
- **3-Drive Scheduler Standardization**: Standardized `C:` / `D:` / `F:` paths across background workers, deduplicated parallel worker slots, and enforced cache-only market comps lookups.
- **GPU Compute Decoupling**: Decoupled GPU compute settings from vision grading so CPU fallback and DirectML configuration operate independently.

### Bug Fixes
- Fixed critical crashes and data-safety issues across database, rate learner, scraper engine, vision grader, and CLI worker pipelines.

---

## [v0.24.0-beta.45] — 2026-11-21 — Baseline 3-Drive Tabulas Card Hub Release

### Features & Improvements
- **3-Drive Architecture Baseline**: Established canonical `C:\Tabulas Card Hub` (App & Data), `D:\Tabulas Set Library` (Collection, Scans & Reference Library), and `F:\Tabulas Archive` (Archives & Snapshots) layout with 8-slot parallel worker execution (`slot_1`–`slot_8`).
