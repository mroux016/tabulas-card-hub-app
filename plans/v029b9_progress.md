# v0.29.0-beta.9 Sprint — Progress Ledger (from v0.29.0-beta.8)

> **Resuming on a different model?** Read THIS file first. Do not re-scan the repo. Each worker section lists owned files, pointers, and status.
> Workspace: `C:\Users\micha\.gemini\antigravity\worktrees\App_Sandbox\tabulas_card_hub_v029b9` (git worktree, base commit `900972f`).
> Python: `C:\Users\micha\tabulas_env\Scripts\python.exe`. Env for tests: set `CARDS_BASE_DIR`, `TABULAS_SET_LIBRARY_DIR`, `TABULAS_ARCHIVE_DIR`, `TABULAS_TEST_VAULT_DIR` to `%TEMP%` copies — never live dirs.

## Checklist

- [x] Step 0 — Recon & JSON API contract lock (Claude Opus)
- [x] Wave 1A — Worker 2: Guided Review top-5, stack re-validation/bump, undo, front pre-sweep, `___Testing` trap, prototype audit
- [x] Wave 1B — Worker 1: clean launch, `/api/health/*`, unified ISO logs + flattened Logs root, unified job status + pause/resume fix, sandbox mode, `safe_image_io`
- [x] Wave 2A — Worker 3: eBay Browse API + active-vs-sold pricing blend
- [x] Wave 2B — Worker 4: App.jsx UI overhaul (sole App.jsx editor)
- [x] Final — consolidated tests, version bump to `0.29.0-beta.9` (Core/app_version.py, App.jsx APP_VERSION, CHANGELOG.json, CHANGELOG.md), final report — **DONE**

**Rules for every worker:** do NOT bump versions / touch CHANGELOG (Final step does it once). Do not edit files you don't own. Never touch live user data (`C:\Tabulas Card Hub\Data`, `D:\Tabulas Set Library`, `F:\Tabulas Archive`, `Cache\Quarantine`); leave every `___Testing` folder in `Incoming_Scans` intact. No live TCDB/eBay/SportsCardsPro calls in tests (mock `requests`). Never print/log secrets (`SecretValue.reveal()` only inside outbound auth headers). Run only `pytest tests/test_<yours>.py -q` + `py_compile` on edited files.

---

## Locked JSON API Contracts

All responses are JSON with `ok: bool` (and legacy `success` mirror where the surrounding code already does that). Errors: `{ok:false, error:"<snake_code>", message:"<human>"}`.

### C1. `GET /api/health/full[?force=1]` — Worker 1 (route in `launch_tabulas_hub.py`, logic in NEW `Core/health_checks.py`)
30 s in-memory cache; `force=1` bypasses. Network probes (TCDB, eBay, CardSight, comp provider) cached 15 min independently; startup sweep runs them once in a background thread.
```json
{
  "ok": true,
  "overall": "green|yellow|red",
  "app_mode": "prod|sandbox",
  "generated_at": "2026-12-07T15:00:00",
  "summary": {"green": 12, "yellow": 3, "red": 0, "disabled": 2},
  "categories": ["apis_vault", "storage_data", "models_indexes", "network_system"],
  "checks": [
    {"id": "ebay_oauth", "category": "apis_vault", "name": "eBay OAuth (App + User token)",
     "status": "green|yellow|red|disabled", "latency_ms": 123, "message": "App token cached, expires in 6912s; user token: absent",
     "fixable": true, "fix_label": "Refresh OAuth token", "last_checked": "2026-12-07T15:00:00"}
  ]
}
```
`overall` = red if any non-disabled check red; yellow if any yellow; else green. `disabled` never affects overall.
**Locked check ids** (category → ids):
- `apis_vault`: `ebay_oauth` (fixable: refresh token), `cardsight_api`, `comp_provider`, `collx` (disabled stub), `card_dealer_pro` (disabled stub)
- `storage_data`: `master_checklist`, `inventory_csv`, `reference_library`, `disk_space`, `data_dirs` (fixable: create missing non-destructive dirs)
- `models_indexes`: `model_dinov2`, `model_yolo_obb`, `catalog_index` (fixable: reload), `prototype_index` (fixable: reload)
- `network_system`: `wireproxy`, `tcdb_reachability` (403/Cloudflare → yellow), `tailscale` (message includes IPv4), `memory_ram_vram`, `stale_temp_files` (fixable: clean `*.tmp` in `Cache/System`, `Cache/Checklists` older than 10 min + `Core/downloaded_files/pyautogui.lock`), `job_slots` (fixable: reset stuck slot = state says running but PID dead)

Paths (resolve via `Core/config.py`, these are defaults): `Data/Checklists_and_Resources/Master_Checklist.csv`, `Data/Inventory_Management/Inventory.csv`, `D:\Tabulas Set Library\Reference_Library`, `Cache/Library/Models/dinov2_vits14.onnx`, `Cache/Library/Models/yolo26n_card_obb.onnx`, `Cache/System/Catalog/catalog_active.json`, `Cache/System/Prototypes/prototypes_active.json`, `Proxy/wireproxy.exe` + `Proxy/wg0.conf|wg1.conf`.
eBay status comes from Worker 3 hooks (C7) via guarded import — if missing, `ebay_oauth` = `yellow` "eBay hook unavailable".

### C2. `POST /api/health/fix/{check_id}` — Worker 1
Body `{}` (optional `{"slot": "slot_3"}` for `job_slots`).
```json
{"ok": true, "check_id": "stale_temp_files", "action": "clean_stale_temp", "message": "Removed 4 stale files",
 "result": {"removed": ["..."], "skipped": []}, "check": { /* refreshed check object, same shape as C1 */ }}
```
404 `{ok:false,error:"unknown_check"}`; 409 `{ok:false,error:"not_fixable"}`. Every fix writes a timestamped `log_master_event("HEALTH_FIX", ...)` entry.

### C3. Sandbox — Worker 1 (`Core/config.py` + route in launch)
- `Core.config.get_app_mode() -> "prod"|"sandbox"`, `Core.config.is_sandbox_mode() -> bool`, `Core.config.is_debug_mode() -> bool`, `Core.config.SANDBOX_DATA_DIR = BASE_DIR / "Sandbox_Data"`. Env `APP_MODE=sandbox` wins; else persisted flag `BASE_DIR/Cache/System/app_mode.json` `{"app_mode": "sandbox"}`.
- `GET /api/sandbox/status` → `{ok, app_mode, sandbox_active, sandbox_root, seeded, prod_job_running, restart_required}`
- `POST /api/sandbox/toggle` body `{"enabled": true, "confirm": false}` → 200 `{ok, app_mode, sandbox_active, sandbox_root, seeded, restart_required, message}`; 409 `{ok:false, error:"prod_job_running", requires_confirm:true, message}` when a prod job is running and `confirm` is not true.
- `GET /api/status` gains top-level `"app_mode"` and `"sandbox_active"`.
- Marketplace write mock: `Core.config.marketplace_writes_mocked() -> bool` (== sandbox). Any external marketplace WRITE helper should check it and log to `Sandbox_Data/Logs/mock_marketplace_writes.jsonl` instead.

### C4. Unified job status — Worker 1 (`Core/global_scan_queue.py`, `Core/job_checkpoints.py`, route in launch)
Job object (single schema for every background task):
```json
{"job_id": "slot_3:scan_ingest:1733612345", "task_type": "scan_ingest", "title": "Scan Ingest — Batch X", "lane": "slot_3",
 "stage": "Embedding fronts 12/40", "completed": 12, "total": 40, "percent": 30.0,
 "status": "running|paused|queued|completed|failed", "started_at": "...", "updated_at": "...",
 "recent_logs": ["... last ≤50 lines ..."]}
```
- `GET /api/jobs/live` → `{ok, revision, active_job_id, jobs: [JobObject...]}` (running/paused/queued first, then ≤10 most recent completed/failed).
- `POST /api/jobs/pause` / `POST /api/jobs/resume` — existing body `{lane}` still accepted; also accept `{job_id}`. Response adds `"job": JobObject`. Resume must keep `completed`/`total` monotonic (never reset to 0), clear stale `paused` flags in `job_state_slot_*.json` / `active_job_state.json`, and keep the same `job_id`.
- Helper: `Core.job_checkpoints.atomic_write_json(path, data)` (tmp + `os.replace`), `Core.job_checkpoints.atomic_write_text(path, text)`.

### C5. Logs — Worker 1
- `Core.config.DAILY_LOGS_ROOT = LOGS_ROOT_DIR` (= `BASE_DIR/Logs`, flattened), `Core.config.LEGACY_DAILY_LOGS_ROOTS = [BASE_DIR/"Logs"/"Logs"]` (read-only, for viewers/listing).
- `Core.master_logger.get_daily_log_dir(dt=None) -> Path` → `DAILY_LOGS_ROOT / "YYYY-MM-DD"` (mkdir). All log writers (master_logger, launch, cli) use ISO `%Y-%m-%d` folders. `/api/logs/list` should include legacy roots read-only.
- Worker 2 must switch `Core/undo_memory_routes.py::_resolve_daily_log_dir` (line ~75) to `get_daily_log_dir()` with a guarded fallback.

### C6. Guided Review — Worker 2 (routes in `Core/undo_memory_routes.py`; prefix `"/api/review/guided"` added to its `DEV_AND_UNDO_ROUTE_PREFIXES` AND Worker 1 adds the same prefix to the duplicate tuple at `launch_tabulas_hub.py:4143`)
Candidate object:
```json
{"rank": 2, "template_path": "...", "front_image_url": "/api/... or null", "set_name": "...", "subset_parallel": "Gold",
 "card_number": "123", "player": "...", "tcdb_id": "12345", "sku_id": "", "confidence_score": 0.873}
```
- Per-item metadata (`batch_items_metadata.json` entry, also added to `HYDRATE_META_KEYS` so it appears on hydrated cards): `top_matches: [Candidate rank1..5]`, `pre_cluster_id: str|null`, `stack_discrepancy: bool`, `stack_discrepancy_score: float|null`.
- `GET /api/review/guided/potential-matches?batch=<b>&sku=<sku>` → `{ok, batch, sku, active: Candidate|null, candidates: [Candidate rank 2..5], stack_id: str|null, stack_size: int, pre_cluster_id: str|null}`
- `POST /api/review/guided/apply-match` body `{batch, sku, rank: 2..5 (or "candidate": Candidate), scope: "single"|"stack"}` → `{ok, batch, sku, scope, undo_token, applied: Candidate, bumped: [{sku, scan_order_index, new_stack_id: str|null, merged_into_stack_id: str|null}], discrepancies: [{sku, similarity, stack_discrepancy: true}], card: <hydrated card>}`
- `POST /api/review/guided/split` body `{batch, sku}` → `{ok, undo_token, bumped: [...same shape...]}`
- `POST /api/review/guided/undo` body `{batch?}` → `{ok, undone: {undo_token, action, batch, skus}, remaining: int}`; 404 `{ok:false, error:"undo_stack_empty"}`
- `GET /api/review/guided/undo-stack[?batch=]` → `{ok, depth, entries: [{undo_token, action, batch, skus, created_at}]}` (bounded, e.g. 50; persisted per batch under the batch dir as `.guided_undo_stack.json` via atomic write).

### C7. eBay / active market — Worker 3 (logic) + Worker 1 (routes in launch)
Worker 3 provides (stable signatures, Worker 1 imports them guarded):
- `Core.market_engine.get_ebay_app_token_status() -> {"configured": bool, "token_cached": bool, "expires_in_s": int|None, "user_token_present": bool, "error": str|None}` (no network)
- `Core.market_engine.refresh_ebay_app_token() -> {"ok": bool, "expires_in_s": int|None, "error": str|None}`
- `Core.valuation_engine.build_active_market_pricing(sku: str, force: bool = False) -> dict` (body below minus `ok`)
- `Core.valuation_engine.refresh_active_market_batch(skus: list[str]|None = None, limit: int = 25, min_value: float = 25.0, stale_days: int = 30) -> dict`
Routes (Worker 1 adds thin wrappers; 501 `{ok:false,error:"market_hook_unavailable"}` on ImportError/AttributeError):
- `GET /api/market/active-supply?sku=<sku>[&force=1]` →
```json
{"ok": true, "sku": "...", "query": "...",
 "active": {"active_min": 4.99, "active_p25": 5.5, "active_median": 6.25, "active_count": 7, "raw_count": 10, "trimmed_count": 7,
            "currency": "USD", "fetched_at": "...", "cache_hit": true, "source": "ebay_browse"},
 "pricing": {"sold_baseline_p75": 7.0, "sold_p85": 8.1, "target_price": 7.0, "suggested_price": 6.25,
             "flags": ["overpriced_vs_live_supply"], "flag_labels": ["Overpriced vs. Live Supply"],
             "provenance": {"sold_comps_count": 9, "active_source": "ebay_browse", "policy_version": "active_blend_v1"}}}
```
  Flags: `overpriced_vs_live_supply` / "Overpriced vs. Live Supply", `low_supply_price_maker` / "Low Supply / Price Maker".
- `POST /api/market/active-supply/refresh` body `{skus?, limit?, min_value?, stale_days?}` → `{ok, refreshed, skipped_cached, failed, calls_used_today, daily_budget}`

### C8. Updates — existing, no change
Worker 4 wires Settings "Check for Updates" to existing `POST /api/updater/check-github` (launch:6685) and `GET /api/updater` (launch:4898).

---

## File / Line Pointers per Worker

### Worker 2 (owns: `Core/batch_processor.py`, `Core/fast_ingest_prep.py`, `Core/copy_stacker.py`, `Core/parallel_inference.py`, `Core/review_api_helpers.py`, `Core/undo_memory_routes.py`, `Core/neural_vision.py`, `Core/prototype_composites.py` + tests)
- `___Testing` trap: `batch_processor.py:702 discover_incoming_scan_batches` (subfolder loop ~732; `_EXCLUDED_SUBDIRS`); also batch listing in `fast_ingest_prep.py` and `review_api_helpers.py:4919/4961` (`batches_root.iterdir()`). Gate with `Core.config.is_debug_mode()/is_sandbox_mode()` via `getattr` fallback (`os.environ APP_MODE`/`TABULAS_DEBUG_MODE`) since Worker 1 adds them concurrently.
- Top-K: existing top-3 string `Top_3_Template_Candidates` built in `batch_processor.py:~3723` via `parallel_inference.format_clean_top3_candidates`; extend to structured `top_matches` (5). Anchor lookups on TCDB ID / SKU id.
- Hydration: `review_api_helpers.py:483 hydrate_card_dict` + `HYDRATE_META_KEYS`; metadata IO `load_batch_items_metadata` (135) / `save_batch_items_metadata` (207); batch lock `_get_batch_lock` (376). Parallel preview resolver `resolve_parallel_preview` (used by `GET /api/templates/parallel-preview`) → use for `front_image_url`.
- Stacks: existing routes `/api/batches/stacks/kick-out|merge|restack` (launch:6998-7035) call into `copy_stacker.py`; reuse those helpers for bump/merge.
- Undo/routes: `undo_memory_routes.py:50` prefixes, `:261 handle_undo_memory_http_request`; fix `_resolve_daily_log_dir` (:75) per C5.
- Pre-sweep: batch init in `batch_processor.py` / `fast_ingest_prep.py`; embeddings via `neural_vision.py` (DINOv2). Log via existing `log_cb` → Live Monitor.
- Prototype audit: `Cache/Scanner_Prototypes/prototypes_vectors.npz` is written by `Core/color_calibration.py:204-434` (+ `commit_pipeline.py:720`, `database.py:2975`) — per-scanner color-calibration prototypes. `Cache/System/Prototypes/prototypes_gen_NNNN.npz` + `prototypes_active.json` is `prototype_composites.py:1057+` (DINOv2 composite generation store). Verify no matching code reads the legacy npz as an embedding store.
- `cv2.imread/imwrite` only in `parallel_inference.py` (1 site) → switch to `Core.safe_image_io` (C9) with guarded import.

### Worker 1 (owns: `Launch_Tabulas_Hub.bat` [NOTE: lives at `C:\Tabulas Card Hub\Launch_Tabulas_Hub.bat`, OUTSIDE the git repo/worktree (live install) — do NOT edit it; implement clear-screen + warning redirection inside `launch_tabulas_hub.py` and record a suggested .bat snippet in this ledger for the user to apply manually], `launch_tabulas_hub.py`, `cli.py`, `updater.py`, `Core/config.py`, `Core/master_logger.py`, `Core/global_scan_queue.py`, `Core/job_checkpoints.py` + NEW `Core/health_checks.py`, `Core/sandbox_mode.py` (optional), `Core/safe_image_io.py` + tests)
- HTTP server = `http.server.BaseHTTPRequestHandler`; `do_GET` launch:4645, `do_POST` :6303; `/api/status` :4825; jobs pause/resume :11349/:11363; `/api/jobs/checkpoints` :5961; `/api/logs/list` :5172; `run_health_check` :2071 and startup call :12417; undo-route prefix tuple :4143 (add `"/api/review/guided"`).
- Logs: `config.py:486 DAILY_LOGS_ROOT = LOGS_ROOT_DIR / "Logs"`, `:580` `%Y%m%d`; `master_logger.py:52-85, 512, 598` (`"Logs"/"Logs"`, `%Y%m%d`); `cli.py:641-678` (already `%Y-%m-%d`), `cli.py:2586` cutoff uses `%Y%m%d` — handle both formats when pruning.

### C9. Safe image IO — Worker 1 creates NEW `Core/safe_image_io.py`
`long_path(p) -> str` (adds `\\?\` on Windows when len > 240), `imread_safe(path, flags=cv2.IMREAD_COLOR) -> np.ndarray|None`, `imwrite_safe(path, img, params=None) -> bool` (`cv2.imencode` + atomic write). Worker 2 wires it into `parallel_inference.py`/`neural_vision.py`; Worker 1 wires into any unowned geometry modules that use `cv2.imread`/`Image.open` on long paths (none found with cv2 outside parallel_inference — document).

### Worker 3 (owns: `Core/market_engine.py`, `Core/comp_sources.py`, `Core/comp_validator.py`, `Core/pricing_policy.py`, `Core/valuation_engine.py`, `Core/valuation_store.py`, `Core/secret_vault.py` + tests) — see C7.

### Worker 4 (owns: `App.jsx` + frontend contract tests)
- `APP_VERSION` const at App.jsx:4 (Final step bumps). `NODE_API_BASE` :221. Nav config array ~:560-630 (Settings group at :619-629 → replace with single static `Settings` link; keep `dev_tools` reachable from Settings/Debug). Top bar running-workers pill ~:31643; Live Monitor page ~:32228; pause/resume fetches :25934/:30978; `/api/status` poll :28640. Guided Review card component `GuidedReviewCardItem` :4681, page ~:34300-34800; existing `Top_3_Template_Candidates` parse :3008. Settings panels e.g. `CompSourcesSettingsPanel` :20327. Existing Ctrl+Z handler :8594 (inventory drafts — don't break; Guided Review undo must be scoped to the Guided Review page).
- Uses contracts C1–C4, C6, C7, C8. Keep Babel classic runtime; no ES import/export.

---

## Progress Log
- 2026-12-07 15:10 — Step 0 complete; contracts locked. Dispatching Wave 1 (Worker 2 + Worker 1) in parallel.
- 2026-12-07 15:24 — Resumed on Gemini 4 Neon (Medium) + Gemini 4 Hydrogen (`flash`) after Claude quota exhaustion.
- 2026-12-07 15:29 — **Worker 2 DONE**: modified `Core/batch_processor.py`, `Core/copy_stacker.py`, `Core/neural_vision.py`, `Core/parallel_inference.py`, `Core/review_api_helpers.py`, `Core/undo_memory_routes.py`; created `tests/test_v029b9_guided_review.py` & `tests/test_v029b9_presweep_testing_trap.py` (`8 passed`).
  - **Prototype store audit**: Cleanly separated with zero cross-reads. `Cache/Scanner_Prototypes/prototypes_vectors.npz` is solely the per-scanner self-learning border/color prototype bank (`Core/color_calibration.py::LocalScannerPrototypeBank`, written by `commit_pipeline.py:720`/`database.py:2975`). `Cache/System/Prototypes/prototypes_gen_NNNN.npz` + `prototypes_active.json` is the authoritative Reference Library zone-decomposed composite `PrototypeLibrary` (`Core/prototype_composites.py::get_prototype_library()`). Neither reads the other's `.npz`.
  - **Worker 4 notes**: `potential-matches` candidates also include `preview_exact: bool` and optional `pre_cluster_hint: true`; `apply-match` also returns `pre_cluster_id` and `pre_cluster_siblings`; hydrated cards expose `top_matches`, `pre_cluster_id`, `stack_discrepancy`, `stack_discrepancy_score`.
- 2026-12-07 15:30 — **Worker 1 DONE**: modified `launch_tabulas_hub.py`, `cli.py`, `updater.py`, `Core/config.py`, `Core/master_logger.py`, `Core/global_scan_queue.py`, `Core/job_checkpoints.py`; created `Core/health_checks.py`, `Core/safe_image_io.py`, `tests/test_v029b9_health.py`, `tests/test_v029b9_logs_sandbox.py`, `tests/test_v029b9_job_status.py`, `tests/test_safe_image_io.py` (`19 passed`).
  - **Worker 4 notes**: `/api/sandbox/status` & `/api/sandbox/toggle` return `restart_required: true` when desired mode differs from running process (`desired_app_mode` vs `sandbox_active`); `/api/health/full` has 6 fixable IDs (`ebay_oauth`, `data_dirs`, `catalog_index`, `prototype_index`, `stale_temp_files`, `job_slots`); `/api/jobs/pause` & `/api/jobs/resume` accept `{job_id}` or `{lane}` and return `"job"` + legacy `"lanes"`.
  - **Suggested `C:\Tabulas Card Hub\Launch_Tabulas_Hub.bat` snippet**:
    ```bat
    @echo off
    setlocal
    cd /d "C:\Tabulas Card Hub"
    set "CARDS_BASE_DIR=C:\Tabulas Card Hub"
    set "TABULAS_SET_LIBRARY_DIR=D:\Tabulas Set Library"
    set "TABULAS_ARCHIVE_DIR=F:\Tabulas Archive"
    set "PYTHONIOENCODING=utf-8"
    set "PYTHONUTF8=1"
    set "ORT_LOG_SEVERITY_LEVEL=3"
    set "TF_CPP_MIN_LOG_LEVEL=3"
    cls
    "C:\Users\micha\tabulas_env\Scripts\python.exe" "C:\Tabulas Card Hub\App\launch_tabulas_hub.py" %*
    ```
- 2026-12-07 15:31 — **Worker 3 DONE**: modified `Core/secret_vault.py`, `Core/valuation_store.py`, `Core/pricing_policy.py`, `Core/market_engine.py`, `Core/valuation_engine.py`; created `tests/test_v29b9_ebay_pricing.py` (`6 passed` new + `63 passed` existing vault/valuation/policy tests). Verified C7 hooks against `Core/health_checks.py`.
- 2026-12-07 15:39 — **Worker 4 DONE**: modified `App.jsx` and `tests/test_bughunt_frontend_contracts.py`; created `tests/test_v029b9_frontend_contracts.py` (`11 passed`, including live headless Chromium + `@babel/standalone` classic-runtime compile with 0 errors).
- 2026-12-07 15:41 — **FINAL VERIFICATION & VERSION BUMP DONE (`0.29.0-beta.9`)**:
  - Updated `Core/app_version.py`, `App.jsx` (`APP_VERSION`), `CHANGELOG.json`, and `CHANGELOG.md`; `python tools/check_or_bump_version.py` -> `Version sync OK: 0.29.0-beta.9`.
  - `py_compile` exit 0 across all 21 modified/new Python files.
  - Consolidated sprint + frontend contract suite: **44 passed in 11.89s** (`tests/test_v029b9_guided_review.py`, `tests/test_v029b9_presweep_testing_trap.py`, `tests/test_v029b9_health.py`, `tests/test_v029b9_logs_sandbox.py`, `tests/test_v029b9_job_status.py`, `tests/test_safe_image_io.py`, `tests/test_v29b9_ebay_pricing.py`, `tests/test_bughunt_frontend_contracts.py`, `tests/test_v029b9_frontend_contracts.py`).
  - Sprint status: **DONE**.
