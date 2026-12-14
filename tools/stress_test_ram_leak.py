from __future__ import annotations

"""
tools/stress_test_ram_leak.py — Isolated Phase A RAM-Leak & /api/batches Latency Stress Test.

Runs 100% inside `%TEMP%/tabulas_sandbox_env` (never touches live C:/D:/F: user data).
Asserts:
  1. Net `private_mb` drift across 50 iterations of batch discovery + checklist mtime reloads
     + taxonomy enrichment + CID indexing + canonical set lookup + parallel-options < 30.0 MB.
  2. p95 `_discover_uncommitted_batches` latency on 500 cards < 0.50 s.
"""

import csv
import gc
import json
import os
import shutil
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _build_synthetic_sandbox(root: Path) -> dict[str, Path]:
    data_dir = root / "Data"
    chk_dir = data_dir / "Checklists_and_Resources"
    set_chk_dir = chk_dir / "Set_Checklists"
    inv_dir = data_dir / "Inventory_Management"
    cache_chk = root / "Cache" / "Checklists"
    cache_sys = root / "Cache" / "System"
    logs_dir = root / "Logs" / "Logs"
    batches_dir = root / "Set_Library" / "Unprocessed_Cards" / "Batches"
    ref_dir = root / "Set_Library" / "Reference_Library"
    vault_dir = root / "Test_Vault"

    for d in (chk_dir, set_chk_dir, inv_dir, cache_chk, cache_sys, logs_dir, batches_dir, ref_dir, vault_dir):
        d.mkdir(parents=True, exist_ok=True)

    # 1. TCDB_Set_Directory.csv (10 sets)
    dir_csv = chk_dir / "TCDB_Set_Directory.csv"
    sets = [f"2026 Topps Test Set {i}" for i in range(10)]
    with open(dir_csv, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["Set_Name", "SID", "Sport", "Year", "Manufacturer"])
        w.writeheader()
        for idx, sn in enumerate(sets):
            w.writerow({"Set_Name": sn, "SID": f"9900{idx}", "Sport": "Baseball", "Year": "2026", "Manufacturer": "Topps"})

    subsets = [
        "Base", "Rainbow Foil", "Gold /2026", "Blue Foil /999", "Green Foil /499",
        "Orange Foil /299", "Red Foil /199", "Black /75", "Gold /50", "Pink /25",
        "Stars of the MLB", "Stars of the MLB Crackle Foil",
    ]

    # 1b. Set_Checklists/<Set>.csv (matching production per-set checklist layout)
    for sn in sets:
        sc_p = set_chk_dir / f"{sn.replace(' ', '_')}.csv"
        with open(sc_p, "w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(
                fh,
                fieldnames=["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes", "TCDB_CID"],
            )
            w.writeheader()
            for sub in subsets[:4]:
                for cnum in range(1, 51):
                    w.writerow({
                        "Set": sn,
                        "Subset": sub,
                        "Card Number": str(cnum),
                        "Player": f"Player {cnum}",
                        "Team": "Test Team",
                        "Print Run": "50" if "/50" in sub else "",
                        "Attributes": "",
                        "TCDB_CID": str(500000 + cnum),
                    })

    # 2. Master_Checklist.csv (25,000 rows: 10 sets x 12 subsets x ~208 cards)
    master_csv = chk_dir / "Master_Checklist.csv"
    with open(master_csv, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(
            fh,
            fieldnames=["Set", "Subset", "Card Number", "Player", "Team", "Print Run", "Attributes", "TCDB_CID"],
        )
        w.writeheader()
        cid = 100000
        for sn in sets:
            for sub in subsets:
                pr = "50" if "/50" in sub else ("2026" if "/2026" in sub else "")
                attr = "SN" if pr else ""
                for cnum in range(1, 209):
                    cid += 1
                    w.writerow({
                        "Set": sn,
                        "Subset": sub,
                        "Card Number": str(cnum),
                        "Player": f"Player {cnum}",
                        "Team": "Test Team",
                        "Print Run": pr,
                        "Attributes": attr,
                        "TCDB_CID": str(cid),
                    })

    # 3. Set_Pack_Odds.json
    pack_odds_json = chk_dir / "Set_Pack_Odds.json"
    po_sets = {}
    for sn in sets:
        po_sets[sn.casefold()] = {
            "set_name": sn,
            "source": "synthetic",
            "subsets": {
                sub.casefold(): {
                    "subset_name": sub,
                    "subset_tier": 0 if sub == "Base" else (3 if sub == "Stars of the MLB" else 2),
                    "est_print_run": 500000 if sub == "Base" else 500,
                    "rarity_rank": idx + 1,
                }
                for idx, sub in enumerate(subsets)
            },
        }
    pack_odds_json.write_text(json.dumps({"schema_version": 1, "sets": po_sets}), encoding="utf-8")

    # 4. 500-card uncommitted batch
    b_dir = batches_dir / "Stress_Batch_500"
    b_dir.mkdir(parents=True, exist_ok=True)
    man_p = b_dir / "Batch_Inventory_Manifest.csv"
    cols = [
        "SKU", "Set", "Subset_Parallel", "Card_Number", "Player", "Team",
        "Print_Run", "Attributes", "Needs_Review", "Review_Reason", "OCR_Signals",
        "Front_File", "Back_File", "Corners_File",
    ]
    with open(man_p, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for i in range(500):
            sn = sets[i % len(sets)]
            sub = subsets[i % len(subsets)]
            cnum = (i % 208) + 1
            sku = f"900{i:04d}"
            w.writerow({
                "SKU": sku,
                "Set": sn,
                "Subset_Parallel": sub,
                "Card_Number": f"#{cnum}",
                "Player": f"Player {cnum}",
                "Team": "Test Team",
                "Print_Run": "50" if "/50" in sub else "",
                "Attributes": "RC",
                "Needs_Review": "True" if i % 5 == 0 else "False",
                "Review_Reason": "parallel_ambiguous" if i % 5 == 0 else "",
                "OCR_Signals": "T1_OCR_Lock",
                "Front_File": f"{sku}_F.jpg",
                "Back_File": f"{sku}_B.jpg",
                "Corners_File": f"{sku}_C.jpg",
            })

    return {
        "root": root,
        "data_dir": data_dir,
        "chk_dir": chk_dir,
        "set_chk_dir": set_chk_dir,
        "dir_csv": dir_csv,
        "master_csv": master_csv,
        "pack_odds_json": pack_odds_json,
        "batches_dir": batches_dir,
        "ref_dir": ref_dir,
        "vault_dir": vault_dir,
    }


def main() -> int:
    sandbox_root = Path(tempfile.gettempdir()) / "tabulas_sandbox_env"
    if sandbox_root.exists():
        shutil.rmtree(sandbox_root, ignore_errors=True)
    sandbox_root.mkdir(parents=True, exist_ok=True)

    try:
        paths = _build_synthetic_sandbox(sandbox_root)
        os.environ["CARDS_BASE_DIR"] = str(paths["root"])
        os.environ["TABULAS_SET_LIBRARY_DIR"] = str(paths["root"] / "Set_Library")
        os.environ["TABULAS_TEST_VAULT_DIR"] = str(paths["vault_dir"])

        import Core.config as cfg
        import pandas as pd
        import Core.database as db
        import Core.memory_manager as mm
        import Core.checklist_cleaner as cc
        import Core.pack_odds_engine as po
        import Core.review_api_helpers as rah
        import Core.parallel_inference as pi
        import launch_tabulas_hub as hub

        # Wire isolated paths on modules so zero live files are touched
        cfg.CHECKLIST_DIR = paths["chk_dir"]
        cfg.CHECKLIST_PATH = paths["master_csv"]
        cfg.SET_CHECKLISTS_DIR = paths["set_chk_dir"]
        cfg.MASTER_DIRECTORY_CSV_FILE = paths["dir_csv"]
        cfg.BATCHES_DIR = paths["batches_dir"]
        cfg.REFERENCE_TEMPLATES_DIR = paths["ref_dir"]
        db.CHECKLIST_PATH = paths["master_csv"]
        hub.CHECKLIST_PATH = paths["master_csv"]
        hub.SET_CHECKLISTS_DIR = paths["set_chk_dir"]
        hub.MASTER_DIRECTORY_CSV_FILE = paths["dir_csv"]
        hub.BATCHES_DIR = paths["batches_dir"]

        small_df = pd.read_csv(paths["master_csv"], dtype=str, keep_default_na=False, nrows=5000)

        def _run_one_cycle(iteration: int) -> float:
            t0 = time.perf_counter()
            batches = hub._discover_uncommitted_batches(include_cards_for="Stress_Batch_500")
            dt_batch = time.perf_counter() - t0
            assert batches and len(batches[0]["cards"]) == 500
            assert "subset_options" not in batches[0]["cards"][0]

            # Periodically bump Master_Checklist.csv mtime to exercise cache replacement
            if iteration in (15, 35):
                now_t = time.time() + iteration
                os.utime(paths["master_csv"], (now_t, now_t))

            set_nm = f"2026 Topps Test Set {iteration % 10}"
            set_df, mt_ns = hub._get_cached_checklist_df_and_mtime(set_nm)
            rah.get_set_checklist_cid_index(set_nm, checklist_path=paths["master_csv"], set_checklists_dir=paths["set_chk_dir"])
            cc.build_canonical_set_name_lookup(set_checklists_dir=paths["set_chk_dir"], directory_csv=paths["dir_csv"])
            pi.enrich_checklist_taxonomy_df(small_df, force_recompute=True, inplace=False)
            rah.fast_parallel_options(set_df, set_nm, card_number="1", subset_hint="Gold /50", mtime_ns=mt_ns)
            return dt_batch

        # Warmup 5 iterations
        for i in range(5):
            _run_one_cycle(i)
        gc.collect()
        gc.collect()
        _, priv_before = mm._get_process_memory_mb(os.getpid())
        peak_priv = priv_before

        latencies: list[float] = []
        for i in range(50):
            dt = _run_one_cycle(i + 5)
            latencies.append(dt)
            if (i + 1) % 10 == 0:
                _, cur_priv = mm._get_process_memory_mb(os.getpid())
                peak_priv = max(peak_priv, cur_priv)

        gc.collect()
        gc.collect()
        _, priv_after = mm._get_process_memory_mb(os.getpid())
        drift_mb = round(priv_after - priv_before, 2)
        sorted_lat = sorted(latencies)
        median_s = round(statistics.median(sorted_lat), 4)
        p95_s = round(sorted_lat[int(0.95 * len(sorted_lat)) - 1], 4)
        thr_cnt = len(threading.enumerate())

        print(
            f"RAM_STRESS_RESULT before_private_mb={priv_before:.2f} after_private_mb={priv_after:.2f} "
            f"net_drift_mb={drift_mb:.2f} peak_private_mb={peak_priv:.2f} "
            f"batches_500_median_s={median_s:.4f} batches_500_p95_s={p95_s:.4f} threads={thr_cnt}"
        )
        assert drift_mb < 30.0, f"Net private_mb drift {drift_mb} MB exceeded 30.0 MB threshold!"
        assert p95_s < 0.50, f"500-card _discover_uncommitted_batches p95 {p95_s}s exceeded 0.50s!"
        return 0
    finally:
        shutil.rmtree(sandbox_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
