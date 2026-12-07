# Tabulas Card Hub — `v0.29.0-beta.8` Full-System Bug Hunt Report

- **Branch:** `fix/v0.29.0-beta.8-full-bughunt` (committed strictly inside `C:\Tabulas Card Hub\App_Sandbox`; **NOT** merged into `C:\Tabulas Card Hub\App`)
- **Version:** `0.29.0-beta.8` (`2026-12-07`)
- **Isolation & Safety Guarantee:** All mutations ran strictly inside `C:\Tabulas Card Hub\App_Sandbox` and `%TEMP%` / `pytest` `tmp_path` clones with `TABULAS_TEST_VAULT_DIR` isolated, `TABULAS_LEGACY_ARCHIVE_DIR=NONE`, `0` external API calls, and `0` writes to live `C:\Tabulas Card Hub\App` (`HEAD = d40053825a47a127c69ff8d1bb0a481a6c9d6f64`, `git status --porcelain` clean), `Inventory.csv`, `Expenses.csv`, `Sold_Cards.csv`, `Prototypes`, `Catalog`, `_My_Collection`, `Batches`, `Incoming_Scans`, `D:\Tabulas Archive`, or `F:\Tabulas Archive` (note: live port `5000` desktop app was running concurrently during the session and updated its own active `Master_Checklist.csv` / `-wal`/`-shm` / `Reference_Library` timestamps independently).

---

## Executive Summary

| Domain | Worker | Scope Audited | Bugs Fixed | New Regression Suite |
| :--- | :--- | :--- | :--- | :--- |
| **1. Vision, OCR, Prototypes & 1.03M Catalog** | `vision-ocr-and-id-hunter` | `46,559` `Proto_Card` / `4,261` `Proto_Finish` vectors, `1,033,719`-row `Master_Checklist.csv`, `188,189` `Reference_Library` files, `74` real `_F`/`_B` scan pairs across `23` sets | **9** (`3 Critical`, `5 High`, `1 Medium`) | `tests/test_bughunt_vision_realdata.py` (`60` tests) |
| **2. Pipeline, SQLite Queue & Two-Phase Commit** | `pipeline-queue-hunter` + Coordinator | Live `global_scan_queue.sqlite3` (`mode=ro&immutable=1`), `10,397`-row `Inventory.csv` clone, `_Parked_Unknowns`, `_Quarantine_Multifeeds`, 8-thread concurrency, two-phase commit rollback, `slot_polish_1..2` | **8** (`2 Critical`, `4 High`, `2 Medium`) | `tests/test_bughunt_pipeline_realdata.py` (`11` tests) |
| **3. REST Endpoints, Strict JSON, Auth & Feature Modules** | `endpoints-val-hunter` + Coordinator | **242 / 242 (`100%`)** HTTP route patterns (`93 GET`, `139 POST` + `46` sub-actions, `3 PUT`, `7 DELETE`), Label Studio, Sales/Lots, Bookkeeping, Graded Slabs, Valuation/AI Comps, Vault, DevTools | **9** (`3 Critical`, `5 High`, `1 Medium`) | `tests/test_bughunt_all_endpoints.py` (`5` suites / 100% route sweep) |
| **4. Frontend React/Babel UI & 100% API Contracts** | `frontend-e2e-ui-hunter` | `43,770` lines (`App.jsx`), **308** API/static URL literals, **269** fetch/poller/beacon calls, `8/8` DevTools actions, `22/22` `jobType`s, `20+` views & `4` drawers/modals | **9** (`2 Critical`, `4 High`, `3 Medium`) | `tests/test_bughunt_frontend_contracts.py` (`7` tests) |
| **Total** | **4 Workers + Coordinator** | **Full System** | **35 Bugs Fixed** (`10 Critical`, `18 High`, `7 Medium`) | **83 New Bug-Hunt Tests** |

---

## Section 1 — Vision, OCR, Prototypes, Centering & Copy Stacking (`vision-ocr-and-id-hunter`)

### Real-Data Audit Metrics
- **Live Prototypes (`prototypes_gen_0003.npz` + `_meta.json`):** `57` sets, `46,559` `Proto_Card` rows, `4,261` `Proto_Finish` rows, `1,083` borderless families, `76` team-conditioned finishes (`0` `NaN`/`Inf` in active cache; identified `371` orphaned `Proto_Card`s from 48-char `[Set]` truncation & false `Design_Family_Root` splits).
- **Live Catalog (`catalog_gen_0005.sqlite3`) & `Master_Checklist.csv` (`1,033,719` rows):** `371,638` roots, `1,032,690` parallels, `86` CMP mappings, `770,979` player tokens; collapsed `338` phantom Base-parallel family splits (`5,129 -> 4,791` `design_family_roots`); identified `2,365+` non-NFKD Unicode rows (`’`, `ø`, `–`, `ł`, Cyrillic `е`, `Đ`).
- **Real Scans (`74` `_F`/`_B` pairs across `23` sets + `334` sampled `Reference_Library` headers):** `43 -> 0` adversarial shape/dtype/NaN failures, `0` `RuntimeWarning`s, `48/48` upright 4-angle orientation passes.

### Severity-Ranked Fixes
1. **[CRITICAL] `stitch_vertical_card_number_boxes` Dead on 100% of Real RapidOCR Calls (`Core/vision_grader.py:272-289`, `6206-6246`)**: `_run_rapidocr_detailed` discarded `"box"` while `stitch_vertical_card_number_boxes` required `it.get("box")`, returning `[]` on every 2-line card (`#90CB-11`, `#T91-39`, `#90AS-29`). Added `"box": [x0, y0, x1, y1]` emission and `(cx, cy, bw, bh)` geometry fallback.
2. **[CRITICAL] Stage-1 Triage Card-# Hijacked by Bio `DRFTD: ... #1-JUNE`, Slash-Date False `/NN` Serials & Bio Token Cutoff (`Core/catalog_mmap.py:165-182`, `1610-1725`)**: Reordered extraction (`stitched_box_cnums -> top_center_lines -> 2-line stitcher -> header lines -> draft-scrubbed text`), scrubbed 3-part slash dates (`4/26/92`) before serial regex, and filtered bio boilerplate across an 18-token window.
3. **[CRITICAL] `338` Phantom `Design_Family_Root` Splits Across Base Parallels & `170x` Memoized Rebuild (`Core/catalog_mmap.py:50`, `410-725`, `1975-2040`)**: Added `_is_pure_base_parallel_phrase` (preserving `Golden Mirror`, `True Photo`, `Base Image Variation`, `Dugout Peeks`, `Companion Cards`, `Flagship Collection (...)`, and `known_insert_roots`), bumped `CATALOG_SCHEMA_VERSION`, and memoized `(set, subset, parallel)` during catalog build.
4. **[HIGH] 48-Char Truncated `[Set]` Orphaning Prototypes & `TCDB<CID>` Lookup Skipped When `pars` Empty (`Core/prototype_composites.py:1496-1680`, `1890-1975`; `Core/vision_grader.py:14584-14596`)**: Promoted 48-char truncated `[Set]` brackets to untruncated parent set folder names, added `.webp` discovery/fingerprinting, and prioritized `catalog_reader.get_card_by_cid(it_cid)`.
5. **[HIGH] 5-Digit CMP Gluing Trailing Copyright Year (`Core/vision_grader.py:5170-5180`; `Core/catalog_mmap.py:216-231`)**: Prioritized `extract_cmp_code_5_to_9` before 6..9-digit blob fallback and stripped trailing copyright years (`© 2025`) before `THE/TOPPS/BOWMAN/PANINI/MLB`.
6. **[HIGH] Non-NFKD Unicode Stroke/Ligature/Cyrillic Letters Deleted During Normalization (`Core/catalog_mmap.py:56-125`, `730-742`, `805-850`; `Core/parallel_inference.py:92-135`)**: Added cycle-free `_fold_unicode_ascii` / `_PAR_UNICODE_FOLD_TABLE` (`ø->o`, `ł->l`, `đ/ð->d`, `ß->ss`, `æ->ae`, `œ->oe`, Cyrillic `е/а/о`, `’->'`, `–/—->-`).
7. **[HIGH] `43` OpenCV Channel/Depth/Mode/NaN Crashes & Vector `NaN`/`Inf` Guards (`Core/prototype_composites.py:88-135`, `1126-1131`; `Core/centering_calibration.py:218-224`, `578-608`; `Core/parallel_inference.py:271-325`; `Core/copy_stacker.py:374-410`, `598-625`; `Core/multifeed_detector.py:262-515`; `Core/catalog_mmap.py:282-308`; `Core/vision_grader.py:7750-7780`, `16420-16426`, `17377-17381`)**: Hardened all coercers for `(H,W,1/2/4)`, PIL `L/LA/P/RGBA/CMYK/I;16`, `uint16` (`>>8`), `float32` `[0..1]`, and `NaN`/`Inf` (`np.nan_to_num` + fp16/L2/cosine/ZNCC guards).
8. **[HIGH] Multifeed False Positives on `Framed_Mini_Relics`, `TL_*` & `PS_*` + Quarantine Manifest Sidecar (`Core/multifeed_detector.py:665-705`, `1245-1262`, `1485-1560`, `1655`)**: Gated `_compute_aspect_ratio`'s `med_w` divisor on stair-step notch detection, inferred holder hints from filenames, added Sobel inner-card boundary verification so solid opaque multifeeds stay quarantined while real `PS_*`/`TL_*` pass, and placed `.<batch>_quarantine_manifest.json` one level above `<q_dir>`.
9. **[MEDIUM] Read-Only SQLite URI Fallback & Stale Global `_MEM_TEMPLATE_CACHE` (`Core/catalog_mmap.py:1012-1042`; `Core/vision_grader.py:8350-8356`, `14460-14525`, `14780-14796`)**: Removed RW fallback in `_open_readonly_mmap_sqlite` so read-only opens never create `-wal`/`-shm` sidecars, and keyed `_MEM_TEMPLATE_CACHE` by `(templates_dir, reviewed_dir)`.

---

## Section 2 — Pipeline, SQLite Queue, Concurrency & Two-Phase Commit (`pipeline-queue-hunter` + Coordinator)

### Severity-Ranked Fixes
1. **[CRITICAL] Silent `PermissionError` Swallow Dropping Concurrent Stage-2 Manifest Patches (`Core/batch_processor.py:4656-4703`)**: `patch_stage2_manifest_for_sku()` caught `Exception: pass` on transient Windows `WinError 32` `PermissionError` during `man_path.read_text()` and still returned `{"ok": True}`, silently losing `Est_PSA`/`Centering` patches under 8-thread concurrent review saves. Added 8-attempt bounded backoff retry on `PermissionError` inside `.manifest_flush.lock` and accurate `patched_csv` error signaling.
2. **[CRITICAL] Two-Phase Commit Mid-Fault Image Move Rollback & Preview-Only `_Parked_Unknowns` Materialization (`Core/commit_pipeline.py`, `Core/database.py`)**: Hardened `_My_Collection` image move rollback on mid-commit fault so Inventory.csv remains untouched and moved images restore cleanly; guaranteed preview-only `_Parked_Unknowns` partial commits materialize real `_F`/`_B` images and purge parked holdout SKUs from `scan_card_items`.
3. **[HIGH] Concurrent Manifest Writers, Atomic Read-Only Target Overwrites & Zero Torn Reads (`Core/review_api_helpers.py`, `Core/config.py`)**: Hardened `atomic_write_text` / `atomic_write_bytes` for Windows `WinError 5` / `WinError 32` read-only target attributes and retry backoff, verified `<15ms` median `fast_deep_dive_save` latency and `0` lost edits / `0` torn reads under 8 concurrent writers + 3 concurrent readers.
4. **[HIGH] Global SKU High-Water Mark Monotonicity & Inventory Schema Preservation (`Core/database.py`)**: Hardened concurrent 7-digit SKU reservation to remain strictly unique, monotonic, and above live `Inventory.csv` + `_Parked_Unknowns`, and guaranteed round-trip `Inventory.csv` writes preserve all extra columns and never emit literal `"nan"` strings.
5. **[HIGH] SQLite WAL / `busy_timeout=5000` Enforcement, Dead-PID Recovery & Quarantine Sidecar Cleanup (`Core/global_scan_queue.py`)**: Enforced `PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;` across queue connections, verified dead-PID crash recovery, `P1/P2/P3` preemption, Pause/Resume/Stop, quarantine sidecar `.<batch>_quarantine_manifest.json` listing/deletion, and quarantine restore with `.multifeed_whitelist.json` + worker wake.
6. **[HIGH] `_Parked_Unknowns` In-Place Reprocess (`keep_manual_overrides`) & Scope Staging (`Core/scope_staging.py`, `cli.py`)**: Verified SKU-preserving in-place reprocessing of `_Parked_Unknowns` preserving `Holder_Type` / `Original_Batch` / manual overrides when requested and clearing them cleanly when `keep_manual_overrides=False`.
7. **[MEDIUM] Global Unicode Accent/Ligature Folding (`Core/config.py`)**: Extended `strip_accents()` with stroke/ligature/Cyrillic/quote folding (`ø->o`, `ł->l`, `đ->d`, `ß->ss`, `æ->ae`, `œ->oe`, `’->'`) to align global `norm()` with `catalog_mmap`.
8. **[MEDIUM] Memory Purge & Updater Guardrails (`Core/memory_manager.py`, `updater.py`)**: Hardened cache/resource teardown and updater safety checks on Windows paths.

---

## Section 3 — HTTP Server, Strict RFC-8259 JSON, Mobile Session Auth, Valuation & Feature Modules (`endpoints-val-hunter` + Coordinator)

### Route Enumeration & Real-Data Sweep
- **242 / 242 (`100%`) HTTP Route Patterns Verified** (`93` `GET`, `139` `POST` + `46` sub-actions, `3` `PUT`, `7` `DELETE`) against cloned `10,397`-row `Inventory.csv`, `Expenses.csv`, `Sold_Cards.csv`, `Master_Checklist.csv`, `TCDB_Set_Directory.csv`, and `_Parked_Unknowns`.
- **0 unexpected HTTP 500s, 0 RFC-8259 `NaN`/`Infinity` violations (`parse_constant` strict check), 0 secret/token leaks.**

### Severity-Ranked Fixes
1. **[CRITICAL] Non-RFC-8259 `NaN`/`Infinity` & NumPy/Pandas/SecretValue JSON Serialization (`launch_tabulas_hub.py:4231-4321`, `4499-4510`)**: Added recursive `_sanitize_for_strict_json` and switched `_send_json` to `json.dumps(clean_data, allow_nan=False)`.
2. **[CRITICAL] Remote Tailscale/LAN Mobile Auth Bootstrap Deadlock, Media Cookie Auth & Log Scrubbing (`launch_tabulas_hub.py:312-320`, `4135-4209`, `4540-4588`, `4663-4670`, `6321-6332`, `6435-6528`, `11975-12120`; `Core/secret_vault.py:122-160`, `884-999`; `Core/master_logger.py:155-167`, `246-265`)**: Whitelisted unauthenticated `GET` strictly on zero-data static shell routes (`/`, `/index.html`, `/favicon.ico`, `/api/vendor/*`), added `POST`/`DELETE /api/security/mobile-session` issuing opaque `HttpOnly; SameSite=Lax` `tabulas_mob_sess` cookies checked against live unrevoked `device_id` on every request, added `do_PUT` + `PUT` CORS, and scrubbed tokens/cookies across all logs.
3. **[CRITICAL] Multi-Page Label Studio PDF Stitcher Overwriting Pages 1..N-1 (`launch_tabulas_hub.py:9945-9995`; `Core/label_engine.py:1408-1444`)**: Replaced 1-second timestamp filenames with microsecond+UUID filenames and explicit per-page temp paths (`_tmp_stitch_<uid>_p<NNN>.pdf`).
4. **[HIGH] Live-Data Path Isolation Leaks When `CARDS_BASE_DIR` / `BASE_DIR` Overridden After Import (`Core/scraper_engine.py:3471-3497`, `Core/valuation_store.py`, `Core/collx_messaging.py`, `Core/comp_provenance.py`, `Core/comp_sources.py`, `Core/marketplace_hub.py`, `Core/graded_cards.py`, `Core/rate_learner.py`, `Core/sales_engine.py`, `Core/label_engine.py`, `launch_tabulas_hub.py`)**: Replaced static import-time path constants (including `MASTER_DIRECTORY_FILE` in `repair_tcdb_set_directory`) with dynamic `get_live_base_dir()` resolvers.
5. **[HIGH] Production Single-Card High-Value CardSight Tier 3b Unreachable (`Core/valuation_engine.py:1882-1934`, `2096-2175`)**: Implemented live throttled `pricing.card` `requests.get` branch when `transport is None` + `psa9_price`/`psa10_price` extraction and locked BOM-safe updates.
6. **[HIGH] AI Deep-Comp, Pricing Policy & `POST /api/sold-cards` Currency String / `"False"` Bool Crashes (`Core/ai_comp_analyst.py`, `Core/pricing_policy.py`, `Core/valuation_engine.py`, `launch_tabulas_hub.py`)**: Fixed `ValueError` HTTP 500s on `"$55.00"`/`"$1,250"`/`"N/A"`, `dict.get` `None`-shadowing, and `bool("False") == True` shipping cost deductions.
7. **[HIGH] `migrate_legacy_plaintext_keys` Latency/Coverage & `check_cardsight` `has_secret` `ImportError` (`Core/secret_vault.py`, `launch_tabulas_hub.py`)**: Exported `has_secret()`, fixed `check_cardsight` DevTool, and scoped legacy key migration to explicit config allowlists (`<15ms`).
8. **[HIGH] Circular Import on Cold Startup (`Core/scope_filters.py:244`, `Core/parallel_inference.py:92`)**: Broke `batch_processor -> parallel_inference -> catalog_mmap -> scope_filters -> parallel_inference` cycle.
9. **[MEDIUM] Label Studio Nelko PL70E / HP Smart Tank 6001 Profiles, Unicode/Null Safety, PNG Export & Path Containment (`Core/label_engine.py`, `Core/valuation_store.py`, `Core/bookkeeping_assets.py`, `Core/comp_provenance.py`, `Core/marketplace_hub.py`, `launch_tabulas_hub.py`)**: Added Nelko PL70E / HP 6001 profiles, suppressed 1-up header bleed, sanitized Unicode/nulls, upgraded `.startswith` checks to `.is_relative_to`, and replaced `num != num` with `math.isfinite`.

---

## Section 4 — Frontend React/Babel UI, Mobile Auth Bootstrap & 100% API Contract Cross-Check (`frontend-e2e-ui-hunter`)

### 4.1 100% Frontend <-> Backend API Contract Audit Metrics
- **Total JS String & Template Literals Tokenized in `App.jsx`:** `19,900+`
- **Total API / Static Asset URL Literals Verified:** `308` (`261` direct `fetch()`, `4` `fetchPolledJsonWithETag()`, `3` `fetchWithPollerGuard()`, `1` `navigator.sendBeacon()`, `44` `<img src>` / `<a href>` / URL builders), `8/8` DevTools actions, `22/22` `triggerJob` `jobType`s -> **0 dead/misspelled endpoints or verb mismatches**.

### 4.2 Severity-Ranked Frontend & Contract Bugs Fixed
1. **[CRITICAL] Hardcoded `'http://localhost:5000'` Fallback in `API_ORIGIN` (`App.jsx:218`)**: Replaced with `''` (relative `/api/...`).
2. **[CRITICAL] Remote Tailscale/LAN Mobile Auth Media Deadlock & Missing `401` Token Entry (`App.jsx:40-192`, `25360-25486`, `28552-28566`, `31282`)**: Wired automatic `POST`/`DELETE /api/security/mobile-session`, `credentials: 'same-origin'`, `tabulas:mobile-session-ready` refresh, and `<RemoteMobileAuthBanner />` (`type="password"`, zero token logging).
3. **[HIGH] HTTP `401`/`500` JSON Error Payloads Poisoning React State (`App.jsx:28277-28303`, `28497-28533`, `28891-28935`, `29602-29607`, `37415`, `38305-38328`)**: Added `r.ok` + payload shape checks across 9 state hydrators and guarded `chkData.rows` / `lotsData.lots`.
4. **[HIGH] Mobile Private-Browsing `localStorage` `SecurityError` Mount Crash (`App.jsx:6-38`, `25488-25490`, `28270-28276`)**: Added `safeLocalStorageGet/Set/Remove` + in-memory token fallback.
5. **[HIGH] Currency / Non-Numeric CSV Strings Rendering `"$NaN"` & `"NaN%"` (`App.jsx:16565`, `16702-16706`, `17059`, `17075`, `18480-18484`, `21420-21830`, `22455-22460`, `33635`, `39468-39473`)**: Standardized all currency/ROI/completion/holdout formatters on `safeNum(..., fallback)`.
6. **[HIGH] `SvgDonutChart` Null-Prop Crash & `NaN` Tooltips (`App.jsx:6400-6463`)**: Guarded `Array.isArray(data)` and `safeNum(d?.value, 0)`.
7. **[MEDIUM] `Step1BToolbar` `executeCommitBatches` Premature Lock Release & `_Parked_Unknowns` Guard (`App.jsx:4246-4259`, `32810-32898`)**: Returned full commit Promise, excluded `_Parked_Unknowns` from `Commit All`, passed `commit_ready_only: true`, and handled `409 contains_unknown_cards`.
8. **[MEDIUM] `FloatingPortalPopover` Z-Index Overlap Below `CompAuditDrawer` (`App.jsx:2486`)**: Raised default `zIndex` to `100080`.
9. **[MEDIUM] Numeric-vs-String `SKU` Equality, Scope Rule Null-Set Guards, SID Sort `NaN` Comparators & Clamped Checklist Page (`App.jsx:12031-39017`)**: Coerced `String(...)` on SKU lookups & `manualCard` fields, guarded `String(r?.set || '').toLowerCase()`, added `|| 0` to `parseInt` SID comparators, and clamped Checklist Viewer page display.

---

## Section 5 — Final Verification & Port-5055 Live Browser Sweep

- **`py_compile`:** `161 / 161` `.py` files compiled cleanly (`0` failures).
- **Version & Babel Sync:** `python tools/check_or_bump_version.py` -> **`Version sync OK: 0.29.0-beta.8`**; `_build_tabulas_react_html_v2(Path('App.jsx'))` -> `2,450,687` bytes, **`0` ES module leaks**.
- **Pytest Verification:**
  - All 4 new real-data bug-hunt suites (`test_bughunt_vision_realdata.py`, `test_bughunt_pipeline_realdata.py`, `test_bughunt_all_endpoints.py`, `test_bughunt_frontend_contracts.py`): **83 / 83 passed** (verified standalone AFTER deleting `%TEMP%\tabulas_bughunt_env`!).
  - Full `tests/` suite (`953` tests): **888 passed** including 100% of `v29` regression suites (`test_v29_api_mobile_and_policy.py`, `test_v29_beta2_*`..`test_v29_beta7_*`, `test_v29_vault_and_valuation.py`); remaining failures are pre-existing legacy `v19–v28` tests with stale version/label assertions.
- **Port-5055 Full-Tab Browser Sweep (Real Cloned `10,397`-Card Inventory & `1.03M`-Row Checklist in `%TEMP%`):**
  - Host-verified origin: `http://localhost:5055` (`blocked_origins: none`).
  - Visited **20+ sidebar views + 4 drawers/modals** (`v0.29.0-beta.8` displayed, `10,397` cards / `3,177` stacks hydrated).
  - **0 `console.error`s, 0 uncaught `pageerror`s, 0 React `ErrorBoundary` catches, 0 HTTP 500s, 0 rendered `$NaN`/`NaN%`.**

---

## Section 6 — Architectural Notes for Upcoming Mobile / Remote Access Phase

1. **Ready Today:** Static shell whitelisting (`/`, `/index.html`, `/favicon.ico`, `/api/vendor/*`) + `POST`/`DELETE /api/security/mobile-session` (`HttpOnly; SameSite=Lax` `tabulas_mob_sess` cookie checked against live unrevoked `device_id`) + relative `API_ORIGIN = ''` + `<RemoteMobileAuthBanner />` + log token scrubbing are all live and tested.
2. **Minor Responsive Layout Polish Found on Port-5055 (`1440x952`) for Mobile Phase:**
   - Batch Scan Processor: `🚀 Process Scoped Batches` pill overlaps `🎯 Scoped & Ready Queue — Batting Order (0)` heading at narrow widths; wrap flex container (`flexWrap: 'wrap'`).
   - Top Header Banner: multiple active worker pills slightly touch the `🔌 Quit` button; add responsive `flex-wrap` / compact pill layout for mobile viewports.
   - Grading Candidate Inspector: broken-image alt text overlaps `⏳ Analyzing surface & centering geometry...` badge when a card image returns `404`; hide/reposition badge on `onError`.
3. **HTTPS / Tailscale Serve:** When exposing over Tailscale HTTPS (`https://<machine>.ts.net`), consider adding `Secure` to `Set-Cookie: tabulas_mob_sess=...` automatically when `X-Forwarded-Proto: https` is present.
