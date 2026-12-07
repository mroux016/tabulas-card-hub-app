"""
v0.29.0-beta.8 Full-System Bug Hunt — Pipeline / Queue / Commit real-data regression suite.

100% self-contained in pytest `tmp_path`:
  - Samples READ-ONLY from the live `Inventory.csv` / `_Parked_Unknowns` / `_Quarantine_Multifeeds` /
    `global_scan_queue.sqlite3` when present (live SQLite opened strictly with `mode=ro&immutable=1` +
    `PRAGMA query_only=ON`), and falls back to deterministic synthetic data when absent.
  - Every write (CSV/JSON/SQLite/images) lands inside `tmp_path`; outbound HTTP is never used.
"""
from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from PIL import Image

# ------------------------------------------------------------------------------
# Read-only live sources (never written). Tests fall back to synthetic data if absent.
# ------------------------------------------------------------------------------
_LIVE_BASE = Path(os.environ.get("TABULAS_LIVE_BASE_DIR_RO") or r"C:\Tabulas Card Hub")
_LIVE_SETLIB = Path(os.environ.get("TABULAS_LIVE_SETLIB_DIR_RO") or r"D:\Tabulas Set Library")
_LIVE_INV = _LIVE_BASE / "Data" / "Inventory_Management" / "Inventory.csv"
_LIVE_QDB = _LIVE_BASE / "Cache" / "System" / "global_scan_queue.sqlite3"
_LIVE_BATCHES = _LIVE_SETLIB / "Unprocessed_Cards" / "Batches"
_LIVE_PARKED_MAN = _LIVE_BATCHES / "_Parked_Unknowns" / "Batch_Inventory_Manifest.csv"
_LIVE_QUAR = _LIVE_BATCHES / "_Quarantine_Multifeeds"

_SYNTH_COLUMNS = [
    "SKU", "Set", "Subset_Parallel", "Card_Number", "Player", "Team", "Print_Run", "Attributes",
    "Copy_Number", "Status", "Hold_Tag", "Needs_Review", "Front_File", "Back_File", "Corners_File",
    "Est_Grade", "Est_PSA", "Est_BGS", "Raw_Price", "Min_Sale_Price", "Rec_Sale_Price", "Is_Graded",
]


def _sample_live_inventory(n_rows: int = 200) -> pd.DataFrame:
    """Read-only sample of the live inventory (header + first `n_rows`), or synthetic fallback."""
    if _LIVE_INV.is_file():
        try:
            df = pd.read_csv(_LIVE_INV, dtype=str, keep_default_na=False, nrows=n_rows, encoding="utf-8-sig")
            if "SKU" in df.columns and len(df) > 0:
                return df
        except Exception:
            pass
    rows = []
    for i in range(n_rows):
        rows.append(
            {
                "SKU": f"{1000001 + i:07d}",
                "Set": "2024 Topps Chrome" if i % 2 == 0 else "2023 Bowman",
                "Subset_Parallel": "Base",
                "Card_Number": f"#{i + 1}",
                "Player": f"Synthetic Player {i + 1}",
                "Team": "Mets",
                "Print_Run": "",
                "Attributes": "RC" if i % 7 == 0 else "",
                "Copy_Number": "1",
                "Status": "In Stock",
                "Hold_Tag": "For Sale",
                "Needs_Review": "False",
                "Front_File": f"{1000001 + i:07d}_F.jpg",
                "Back_File": f"{1000001 + i:07d}_B.jpg",
                "Corners_File": "",
                "Est_Grade": "",
                "Est_PSA": "9" if i % 3 == 0 else "",
                "Est_BGS": "",
                "Raw_Price": "1.00",
                "Min_Sale_Price": "",
                "Rec_Sale_Price": "",
                "Is_Graded": "False",
            }
        )
    return pd.DataFrame(rows, columns=_SYNTH_COLUMNS)


def _sample_live_parked_rows(max_rows: int = 6) -> list[dict[str, str]]:
    if _LIVE_PARKED_MAN.is_file():
        try:
            with open(_LIVE_PARKED_MAN, "r", encoding="utf-8-sig", newline="") as fh:
                rows = [dict(r) for r in csv.DictReader(fh)]
            rows = [r for r in rows if str(r.get("SKU") or "").strip()]
            if rows:
                return rows[:max_rows]
        except Exception:
            pass
    return []


def _make_img(path: Path, color: tuple[int, int, int], fmt: str = "JPEG", size=(240, 336)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format=fmt)


def _write_manifest(batch_dir: Path, rows: list[dict[str, Any]], fields: list[str] | None = None) -> None:
    batch_dir.mkdir(parents=True, exist_ok=True)
    fields = fields or list(rows[0].keys())
    with open(batch_dir / "Batch_Inventory_Manifest.csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def _read_manifest(batch_dir: Path) -> list[dict[str, str]]:
    with open(batch_dir / "Batch_Inventory_Manifest.csv", "r", encoding="utf-8-sig", newline="") as fh:
        return [dict(r) for r in csv.DictReader(fh)]


def _card_row(sku: str, *, set_name: str = "2024 Topps Chrome", player: str = "Test Player", needs_review: str = "False",
              unknown: str = "False", **extra: str) -> dict[str, str]:
    row = {
        "Scan_Order": "1",
        "SKU": sku,
        "Set": set_name,
        "Subset_Parallel": "Base",
        "Card_Number": "#1",
        "Player": player,
        "Team": "Angels",
        "Print_Run": "",
        "Attributes": "",
        "Copy_Number": "1",
        "Status": "In Stock",
        "Hold_Tag": "For Sale",
        "Needs_Review": needs_review,
        "Unknown_Card": unknown,
        "Manual_Override": "False",
        "OCR_Signals": "Card# | Player",
        "Holder_Type": "Toploader",
        "Front_File": f"{sku}_F.jpg",
        "Back_File": f"{sku}_B.jpg",
        "Corners_File": "",
        "Est_PSA": "",
        "Est_BGS": "",
        "Centering_LR": "",
        "Centering_TB": "",
        "Stage2_Status": "",
        "Is_Graded": "False",
        "Raw_Price": "1.00",
        "Original_Batch": "",
        "Parked_At": "",
        "Parked_Note": "",
    }
    row.update(extra)
    return row


# ------------------------------------------------------------------------------
# Isolated %TEMP% environment fixture
# ------------------------------------------------------------------------------
@pytest.fixture()
def iso(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    base_dir = tmp_path / "Hub"
    set_lib = tmp_path / "SetLibrary"
    archive_dir = tmp_path / "Archive"
    vault_dir = tmp_path / "Vault"
    data_dir = base_dir / "Data"
    inv_dir = data_dir / "Inventory_Management"
    cache_dir = base_dir / "Cache"
    cache_sys = cache_dir / "System"
    logs_dir = base_dir / "Logs"
    batches_dir = set_lib / "Unprocessed_Cards" / "Batches"
    input_dir = set_lib / "Unprocessed_Cards" / "Incoming_Scans"
    reviewed_dir = set_lib / "_My_Collection"
    ref_dir = set_lib / "Reference_Library"
    processed_arc = archive_dir / "Processed_Batches"
    raw_arc = archive_dir / "Raw_Scans"
    for d in (inv_dir, cache_sys, logs_dir, batches_dir, input_dir, reviewed_dir, ref_dir, processed_arc, raw_arc, vault_dir):
        d.mkdir(parents=True, exist_ok=True)

    inv_file = inv_dir / "Inventory.csv"
    chk_file = data_dir / "Master_Checklist.csv"
    active_file = data_dir / "Active_Staging_Batch.csv"
    pd.DataFrame(
        [{"Set": "2024 Topps Chrome", "Subset": "Base", "Card Number": "1", "Player": "Shohei Ohtani", "Team": "Dodgers",
          "Print Run": "", "Attributes": ""}]
    ).to_csv(chk_file, index=False, encoding="utf-8-sig")

    monkeypatch.setenv("CARDS_BASE_DIR", str(base_dir))
    monkeypatch.setenv("TABULAS_SET_LIBRARY_DIR", str(set_lib))
    monkeypatch.setenv("TABULAS_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setenv("TABULAS_TEST_VAULT_DIR", str(vault_dir))
    monkeypatch.setenv("TABULAS_LEGACY_ARCHIVE_DIR", "NONE")

    import Core.config as _cfg
    import Core.database as _db
    import Core.commit_pipeline as _cp
    import Core.batch_processor as _bp
    import Core.review_api_helpers as _rah

    for mod in (_cfg, _db, _bp, _rah):
        for attr, val in (
            ("BASE_DIR", base_dir),
            ("SET_LIBRARY_ROOT", set_lib),
            ("ARCHIVE_DIR", archive_dir),
            ("DATA_DIR", data_dir),
            ("CACHE_DIR", cache_dir),
            ("CACHE_SYSTEM_DIR", cache_sys),
            ("LOGS_DIR", logs_dir),
            ("INVENTORY_FILE", inv_file),
            ("CHECKLIST_PATH", chk_file),
            ("ACTIVE_BATCH_FILE", active_file),
            ("BATCHES_DIR", batches_dir),
            ("INPUT_PATH", input_dir),
            ("FALLBACK_SCAN_PATH", input_dir),
            ("REVIEWED_CARDS_DIR", reviewed_dir),
            ("REFERENCE_TEMPLATES_DIR", ref_dir),
            ("PROCESSED_ARCHIVE_DIR", processed_arc),
            ("ARCHIVE_SCAN_PATH", raw_arc),
        ):
            if hasattr(mod, attr):
                monkeypatch.setattr(mod, attr, val, raising=False)

    monkeypatch.setattr(
        _cp,
        "_resolve_runtime_paths",
        lambda: {
            "base_dir": base_dir,
            "set_lib_dir": set_lib,
            "archive_dir": archive_dir,
            "batches_dir": batches_dir,
            "reviewed_dir": reviewed_dir,
            "input_path": input_dir,
            "fallback_scan_path": input_dir,
            "archive_scan_path": raw_arc,
            "processed_archive_dir": processed_arc,
            "cache_dir": cache_dir,
            "cache_system_dir": cache_sys,
            "logs_dir": logs_dir,
            "inventory_file": inv_file,
        },
        raising=False,
    )
    return {
        "tmp": tmp_path,
        "base": base_dir,
        "set_lib": set_lib,
        "archive": archive_dir,
        "data": data_dir,
        "inv": inv_file,
        "batches": batches_dir,
        "input": input_dir,
        "reviewed": reviewed_dir,
        "cache_sys": cache_sys,
        "logs": logs_dir,
        "q_db": cache_sys / "global_scan_queue.sqlite3",
    }


# ==============================================================================
# 1. LIVE SQLITE QUEUE READ-ONLY AUDIT (zero -wal/-shm/mtime touches) + DEAD-PID RECOVERY
# ==============================================================================
def test_live_queue_db_readonly_audit_never_mutates_and_dead_pid_recovery(iso, monkeypatch):
    import Core.global_scan_queue as gsq

    if _LIVE_QDB.is_file():
        side_files = [Path(str(_LIVE_QDB) + sfx) for sfx in ("-wal", "-shm")]
        before = (_LIVE_QDB.stat().st_mtime_ns, _LIVE_QDB.stat().st_size, [p.exists() for p in side_files])
        conn = sqlite3.connect(f"file:{_LIVE_QDB.as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            conn.execute("PRAGMA query_only=ON;")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            assert "scan_batches" in tables and "scan_card_items" in tables
            bad_json = 0
            for (mj,) in conn.execute("SELECT manifest_row_json FROM scan_card_items WHERE status='done' LIMIT 2000"):
                if mj and str(mj).strip():
                    try:
                        json.loads(mj)
                    except Exception:
                        bad_json += 1
            assert bad_json == 0, f"{bad_json} malformed manifest_row_json rows in live queue DB"
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("CREATE TABLE __w2_probe (x INTEGER)")
        finally:
            conn.close()
        after = (_LIVE_QDB.stat().st_mtime_ns, _LIVE_QDB.stat().st_size, [p.exists() for p in side_files])
        assert before == after, "Live queue DB was touched by a read-only audit!"

    # Synthetic tmp queue: dead-PID claimed rows are released back to `pending` by the summary
    db = gsq.init_queue_db(iso["q_db"])
    conn_w = gsq._open_queue_db(db)
    try:
        conn_w.execute(
            "INSERT INTO scan_batches (batch_name, batting_order, status, total_cards, created_at, updated_at) "
            "VALUES ('W2_Dead', 1, 'running', 3, ?, ?)",
            (time.time(), time.time()),
        )
        for i in range(3):
            conn_w.execute(
                "INSERT INTO scan_card_items (batch_name, batting_order, scan_index, preassigned_sku, source_key, status, "
                "worker_id, worker_pid, claimed_at) VALUES ('W2_Dead', 1, ?, ?, ?, ?, ?, ?, ?)",
                (i, f"{1500001 + i:07d}", f"k{i}", "claimed" if i == 0 else "pending",
                 "slot_dead" if i == 0 else None, 99999991 if i == 0 else None, time.time() - 30 if i == 0 else None),
            )
        conn_w.execute(
            "INSERT INTO stage2_polish_queue (batch_name, sku, out_dir, status, source, worker_id, claimed_by, worker_pid, enqueued_at, claimed_at) "
            "VALUES ('W2_Dead', '1500002', ?, 'claimed', 'stage1', 'slot_polish_1', 'slot_polish_1', 99999992, ?, ?)",
            (str(iso["batches"] / "W2_Dead"), time.time() - 40, time.time() - 30),
        )
    finally:
        conn_w.close()

    summ = gsq.get_active_queue_summary(db)
    assert summ["total_cards"] == 3
    conn_r = sqlite3.connect(str(db))
    try:
        st0 = conn_r.execute("SELECT status, worker_pid FROM scan_card_items WHERE scan_index=0").fetchone()
        st_s2 = conn_r.execute("SELECT status, worker_pid FROM stage2_polish_queue WHERE sku='1500002'").fetchone()
    finally:
        conn_r.close()
    assert st0[0] == "pending" and st0[1] is None
    assert st_s2[0] == "pending" and st_s2[1] is None
    assert summ["queue_state"] == "paused_or_interrupted" and summ["can_resume"] is True

    # With zero dead claims the summary must open ZERO read-write connections (pure read-only path)
    rw_opens = {"n": 0}
    orig_open = gsq._open_queue_db

    def _count_open(*a, **kw):
        rw_opens["n"] += 1
        return orig_open(*a, **kw)

    monkeypatch.setattr(gsq, "_open_queue_db", _count_open)
    gsq.get_active_queue_summary(db)
    assert rw_opens["n"] == 0


# ==============================================================================
# 2. INVENTORY SCHEMA PRESERVATION (extra columns, zero "nan") ON REAL-DATA SAMPLE
# ==============================================================================
def test_inventory_round_trip_preserves_extra_columns_and_never_writes_nan(iso):
    import Core.database as db

    sample = _sample_live_inventory(200).copy()
    sample["W2_Extra_Custom_Col"] = ""
    sample.loc[sample.index[0], "W2_Extra_Custom_Col"] = "keep-me"
    if "Raw_Price" in sample.columns:
        sample.loc[sample.index[1], "Raw_Price"] = ""
    sample.to_csv(iso["inv"], index=False, encoding="utf-8-sig")
    orig_cols = list(sample.columns)

    loaded = db.load_inventory_df()
    assert len(loaded) == len(sample)
    assert "W2_Extra_Custom_Col" in loaded.columns
    db.save_inventory_df(loaded)

    raw_txt = iso["inv"].read_text(encoding="utf-8-sig")
    reread = pd.read_csv(io.StringIO(raw_txt), dtype=str, keep_default_na=False)
    for c in orig_cols:
        assert c in reread.columns, f"Column dropped on save: {c}"
    assert reread.loc[0, "W2_Extra_Custom_Col"] == "keep-me"
    nan_cells = int(reread.apply(lambda s: s.astype(str).str.strip().str.lower().isin(["nan", "<na>", "none"])).sum().sum())
    assert nan_cells == 0
    assert sorted(reread["SKU"].tolist()) == sorted(sample["SKU"].tolist())


# ==============================================================================
# 3. STRICT 7-DIGIT SKU HIGH-WATER MONOTONICITY UNDER CONCURRENCY
# ==============================================================================
def test_concurrent_sku_reservation_is_unique_monotonic_and_above_inventory(iso):
    import Core.database as db

    sample = _sample_live_inventory(200)
    sample.to_csv(iso["inv"], index=False, encoding="utf-8-sig")
    inv_max = max((int(s) for s in sample["SKU"] if str(s).isdigit()), default=1000000)

    with ThreadPoolExecutor(max_workers=8) as pool:
        got = list(pool.map(lambda _i: db.reserve_next_sku_int(1), range(40)))
    assert len(set(got)) == 40, "Duplicate SKU reserved under concurrency!"
    assert min(got) > inv_max
    assert all(len(f"{s:07d}") == 7 for s in got)
    nxt = db.reserve_next_sku_int(1)
    assert nxt > max(got)


# ==============================================================================
# 4. CONCURRENT MANIFEST WRITERS + READERS: ZERO LOST EDITS / TORN READS / TMP LEFTOVERS
# ==============================================================================
def test_concurrent_manifest_writers_zero_lost_edits_and_no_torn_reads(iso):
    import Core.batch_processor as bp
    import Core.review_api_helpers as rah

    bn = "W2_Concurrency_Batch"
    b_dir = iso["batches"] / bn
    n_cards = 24
    skus = [f"{1600001 + i:07d}" for i in range(n_cards)]
    rows = [_card_row(s, player=f"Initial {i}", Scan_Order=str(i + 1), needs_review="True") for i, s in enumerate(skus)]
    _write_manifest(b_dir, rows)
    for s in skus:
        _make_img(b_dir / f"{s}_F.jpg", (60, 90, 160))
        _make_img(b_dir / f"{s}_B.jpg", (210, 210, 210))

    # Single-thread <15ms latency check on `fast_deep_dive_save` (warm 1 call, measure 10 saves)
    rah.fast_deep_dive_save(
        skus[0],
        {"batch_name": bn, "target_type": "batch", "outer_box": [0.04, 0.04, 0.92, 0.92], "inner_box": [0.09, 0.09, 0.82, 0.82]},
    )
    dd_ms = []
    for k_lat in range(10):
        t_dd0 = time.perf_counter()
        r_lat = rah.fast_deep_dive_save(
            skus[k_lat],
            {"batch_name": bn, "target_type": "batch", "outer_box": [0.05, 0.05, 0.90, 0.90], "inner_box": [0.10, 0.10, 0.80, 0.80]},
        )
        dd_ms.append((time.perf_counter() - t_dd0) * 1000.0)
        assert r_lat.get("ok") is True
    assert sorted(dd_ms)[len(dd_ms) // 2] < 15.0, f"fast_deep_dive_save median >=15ms: {dd_ms}"

    stop = threading.Event()
    torn: list[str] = []

    def _reader() -> None:
        man = b_dir / "Batch_Inventory_Manifest.csv"
        while not stop.is_set():
            try:
                parsed = list(csv.reader(io.StringIO(man.read_text(encoding="utf-8-sig"))))
            except PermissionError:
                continue
            except Exception as exc:  # pragma: no cover - diagnostic
                torn.append(f"parse: {exc}")
                continue
            if len(parsed) != n_cards + 1:
                torn.append(f"rows={len(parsed)}")
                continue
            hdr = len(parsed[0])
            if any(len(r) != hdr for r in parsed[1:]):
                torn.append("column misalignment")

    readers = [threading.Thread(target=_reader, daemon=True) for _ in range(3)]
    for t in readers:
        t.start()

    expected: dict[str, tuple[str, str]] = {}
    guard = threading.Lock()

    def _writer(i: int) -> None:
        sku = skus[i]
        mode = i % 4
        if mode == 0:
            val = f"Deferred_{i}"
            r = rah.fast_deferred_batch_update(
                b_dir, bn, [{"SKU": sku, "Player": val, "Needs_Review": "False"}],
                get_checklist_df_fn=lambda _s: None, apply_to_stack=False,
            )
            assert r.get("ok") is True, r
            with guard:
                expected[sku] = ("Player", val)
        elif mode == 1:
            r = rah.fast_confirm_batch_cards(b_dir, bn, [{"SKU": sku}], apply_to_stack=False)
            assert r.get("ok") is True, r
            with guard:
                expected[sku] = ("Needs_Review", "False")
        elif mode == 2:
            val = f"DeepDive_{i}"
            r = rah.fast_deep_dive_save(
                sku,
                {"batch_name": bn, "target_type": "batch", "Player": val, "outer_box": [0.05, 0.05, 0.90, 0.90], "inner_box": [0.10, 0.10, 0.80, 0.80]},
            )
            assert r.get("ok") is True, r
            with guard:
                expected[sku] = ("Player", val)
        else:
            r = bp.patch_stage2_manifest_for_sku(
                b_dir, sku, status="done",
                grade_fields={"Est_PSA": "9", "Est_BGS": "9.5", "Centering_LR": "51/49", "Centering_TB": "50/50"},
            )
            assert r.get("ok") is True, r
            with guard:
                expected[sku] = ("Est_PSA", "9")

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for f in [pool.submit(_writer, i) for i in range(n_cards)]:
                f.result(timeout=60)
    finally:
        stop.set()
        for t in readers:
            t.join(timeout=5)

    assert not torn, f"Torn/misaligned manifest reads: {torn[:5]}"
    final = {r["SKU"]: r for r in _read_manifest(b_dir)}
    assert len(final) == n_cards
    lost = [(s, c, v, final[s].get(c)) for s, (c, v) in expected.items() if str(final[s].get(c) or "") != v]
    assert not lost, f"Lost concurrent edits: {lost}"
    leftovers = [p.name for p in b_dir.iterdir() if p.name.endswith(".tmp")]
    assert not leftovers, f"Leftover temp files: {leftovers}"


# ==============================================================================
# 5. TWO-PHASE COMMIT: MID-COMMIT FAULT ROLLS BACK EVERY MOVED IMAGE + INVENTORY UNCHANGED
# ==============================================================================
def test_commit_mid_fault_rolls_back_images_and_leaves_inventory_untouched(iso):
    import Core.commit_pipeline as cp

    sample = _sample_live_inventory(120).copy()
    sample.to_csv(iso["inv"], index=False, encoding="utf-8-sig")
    inv_bytes_before = iso["inv"].read_bytes()

    bn = "W2_Rollback_Fault"
    b_dir = iso["batches"] / bn
    rows = []
    for i in range(4):
        s = f"{1700001 + i:07d}"
        _make_img(b_dir / f"{s}_F.jpg", (90, 130, 170))
        _make_img(b_dir / f"{s}_B.jpg", (210, 210, 210))
        rows.append(_card_row(s, set_name="2025 W2 Rollback Set", player=f"Rollback {i}", Scan_Order=str(i + 1)))
    _write_manifest(b_dir, rows)

    def _faulty(pos: int, _tot: int, _rec: dict) -> None:
        if pos == 3:
            raise RuntimeError("Injected mid-commit disk fault")

    raised = False
    try:
        res = cp.commit_batches([bn], move_images=True, wait_phase2=True, recalculate_sales_strategy=False, progress_cb=_faulty)
        raised = not bool(res.get("success"))
    except RuntimeError as exc:
        raised = "Injected mid-commit disk fault" in str(exc)
    assert raised, "Injected fault was swallowed and the commit reported success"

    for r in rows:
        assert (b_dir / r["Front_File"]).is_file(), f"Not rolled back: {r['Front_File']}"
        assert (b_dir / r["Back_File"]).is_file(), f"Not rolled back: {r['Back_File']}"
    leaked = [p for p in iso["reviewed"].rglob("*") if p.is_file() and p.suffix.lower() in (".jpg", ".png", ".webp")]
    assert not leaked, f"Partial copies left in _My_Collection: {leaked}"
    assert iso["inv"].read_bytes() == inv_bytes_before
    assert not (b_dir / "_COMMITTED.lock").exists()


# ==============================================================================
# 6. _Parked_Unknowns PREVIEW-ONLY PARTIAL COMMIT (webp -> real image) + SCHEMA SAFETY
# ==============================================================================
def test_parked_unknowns_preview_only_partial_commit_materializes_real_images(iso):
    import Core.commit_pipeline as cp

    sample = _sample_live_inventory(60).copy()
    sample["W2_Extra_Custom_Col"] = "x"
    sample.to_csv(iso["inv"], index=False, encoding="utf-8-sig")
    n_before = len(sample)

    live_parked = _sample_live_parked_rows(4)
    p_dir = iso["batches"] / "_Parked_Unknowns"
    prev_dir = p_dir / "_previews"
    rows = []
    for i in range(4):
        s = f"{1800001 + i:07d}"
        src = dict(live_parked[i]) if i < len(live_parked) else {}
        ready = i < 2
        row = _card_row(
            s,
            set_name=(src.get("Set") or "2024 Topps Chrome") if ready else "Unknown Set",
            player=(src.get("Player") or f"Parked Player {i}") if ready else "Unknown Card",
            needs_review="False" if ready else "True",
            unknown="False" if ready else "True",
            Original_Batch=src.get("Original_Batch") or "W2_Original_Batch",
            Parked_At=src.get("Parked_At") or "2026-12-07 06:00:00",
            Parked_Note="w2 preview-only",
            Scan_Order=str(i + 1),
        )
        if ready and str(row["Set"]).strip().lower().startswith("unknown"):
            row["Set"] = "2024 Topps Chrome"
        if ready and str(row["Player"]).strip().lower().startswith("unknown"):
            row["Player"] = f"Parked Player {i}"
        rows.append(row)
        # ONLY preview webps exist (mirrors the real-world `_Parked_Unknowns` state found in the hunt)
        _make_img(prev_dir / f"{s}_F.webp", (40 + i * 30, 100, 180), fmt="WEBP")
        _make_img(prev_dir / f"{s}_B.webp", (220, 220, 215), fmt="WEBP")
    _write_manifest(p_dir, rows)

    res = cp.commit_batches(["_Parked_Unknowns"], move_images=True, wait_phase2=True, recalculate_sales_strategy=False,
                            commit_ready_only=True)
    assert res.get("success") is True, res
    committed = {str(s) for s in (res.get("skus") or [])}
    assert committed == {rows[0]["SKU"], rows[1]["SKU"]}
    assert not (p_dir / "_COMMITTED.lock").exists()

    remaining = {r["SKU"] for r in _read_manifest(p_dir)}
    assert remaining == {rows[2]["SKU"], rows[3]["SKU"]}

    for s in committed:
        mats = [p for p in iso["reviewed"].rglob(f"*{s}*_F.*") if p.is_file()]
        assert len(mats) == 1 and mats[0].stat().st_size > 200, f"No materialized front image for parked SKU {s}"
        with Image.open(mats[0]) as im:
            assert im.size[0] > 0

    inv_after = pd.read_csv(iso["inv"], dtype=str, keep_default_na=False)
    assert len(inv_after) == n_before + 2
    assert "W2_Extra_Custom_Col" in inv_after.columns
    new_rows = inv_after[inv_after["SKU"].isin(committed)]
    assert len(new_rows) == 2
    assert all(str(v).strip() for v in new_rows["Front_File"]), "Committed parked rows lost their Front_File"
    nan_cells = int(inv_after.apply(lambda s: s.astype(str).str.strip().str.lower().isin(["nan", "<na>"])).sum().sum())
    assert nan_cells == 0


# ==============================================================================
# 7. MULTIFEED QUARANTINE SIDECAR MANIFEST -> LIST -> DELETE (prunes sidecar) ON REAL/SYNTHETIC PAIRS
# ==============================================================================
def test_quarantine_sidecar_manifest_list_and_delete_prunes_sidecar(iso):
    import Core.global_scan_queue as gsq

    q_base = iso["batches"] / "_Quarantine_Multifeeds"
    q_dir = q_base / "W2_Batch"
    q_dir.mkdir(parents=True, exist_ok=True)

    real_pairs: list[tuple[Path, Path]] = []
    if _LIVE_QUAR.is_dir():
        try:
            for sub in sorted(_LIVE_QUAR.iterdir()):
                if not sub.is_dir():
                    continue
                for fp in sorted(sub.glob("*_F.*")):
                    bp_ = fp.with_name(fp.name.replace("_F.", "_B."))
                    if bp_.is_file() and fp.stat().st_size < 30_000_000:
                        real_pairs.append((fp, bp_))
                    if len(real_pairs) >= 2:
                        break
                if len(real_pairs) >= 2:
                    break
        except OSError:
            real_pairs = []

    entries = []
    for i in range(2):
        f_name, b_name = f"PS_{i + 1:04d}_F.jpg", f"PS_{i + 1:04d}_B.jpg"
        if i < len(real_pairs):
            (q_dir / f_name).write_bytes(real_pairs[i][0].read_bytes())  # read-only copy of a real quarantined scan
            (q_dir / b_name).write_bytes(real_pairs[i][1].read_bytes())
        else:
            _make_img(q_dir / f_name, (180, 140, 90), size=(300, 320))
            _make_img(q_dir / b_name, (180, 140, 90), size=(300, 320))
        entries.append(
            {
                "id": f"W2_Batch::{f_name}",
                "batch_name": "W2 Batch",
                "front_file": f_name,
                "back_file": b_name,
                "reason": "w2_sidecar_reason",
                "signals": ["aspect_ratio_compressed"],
                "confidence": 0.91,
                "quarantined_at": "2026-12-07T06:00:00",
            }
        )
    sidecar = q_base / ".W2_Batch_quarantine_manifest.json"
    sidecar.write_text(json.dumps(entries), encoding="utf-8")

    listed = gsq.list_quarantined_multifeeds(batches_dir=iso["batches"], db_path=iso["q_db"])
    items = {it["id"]: it for it in listed["items"]}
    assert set(items) == {e["id"] for e in entries}
    assert all(it["reason"] == "w2_sidecar_reason" for it in items.values()), "Sidecar manifest metadata ignored"

    res_del = gsq.delete_quarantined_multifeeds(
        [entries[0]["id"]], batches_dir=iso["batches"], archive_dir=iso["archive"], permanent=False, db_path=iso["q_db"],
    )
    assert res_del["ok"] is True and res_del["deleted_count"] == 1
    kept = json.loads(sidecar.read_text(encoding="utf-8"))
    assert [e["id"] for e in kept] == [entries[1]["id"]]

    res_del2 = gsq.delete_quarantined_multifeeds(
        [entries[1]["id"]], batches_dir=iso["batches"], archive_dir=iso["archive"], permanent=False, db_path=iso["q_db"],
    )
    assert res_del2["deleted_count"] == 1
    assert not sidecar.exists(), "Empty sidecar manifest not pruned"
    assert gsq.list_quarantined_multifeeds(batches_dir=iso["batches"], db_path=iso["q_db"])["items"] == []


# ==============================================================================
# 8. ATOMIC WRITES ON READ-ONLY TARGETS, ACCENT FOLDING, MEMORY PURGE & UPDATER ISOLATION
# ==============================================================================
def test_atomic_write_readonly_target_accent_fold_memory_purge_and_updater(iso, monkeypatch):
    import Core.config as cfg
    import Core.memory_manager as mm
    import updater

    # 8a. `atomic_write_text` succeeds even if the target carries FILE_ATTRIBUTE_READONLY (WinError 5 path)
    tgt = iso["tmp"] / "ro_target.json"
    tgt.write_text("{}", encoding="utf-8")
    os.chmod(tgt, stat.S_IREAD)
    try:
        cfg.atomic_write_text(tgt, json.dumps({"ok": True}), encoding="utf-8")
        assert json.loads(tgt.read_text(encoding="utf-8")) == {"ok": True}
    finally:
        os.chmod(tgt, stat.S_IREAD | stat.S_IWRITE)
    assert not [p for p in iso["tmp"].iterdir() if p.name.startswith("ro_target") and p.name.endswith(".tmp")]

    # 8b. Non-NFKD stroke / ligature / Cyrillic homoglyph folding for checklist matching
    assert cfg.norm("Bjørn Łukasz") == cfg.norm("Bjorn Lukasz")
    assert cfg.norm("Œuvre Straße") == cfg.norm("OEuvre Strasse")
    assert cfg.norm("J\u0435sus Luzardo") == cfg.norm("Jesus Luzardo")  # Cyrillic 'е'
    assert cfg.strip_accents("José Ramírez") == "Jose Ramirez"
    assert cfg.strip_accents("Plain ASCII") == "Plain ASCII"

    # 8c. Full-cold memory purge clears pipeline RAM caches without touching disk outside tmp
    purge = mm.purge_memory(mode="full_cold", clear_disk_temp=False)
    assert purge.get("ok") is True

    # 8d. Updater registry atomic save + archive isolation stay 100% inside tmp_path
    upd_dir = iso["tmp"] / "Updates"
    monkeypatch.setattr(updater, "UPDATES_DIR", upd_dir, raising=False)
    monkeypatch.setattr(updater, "SNAPSHOTS_DIR", upd_dir / ".snapshots", raising=False)
    monkeypatch.setattr(updater, "REGISTRY_FILE", upd_dir / "version_registry.json", raising=False)
    monkeypatch.setattr(updater, "VERIFIED_BACKUPS_DIR", iso["tmp"] / ".verified_backups", raising=False)
    monkeypatch.setattr(updater, "ARCHIVE_UPDATES_PACKAGES_DIR", iso["archive"] / "Updates" / "Packages", raising=False)
    monkeypatch.setattr(updater, "ARCHIVE_UPDATES_SNAPSHOTS_DIR", iso["archive"] / "Updates" / "Snapshots", raising=False)

    def _hammer(i: int) -> None:
        updater.save_version_registry({"current_release_version": f"0.29.0-beta.{i}", "applied_packages": [], "history": []})

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(_hammer, range(12)))
    reg = json.loads((upd_dir / "version_registry.json").read_text(encoding="utf-8"))
    assert reg["current_release_version"].startswith("0.29.0-beta.")
    assert not [p for p in upd_dir.iterdir() if p.name.endswith(".tmp")]

    arc_res = updater.archive_old_updates(keep_recent=5)
    assert isinstance(arc_res, dict) and "archived_packages" in arc_res


# ==============================================================================
# 9. PDF/PAIR DISCOVERY + SCOPE BUILDER COMBOS + ASYNC STAGING + P1/P2/P3 PREEMPTION + PAUSE/RESUME
# ==============================================================================
def test_pdf_discovery_scope_builder_async_staging_p1_p2_p3_preemption_and_pause_resume(iso, monkeypatch):
    import Core.batch_processor as bp
    import Core.database as db
    import Core.global_scan_queue as gsq
    import Core.scope_filters as sf
    import Core.scope_staging as ss

    monkeypatch.setattr(ss, "get_assignments_path", lambda: iso["data"] / "batch_scope_assignments.json", raising=False)

    # Create Batch A with 3 JPEG pairs + 1 multi-page PDF unit, and Batch B with 3 JPEG pairs
    b_a = iso["input"] / "W2_Mixed_PDF_And_Pairs"
    b_b = iso["input"] / "W2_Scoped_Pairs"
    for i in range(1, 4):
        _make_img(b_a / f"TL_{i:04d}_F.jpg", (55, 115, 195), size=(232, 312))
        _make_img(b_a / f"TL_{i:04d}_B.jpg", (230, 230, 225), size=(232, 312))
        _make_img(b_b / f"PS_{i:04d}_F.jpg", (70, 130, 200), size=(232, 312))
        _make_img(b_b / f"PS_{i:04d}_B.jpg", (232, 232, 228), size=(232, 312))

    # Multi-page PDF (2 pages = front + back) saved via Pillow PDF writer
    p_front = Image.new("RGB", (232, 312), (60, 120, 210))
    p_back = Image.new("RGB", (232, 312), (235, 235, 230))
    pdf_path = b_a / "Card_0004_Duplex.pdf"
    p_front.save(pdf_path, "PDF", save_all=True, append_images=[p_back])

    units_a, orphans_a = bp.pair_scan_folder_inputs(b_a)
    assert len(orphans_a) == 0
    assert {u.unit_type for u in units_a} == {"jpg_pair", "pdf"} and len(units_a) == 4

    # Exercise Scope Builder filter combinations (sport, year, set, mode, fast_id_only, CardSight flag, preset)
    root_df, pmap, _, prmap = db.load_master_checklist(iso["data"] / "Master_Checklist.csv")
    for rules in (
        [{"set": "2024 Topps Chrome", "mode": "all"}],
        [{"set": "2024 Topps Chrome", "mode": "base_only"}],
        [{"set": "2024 Topps Chrome", "sport": "Baseball", "year": "2024", "mode": "all"}],
    ):
        norm_r = sf.normalize_scope_filters(scope_filters=rules)
        sc_df, _ = sf.compile_scoped_checklist(root_df, scope_filters=norm_r, parallels_map=pmap, print_run_map=prmap)
        assert len(sc_df) >= 1

    st_asg, res_asg = ss.assign_batch_scopes(
        {
            "batch_names": ["W2_Mixed_PDF_And_Pairs", "W2_Scoped_Pairs"],
            "scope_mode": "scoped",
            "scope_filters": [{"set": "2024 Topps Chrome", "mode": "all"}],
            "preset_name": "2024 Baseball Preset",
            "fast_id_only": True,
            "enable_cardsight_fallback": False,
            "auto_split_flatbed": True,
        }
    )
    assert st_asg == 200 and res_asg["ok"] is True
    st_ro, res_ro = ss.reorder_scoped_batches({"ordered_batch_names": ["W2_Scoped_Pairs", "W2_Mixed_PDF_And_Pairs"]})
    assert st_ro == 200 and res_ro["ok"] is True

    # Async staging of the 3-pair batch + P1/P2/P3 lane preemption + pause/resume
    specs = [
        {
            "batch_name": "W2_Scoped_Pairs",
            "folder_path": str(b_b),
            "batting_order": 1,
            "scope_mode": "scoped",
            "scope_filters": [{"set": "2024 Topps Chrome", "mode": "all"}],
            "fast_id_only": True,
        }
    ]
    sess = gsq.start_async_staging_session(specs, db_path=iso["q_db"], auto_spawn_workers=False)
    gsq.wait_for_active_staging(timeout=15.0, db_path=iso["q_db"], staging_job_id=sess.get("staging_job_id"))

    conn = gsq._open_queue_db(iso["q_db"])
    try:
        ids = [r["item_id"] for r in conn.execute("SELECT item_id FROM scan_card_items ORDER BY scan_index ASC").fetchall()]
        assert len(ids) == 3
        conn.execute("UPDATE scan_card_items SET priority_lane = 3 WHERE item_id = ?", (ids[0],))
        conn.execute("UPDATE scan_card_items SET priority_lane = 2 WHERE item_id = ?", (ids[1],))
        conn.execute("UPDATE scan_card_items SET priority_lane = 1 WHERE item_id = ?", (ids[2],))
    finally:
        conn.close()

    # Pause blocks claiming / marks summary paused; resume clears pause cleanly
    st_p, _ = ss.pause_scoped_queue({"db_path": str(iso["q_db"])})
    assert st_p == 200 and gsq.get_active_queue_summary(iso["q_db"])["is_paused"] is True
    st_r, _ = ss.resume_scoped_queue({"db_path": str(iso["q_db"]), "auto_spawn_workers": False})
    assert st_r == 200 and gsq.get_active_queue_summary(iso["q_db"])["is_paused"] is False

    c1 = gsq.claim_next_micro_slice("slot_1", os.getpid(), slice_size=1, db_path=iso["q_db"])
    c2 = gsq.claim_next_micro_slice("slot_1", os.getpid(), slice_size=1, db_path=iso["q_db"])
    c3 = gsq.claim_next_micro_slice("slot_1", os.getpid(), slice_size=1, db_path=iso["q_db"])
    assert c1 and c2 and c3
    assert [int(c1["items"][0]["priority_lane"]), int(c2["items"][0]["priority_lane"]), int(c3["items"][0]["priority_lane"])] == [1, 2, 3]


# ==============================================================================
# 10. MULTIFEED QUARANTINE RESTORE (UNCOMMITTED + COMMITTED `_Restored` + WHITELIST + WORKER WAKE)
# ==============================================================================
def test_quarantine_restore_uncommitted_and_committed_batches_with_whitelist_and_worker_wake(iso, monkeypatch):
    import cli
    import Core.global_scan_queue as gsq

    # Record `Committed_Hist_Batch` inside v0.24 `Data/Inventory_Management/Inventory.csv`
    pd.DataFrame([{"SKU": "1000900", "Player": "Committed Card", "Source_Batch": "Committed_Hist_Batch"}]).to_csv(
        iso["inv"], index=False, encoding="utf-8-sig"
    )
    # Create active uncommitted batch directory in `Batches/`
    (iso["batches"] / "Active_Uncommitted_Batch").mkdir(parents=True, exist_ok=True)

    q_base = iso["batches"] / "_Quarantine_Multifeeds"
    for b_nm, fn_prefix in (("Active_Uncommitted_Batch", "PS_0010"), ("Committed_Hist_Batch", "TL_0020")):
        qd = q_base / b_nm
        _make_img(qd / f"{fn_prefix}_F.jpg", (70, 120, 190), size=(232, 312))
        _make_img(qd / f"{fn_prefix}_B.jpg", (225, 225, 220), size=(232, 312))

    woke = {"calls": 0}
    monkeypatch.setattr(
        cli,
        "ensure_global_scan_queue_workers",
        lambda **kw: (woke.__setitem__("calls", woke["calls"] + 1) or {"ok": True, "workers_started": 1}),
    )

    items = gsq.list_quarantined_multifeeds(batches_dir=iso["batches"], db_path=iso["q_db"])["items"]
    assert len(items) == 2

    res = gsq.restore_quarantined_multifeeds(
        [it["id"] for it in items],
        batches_dir=iso["batches"],
        input_dir=iso["input"],
        inventory_path=iso["inv"],
        db_path=iso["q_db"],
        start_workers=True,
    )
    assert res["ok"] is True and res["restored_count"] == 2
    assert woke["calls"] == 1, "restore_quarantined_multifeeds(start_workers=True) must wake global scan queue workers"
    assert set(res["target_batches"]) == {"Active_Uncommitted_Batch", "Committed_Hist_Batch_Restored"}
    assert (iso["input"] / "Active_Uncommitted_Batch" / ".multifeed_whitelist.json").is_file()
    assert (iso["input"] / "Committed_Hist_Batch_Restored" / ".multifeed_whitelist.json").is_file()


# ==============================================================================
# 11. REPROCESS FROM SCRATCH (`_Parked_Unknowns` + `keep_manual_overrides`) + SMART COMMIT + POST-COMMIT STAGE-2
# ==============================================================================
def test_reprocess_parked_unknowns_smart_commit_sqlite_cleanup_and_postcommit_stage2(iso, monkeypatch):
    import Core.batch_processor as bp
    import Core.commit_pipeline as cp
    import Core.global_scan_queue as gsq
    import Core.review_api_helpers as rah
    import Core.scope_staging as ss
    import Core.vision_grader as vg

    sample = _sample_live_inventory(40).copy()
    sample.to_csv(iso["inv"], index=False, encoding="utf-8-sig")

    # 11a. `_Parked_Unknowns` in-place reprocess with `keep_manual_overrides=True` vs `False`
    p_dir = iso["batches"] / "_Parked_Unknowns"
    p_rows = [
        _card_row("1850001", set_name="2024 Topps Chrome", player="Manual Locked Player", Manual_Override="True",
                  Holder_Type="Toploader", Original_Batch="Orig_A", Parked_At="2026-12-07 05:00:00", Parked_Note="manual"),
        _card_row("1850009", set_name="Unknown Set", player="Unknown Card", needs_review="True", unknown="True",
                  Holder_Type="Penny Sleeve", Original_Batch="Orig_B", Parked_At="2026-12-07 05:05:00", Parked_Note="auto"),
    ]
    for pr in p_rows:
        _make_img(p_dir / pr["Front_File"], (60, 110, 185))
        _make_img(p_dir / pr["Back_File"], (220, 220, 215))
    _write_manifest(p_dir, p_rows)
    rah.save_batch_items_metadata(p_dir, {"1850001": {"sku": "1850001", "manual_override": True, "centering_manual_override": True}})

    reid_calls: list[dict[str, Any]] = []

    def _fake_reidentify(b_dir_arg, **kw):
        df_in = pd.read_csv(Path(b_dir_arg) / "Batch_Inventory_Manifest.csv", dtype=str, keep_default_na=False)
        reid_calls.append({"target_mode": kw.get("target_mode"), "selected_skus": list(kw.get("selected_skus") or [])})
        return df_in, len(df_in), {}

    monkeypatch.setattr(vg, "reidentify_batch_cards", _fake_reidentify)

    st_keep, res_keep = ss.reprocess_batch_from_scratch(
        {"batch_name": "_Parked_Unknowns", "keep_manual_overrides": True, "db_path": str(iso["q_db"])}
    )
    assert st_keep == 200 and res_keep["ok"] is True
    assert res_keep["preserved_manual_overrides"] == 1
    assert reid_calls[-1] == {"target_mode": "selected", "selected_skus": ["1850009"]}, reid_calls
    after_keep = {r["SKU"]: r for r in _read_manifest(p_dir)}
    assert after_keep["1850001"]["Player"] == "Manual Locked Player"
    assert after_keep["1850001"]["Holder_Type"] == "Toploader"
    assert after_keep["1850009"]["Holder_Type"] == "Penny Sleeve"
    assert after_keep["1850009"]["Original_Batch"] == "Orig_B"

    st_clean, res_clean = ss.reprocess_batch_from_scratch(
        {"batch_name": "_Parked_Unknowns", "keep_manual_overrides": False, "db_path": str(iso["q_db"])}
    )
    assert st_clean == 200 and res_clean["preserved_manual_overrides"] == 0
    meta_clean = rah.load_batch_items_metadata(p_dir)
    assert not meta_clean.get("1850001", {}).get("manual_override")

    # 11b. Smart Commit (`auto_park_holdouts=True`) + SQLite `_remove_parked_skus_from_queue_db` + Post-Commit Stage-2
    bn = "W2_Smart_Commit_Batch"
    b_dir = iso["batches"] / bn
    c_rows = [
        _card_row("1860001", set_name="2024 Topps Chrome", player="Ready Commit Hero"),
        _card_row("1860002", set_name="Unknown Set", player="Unknown Holdout", needs_review="True", unknown="True"),
    ]
    for cr in c_rows:
        _make_img(b_dir / cr["Front_File"], (80, 130, 200))
        _make_img(b_dir / cr["Back_File"], (225, 225, 220))
    _write_manifest(b_dir, c_rows)

    db = gsq.init_queue_db(iso["q_db"])
    conn = gsq._open_queue_db(db)
    try:
        conn.execute(
            "INSERT INTO scan_batches (batch_name, batting_order, status, total_cards, created_at, updated_at) "
            "VALUES (?, 1, 'READY_FOR_REVIEW', 2, ?, ?)",
            (bn, time.time(), time.time()),
        )
        for idx_s, sk_s in enumerate(("1860001", "1860002")):
            conn.execute(
                "INSERT INTO scan_card_items (batch_name, batting_order, scan_index, preassigned_sku, source_key, status) "
                "VALUES (?, 1, ?, ?, ?, 'done')",
                (bn, idx_s, sk_s, f"k_{sk_s}"),
            )
    finally:
        conn.close()

    res_cm = cp.commit_batches([bn], move_images=True, wait_phase2=True, recalculate_sales_strategy=False, auto_park_holdouts=True)
    assert res_cm["success"] is True and res_cm["committed_cards"] == 1 and res_cm["parked_cards"] == 1

    conn_chk = sqlite3.connect(str(db))
    try:
        rem_q = [r[0] for r in conn_chk.execute("SELECT preassigned_sku FROM scan_card_items WHERE batch_name=?", (bn,)).fetchall()]
    finally:
        conn_chk.close()
    assert "1860002" not in rem_q, "Parked holdout SKU was not purged from scan_card_items!"

    # Post-commit Stage-2/Stage-3 `slot_polish_1..2` grading handoff on committed SKU `1860001`
    monkeypatch.setattr(
        vg,
        "estimate_card_pregrade",
        lambda *_a, **_kw: {
            "Est_Grade": "PSA 10 (Gem Mint)",
            "Est_PSA": "10",
            "Est_BGS": "9.5",
            "Centering_LR": "50/50",
            "Centering_TB": "50/50",
            "Sub_Centering": "10.0",
            "Sub_Corners": "9.5",
            "Sub_Edges": "9.5",
            "Sub_Surface": "9.5",
            "Grading_Notes": "Post-commit polish ok",
        },
    )
    monkeypatch.setattr(gsq, "ensure_stage2_polish_workers", lambda *a, **kw: {"ok": True, "workers_started": 0}, raising=False)
    enq_s3 = gsq.enqueue_committed_skus_for_stage3(["1860001"], batch_name="Committed_Inventory", db_path=db)
    assert "1860001" in (enq_s3.get("matched_skus") or [])
    conn_s3 = sqlite3.connect(str(db))
    try:
        s3_rows = [r[0] for r in conn_s3.execute("SELECT sku FROM stage2_polish_queue WHERE sku=?", ("1860001",)).fetchall()]
    finally:
        conn_s3.close()
    assert enq_s3["enqueued"] >= 1 or "1860001" in s3_rows, f"1860001 not queued in stage2_polish_queue: {enq_s3}"
    s2_res = bp.run_stage2_polish_for_sku(b_dir, "1860001", write_corners=True)
    assert s2_res["ok"] is True and s2_res.get("committed_inventory") is True

    inv_df = pd.read_csv(iso["inv"], dtype=str, keep_default_na=False)
    row_186 = inv_df[inv_df["SKU"] == "1860001"].iloc[0]
    assert row_186["Est_PSA"] == "10" and row_186["Corners_File"].endswith("_C.jpg")

