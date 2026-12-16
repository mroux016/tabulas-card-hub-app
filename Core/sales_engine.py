from __future__ import annotations
# ==============================================================================
# Core/sales_engine.py - PHASE 2 (#7-10): PC/OFFER/SALE TAGGING, CARD-LEVEL
# INVENTORY ROLLUP, LOT/SET/RAINBOW RECOMMENDER, EXPENSES/COGS CALCULATOR &
# HUMAN-WRITTEN BIO / STATS / ACCOLADES LISTING WRITER
# ==============================================================================
import json
import re
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

import numpy as np
import pandas as pd
import requests

__version__ = "0.25.0-beta.1"
__last_updated__ = "2026-11-21 18:45:00"

import Core.config as _cfg
from Core.config import (
    CARD_LEVEL_TARGETS_FILE,
    CHECKLIST_PATH,
    EXPENSES_CSV_COLUMNS,
    EXPENSES_CSV_FILE,
    EXPENSES_PRICING_CONFIG_FILE,
    HOLD_TAG_OPTIONS,
    LISTING_DRAFTS_FILE,
    PLAYER_BIOS_CACHE_FILE,
    RECOMMENDED_LOTS_FILE,
    atomic_write_text,
    canonical_subset_key,
    ensure_directories,
    format_print_run,
    norm,
    strip_accents,
)
from Core.vision_grader import recalculate_dataframe_multi_grader_roi
from Core.rate_learner import get_rate_learner


def _bio_adaptive_get(endpoint: str, url: str, headers: dict, timeout: int = 7):
    learner = get_rate_learner()
    learner.wait_before_request(endpoint)
    t0 = time.time()
    resp = requests.get(url, headers=headers, timeout=timeout)
    el_ms = int((time.time() - t0) * 1000)
    if resp.status_code == 429:
        wait_s, _ = learner.record_rate_limit(endpoint, retry_after_header=resp.headers.get("Retry-After"))
        time.sleep(min(wait_s, 30.0))
        return None
    if resp.status_code in (200, 404):
        learner.record_success(endpoint, elapsed_ms=el_ms, status_code=resp.status_code)
    return resp

LISTING_DRAFTS_COLUMNS = [
    "Draft_ID",
    "Listing_Type",
    "SKU_or_Lot_ID",
    "Set",
    "Subset",
    "Card_Number",
    "Player_or_Bundle",
    "Team",
    "Quantity",
    "Recommended_Price",
    "Platform_Target",
    "SEO_Title_80Char",
    "Description_Body",
    "Front_File",
    "Back_File",
    "Created_At",
]

EXPENSE_CATEGORIES = [
    "Boxes / Packs / Cases (COGS)",
    "Single Card Acquisitions (COGS)",
    "Card Protection & Storage (Sleeves, Toploaders, One-Touch, Boxes)",
    "Shipping Materials (Mailers, Team Bags, Tape, Labels)",
    "Equipment & Software (Scanner, Printer, Thermal Labels)",
    "Grading & Authentication Fees",
    "Other / Miscellaneous",
]

SET_BLURBS_CACHE_FILE = PLAYER_BIOS_CACHE_FILE.parent / "set_blurbs_cache.json"
_ORIG_SALES_PATHS = {
    "EXPENSES_CSV_FILE": EXPENSES_CSV_FILE,
    "EXPENSES_PRICING_CONFIG_FILE": EXPENSES_PRICING_CONFIG_FILE,
    "CARD_LEVEL_TARGETS_FILE": CARD_LEVEL_TARGETS_FILE,
    "LISTING_DRAFTS_FILE": LISTING_DRAFTS_FILE,
    "PLAYER_BIOS_CACHE_FILE": PLAYER_BIOS_CACHE_FILE,
    "RECOMMENDED_LOTS_FILE": RECOMMENDED_LOTS_FILE,
    "SET_BLURBS_CACHE_FILE": SET_BLURBS_CACHE_FILE,
}


def _resolve_sales_path(attr_name: str, rel_from_base: tuple[str, ...]) -> Path:
    cur_mod_val = globals().get(attr_name)
    orig_val = _ORIG_SALES_PATHS.get(attr_name)
    if cur_mod_val is not None and orig_val is not None and Path(cur_mod_val) != Path(orig_val):
        return Path(cur_mod_val)
    cfg_val = getattr(_cfg, attr_name, None)
    if cfg_val is not None and orig_val is not None and Path(cfg_val) != Path(orig_val):
        return Path(cfg_val)
    base = _cfg.get_live_base_dir()
    out = base
    for part in rel_from_base:
        out = out / part
    return _cfg.resolve_sandbox_write_path(out)


def _live_expenses_csv() -> Path:
    return _resolve_sales_path("EXPENSES_CSV_FILE", ("Data", "Bookkeeping", "Expenses.csv"))


def _live_expenses_cfg() -> Path:
    return _resolve_sales_path("EXPENSES_PRICING_CONFIG_FILE", ("Cache", "Sales_and_Market", "pricing_strategy.json"))


def _live_card_targets() -> Path:
    return _resolve_sales_path("CARD_LEVEL_TARGETS_FILE", ("Cache", "Sales_and_Market", "card_level_targets.json"))


def _live_listing_drafts() -> Path:
    return _resolve_sales_path("LISTING_DRAFTS_FILE", ("Data", "Sales_Hub", "Listing_Drafts.csv"))


def _live_player_bios() -> Path:
    return _resolve_sales_path("PLAYER_BIOS_CACHE_FILE", ("Cache", "Sales_and_Market", "player_bios_cache.json"))


def _live_set_blurbs() -> Path:
    return _resolve_sales_path("SET_BLURBS_CACHE_FILE", ("Cache", "Sales_and_Market", "set_blurbs_cache.json"))


def _live_recommended_lots() -> Path:
    return _resolve_sales_path("RECOMMENDED_LOTS_FILE", ("Cache", "Sales_and_Market", "recommended_lots.json"))

DEFAULT_LISTING_CONTENT_OPTIONS = {
    "include_opening": True,
    "include_set_blurb": True,
    "include_player_bio": True,
    "include_player_stats": True,
    "include_player_accolades": True,
    "include_pregrade_notes": True,
    "include_grading_disclaimer": True,
    "include_shipping_policy": True,
    "include_as_is_disclaimer": True,
    "include_sku_ref": True,
}

COMPUTER_GRADING_DISCLAIMER = (
    "Please Note: The photos in this listing show the exact physical card you will receive. "
    "Any centering measurements or estimated pre-grades (PSA/BGS) mentioned above are computer-generated "
    "from our scanner for informational purposes only and do not represent a professional grade or a "
    "guarantee of card condition or quality."
)

AS_IS_48HR_DISCLAIMER = (
    "*Disclaimer: All cards are sold as-is based on the high-resolution scans provided. "
    "Please inspect all photos carefully prior to purchasing. Any questions, issues, or "
    "condition discrepancies must be reported within 48 hours of delivery.*"
)

DEFAULT_SHIPPING_POLICY_NOTE = (
    "Shipping method and protective holder depend on the card(s) purchased, total order value, quantity, "
    "and the shipping option selected at checkout. Every card ships at minimum in a penny sleeve with "
    "reinforced cardboard or equivalent rigid protection; higher-value cards may ship in semi-rigid "
    "Card Savers or rigid toploaders depending on value and shipping method selected. Please note that "
    "tracking may not be available on all economy/standard envelope shipments."
)


def _safe_float(val, default: float = 0.0) -> float:
    if val is None:
        return default
    s = re.sub(r"[^0-9.\-]", "", str(val).strip())
    if not s or s in (".", "-", "-."):
        return default
    try:
        return float(s)
    except Exception:
        return default


def build_unique_card_key(set_name: str, subset_name: str, card_number: str, player_name: str) -> str:
    """Builds a canonical unique card design identifier `(Set, Subset, Card Number, Player)`."""
    s_k = norm(set_name)
    sub_k = canonical_subset_key(subset_name, set_name)
    cn_k = norm(str(card_number or "").lstrip("#"))
    p_k = norm(player_name)
    return f"{s_k}|{sub_k}|{cn_k}|{p_k}"


# ==============================================================================
# 0. EXPENSES (Inventory\Expenses.csv), COST-BASIS & MARKET MARKUP CALCULATOR
# ==============================================================================
def _default_expenses_seed_rows() -> list[dict]:
    return [
        {
            "ID": "EXP-001",
            "Date": datetime.now().strftime("%Y-%m-%d"),
            "Category": "Card Protection & Storage (Sleeves, Toploaders, One-Touch, Boxes)",
            "Vendor": "",
            "Description": "Penny Sleeves, Toploaders & Card Savers Starter Stock",
            "Set Scope": "All Sets (Global Overhead)",
            "Cost": "25.00",
        },
        {
            "ID": "EXP-002",
            "Date": datetime.now().strftime("%Y-%m-%d"),
            "Category": "Shipping Materials (Mailers, Team Bags, Tape, Labels)",
            "Vendor": "",
            "Description": "Envelopes, Bubble Mailers & R037L Labels",
            "Set Scope": "All Sets (Global Overhead)",
            "Cost": "20.00",
        },
    ]


def _default_expenses_and_pricing_config() -> dict:
    return {
        "expenses_ledger": _default_expenses_seed_rows(),
        "pricing_strategy": {
            "market_markup_pct": 50.0,
            "make_offer_markup_pct": 75.0,
            "rookie_serial_bonus_pct": 15.0,
            "gem_mint_pregrade_bonus_pct": 20.0,
            "global_min_price_floor": 1.49,
            "target_min_net_profit_per_card": 0.65,
            "per_card_supplies_cost": 0.18,
            "per_order_packaging_cost": 0.35,
            "per_order_shipping_cost": 0.00,
            "marketplace_fee_pct": 13.25,
            "fixed_transaction_fee": 0.30,
            "amortize_overhead_across": "For Sale Cards Only",
            "custom_amortization_card_count": 500,
            "computed_unit_cogs_and_overhead": 0.25,
            "per_set_unit_cogs": {},
        },
    }


def load_expenses_csv_rows() -> list[dict]:
    """
    Reads `Inventory/Expenses.csv` using the exact columns:
      ID, Date, Category, Vendor, Description, Set Scope, Cost
    Trims any stray whitespace/tabs in CSV headers (e.g. 'Set Scope\\t' -> 'Set Scope')
    and preserves existing files on disk without overwriting them.
    """
    ensure_directories()
    exp_p = _live_expenses_csv()
    if exp_p.exists():
        try:
            if exp_p.stat().st_size == 0:
                return []
            df = pd.read_csv(exp_p, dtype=str, keep_default_na=False)
            df.columns = [str(c).strip() for c in df.columns]

            # Map any legacy column names if encountered
            rename_legacy = {
                "Expense_ID": "ID",
                "Item_Description": "Description",
                "Associated_Set": "Set Scope",
                "Amount_USD": "Cost",
                "Notes": "Vendor",
            }
            for old_c, new_c in rename_legacy.items():
                if old_c in df.columns and new_c not in df.columns:
                    df.rename(columns={old_c: new_c}, inplace=True)

            for col in EXPENSES_CSV_COLUMNS:
                if col not in df.columns:
                    df[col] = ""

            rows = []
            for idx, r in df.iterrows():
                rec = {c: str(r.get(c, "")).strip() for c in df.columns}
                if not any(rec.values()):
                    continue
                if not rec.get("ID"):
                    rec["ID"] = f"EXP-{idx + 1:03d}"
                amt_f = _safe_float(rec.get("Cost"), 0.0)
                rec["Cost"] = f"{amt_f:.2f}"
                rows.append(rec)
            return rows
        except Exception:
            return []

    # Only seed starter rows if Inventory/Expenses.csv does not exist at all
    return save_expenses_csv_rows(_default_expenses_seed_rows())


def save_expenses_csv_rows(rows: list[dict]) -> list[dict]:
    """Persists expense records directly to `Inventory/Expenses.csv` (ID, Date, Category, Vendor, Description, Set Scope, Cost)."""
    ensure_directories()
    cleaned: list[dict] = []
    extra_cols: list[str] = []

    for idx, item in enumerate(rows or [], 1):
        if not isinstance(item, dict):
            continue
        norm_item = {str(k).strip(): v for k, v in item.items()}
        desc_s = str(norm_item.get("Description") or norm_item.get("Item_Description") or "").strip()
        vendor_s = str(norm_item.get("Vendor") or norm_item.get("Notes") or "").strip()
        scope_s = str(norm_item.get("Set Scope") or norm_item.get("Associated_Set") or "All Sets (Global Overhead)").strip()
        amt_raw = norm_item.get("Cost") if "Cost" in norm_item else norm_item.get("Amount_USD")
        amt_v = _safe_float(amt_raw, 0.0)

        if not desc_s and not vendor_s and amt_v <= 0 and len(rows) > 1:
            continue

        rec = {
            "ID": str(norm_item.get("ID") or norm_item.get("Expense_ID") or f"EXP-{idx:03d}").strip(),
            "Date": str(norm_item.get("Date") or datetime.now().strftime("%Y-%m-%d")).strip(),
            "Category": str(norm_item.get("Category") or EXPENSE_CATEGORIES[0]).strip(),
            "Vendor": vendor_s,
            "Description": desc_s or "Card Business Expense",
            "Set Scope": scope_s or "All Sets (Global Overhead)",
            "Cost": f"{amt_v:.2f}",
        }
        for k, v in norm_item.items():
            if k not in rec and k not in ("Expense_ID", "Item_Description", "Associated_Set", "Amount_USD", "Notes"):
                rec[k] = str(v or "").strip()
                if k not in extra_cols:
                    extra_cols.append(k)
        cleaned.append(rec)

    all_cols = list(EXPENSES_CSV_COLUMNS) + extra_cols
    out_df = pd.DataFrame(cleaned, columns=all_cols) if cleaned else pd.DataFrame(columns=all_cols)
    exp_p = _live_expenses_csv()
    exp_p.parent.mkdir(parents=True, exist_ok=True)
    with _cfg.interprocess_file_lock(exp_p.with_suffix(".csv.lock")):
        atomic_write_text(exp_p, out_df.to_csv(index=False), encoding="utf-8-sig")
    return cleaned


def load_expenses_and_pricing_config() -> dict:
    """Loads `Inventory/Expenses.csv` + `pricing_strategy` from `expenses_and_pricing_config.json`."""
    ensure_directories()
    default_cfg = _default_expenses_and_pricing_config()
    default_cfg["last_recalculated_at"] = ""
    default_cfg["last_recalc_trigger"] = ""
    cfg_p = _live_expenses_cfg()
    if cfg_p.exists():
        try:
            loaded = json.loads(cfg_p.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict) and isinstance(loaded.get("pricing_strategy"), dict):
                default_cfg["pricing_strategy"].update(loaded["pricing_strategy"])
            if isinstance(loaded, dict):
                default_cfg["last_recalculated_at"] = str(loaded.get("last_recalculated_at") or "").strip()
                default_cfg["last_recalc_trigger"] = str(loaded.get("last_recalc_trigger") or "").strip()
        except Exception:
            pass
    default_cfg["expenses_ledger"] = load_expenses_csv_rows()
    return default_cfg


def save_expenses_and_pricing_config(cfg: dict) -> dict:
    """Saves `expenses_ledger` to `Inventory/Expenses.csv` and `pricing_strategy` atomically to JSON."""
    ensure_directories()
    ledger_rows = cfg.get("expenses_ledger")
    if isinstance(ledger_rows, list):
        saved_rows = save_expenses_csv_rows(ledger_rows)
        cfg["expenses_ledger"] = saved_rows

    exp_p = _live_expenses_csv()
    cfg_p = _live_expenses_cfg()
    strat_payload = {
        "pricing_strategy": cfg.get("pricing_strategy", _default_expenses_and_pricing_config()["pricing_strategy"]),
        "expenses_csv_path": str(exp_p),
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "last_recalculated_at": str(cfg.get("last_recalculated_at") or "").strip(),
        "last_recalc_trigger": str(cfg.get("last_recalculated_trigger") or cfg.get("last_recalc_trigger") or "").strip(),
    }
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(cfg_p, json.dumps(strat_payload, indent=2), encoding="utf-8")
    return cfg


def compute_expense_and_cost_basis_summary(inv_df: pd.DataFrame, cfg: Optional[dict] = None) -> dict:
    """
    Aggregates all logged expenses from `Inventory/Expenses.csv` (`ID`, `Date`, `Category`,
    `Vendor`, `Description`, `Set Scope`, `Cost`) and computes per-card cost basis & break-even metrics.
    """
    if cfg is None:
        cfg = load_expenses_and_pricing_config()

    ledger = cfg.get("expenses_ledger", [])
    strat = cfg.get("pricing_strategy", {})

    cat_totals: dict[str, float] = defaultdict(float)
    set_specific_spend: dict[str, float] = defaultdict(float)
    global_overhead_spend = 0.0

    for item in ledger:
        amt = _safe_float(item.get("Cost") if "Cost" in item else item.get("Amount_USD"), 0.0)
        if amt <= 0:
            continue
        cat = str(item.get("Category", "Other / Miscellaneous")).strip()
        assoc_set = str(item.get("Set Scope") or item.get("Associated_Set") or "All Sets (Global Overhead)").strip()
        cat_totals[cat] += amt
        if assoc_set and assoc_set not in ("All Sets (Global Overhead)", "All Sets", "Global", "None", ""):
            set_specific_spend[assoc_set] += amt
        else:
            global_overhead_spend += amt

    total_expenses = sum(cat_totals.values())

    active_inv = inv_df[inv_df["Status"] != "Sold"].copy() if (inv_df is not None and not inv_df.empty) else pd.DataFrame()
    total_in_stock_count = max(1, len(active_inv))
    for_sale_count = (
        max(
            1,
            int(
                (
                    ~active_inv["Hold_Tag"]
                    .astype(str)
                    .str.contains("Personal Collection", case=False, na=False)
                ).sum()
            ),
        )
        if not active_inv.empty and "Hold_Tag" in active_inv.columns
        else total_in_stock_count
    )

    amort_mode = str(strat.get("amortize_overhead_across", "For Sale Cards Only"))
    if amort_mode == "All In-Stock Cards":
        denom_cards = total_in_stock_count
    elif amort_mode == "Custom Card Count":
        denom_cards = max(1, int(_safe_float(strat.get("custom_amortization_card_count"), 500)))
    else:
        denom_cards = for_sale_count

    global_overhead_per_card = round(global_overhead_spend / float(denom_cards), 4)

    per_set_unit_cogs: dict[str, float] = {}
    if not active_inv.empty:
        for s_name, grp in active_inv.groupby("Set"):
            s_cnt = max(1, len(grp))
            s_direct = set_specific_spend.get(str(s_name).strip(), 0.0) / float(s_cnt)
            per_set_unit_cogs[str(s_name).strip()] = round(global_overhead_per_card + s_direct, 2)

    overall_unit_cogs = round(total_expenses / float(denom_cards), 2)

    supplies_per_order = (
        _safe_float(strat.get("per_card_supplies_cost"), 0.18)
        + _safe_float(strat.get("per_order_packaging_cost"), 0.35)
        + _safe_float(strat.get("per_order_shipping_cost"), 0.00)
    )
    fixed_fee = _safe_float(strat.get("fixed_transaction_fee"), 0.30)
    fee_rate = min(0.50, max(0.0, _safe_float(strat.get("marketplace_fee_pct"), 13.25) / 100.0))
    target_profit = _safe_float(strat.get("target_min_net_profit_per_card"), 0.65)
    global_floor = _safe_float(strat.get("global_min_price_floor"), 1.49)

    avg_break_even = round((overall_unit_cogs + supplies_per_order + fixed_fee) / max(0.10, 1.0 - fee_rate), 2)
    avg_min_sale_price = max(
        global_floor,
        round(avg_break_even + (target_profit / max(0.10, 1.0 - fee_rate)), 2),
    )

    net_margin_at_min = max(
        0.25,
        (avg_min_sale_price * (1.0 - fee_rate)) - fixed_fee - supplies_per_order,
    )
    cards_to_break_even = int(np.ceil(total_expenses / net_margin_at_min)) if total_expenses > 0 else 0

    cogs_boxes_sum = sum(
        v for k, v in cat_totals.items()
        if any(kw in k.lower() for kw in ("box", "pack", "case", "cogs", "single", "acquisition"))
    )
    protection_sum = sum(
        v for k, v in cat_totals.items()
        if any(kw in k.lower() for kw in ("protect", "storage", "sleeve", "toploader", "holder", "suppl"))
    )
    shipping_sum = sum(
        v for k, v in cat_totals.items()
        if any(kw in k.lower() for kw in ("ship", "mailer", "envelope", "postage", "label"))
    )
    equipment_sum = max(0.0, total_expenses - cogs_boxes_sum - protection_sum - shipping_sum)

    return {
        "total_expenses": round(total_expenses, 2),
        "total_cogs_boxes": round(cogs_boxes_sum, 2),
        "total_protection": round(protection_sum, 2),
        "total_shipping_mat": round(shipping_sum, 2),
        "total_equipment": round(equipment_sum, 2),
        "denom_cards": denom_cards,
        "global_overhead_per_card": round(global_overhead_per_card, 2),
        "overall_unit_cogs": overall_unit_cogs,
        "per_set_unit_cogs": per_set_unit_cogs,
        "supplies_per_order": round(supplies_per_order, 2),
        "avg_break_even_price": avg_break_even,
        "avg_min_sale_price": avg_min_sale_price,
        "cards_to_break_even": cards_to_break_even,
        "category_breakdown": dict(cat_totals),
    }


def apply_pricing_strategy_to_inventory_df(inv_df: pd.DataFrame, cfg: Optional[dict] = None) -> tuple[pd.DataFrame, dict]:
    """
    Persists the latest computed unit COGS and per-set COGS into `expenses_and_pricing_config.json`,
    then recalculates `Min_Sale_Price`, `Rec_Sale_Price` (applying the user's `% Increase Over Market Price`),
    Graded Comps, and ROI across all rows of `inv_df`.
    """
    if cfg is None:
        cfg = load_expenses_and_pricing_config()
    summary = compute_expense_and_cost_basis_summary(inv_df, cfg=cfg)
    cfg["pricing_strategy"]["computed_unit_cogs_and_overhead"] = summary["overall_unit_cogs"]
    cfg["pricing_strategy"]["per_set_unit_cogs"] = summary["per_set_unit_cogs"]
    save_expenses_and_pricing_config(cfg)

    if inv_df is None or inv_df.empty:
        return inv_df, summary

    updated_df = recalculate_dataframe_multi_grader_roi(inv_df)
    return updated_df, summary


# ==============================================================================
# 1. ITEMS #7 & #8: CARD-LEVEL INVENTORY ROLLUP & PC / FOR-SALE AUTO-ALLOCATOR
# ==============================================================================
def load_card_level_targets() -> dict[str, dict]:
    """Loads custom per-card target retain quantities from Inventory/card_level_targets.json."""
    ensure_directories()
    ct_p = _live_card_targets()
    if not ct_p.exists():
        return {}
    try:
        data = json.loads(ct_p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_card_level_targets(targets_map: dict[str, dict]) -> dict[str, dict]:
    ensure_directories()
    ct_p = _live_card_targets()
    ct_p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(ct_p, json.dumps(targets_map, indent=2), encoding="utf-8")
    return targets_map


def build_card_level_inventory_df(
    inv_df: pd.DataFrame,
    default_retain_qty: int = 1,
) -> pd.DataFrame:
    """
    Item #8: Aggregates copy-level `Inventory.csv` into a unique Card-Level Inventory table:
      - Total_Copies (In-Stock physical copies owned)
      - Target_Retain_Qty (Desired copies to keep for PC, defaulting to `default_retain_qty`, usually 1)
      - PC_Retained_Qty (Copies currently tagged `Personal Collection (PC)`)
      - Make_Offer_Qty (Copies currently tagged `Make Me an Offer`)
      - For_Sale_Qty (Copies currently tagged `For Sale`)
      - Surplus_Sellable_Qty (`max(0, Total_Copies - Target_Retain_Qty)`)
      - Sold_Qty (Historical copies marked `Sold`)
      - Best_SKU, Best_PSA, Best_BGS (Highest pre-graded physical copy in stock)
      - Unit_Raw_Price, Unit_Rec_Sale_Price, Total_Sellable_Value
    """
    cols = [
        "Card_Key",
        "Set",
        "Subset",
        "Card Number",
        "Player",
        "Team",
        "Print Run",
        "Attributes",
        "Total_Copies",
        "Target_Retain_Qty",
        "PC_Retained_Qty",
        "Make_Offer_Qty",
        "For_Sale_Qty",
        "Surplus_Sellable_Qty",
        "Sold_Qty",
        "Best_SKU",
        "Best_PSA",
        "Best_BGS",
        "Unit_Raw_Price",
        "Valuation_Source",
        "Unit_Rec_Sale_Price",
        "Total_Sellable_Value",
        "For_Sale_SKUs",
        "PC_SKUs",
    ]
    if inv_df is None or inv_df.empty:
        return pd.DataFrame(columns=cols)

    targets_map = load_card_level_targets()
    grouped_records: dict[str, list[dict]] = defaultdict(list)

    for _, row in inv_df.iterrows():
        c_key = build_unique_card_key(
            row.get("Set", ""),
            row.get("Subset", "Base"),
            row.get("Card Number", ""),
            row.get("Player", ""),
        )
        grouped_records[c_key].append(row.to_dict())

    rollup_rows = []
    for c_key, copies in grouped_records.items():
        first = copies[0]
        in_stock_copies = [c for c in copies if str(c.get("Status", "In Stock")) != "Sold"]
        sold_copies = [c for c in copies if str(c.get("Status", "")) == "Sold"]

        total_in_stock = len(in_stock_copies)
        target_retain = int(
            targets_map.get(c_key, {}).get("target_retain_qty", default_retain_qty)
        )

        pc_skus = []
        offer_skus = []
        sale_skus = []
        for c in in_stock_copies:
            ht = str(c.get("Hold_Tag", "For Sale")).strip()
            sku_s = str(c.get("SKU", "")).strip()
            if "Personal Collection" in ht or str(c.get("Status", "")) == "PC / Hold":
                pc_skus.append(sku_s)
            elif "Make Me an Offer" in ht:
                offer_skus.append(sku_s)
            else:
                sale_skus.append(sku_s)

        surplus_qty = max(0, total_in_stock - target_retain)

        def _grade_sort_key(c_dict: dict) -> tuple[float, float, float]:
            return (
                _safe_float(c_dict.get("Est_Grade"), 0.0),
                _safe_float(c_dict.get("Est_PSA"), 0.0),
                _safe_float(c_dict.get("Est_BGS"), 0.0),
            )

        sorted_by_grade = sorted(in_stock_copies, key=_grade_sort_key, reverse=True) if in_stock_copies else copies
        best_copy = sorted_by_grade[0]

        unit_raw = _safe_float(best_copy.get("Raw_Price"), 0.0)
        val_src = str(best_copy.get("Valuation_Source") or ("Manual" if unit_raw > 0 else "Uncomped")).strip()
        unit_rec = _safe_float(best_copy.get("Rec_Sale_Price"), unit_raw)
        sellable_val = round(len(sale_skus) * unit_rec, 2)

        rollup_rows.append({
            "Card_Key": c_key,
            "Set": str(first.get("Set", "")).strip(),
            "Subset": str(first.get("Subset", "Base")).strip(),
            "Card Number": str(first.get("Card Number", "")).strip().lstrip("#"),
            "Player": str(first.get("Player", "")).strip(),
            "Team": str(first.get("Team", "")).strip(),
            "Print Run": format_print_run(first.get("Print Run", "")),
            "Attributes": str(first.get("Attributes", "")).strip(),
            "Total_Copies": total_in_stock,
            "Target_Retain_Qty": target_retain,
            "PC_Retained_Qty": len(pc_skus),
            "Make_Offer_Qty": len(offer_skus),
            "For_Sale_Qty": len(sale_skus),
            "Surplus_Sellable_Qty": surplus_qty,
            "Sold_Qty": len(sold_copies),
            "Best_SKU": str(best_copy.get("SKU", "")),
            "Best_PSA": str(best_copy.get("Est_PSA", "")),
            "Best_BGS": str(best_copy.get("Est_BGS", "")),
            "Unit_Raw_Price": round(unit_raw, 2) if unit_raw > 0 else "",
            "Valuation_Source": val_src,
            "Unit_Rec_Sale_Price": round(unit_rec, 2),
            "Total_Sellable_Value": sellable_val,
            "For_Sale_SKUs": ", ".join(sale_skus),
            "PC_SKUs": ", ".join(pc_skus),
        })

    out_df = pd.DataFrame(rollup_rows, columns=cols)
    if not out_df.empty:
        out_df["_num_cn"] = pd.to_numeric(out_df["Card Number"], errors="coerce").fillna(999999)
        out_df = (
            out_df.sort_values(by=["Set", "_num_cn", "Card Number", "Subset"])
            .drop(columns=["_num_cn"])
            .reset_index(drop=True)
        )
    return out_df


def auto_allocate_pc_and_sale_copies(
    inv_df: pd.DataFrame,
    card_level_df: Optional[pd.DataFrame] = None,
    default_retain_qty: int = 1,
    preserve_make_offer: bool = True,
) -> tuple[pd.DataFrame, dict]:
    """
    Items #7 & #8 Smart Auto-Allocator:
    For each unique card design `(Set, Subset, Card Number, Player)`:
      1. Sorts all in-stock physical copies by highest estimated grade (`Est_Grade`, `Est_PSA`, `Est_BGS`).
      2. Tags the top `Target_Retain_Qty` copy/copies (e.g., your sharpest copy) as `Personal Collection (PC)`.
      3. Tags all remaining duplicate/surplus copies as `For Sale` (while optionally preserving
         any copies explicitly tagged `Make Me an Offer`).
    """
    if inv_df is None or inv_df.empty:
        return inv_df, {"pc_tagged": 0, "for_sale_tagged": 0, "offer_preserved": 0}

    targets_map = load_card_level_targets()
    if card_level_df is not None and not card_level_df.empty:
        for _, r in card_level_df.iterrows():
            ck = str(r.get("Card_Key", "")).strip()
            if ck:
                targets_map[ck] = {"target_retain_qty": max(0, int(_safe_float(r.get("Target_Retain_Qty"), default_retain_qty)))}
        save_card_level_targets(targets_map)

    out = inv_df.copy()
    if "Hold_Tag" not in out.columns:
        out["Hold_Tag"] = "For Sale"

    grouped_indices: dict[str, list[int]] = defaultdict(list)
    for row_idx, row in out.iterrows():
        if str(row.get("Status", "In Stock")) == "Sold":
            continue
        ck = build_unique_card_key(
            row.get("Set", ""),
            row.get("Subset", "Base"),
            row.get("Card Number", ""),
            row.get("Player", ""),
        )
        grouped_indices[ck].append(row_idx)

    pc_count = 0
    sale_count = 0
    offer_count = 0

    for ck, idx_list in grouped_indices.items():
        retain_q = int(targets_map.get(ck, {}).get("target_retain_qty", default_retain_qty))

        def _idx_grade_key(i: int) -> tuple:
            r = out.loc[i]
            return (
                _safe_float(r.get("Est_Grade"), 0.0),
                _safe_float(r.get("Est_PSA"), 0.0),
                _safe_float(r.get("Est_BGS"), 0.0),
                _safe_float(r.get("Sub_Centering"), 0.0),
                _safe_float(r.get("Sub_Corners"), 0.0),
                -_safe_float(r.get("SKU"), 0.0),
            )

        sorted_idxs = sorted(idx_list, key=_idx_grade_key, reverse=True)
        for rank_i, r_idx in enumerate(sorted_idxs, 1):
            curr_tag = str(out.at[r_idx, "Hold_Tag"]).strip()
            if rank_i <= retain_q:
                out.at[r_idx, "Hold_Tag"] = "Personal Collection (PC)"
                pc_count += 1
            else:
                if preserve_make_offer and "Make Me an Offer" in curr_tag:
                    out.at[r_idx, "Hold_Tag"] = "Make Me an Offer"
                    offer_count += 1
                else:
                    out.at[r_idx, "Hold_Tag"] = "For Sale"
                    sale_count += 1

    out = recalculate_dataframe_multi_grader_roi(out)
    return out, {
        "pc_tagged": pc_count,
        "for_sale_tagged": sale_count,
        "offer_preserved": offer_count,
    }


# ==============================================================================
# 2. ITEM #9: LOT, COMPLETE SET, TEAM SET, ROOKIE & RAINBOW RECOMMENDER
# ==============================================================================
def _clean_str(val, default: str = "") -> str:
    if val is None:
        return default
    try:
        if pd.isna(val):
            return default
    except Exception:
        pass
    s = str(val).strip()
    if s.lower() == "nan":
        return default
    return s if s else default


def _safe_round_float(val, default: float = 0.0) -> float:
    f = float(_safe_float(val, default))
    if not np.isfinite(f):
        f = float(default)
    return round(f, 2)


def _natural_card_number_sort_key(card_number: str) -> tuple:
    """Natural sort key for card numbers: numeric prefixes first (#2 before #10), then alphanumeric (BP-2 before BP-10)."""
    raw = _clean_str(card_number).lstrip("#").strip()
    if not raw:
        return (2, 0, (), "")
    m_num = re.match(r"^(\d+)(.*)$", raw)
    if m_num:
        num_val = int(m_num.group(1))
        suffix = m_num.group(2).strip().upper()
        suffix_parts = (
            tuple(
                (0, int(tok), "") if tok.isdigit() else (1, 0, tok)
                for tok in re.split(r"(\d+)", suffix)
                if tok
            )
            if suffix
            else ()
        )
        return (0, num_val, suffix_parts, raw.upper())
    parts = tuple(
        (0, int(tok), "") if tok.isdigit() else (1, 0, tok.upper())
        for tok in re.split(r"(\d+)", raw)
        if tok
    )
    return (1, 0, parts, raw.upper())


def _plural_count(count: int, singular: str, plural: str) -> str:
    return f"{int(count)} {singular if int(count) == 1 else plural}"


def _build_included_card_dict(item: dict) -> dict:
    raw_val = _safe_round_float(item.get("Raw_Price"), 0.0)
    rec_val_raw = item.get("Rec_Sale_Price")
    if _clean_str(rec_val_raw):
        rec_val = _safe_round_float(rec_val_raw, raw_val)
    else:
        rec_val = raw_val
    est_grade = _clean_str(item.get("Est_Grade")) or _clean_str(item.get("Est_PSA"))
    return {
        "sku": _clean_str(item.get("SKU")),
        "set_name": _clean_str(item.get("Set")),
        "subset": _clean_str(item.get("Subset"), "Base"),
        "card_number": _clean_str(item.get("Card Number")).lstrip("#").strip(),
        "player": _clean_str(item.get("Player")),
        "team": _clean_str(item.get("Team")),
        "est_grade": est_grade,
        "raw_value": raw_val,
        "rec_sale_price": rec_val,
        "status": _clean_str(item.get("Status"), "In Stock"),
    }


def _sort_included_cards(cards: list[dict]) -> list[dict]:
    return sorted(
        cards,
        key=lambda c: (_natural_card_number_sort_key(c.get("card_number", "")), c.get("sku", "")),
    )


def _build_missing_card_dict(row) -> dict:
    return {
        "card_number": _clean_str(row.get("Card Number", "")).lstrip("#").strip(),
        "player": _clean_str(row.get("Player", "")),
        "team": _clean_str(row.get("Team", "")),
        "subset": _clean_str(row.get("Subset", "Base"), "Base"),
    }


def _sort_missing_cards(cards: list[dict]) -> list[dict]:
    return sorted(
        cards,
        key=lambda c: (
            _natural_card_number_sort_key(c.get("card_number", "")),
            c.get("subset", "").upper(),
            c.get("player", "").upper(),
        ),
    )


def generate_lot_and_set_recommendations(
    inv_df: pd.DataFrame,
    master_chk_df: Optional[pd.DataFrame] = None,
    only_surplus_multi_copies: bool = True,
    default_retain_qty: int = 1,
    lot_discount_pct: float = 12.0,
    complete_set_premium_pct: float = 15.0,
) -> pd.DataFrame:
    """
    Item #9: Analyzes Inventory.csv and Master_Checklist.csv to recommend profitable
    selling bundles (Complete Sets, Insert Sets, Team Sets/Lots, Player/Rookie Lots,
    Parallel/Rainbow Lots, and Duplicate Card Bulk Lots).
    """
    cols = [
        "Lot_ID",
        "Lot_Category",
        "Set",
        "Lot_Title",
        "Unique_Cards",
        "Total_Cards",
        "Sum_Individual_Raw_USD",
        "Recommended_Lot_Price_USD",
        "Pricing_Strategy",
        "Rationale",
        "Included_SKUs",
        "Target_Total_Cards",
        "Included_Count",
        "Missing_Count",
        "Completion_Summary",
        "Included_Cards",
        "Missing_Cards",
    ]
    if inv_df is None or inv_df.empty:
        return pd.DataFrame(columns=cols)

    if master_chk_df is None:
        # Load ONLY per-set CSVs from Set_Checklists/ for sets actually present in inv_df
        # instead of blindly reading the entire multi-hundred-MB Master_Checklist.csv.
        from Core.config import SET_CHECKLISTS_DIR, sanitize_filename_part

        relevant_sets = {
            str(s or "").strip()
            for s in (inv_df["Set"].dropna().unique().tolist() if "Set" in inv_df.columns else [])
            if str(s or "").strip() and str(s or "").strip().lower() != "unknown set"
        }
        per_set_frames: list[pd.DataFrame] = []
        missing_sets: set[str] = set()
        if relevant_sets and SET_CHECKLISTS_DIR.is_dir():
            for rs in relevant_sets:
                cand_p = SET_CHECKLISTS_DIR / f"{sanitize_filename_part(rs)}.csv"
                if not cand_p.is_file():
                    rs_low = sanitize_filename_part(rs).lower()
                    cand_p = next((p for p in SET_CHECKLISTS_DIR.glob("*.csv") if p.stem.lower() == rs_low), cand_p)
                if cand_p.is_file():
                    try:
                        per_set_frames.append(pd.read_csv(cand_p, dtype=str, keep_default_na=False))
                    except Exception:
                        missing_sets.add(rs)
                else:
                    missing_sets.add(rs)
        else:
            missing_sets = relevant_sets

        if missing_sets and CHECKLIST_PATH.exists():
            try:
                master_chk_df = pd.read_csv(CHECKLIST_PATH, dtype=str, keep_default_na=False)
            except Exception:
                master_chk_df = pd.DataFrame()
        elif per_set_frames:
            master_chk_df = pd.concat(per_set_frames, ignore_index=True).fillna("")
        else:
            master_chk_df = pd.DataFrame()

    card_lvl_df = build_card_level_inventory_df(inv_df, default_retain_qty=default_retain_qty)
    if card_lvl_df.empty:
        return pd.DataFrame(columns=cols)

    if only_surplus_multi_copies:
        sellable_cards = card_lvl_df[
            (card_lvl_df["Total_Copies"] >= 2) & (card_lvl_df["Surplus_Sellable_Qty"] >= 1)
        ].copy()
    else:
        sellable_cards = card_lvl_df[card_lvl_df["For_Sale_Qty"] >= 1].copy()

    if sellable_cards.empty:
        return pd.DataFrame(columns=cols)

    active_inv = inv_df[inv_df["Status"] != "Sold"].copy()
    surplus_skus_by_key: dict[str, list[dict]] = defaultdict(list)

    targets_map = load_card_level_targets()
    grouped_rows: dict[str, list[dict]] = defaultdict(list)
    for _, r in active_inv.iterrows():
        ck = build_unique_card_key(r["Set"], r["Subset"], r["Card Number"], r["Player"])
        grouped_rows[ck].append(r.to_dict())

    for ck, c_list in grouped_rows.items():
        retain_q = int(targets_map.get(ck, {}).get("target_retain_qty", default_retain_qty))
        if only_surplus_multi_copies and len(c_list) <= max(1, retain_q):
            continue
        c_sorted = sorted(
            c_list,
            key=lambda x: (
                1 if "Personal Collection" in str(x.get("Hold_Tag", "")) else 0,
                _safe_float(x.get("Est_Grade"), 0.0),
                _safe_float(x.get("Est_PSA"), 0.0),
            ),
            reverse=True,
        )
        surplus_slice = c_sorted[retain_q:] if only_surplus_multi_copies else [
            x for x in c_sorted if "Personal Collection" not in str(x.get("Hold_Tag", ""))
        ]
        if surplus_slice:
            surplus_skus_by_key[ck] = surplus_slice

    # Pre-index checklist rows by set name for fast lookup across all categories
    chk_by_set: dict[str, pd.DataFrame] = {}
    if (
        master_chk_df is not None
        and not master_chk_df.empty
        and "Set" in master_chk_df.columns
    ):
        relevant_sets = set(sellable_cards["Set"].astype(str).unique())
        filtered_chk = master_chk_df[master_chk_df["Set"].astype(str).isin(relevant_sets)]
        for s_name, s_df in filtered_chk.groupby("Set"):
            chk_by_set[str(s_name)] = s_df.copy()

    def _get_chk_set(set_name: str) -> pd.DataFrame:
        return chk_by_set.get(str(set_name), pd.DataFrame())

    recommendations = []
    lot_seq = 1
    disc_mult = max(0.50, 1.0 - (float(lot_discount_pct) / 100.0))
    prem_mult = 1.0 + (float(complete_set_premium_pct) / 100.0)

    # CATEGORY 1: COMPLETE BASE SETS & SET BUILDER LOTS
    for set_name, set_surplus_df in sellable_cards.groupby("Set"):
        set_name_str = _clean_str(set_name)
        chk_set = _get_chk_set(set_name_str)
        base_surplus = set_surplus_df[set_surplus_df["Subset"].str.upper().isin(("BASE", "BASE SET"))]
        if base_surplus.empty:
            continue

        chosen_items = []
        for _, b_row in base_surplus.iterrows():
            ck = b_row["Card_Key"]
            if surplus_skus_by_key.get(ck):
                chosen_items.append(surplus_skus_by_key[ck][0])

        included_cards = _sort_included_cards([_build_included_card_dict(item) for item in chosen_items])
        if not included_cards:
            continue
        chosen_skus = [c["sku"] for c in included_cards]
        included_cnums = {norm(c["card_number"]) for c in included_cards if norm(c["card_number"])}
        raw_sum = _safe_round_float(sum(c["raw_value"] for c in included_cards), 0.0)

        chk_base = pd.DataFrame()
        all_base_cnums: set[str] = set()
        if (
            not chk_set.empty
            and "Subset" in chk_set.columns
            and "Card Number" in chk_set.columns
        ):
            chk_base = chk_set[
                chk_set["Subset"].astype(str).str.strip().str.upper().isin(("BASE", "BASE SET"))
            ].copy()
            if not chk_base.empty:
                chk_base["_norm_cn"] = chk_base["Card Number"].map(norm)
                chk_base = chk_base[chk_base["_norm_cn"] != ""].drop_duplicates(subset=["_norm_cn"])
                all_base_cnums = set(chk_base["_norm_cn"])

        if all_base_cnums and all_base_cnums.issubset(included_cnums):
            max_complete_sets = int(base_surplus["Surplus_Sellable_Qty"].min())
            rec_price = _safe_round_float(raw_sum * prem_mult, 0.0)
            target_total = int(len(all_base_cnums))
            recommendations.append({
                "Lot_ID": f"LOT-{lot_seq:03d}",
                "Lot_Category": "Complete Base Set",
                "Set": set_name_str,
                "Lot_Title": f"{set_name_str} Complete Base Set ({target_total} Cards)",
                "Unique_Cards": target_total,
                "Total_Cards": target_total,
                "Sum_Individual_Raw_USD": raw_sum,
                "Recommended_Lot_Price_USD": rec_price,
                "Pricing_Strategy": f"+{complete_set_premium_pct:.0f}% Complete Set Convenience Premium",
                "Rationale": f"100% of checklist present in duplicate/surplus inventory ({max_complete_sets} extra set(s) available while retaining PC set).",
                "Included_SKUs": ", ".join(chosen_skus),
                "Target_Total_Cards": target_total,
                "Included_Count": int(len(included_cards)),
                "Missing_Count": 0,
                "Completion_Summary": f"Complete Base Set ({target_total}/{target_total})",
                "Included_Cards": included_cards,
                "Missing_Cards": [],
            })
            lot_seq += 1

        elif len(base_surplus) >= 15:
            rec_price = _safe_round_float(raw_sum * disc_mult, 0.0)
            if all_base_cnums:
                missing_cnums = all_base_cnums - included_cnums
                missing_rows = chk_base[chk_base["_norm_cn"].isin(missing_cnums)]
                missing_cards = _sort_missing_cards([_build_missing_card_dict(r) for _, r in missing_rows.iterrows()])
                target_total = int(len(all_base_cnums))
                missing_count = int(len(missing_cards))
                completion_summary = (
                    f"{_plural_count(missing_count, 'card', 'cards')} missing from full base set"
                    if missing_count > 0
                    else f"Complete Base Set ({target_total}/{target_total})"
                )
            else:
                missing_cards = []
                target_total = int(len(chosen_skus))
                missing_count = 0
                completion_summary = "No checklist reference"

            recommendations.append({
                "Lot_ID": f"LOT-{lot_seq:03d}",
                "Lot_Category": "Base Set Builder Lot",
                "Set": set_name_str,
                "Lot_Title": f"{set_name_str} Base Set Builder Lot ({len(included_cards)} Unique Cards, No Duplicates)",
                "Unique_Cards": int(len(included_cards)),
                "Total_Cards": int(len(included_cards)),
                "Sum_Individual_Raw_USD": raw_sum,
                "Recommended_Lot_Price_USD": rec_price,
                "Pricing_Strategy": f"-{lot_discount_pct:.0f}% Set-Builder Bundle Discount",
                "Rationale": f"{len(included_cards)} unique base cards with multiple copies in inventory (retains 1 copy of each for your PC).",
                "Included_SKUs": ", ".join(chosen_skus),
                "Target_Total_Cards": target_total,
                "Included_Count": int(len(included_cards)),
                "Missing_Count": missing_count,
                "Completion_Summary": completion_summary,
                "Included_Cards": included_cards,
                "Missing_Cards": missing_cards,
            })
            lot_seq += 1

    # CATEGORY 2: TEAM SETS & TEAM LOTS
    for (set_name, team_name), team_df in sellable_cards.groupby(["Set", "Team"]):
        set_name_str = _clean_str(set_name)
        t_clean = _clean_str(team_name)
        if not t_clean or t_clean.upper() in ("NO TEAM", "UNKNOWN", "NAN"):
            continue
        if len(team_df) < 3:
            continue

        chosen_items = []
        for _, t_row in team_df.iterrows():
            ck = t_row["Card_Key"]
            if surplus_skus_by_key.get(ck):
                chosen_items.append(surplus_skus_by_key[ck][0])

        included_cards = _sort_included_cards([_build_included_card_dict(item) for item in chosen_items])
        if len(included_cards) >= 3:
            chosen_skus = [c["sku"] for c in included_cards]
            raw_sum = _safe_round_float(sum(c["raw_value"] for c in included_cards), 0.0)
            rec_price = max(3.99, _safe_round_float(raw_sum * disc_mult, 0.0))

            chk_set = _get_chk_set(set_name_str)
            missing_cards: list[dict] = []
            target_total = int(len(included_cards))
            missing_count = 0
            completion_summary = "No checklist reference"

            if (
                not chk_set.empty
                and "Team" in chk_set.columns
                and "Card Number" in chk_set.columns
            ):
                chk_team_all = chk_set[
                    chk_set["Team"].astype(str).str.strip().str.upper() == t_clean.upper()
                ].copy()
                chk_team_base = (
                    chk_team_all[
                        chk_team_all["Subset"].astype(str).str.strip().str.upper().isin(("BASE", "BASE SET"))
                    ].copy()
                    if (not chk_team_all.empty and "Subset" in chk_team_all.columns)
                    else pd.DataFrame()
                )
                if not chk_team_base.empty:
                    chk_team_base["_norm_cn"] = chk_team_base["Card Number"].map(norm)
                    chk_team_base = chk_team_base[chk_team_base["_norm_cn"] != ""].drop_duplicates(subset=["_norm_cn"])
                    target_cnums = set(chk_team_base["_norm_cn"])
                    included_team_base_cnums = {
                        norm(c["card_number"])
                        for c in included_cards
                        if c["subset"].strip().upper() in ("BASE", "BASE SET") and norm(c["card_number"])
                    }
                    missing_cnums = target_cnums - included_team_base_cnums
                    missing_rows = chk_team_base[chk_team_base["_norm_cn"].isin(missing_cnums)]
                    missing_cards = _sort_missing_cards([_build_missing_card_dict(r) for _, r in missing_rows.iterrows()])
                    target_total = int(len(target_cnums))
                    missing_count = int(len(missing_cards))
                    completion_summary = (
                        f"Complete Team Set ({target_total}/{target_total})"
                        if missing_count == 0
                        else f"{_plural_count(missing_count, 'card', 'cards')} missing from full team set"
                    )
                elif not chk_team_all.empty:
                    chk_team_all["_norm_cn"] = chk_team_all["Card Number"].map(norm)
                    chk_team_all["_sub_k"] = (
                        chk_team_all["Subset"].map(lambda s: canonical_subset_key(s, set_name_str))
                        if "Subset" in chk_team_all.columns
                        else "BASE"
                    )
                    chk_team_all = chk_team_all[chk_team_all["_norm_cn"] != ""].drop_duplicates(
                        subset=["_norm_cn", "_sub_k"]
                    )
                    included_pairs = {
                        (norm(c["card_number"]), canonical_subset_key(c["subset"], set_name_str))
                        for c in included_cards
                        if norm(c["card_number"])
                    }
                    missing_rows_list = [
                        _build_missing_card_dict(r)
                        for _, r in chk_team_all.iterrows()
                        if (r["_norm_cn"], r["_sub_k"]) not in included_pairs
                    ]
                    missing_cards = _sort_missing_cards(missing_rows_list)
                    target_total = int(len(chk_team_all))
                    missing_count = int(len(missing_cards))
                    completion_summary = (
                        f"Complete Team Set ({target_total}/{target_total})"
                        if missing_count == 0
                        else f"{_plural_count(missing_count, 'card', 'cards')} missing from full team set"
                    )

            recommendations.append({
                "Lot_ID": f"LOT-{lot_seq:03d}",
                "Lot_Category": "Team Set / Lot",
                "Set": set_name_str,
                "Lot_Title": f"{set_name_str} {t_clean} Team Lot ({len(chosen_skus)} Unique Cards)",
                "Unique_Cards": int(len(chosen_skus)),
                "Total_Cards": int(len(chosen_skus)),
                "Sum_Individual_Raw_USD": raw_sum,
                "Recommended_Lot_Price_USD": rec_price,
                "Pricing_Strategy": f"-{lot_discount_pct:.0f}% Team Fan Bundle",
                "Rationale": f"Includes {len(chosen_skus)} unique {t_clean} cards pulled strictly from duplicate copies.",
                "Included_SKUs": ", ".join(chosen_skus),
                "Target_Total_Cards": target_total,
                "Included_Count": int(len(included_cards)),
                "Missing_Count": missing_count,
                "Completion_Summary": completion_summary,
                "Included_Cards": included_cards,
                "Missing_Cards": missing_cards,
            })
            lot_seq += 1

    # CATEGORY 3: PARALLEL & PARTIAL RAINBOW LOTS
    for (set_name, cnum_str, player_name), rb_df in sellable_cards.groupby(["Set", "Card Number", "Player"]):
        set_name_str = _clean_str(set_name)
        cnum_clean = _clean_str(cnum_str).lstrip("#").strip()
        player_clean = _clean_str(player_name)
        if len(rb_df) >= 2:
            chosen_items = []
            subs_included = []
            for _, r_row in rb_df.iterrows():
                ck = r_row["Card_Key"]
                if surplus_skus_by_key.get(ck):
                    chosen_items.append(surplus_skus_by_key[ck][0])
                    subs_included.append(_clean_str(r_row["Subset"], "Base"))

            included_cards = _sort_included_cards([_build_included_card_dict(item) for item in chosen_items])
            if len(included_cards) >= 2:
                chosen_skus = [c["sku"] for c in included_cards]
                raw_sum = _safe_round_float(sum(c["raw_value"] for c in included_cards), 0.0)
                rec_price = _safe_round_float(raw_sum * 1.05, 0.0)

                chk_set = _get_chk_set(set_name_str)
                missing_cards = []
                target_total = int(len(included_cards))
                missing_count = 0
                completion_summary = "No checklist reference"

                if (
                    not chk_set.empty
                    and "Card Number" in chk_set.columns
                    and "Subset" in chk_set.columns
                ):
                    target_cn = norm(cnum_clean)
                    cn_matches = chk_set[chk_set["Card Number"].map(norm) == target_cn].copy()
                    if not cn_matches.empty:
                        p_matches = cn_matches
                        if "Player" in cn_matches.columns and player_clean:
                            exact_p = cn_matches[
                                cn_matches["Player"].astype(str).str.strip().str.upper() == player_clean.upper()
                            ]
                            if not exact_p.empty:
                                p_matches = exact_p.copy()
                            else:
                                norm_p = cn_matches[cn_matches["Player"].map(norm) == norm(player_clean)]
                                if not norm_p.empty:
                                    p_matches = norm_p.copy()
                        p_matches["_sub_k"] = p_matches["Subset"].map(lambda s: canonical_subset_key(s, set_name_str))
                        p_matches = p_matches.drop_duplicates(subset=["_sub_k"])
                        target_sub_keys = set(p_matches["_sub_k"])
                        included_sub_keys = {
                            canonical_subset_key(c["subset"], set_name_str) for c in included_cards
                        }
                        missing_sub_keys = target_sub_keys - included_sub_keys
                        missing_rows = p_matches[p_matches["_sub_k"].isin(missing_sub_keys)]
                        missing_cards = _sort_missing_cards([_build_missing_card_dict(r) for _, r in missing_rows.iterrows()])
                        target_total = int(len(target_sub_keys))
                        missing_count = int(len(missing_cards))
                        completion_summary = (
                            f"Complete Rainbow ({target_total}/{target_total})"
                            if missing_count == 0
                            else f"{_plural_count(missing_count, 'parallel', 'parallels')} missing from full rainbow"
                        )

                recommendations.append({
                    "Lot_ID": f"LOT-{lot_seq:03d}",
                    "Lot_Category": "Player Rainbow Lot",
                    "Set": set_name_str,
                    "Lot_Title": f"{set_name_str} #{cnum_clean} {player_clean} Rainbow Starter Lot ({', '.join(subs_included[:4])})",
                    "Unique_Cards": int(len(chosen_skus)),
                    "Total_Cards": int(len(chosen_skus)),
                    "Sum_Individual_Raw_USD": raw_sum,
                    "Recommended_Lot_Price_USD": rec_price,
                    "Pricing_Strategy": "+5% Rainbow Collector Premium",
                    "Rationale": f"Bundles {len(chosen_skus)} surplus variations/parallels of #{cnum_clean} {player_clean}.",
                    "Included_SKUs": ", ".join(chosen_skus),
                    "Target_Total_Cards": target_total,
                    "Included_Count": int(len(included_cards)),
                    "Missing_Count": missing_count,
                    "Completion_Summary": completion_summary,
                    "Included_Cards": included_cards,
                    "Missing_Cards": missing_cards,
                })
                lot_seq += 1

    non_base_sellable = sellable_cards[~sellable_cards["Subset"].str.upper().isin(("BASE", "BASE SET"))]
    for (set_name, sub_name), sub_df in non_base_sellable.groupby(["Set", "Subset"]):
        set_name_str = _clean_str(set_name)
        sub_name_str = _clean_str(sub_name)
        if len(sub_df) >= 3:
            chosen_items = []
            for _, s_row in sub_df.iterrows():
                ck = s_row["Card_Key"]
                if surplus_skus_by_key.get(ck):
                    chosen_items.append(surplus_skus_by_key[ck][0])

            included_cards = _sort_included_cards([_build_included_card_dict(item) for item in chosen_items])
            if len(included_cards) >= 3:
                chosen_skus = [c["sku"] for c in included_cards]
                raw_sum = _safe_round_float(sum(c["raw_value"] for c in included_cards), 0.0)
                rec_price = _safe_round_float(raw_sum * disc_mult, 0.0)

                chk_set = _get_chk_set(set_name_str)
                missing_cards = []
                target_total = int(len(included_cards))
                missing_count = 0
                completion_summary = "No checklist reference"

                if (
                    not chk_set.empty
                    and "Subset" in chk_set.columns
                    and "Card Number" in chk_set.columns
                ):
                    chk_sub = chk_set[
                        chk_set["Subset"].astype(str).str.strip().str.upper() == sub_name_str.upper()
                    ].copy()
                    if chk_sub.empty:
                        sub_ck = canonical_subset_key(sub_name_str, set_name_str)
                        chk_sub = chk_set[
                            chk_set["Subset"].map(lambda s: canonical_subset_key(s, set_name_str)) == sub_ck
                        ].copy()
                    if not chk_sub.empty:
                        chk_sub["_norm_cn"] = chk_sub["Card Number"].map(norm)
                        chk_sub = chk_sub[chk_sub["_norm_cn"] != ""].drop_duplicates(subset=["_norm_cn"])
                        target_cnums = set(chk_sub["_norm_cn"])
                        included_cnums = {norm(c["card_number"]) for c in included_cards if norm(c["card_number"])}
                        missing_cnums = target_cnums - included_cnums
                        missing_rows = chk_sub[chk_sub["_norm_cn"].isin(missing_cnums)]
                        missing_cards = _sort_missing_cards([_build_missing_card_dict(r) for _, r in missing_rows.iterrows()])
                        target_total = int(len(target_cnums))
                        missing_count = int(len(missing_cards))
                        completion_summary = (
                            f"Complete Insert Set ({target_total}/{target_total})"
                            if missing_count == 0
                            else f"{_plural_count(missing_count, 'card', 'cards')} missing from full insert set"
                        )

                recommendations.append({
                    "Lot_ID": f"LOT-{lot_seq:03d}",
                    "Lot_Category": "Parallel / Insert Lot",
                    "Set": set_name_str,
                    "Lot_Title": f"{set_name_str} {sub_name_str} Parallel/Insert Lot ({len(chosen_skus)} Cards)",
                    "Unique_Cards": int(len(chosen_skus)),
                    "Total_Cards": int(len(chosen_skus)),
                    "Sum_Individual_Raw_USD": raw_sum,
                    "Recommended_Lot_Price_USD": rec_price,
                    "Pricing_Strategy": f"-{lot_discount_pct:.0f}% Parallel Lot Discount",
                    "Rationale": f"{len(chosen_skus)} unique '{sub_name_str}' cards with duplicate copies in inventory.",
                    "Included_SKUs": ", ".join(chosen_skus),
                    "Target_Total_Cards": target_total,
                    "Included_Count": int(len(included_cards)),
                    "Missing_Count": missing_count,
                    "Completion_Summary": completion_summary,
                    "Included_Cards": included_cards,
                    "Missing_Cards": missing_cards,
                })
                lot_seq += 1

    # CATEGORY 4: HIGH-DUPLICATE SINGLE-CARD / PLAYER INVESTOR LOTS (4+ SURPLUS COPIES)
    high_dups = sellable_cards[sellable_cards["Surplus_Sellable_Qty"] >= 4].copy()
    for _, d_row in high_dups.iterrows():
        ck = d_row["Card_Key"]
        surplus_list = surplus_skus_by_key.get(ck, [])
        if len(surplus_list) < 4:
            continue
        lot_qty = int(min(10, len(surplus_list)))
        picked_items = surplus_list[:lot_qty]
        included_cards = _sort_included_cards([_build_included_card_dict(x) for x in picked_items])
        skus_str = ", ".join(c["sku"] for c in included_cards)
        raw_sum = _safe_round_float(sum(c["raw_value"] for c in included_cards), 0.0)
        rec_price = max(3.99, _safe_round_float(raw_sum * 0.80, 0.0))
        set_name_str = _clean_str(d_row["Set"])
        cnum_clean = _clean_str(d_row["Card Number"]).lstrip("#").strip()
        player_clean = _clean_str(d_row["Player"])
        sub_clean = _clean_str(d_row["Subset"], "Base")
        recommendations.append({
            "Lot_ID": f"LOT-{lot_seq:03d}",
            "Lot_Category": "Multi-Copy Player Lot",
            "Set": set_name_str,
            "Lot_Title": f"({lot_qty}) {set_name_str} #{cnum_clean} {player_clean} [{sub_clean}] Lot",
            "Unique_Cards": 1,
            "Total_Cards": lot_qty,
            "Sum_Individual_Raw_USD": raw_sum,
            "Recommended_Lot_Price_USD": rec_price,
            "Pricing_Strategy": "-20% Multi-Copy Bulk Investor Lot",
            "Rationale": f"Moves {lot_qty} surplus copies of #{cnum_clean} {player_clean} in one transaction while keeping {int(d_row['Target_Retain_Qty'])} in PC.",
            "Included_SKUs": skus_str,
            "Target_Total_Cards": lot_qty,
            "Included_Count": lot_qty,
            "Missing_Count": 0,
            "Completion_Summary": f"Multi-copy bulk lot ({lot_qty} copies)",
            "Included_Cards": included_cards,
            "Missing_Cards": [],
        })
        lot_seq += 1

    rec_df = pd.DataFrame(recommendations, columns=cols)
    try:
        lots_p = _live_recommended_lots()
        lots_p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            lots_p,
            json.dumps(recommendations, indent=2, allow_nan=False),
            encoding="utf-8",
        )
    except Exception:
        pass
    return rec_df


# ==============================================================================
# 3. ITEM #10: LISTING WRITER AGENT (HUMAN-WRITTEN BIO, STATS & ACCOLADES)
# ==============================================================================
def load_player_bios_cache() -> dict[str, dict]:
    """Loads cached web player bios, stats, and accolades from Inventory/player_bios_cache.json."""
    ensure_directories()
    pb_p = _live_player_bios()
    if not pb_p.exists():
        return {}
    try:
        data = json.loads(pb_p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_player_bios_cache(cache_map: dict[str, dict]) -> dict[str, dict]:
    ensure_directories()
    try:
        pb_p = _live_player_bios()
        pb_p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(pb_p, json.dumps(cache_map, indent=2), encoding="utf-8")
    except Exception:
        pass
    return cache_map


def _fetch_mlb_stats_and_awards(player_name: str) -> dict[str, str]:
    """
    Queries the official MLB StatsAPI (statsapi.mlb.com) for a player's position,
    career/season statistics, and official awards/accolades (All-Star, MVP, Gold Glove,
    Silver Slugger, Rookie of the Year, World Series, etc.), written in natural collector prose.
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    out = {"stats_summary": "", "accolades": "", "mlb_bio_line": ""}
    try:
        s_url = f"https://statsapi.mlb.com/api/v1/people/search?names={quote(player_name)}"
        resp = _bio_adaptive_get("mlb_statsapi", s_url, headers=headers, timeout=6)
        if not resp or resp.status_code != 200:
            return out
        people = (resp.json() or {}).get("people") or []
        if not people:
            return out

        person_id = people[0].get("id")
        if not person_id:
            return out

        d_url = (
            f"https://statsapi.mlb.com/api/v1/people/{person_id}"
            "?hydrate=awards,stats(group=[hitting,pitching],type=[career,yearByYear]),currentTeam"
        )
        d_resp = _bio_adaptive_get("mlb_statsapi", d_url, headers=headers, timeout=7)
        if not d_resp or d_resp.status_code != 200:
            return out
        p_data = ((d_resp.json() or {}).get("people") or [{}])[0]

        full_name = strip_accents(str(p_data.get("fullName") or player_name)).strip()
        pos_name = str((p_data.get("primaryPosition") or {}).get("name") or "").strip()
        curr_team = strip_accents(str((p_data.get("currentTeam") or {}).get("name") or "")).strip()
        debut = str(p_data.get("mlbDebutDate") or "").strip()
        bat_side = str((p_data.get("batSide") or {}).get("description") or "").strip()
        pitch_hand = str((p_data.get("pitchHand") or {}).get("description") or "").strip()

        bio_sentence = f"{full_name} is a {pos_name.lower() or 'ballplayer'}"
        if curr_team:
            bio_sentence += f" for the {curr_team}"
        if debut:
            bio_sentence += f" who made his big-league debut in {debut[:4]}"
        if bat_side and pitch_hand:
            bio_sentence += f" (bats {bat_side.lower()}, throws {pitch_hand.lower()})"
        out["mlb_bio_line"] = bio_sentence + "."

        awards_raw = p_data.get("awards") or []
        major_award_counts: dict[str, int] = defaultdict(int)
        for aw in awards_raw:
            aw_name = strip_accents(str(aw.get("name") or "")).strip()
            up_aw = aw_name.upper()
            if "ALL-STAR" in up_aw and ("AL " in up_aw or "NL " in up_aw or "MLB" in up_aw):
                major_award_counts["MLB All-Star"] += 1
            elif "MOST VALUABLE PLAYER" in up_aw and ("AL " in up_aw or "NL " in up_aw):
                major_award_counts["MVP"] += 1
            elif "CY YOUNG" in up_aw:
                major_award_counts["Cy Young Award winner"] += 1
            elif "ROOKIE OF THE YEAR" in up_aw or "BBWAA ROOKIE" in up_aw:
                major_award_counts["Rookie of the Year"] += 1
            elif "SILVER SLUGGER" in up_aw:
                major_award_counts["Silver Slugger"] += 1
            elif "GOLD GLOVE" in up_aw:
                major_award_counts["Gold Glove winner"] += 1
            elif "WORLD SERIES CHAMPION" in up_aw:
                major_award_counts["World Series Champion"] += 1
            elif "HALL OF FAME" in up_aw:
                major_award_counts["Baseball Hall of Fame inductee"] += 1
            elif "ALL-MLB" in up_aw:
                major_award_counts["All-MLB selection"] += 1
            elif "FUTURES GAME" in up_aw:
                major_award_counts["All-Star Futures Game selection"] += 1

        accolade_pills = []
        for aw_label, cnt in major_award_counts.items():
            if "Hall of Fame" in aw_label:
                accolade_pills.append("Baseball Hall of Fame inductee")
            elif cnt > 1:
                accolade_pills.append(f"{cnt}x {aw_label}")
            else:
                accolade_pills.append(aw_label)
        if accolade_pills:
            out["accolades"] = ", ".join(accolade_pills[:7])

        stats_list = p_data.get("stats") or []
        is_pitcher = "PITCHER" in pos_name.upper() or pos_name.upper() == "TWO-WAY PLAYER"
        is_hitter = not ("PITCHER" in pos_name.upper() and pos_name.upper() != "TWO-WAY PLAYER")

        stat_parts = []
        for s_block in stats_list:
            grp = str((s_block.get("group") or {}).get("displayName") or "").lower()
            s_type = str((s_block.get("type") or {}).get("displayName") or "").lower()
            splits = s_block.get("splits") or []
            if not splits:
                continue

            if s_type == "career":
                st = splits[-1].get("stat") or {}
                if grp == "hitting" and is_hitter and int(st.get("gamesPlayed", 0) or 0) > 0:
                    stat_parts.append(
                        f"Across {st.get('gamesPlayed', 0)} career MLB games, he has posted a {st.get('avg', '.---')} batting average "
                        f"with {st.get('homeRuns', 0)} home runs, {st.get('rbi', 0)} RBIs, {st.get('hits', 0)} hits, and a {st.get('ops', '.---')} OPS."
                    )
                elif grp == "pitching" and is_pitcher and int(st.get("gamesPlayed", 0) or 0) > 0:
                    stat_parts.append(
                        f"On the mound, he holds a {st.get('wins', 0)}-{st.get('losses', 0)} career record with a {st.get('era', '-.--')} ERA, "
                        f"{st.get('strikeOuts', 0)} strikeouts, and a {st.get('whip', '-.--')} WHIP over {st.get('inningsPitched', '0.0')} innings pitched."
                    )
            elif s_type == "yearbyyear" and splits:
                last_split = splits[-1]
                yr_s = str(last_split.get("season") or "")
                st = last_split.get("stat") or {}
                if grp == "hitting" and is_hitter and int(st.get("gamesPlayed", 0) or 0) >= 10:
                    stat_parts.append(
                        f"In {yr_s}, he hit {st.get('avg', '.---')} with {st.get('homeRuns', 0)} HRs, {st.get('rbi', 0)} RBIs, and a {st.get('ops', '.---')} OPS."
                    )
                elif grp == "pitching" and is_pitcher and int(st.get("gamesPlayed", 0) or 0) >= 3:
                    stat_parts.append(
                        f"In {yr_s}, he went {st.get('wins', 0)}-{st.get('losses', 0)} with a {st.get('era', '-.--')} ERA and {st.get('strikeOuts', 0)} strikeouts."
                    )

        if stat_parts:
            out["stats_summary"] = " ".join(stat_parts[:2])
    except Exception:
        pass
    return out


def _fetch_wikipedia_player_bio(player_name: str, sport_hint: str = "baseball") -> str:
    """
    Fetches a clean 2-sentence player biography from Wikipedia's REST API,
    stripping phonetic pronunciation clutter so it reads naturally.
    """
    headers = {"User-Agent": "TabulasCardHub/1.0 (https://localhost; support@tabulas.local)"}
    clean_name = strip_accents(player_name).strip()
    candidates = [
        clean_name.replace(" ", "_"),
        f"{clean_name.replace(' ', '_')}_({sport_hint}_player)",
        f"{clean_name.replace(' ', '_')}_(baseball)",
        f"{clean_name.replace(' ', '_')}_(American_football)",
        f"{clean_name.replace(' ', '_')}_(basketball)",
    ]
    for slug in candidates:
        try:
            url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote(slug)}"
            resp = _bio_adaptive_get("wikipedia", url, headers=headers, timeout=5)
            if not resp or resp.status_code != 200:
                continue
            data = resp.json() or {}
            if data.get("type") == "disambiguation":
                continue
            extract = strip_accents(str(data.get("extract") or "")).strip()
            if len(extract) < 40:
                continue
            sentences = re.split(r"(?<=[.!?])\s+", extract)
            bio_short = " ".join(sentences[:2]).strip()
            bio_short = re.sub(r"\s*\([^)]*born\s+[^)]*\)", "", bio_short)
            return re.sub(r"\s+", " ", bio_short).strip()
        except Exception:
            continue
    return ""


def fetch_and_cache_player_profile(
    player_name: str,
    team_name: str = "",
    set_name: str = "",
    force_refresh: bool = False,
    cache_ttl_days: int = 14,
) -> dict[str, str]:
    """
    Retrieves (or refreshes from the web) a player's standard biography, career/season stats,
    and career accolades. Supports multi-player cards ('/' separated).
    """
    cache_map = load_player_bios_cache()
    players = [p.strip() for p in strip_accents(str(player_name or "")).split("/") if p.strip()]
    if not players:
        return {"bio": "", "stats": "", "accolades": ""}

    sport_hint = "baseball"
    if "football" in set_name.lower() or "nfl" in set_name.lower():
        sport_hint = "American_football"
    elif "basketball" in set_name.lower() or "nba" in set_name.lower():
        sport_hint = "basketball"

    bios_out = []
    stats_out = []
    accolades_out = []
    cache_updated = False
    now_ep = time.time()

    for p_single in players[:3]:
        p_key = norm(p_single)
        if not p_key or p_key in ("UNKNOWNPLAYER", "CHECKLIST") or p_key.startswith("CHECKLISTTEAMCARD"):
            continue
        cached_entry = cache_map.get(p_key)
        is_fresh = False
        if cached_entry and not force_refresh:
            age_days = (now_ep - float(cached_entry.get("updated_epoch", 0.0))) / 86400.0
            if age_days <= float(cache_ttl_days) and cached_entry.get("bio"):
                is_fresh = True

        if not is_fresh:
            mlb_info = (
                _fetch_mlb_stats_and_awards(p_single)
                if sport_hint == "baseball"
                else {"stats_summary": "", "accolades": "", "mlb_bio_line": ""}
            )
            wiki_bio = _fetch_wikipedia_player_bio(p_single, sport_hint=sport_hint)
            final_bio = wiki_bio or mlb_info.get("mlb_bio_line") or ""
            cached_entry = {
                "player": p_single,
                "bio": final_bio,
                "stats": mlb_info.get("stats_summary", ""),
                "accolades": mlb_info.get("accolades", ""),
                "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "updated_epoch": now_ep,
            }
            cache_map[p_key] = cached_entry
            cache_updated = True

        if cached_entry.get("bio"):
            bios_out.append(cached_entry["bio"])
        if cached_entry.get("stats"):
            stats_out.append(f"{p_single}: {cached_entry['stats']}" if len(players) > 1 else cached_entry["stats"])
        if cached_entry.get("accolades"):
            accolades_out.append(
                f"{p_single} ({cached_entry['accolades']})" if len(players) > 1 else cached_entry["accolades"]
            )

    if cache_updated:
        save_player_bios_cache(cache_map)

    return {
        "bio": " ".join(bios_out),
        "stats": " ".join(stats_out),
        "accolades": ", ".join(accolades_out),
    }


def extract_card_back_blurb_and_accolades(card_row: dict, force_web_refresh: bool = False) -> dict[str, str]:
    """
    Fetches standard web-sourced player biography, official career/season statistics,
    and career accolades for a card.
    """
    player_raw = strip_accents(str(card_row.get("Player", ""))).strip()
    team_raw = strip_accents(str(card_row.get("Team", ""))).strip()
    set_name = str(card_row.get("Set", "")).strip()

    profile = fetch_and_cache_player_profile(
        player_name=player_raw,
        team_name=team_raw,
        set_name=set_name,
        force_refresh=force_web_refresh,
    )
    return {
        "accolades": profile.get("accolades", ""),
        "card_back_blurb": profile.get("bio", ""),
        "stats_summary": profile.get("stats", ""),
    }


def load_set_blurbs_cache() -> dict[str, dict]:
    ensure_directories()
    sb_p = _live_set_blurbs()
    if not sb_p.exists():
        return {}
    try:
        data = json.loads(sb_p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_set_blurbs_cache(cache_map: dict[str, dict]) -> dict[str, dict]:
    ensure_directories()
    try:
        sb_p = _live_set_blurbs()
        sb_p.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(sb_p, json.dumps(cache_map, indent=2), encoding="utf-8")
    except Exception:
        pass
    return cache_map


def save_custom_set_blurb(set_name: str, blurb_text: str) -> dict:
    clean_set = strip_accents(str(set_name or "")).strip()
    if not clean_set:
        return {"set": "", "blurb": ""}
    cache_map = load_set_blurbs_cache()
    s_key = norm(clean_set)
    entry = {
        "set": clean_set,
        "blurb": str(blurb_text or "").strip(),
        "is_custom": True,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    cache_map[s_key] = entry
    save_set_blurbs_cache(cache_map)
    return entry


def _build_default_set_blurb(set_name: str) -> str:
    s_clean = strip_accents(str(set_name or "")).strip()
    low = s_clean.lower()
    m_yr = re.search(r"\b((?:19|20)\d{2}(?:-\d{2})?)\b", s_clean)
    yr_s = m_yr.group(1) if m_yr else ""

    if "allen" in low and "ginter" in low:
        return (
            f"The {s_clean} release continues Topps' beloved vintage-inspired tobacco-card tradition, "
            "pairing MLB stars and rookies with pop-culture icons, world champions, and framed mini inserts on classic textured card stock."
        )
    if "chrome" in low and "sapphire" in low:
        return (
            f"{s_clean} is Topps' ultra-limited online-exclusive cracked-ice Chromium release, "
            "highly sought after by collectors for its signature blue-sapphire refractor finish and low-numbered parallels."
        )
    if "chrome" in low and "topps" in low:
        return (
            f"{s_clean} brings the flagship checklist onto premium Chromium card stock, "
            "featuring refractor rainbows, rookie debuts, and crisp metallic photography prized by modern collectors."
        )
    if "heritage" in low:
        return (
            f"{s_clean} honors classic vintage Topps card design on traditional heritage paper stock, "
            "blending nostalgic throwback styling with today's top rookies, short prints, and image variations."
        )
    if "bowman" in low:
        return (
            f"{s_clean} is the premier hobby showcase for baseball's top prospects and 1st Bowman debuts, "
            "combining crisp paper and Chrome cards with sought-after parallel rainbows."
        )
    if "prizm" in low:
        return (
            f"{s_clean} is Panini's flagship opti-chrome release, renowned across the hobby for its vibrant "
            "Prizm parallels, sharp action photography, and strong long-term collector demand."
        )
    if "topps" in low and "baseball" in low:
        return (
            f"{s_clean} is the cornerstone flagship baseball release of the {yr_s or 'modern'} collecting season, "
            "showcasing the league's biggest superstars, key Rookie Cards, foil parallels, and classic hobby inserts."
        )
    return (
        f"From the {s_clean} release, this officially licensed trading card highlights standout players, "
        "crisp photography, and collectible design details favored by set builders and player collectors alike."
    )


def fetch_and_cache_set_blurb(set_name: str, force_refresh: bool = False, reset_to_default: bool = False) -> dict:
    """Returns cached or newly generated collector prose blurb for a Card Set."""
    clean_set = strip_accents(str(set_name or "")).strip()
    if not clean_set:
        return {"set": "", "blurb": "", "is_custom": False}
    cache_map = load_set_blurbs_cache()
    s_key = norm(clean_set)
    existing = cache_map.get(s_key)
    if not reset_to_default and existing and existing.get("blurb") and (not force_refresh or existing.get("is_custom")):
        return existing

    blurb = _build_default_set_blurb(clean_set)
    entry = {
        "set": clean_set,
        "blurb": blurb,
        "is_custom": False,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    cache_map[s_key] = entry
    save_set_blurbs_cache(cache_map)
    return entry


def build_seo_listing_title(card_row: dict, max_len: int = 80) -> str:
    """
    Constructs a high-converting eBay / CollX SEO title strictly <= 80 characters:
      '{Set} #{CardNumber} {Player} {RC/ASR/Auto} {Subset} {#/PrintRun} {Team}'
    """
    set_raw = strip_accents(str(card_row.get("Set", ""))).strip()
    set_short = re.sub(r"\b(Baseball|Football|Basketball|Hockey|Soccer)\b", "", set_raw, flags=re.IGNORECASE).strip()
    cnum = str(card_row.get("Card Number") or card_row.get("Card_Number") or "").strip().lstrip("#")
    player = strip_accents(str(card_row.get("Player", ""))).strip()
    subset = strip_accents(str(card_row.get("Subset") or card_row.get("Subset_Parallel") or "Base")).strip()
    team = strip_accents(str(card_row.get("Team", ""))).strip()
    pr = format_print_run(card_row.get("Print Run") or card_row.get("Print_Run") or "")
    attrs = str(card_row.get("Attributes", "")).upper()

    pr_tag = "1/1" if pr == "1" else (f"#/{pr}" if pr else "")
    sub_tag = "" if subset.upper() in ("BASE", "BASE SET") else subset
    rc_badge = "RC" if re.search(r"\bRC\b", attrs) and "RC" not in player.upper() else (
        "All-Star Rookie" if re.search(r"\bASR\b", attrs) else ""
    )

    parts = [set_short, f"#{cnum}" if cnum else "", player, rc_badge]
    if sub_tag:
        parts.append(sub_tag)
    if pr_tag and pr_tag not in sub_tag:
        parts.append(pr_tag)
    if team and team.upper() != "NO TEAM" and team.lower() not in player.lower():
        parts.append(team)

    full_title = re.sub(r"\s+", " ", " ".join(p for p in parts if p)).strip()
    if len(full_title) <= max_len:
        return full_title

    if team and " " in team:
        nick = team.split()[-1]
        parts_nick = [set_short, f"#{cnum}" if cnum else "", player, sub_tag, pr_tag, nick]
        cand_nick = re.sub(r"\s+", " ", " ".join(p for p in parts_nick if p)).strip()
        if len(cand_nick) <= max_len:
            return cand_nick

    parts_no_tm = [set_short, f"#{cnum}" if cnum else "", player, sub_tag, pr_tag]
    cand_no_tm = re.sub(r"\s+", " ", " ".join(p for p in parts_no_tm if p)).strip()
    if len(cand_no_tm) <= max_len:
        return cand_no_tm

    return cand_no_tm[:max_len].rsplit(" ", 1)[0].strip()


def generate_card_listing_copy(
    card_row: dict,
    platform: str = "eBay & CollX",
    include_pregrade_notes: bool = True,
    extract_back_ocr_blurb: bool = True,
    force_web_refresh: bool = False,
    shipping_policy_note: str = DEFAULT_SHIPPING_POLICY_NOTE,
    content_options: Optional[dict] = None,
    custom_set_blurb: Optional[str] = None,
) -> dict[str, str]:
    """
    Item #10: Generates natural, human-sounding collector listing copy for a single physical card SKU,
    respecting granular `content_options` toggles (opening, set blurb, player bio, stats, accolades,
    scanner pre-grade notes, computer-grading disclaimer, shipping policy, 48h as-is disclaimer, SKU ref).
    """
    opts = dict(DEFAULT_LISTING_CONTENT_OPTIONS)
    opts["include_pregrade_notes"] = bool(include_pregrade_notes)
    if not extract_back_ocr_blurb:
        opts["include_player_bio"] = False
        opts["include_player_stats"] = False
        opts["include_player_accolades"] = False
    if isinstance(content_options, dict):
        for k, v in content_options.items():
            if k in opts:
                opts[k] = bool(v)

    sku_str = str(card_row.get("SKU", "")).strip()
    set_name = strip_accents(str(card_row.get("Set", ""))).strip()
    sub_name = strip_accents(str(card_row.get("Subset") or card_row.get("Subset_Parallel") or "Base")).strip()
    cnum_str = str(card_row.get("Card Number") or card_row.get("Card_Number") or "").strip().lstrip("#")
    player_name = strip_accents(str(card_row.get("Player", ""))).strip()
    team_name = strip_accents(str(card_row.get("Team", ""))).strip()
    pr_str = format_print_run(card_row.get("Print Run") or card_row.get("Print_Run") or "")
    rec_price = str(card_row.get("Rec_Sale_Price") or card_row.get("Raw_Price") or "2.00").strip()
    hold_tag = str(card_row.get("Hold_Tag", "For Sale")).strip()

    seo_title = build_seo_listing_title(card_row, max_len=80)
    need_player_web = opts["include_player_bio"] or opts["include_player_stats"] or opts["include_player_accolades"]
    blurb_data = (
        extract_card_back_blurb_and_accolades(card_row, force_web_refresh=force_web_refresh)
        if need_player_web
        else {"accolades": "", "card_back_blurb": "", "stats_summary": ""}
    )

    set_blurb_text = ""
    if opts["include_set_blurb"]:
        if custom_set_blurb and str(custom_set_blurb).strip():
            set_blurb_text = str(custom_set_blurb).strip()
        elif set_name:
            set_blurb_text = fetch_and_cache_set_blurb(set_name).get("blurb", "")

    is_base = sub_name.upper() in ("BASE", "BASE SET")
    team_phrase = f" ({team_name})" if team_name and team_name.upper() != "NO TEAM" else ""
    pr_phrase = (
        ", a 1/1 One-of-One"
        if pr_str == "1"
        else (f", serial-numbered #/{pr_str}" if pr_str else "")
    )

    paragraphs = []
    if opts["include_opening"]:
        if is_base:
            opening_line = (
                f"Up for sale is a {set_name} #{cnum_str} {player_name}{team_phrase} Base card{pr_phrase}. "
                f"This card was pulled, sleeved immediately, and scanned directly in its holder."
            )
        else:
            opening_line = (
                f"Up for sale is a {set_name} #{cnum_str} {player_name}{team_phrase} {sub_name}{pr_phrase}. "
                f"A great addition to any {player_name}{(' or ' + team_name) if team_name and team_name.upper() != 'NO TEAM' else ''} collection or set build."
            )
        if "Make Me an Offer" in hold_tag:
            opening_line += " Feel free to send over a reasonable offer if you're looking to add this one to your collection."
        paragraphs.append(opening_line)

    if opts["include_set_blurb"] and set_blurb_text:
        paragraphs.append(f"About the Set: {set_blurb_text}")

    player_sentences = []
    if opts["include_player_bio"] and blurb_data.get("card_back_blurb"):
        player_sentences.append(blurb_data["card_back_blurb"].strip())
    if opts["include_player_stats"] and blurb_data.get("stats_summary"):
        player_sentences.append(blurb_data["stats_summary"].strip())
    if opts["include_player_accolades"] and blurb_data.get("accolades"):
        player_sentences.append(f"Career honors include: {blurb_data['accolades'].strip()}.")
    if player_sentences:
        paragraphs.append(" ".join(player_sentences))

    cond_sentences = []
    if opts["include_pregrade_notes"]:
        est_psa = str(card_row.get("Est_PSA", "")).strip()
        est_bgs = str(card_row.get("Est_BGS", "")).strip()
        cent_lr = str(card_row.get("Centering_LR", "")).strip()
        cent_tb = str(card_row.get("Centering_TB", "")).strip()
        g_notes = str(card_row.get("Grading_Notes", "")).strip()
        details_bits = []
        if cent_lr or cent_tb:
            details_bits.append(f"centering around {cent_lr or '50/50'} L/R and {cent_tb or '50/50'} T/B")
        if est_psa or est_bgs:
            details_bits.append(f"an automated pre-grade estimate of PSA {est_psa or '9.0'} / BGS {est_bgs or '9.0'}")
        if details_bits:
            cond_sentences.append(f"Condition Notes: Our scanner check measured {' with '.join(details_bits)}.")
        if g_notes:
            cond_sentences.append(f"Inspection notes: {g_notes}.")
    if opts["include_grading_disclaimer"]:
        cond_sentences.append(COMPUTER_GRADING_DISCLAIMER)
    if cond_sentences:
        paragraphs.append(" ".join(cond_sentences))

    if opts["include_shipping_policy"]:
        paragraphs.append(f"Shipping & Packaging: {shipping_policy_note}")
    if opts["include_as_is_disclaimer"]:
        paragraphs.append(AS_IS_48HR_DISCLAIMER)
    if opts["include_sku_ref"] and sku_str:
        paragraphs.append(f"Inventory Ref: {sku_str}")

    return {
        "SEO_Title_80Char": seo_title,
        "Description_Body": "\n\n".join(paragraphs),
        "Recommended_Price": rec_price,
        "Set_Blurb": set_blurb_text,
        "Accolades": blurb_data.get("accolades", ""),
        "Card_Back_Blurb": blurb_data.get("card_back_blurb", ""),
        "Stats_Summary": blurb_data.get("stats_summary", ""),
    }


def generate_lot_listing_copy(lot_row: dict, inv_df: pd.DataFrame) -> dict[str, str]:
    """Generates custom SEO title and description for a recommended Set, Team Lot, or Rainbow Lot."""
    lot_title_raw = strip_accents(str(lot_row.get("Lot_Title", "Trading Card Lot"))).strip()
    seo_title = lot_title_raw[:80].rsplit(" ", 1)[0] if len(lot_title_raw) > 80 else lot_title_raw

    skus_list = [s.strip() for s in str(lot_row.get("Included_SKUs", "")).split(",") if s.strip()]
    lot_cards_df = inv_df[inv_df["SKU"].isin(skus_list)] if (inv_df is not None and not inv_df.empty) else pd.DataFrame()

    card_bullet_lines = []
    if not lot_cards_df.empty:
        for _, r in lot_cards_df.head(35).iterrows():
            pr = format_print_run(r.get("Print Run", ""))
            pr_s = f" (#/{pr})" if pr else ""
            card_bullet_lines.append(
                f"  - #{r.get('Card Number','')} {r.get('Player','')} [{r.get('Subset','Base')}]{pr_s} (SKU {r.get('SKU','')})"
            )
        if len(lot_cards_df) > 35:
            card_bullet_lines.append(f"  - ... plus {len(lot_cards_df) - 35} additional cards in this lot!")

    body_lines = [
        f"Up for sale is a {lot_title_raw} from {lot_row.get('Set', '')} ({lot_row.get('Total_Cards', len(skus_list))} total cards, {lot_row.get('Unique_Cards', len(skus_list))} unique).",
        "",
        "Cards Included in This Lot:",
        *(card_bullet_lines or ["  - Complete bundle as titled"]),
        "",
        f"Condition Note: {COMPUTER_GRADING_DISCLAIMER}",
        "",
        f"Shipping & Packaging: {DEFAULT_SHIPPING_POLICY_NOTE}",
        "",
        AS_IS_48HR_DISCLAIMER,
        f"Lot Ref: {lot_row.get('Lot_ID', 'LOT')}",
    ]
    return {
        "SEO_Title_80Char": seo_title,
        "Description_Body": "\n".join(body_lines),
        "Recommended_Price": f"{_safe_float(lot_row.get('Recommended_Lot_Price_USD'), 9.99):.2f}",
    }


def load_listing_drafts_df() -> pd.DataFrame:
    ensure_directories()
    ld_p = _live_listing_drafts()
    if not ld_p.exists():
        return pd.DataFrame(columns=LISTING_DRAFTS_COLUMNS)
    try:
        df = pd.read_csv(ld_p, dtype=str, keep_default_na=False)
        for c in LISTING_DRAFTS_COLUMNS:
            if c not in df.columns:
                df[c] = ""
        return df[LISTING_DRAFTS_COLUMNS]
    except Exception:
        return pd.DataFrame(columns=LISTING_DRAFTS_COLUMNS)


def save_listing_drafts_df(df: pd.DataFrame) -> pd.DataFrame:
    ensure_directories()
    out = df.copy()
    for c in LISTING_DRAFTS_COLUMNS:
        if c not in out.columns:
            out[c] = ""
    out = out.drop_duplicates(subset=["Draft_ID"], keep="last")[LISTING_DRAFTS_COLUMNS].reset_index(drop=True)
    ld_p = _live_listing_drafts()
    ld_p.parent.mkdir(parents=True, exist_ok=True)
    with _cfg.interprocess_file_lock(ld_p.with_suffix(".csv.lock")):
        atomic_write_text(ld_p, out.to_csv(index=False), encoding="utf-8-sig")
    return out


def _read_drafts_for_delete(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame(columns=LISTING_DRAFTS_COLUMNS)
    df = pd.read_csv(path, dtype=str, keep_default_na=False)
    for c in LISTING_DRAFTS_COLUMNS:
        if c not in df.columns:
            df[c] = ""
    return df[LISTING_DRAFTS_COLUMNS]


def delete_listing_drafts_bulk(draft_ids, drafts_path=None) -> dict:
    """Atomically removes multiple listing drafts (by Draft_ID) in a single write.

    Only touches Listing_Drafts.csv (or `drafts_path`); never inventory files.
    """
    path = Path(drafts_path) if drafts_path else _live_listing_drafts()
    ids: list = []
    for d in (draft_ids or []):
        s = str(d).strip()
        if s and s not in ids:
            ids.append(s)
    df = _read_drafts_for_delete(path)
    existing = set(df["Draft_ID"].astype(str).str.strip())
    deleted_ids = [i for i in ids if i in existing]
    missing_ids = [i for i in ids if i not in existing]
    if deleted_ids:
        keep = ~df["Draft_ID"].astype(str).str.strip().isin(deleted_ids)
        df = df[keep].reset_index(drop=True)
        atomic_write_text(path, df.to_csv(index=False), encoding="utf-8-sig")
    return {
        "success": bool(deleted_ids),
        "deleted_ids": deleted_ids,
        "deleted_count": len(deleted_ids),
        "missing_ids": missing_ids,
        "remaining_count": int(len(df)),
    }


def delete_listing_draft(draft_id: str, drafts_path=None) -> dict:
    """Atomically deletes a single listing draft by Draft_ID."""
    did = str(draft_id or "").strip()
    res = delete_listing_drafts_bulk([did] if did else [], drafts_path=drafts_path)
    if res["deleted_count"] > 0:
        return {"success": True, "deleted_id": did, "remaining_count": res["remaining_count"]}
    return {
        "success": False,
        "not_found": True,
        "error": f"Listing draft not found: {did}" if did else "No draft id provided",
        "deleted_id": did,
        "remaining_count": res["remaining_count"],
    }


# ------------------------------------------------------------------------------
# GRADING RECOMMENDATION FILTERS (pure)
# ------------------------------------------------------------------------------
def _rec_get(rec: dict, *keys, default=""):
    for k in keys:
        if k in rec and rec[k] is not None and str(rec[k]).strip() != "":
            return rec[k]
    return default


def _rec_num(v) -> Optional[float]:
    if v is None:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", str(v).replace(",", "").replace("$", ""))
    return float(m.group(0)) if m else None


def _rec_net_profit(rec: dict) -> Optional[float]:
    return _rec_num(_rec_get(rec, "Max_Net_Gain", "max_net_gain", "net_profit", "Net_Profit", "net_gain", default=None))


def _rec_roi_pct(rec: dict) -> Optional[float]:
    direct = _rec_num(_rec_get(rec, "ROI_Pct", "roi_pct", "ROI", "roi", "Max_ROI_Pct", default=None))
    if direct is not None:
        return direct
    net = _rec_net_profit(rec)
    base = _rec_num(_rec_get(rec, "Raw_Price", "raw_price", "raw_value", default=None))
    if net is not None and base and base > 0:
        return net / base * 100.0
    return None


def _rec_grader(rec: dict) -> str:
    g = str(_rec_get(rec, "Best_Grader", "best_grader", "grader", "Grader", default="")).strip()
    u = g.upper()
    if u in ("PSA", "BGS"):
        return u
    if u in ("", "RAW", "HOLD", "HOLD RAW", "NONE"):
        return "Hold Raw"
    return g


def _rec_grade_str(rec: dict) -> str:
    return str(_rec_get(rec, "Est_Grade", "est_grade", "Est_Grade_Label", default="")).strip()


def _rec_grade_for(rec: dict, company: str) -> Optional[float]:
    key = "Est_PSA" if company == "PSA" else "Est_BGS"
    v = _rec_num(_rec_get(rec, key, key.lower(), default=None))
    if v is None:
        v = _rec_num(_rec_grade_str(rec))
    return v


def _rec_matches_grade(rec: dict, est_grade: str) -> bool:
    spec = str(est_grade or "").strip()
    if not spec or spec.lower() == "all":
        return True
    m = re.match(r"^(PSA|BGS)\s*(\d+(?:\.\d+)?)(\+?)$", spec, re.I)
    if m:
        company, target, plus = m.group(1).upper(), float(m.group(2)), bool(m.group(3))
        val = _rec_grade_for(rec, company)
        if val is None:
            return False
        return val >= target if plus else abs(val - target) < 1e-9 or (company == "PSA" and val >= target and target >= 10)
    if spec.endswith("+") and _rec_num(spec) is not None:
        val = _rec_num(_rec_grade_str(rec))
        return val is not None and val >= float(_rec_num(spec))
    gs = _rec_grade_str(rec)
    if gs.lower() == spec.lower():
        return True
    a, b = _rec_num(gs), _rec_num(spec)
    return a is not None and b is not None and abs(a - b) < 1e-9


def filter_grading_recommendations(recs, filters: Optional[dict] = None) -> dict:
    """Pure filter over grading recommendation records (Inventory-style fields:
    Player, Set, Subset/Subset_Parallel/Parallel, Est_Grade/Est_PSA/Est_BGS,
    Best_Grader, Max_Net_Gain, optional ROI_Pct, Raw_Price).
    Snake/camel aliases are tolerated for reads; records are returned unmodified.
    """
    recs = [r for r in (recs or []) if isinstance(r, dict)]
    f = filters or {}

    def _s(k):
        return str(f.get(k) if f.get(k) is not None else "").strip()

    def _active(v):
        return bool(v) and v.lower() != "all"

    player = _s("player").lower()
    set_name = _s("set_name")
    subset = _s("subset")
    est_grade = _s("est_grade")
    grader = _s("grader")
    min_net = _rec_num(f.get("min_net_profit")) if f.get("min_net_profit") not in (None, "") else None
    min_roi = _rec_num(f.get("min_roi_pct")) if f.get("min_roi_pct") not in (None, "") else None

    def _rec_set(r):
        return str(_rec_get(r, "Set", "set", "set_name", default="")).strip()

    def _rec_subsets(r):
        vals = [_rec_get(r, k, default="") for k in ("Subset", "subset", "Subset_Parallel", "Parallel", "parallel")]
        return [str(v).strip() for v in vals if str(v).strip()]

    items = []
    for r in recs:
        if player and player not in str(_rec_get(r, "Player", "player", "Player_or_Bundle", default="")).lower():
            continue
        if _active(set_name) and _rec_set(r).lower() != set_name.lower():
            continue
        if _active(subset) and subset.lower() not in [x.lower() for x in _rec_subsets(r)]:
            continue
        if not _rec_matches_grade(r, est_grade):
            continue
        if _active(grader) and _rec_grader(r).lower() != grader.lower():
            continue
        if min_net is not None:
            n = _rec_net_profit(r)
            if n is None or n < min_net:
                continue
        if min_roi is not None:
            ro = _rec_roi_pct(r)
            if ro is None or ro < min_roi:
                continue
        items.append(r)

    def _sorted(vals):
        return sorted({v for v in vals if v}, key=lambda x: x.lower())

    def _grade_key(g):
        n = _rec_num(g)
        return (0, -n, g) if n is not None else (1, 0.0, g)

    return {
        "items": items,
        "total_count": len(recs),
        "filtered_count": len(items),
        "filter_options": {
            "sets": _sorted([_rec_set(r) for r in recs]),
            "subsets": _sorted([s for r in recs for s in _rec_subsets(r)]),
            "grades": sorted({_rec_grade_str(r) for r in recs if _rec_grade_str(r)}, key=_grade_key),
            "graders": _sorted([_rec_grader(r) for r in recs]),
        },
    }


def compute_expense_based_strategy_recommendations(inv_df: pd.DataFrame, cfg: Optional[dict] = None) -> dict:
    """
    Analyzes logged expenses (Inventory/Expenses.csv) against current For-Sale inventory
    to generate actionable pricing, floor, and break-even strategy recommendations.
    """
    if cfg is None:
        cfg = load_expenses_and_pricing_config()
    summary = compute_expense_and_cost_basis_summary(inv_df, cfg=cfg)
    strat = cfg.get("pricing_strategy", {})

    curr_floor = _safe_float(strat.get("global_min_price_floor"), 1.49)
    curr_markup = _safe_float(strat.get("market_markup_pct"), 50.0)
    avg_be = float(summary.get("avg_break_even_price", 1.25))
    avg_min = float(summary.get("avg_min_sale_price", 1.49))
    unit_cogs = float(summary.get("overall_unit_cogs", 0.25))
    total_exp = float(summary.get("total_expenses", 0.0))

    active_inv = inv_df[inv_df["Status"] != "Sold"].copy() if (inv_df is not None and not inv_df.empty) else pd.DataFrame()
    if not active_inv.empty:
        raw_series = pd.to_numeric(active_inv.get("Raw_Price", 0.0), errors="coerce").fillna(0.0)
        rec_series = pd.to_numeric(active_inv.get("Rec_Sale_Price", raw_series), errors="coerce").fillna(0.0)
        total_verified_market_val = round(float(raw_series[raw_series > 0.0].sum()), 2)
        total_rec_val = round(float(rec_series.sum()), 2)
        comped_count = int((raw_series > 0.0).sum())
        uncomped_count = int(len(active_inv) - comped_count)
    else:
        total_verified_market_val = 0.0
        total_rec_val = 0.0
        comped_count = 0
        uncomped_count = 0

    recommendations = []
    if curr_floor < avg_min:
        recommendations.append({
            "priority": "HIGH",
            "title": f"Raise Global Price Floor to ${avg_min:.2f}",
            "detail": (
                f"Your current floor (${curr_floor:.2f}) is below your cost-recovered minimum sale price "
                f"(${avg_min:.2f} based on ${unit_cogs:.2f}/card COGS + ${summary['supplies_per_order']:.2f} supplies/order)."
            ),
            "suggested_patch": {"global_min_price_floor": round(avg_min, 2)},
        })
    if total_exp > 0 and total_rec_val < total_exp * 1.25:
        target_mk = round(min(150.0, max(curr_markup + 15.0, 60.0)), 1)
        recommendations.append({
            "priority": "MEDIUM",
            "title": f"Increase Market Markup to {target_mk:.0f}% to Cover Overhead",
            "detail": (
                f"Total logged expenses (${total_exp:,.2f}) vs. projected sellable inventory value "
                f"(${total_rec_val:,.2f}) leaves a thin margin after marketplace fees. Raising markup to {target_mk:.0f}% improves net recovery."
            ),
            "suggested_patch": {"market_markup_pct": target_mk},
        })
    if summary.get("cards_to_break_even", 0) > max(1, len(active_inv)):
        recommendations.append({
            "priority": "INFO",
            "title": "Bundle Low-Dollar Commons into Team/Set Lots",
            "detail": (
                f"Selling singles individually requires ~{summary['cards_to_break_even']:,} sales to break even. "
                "Bundling sub-$2 cards into 10-25 card Team or Set Builder lots amortizes the $0.30 fixed fee and packaging cost."
            ),
            "suggested_patch": {},
        })
    if not recommendations:
        recommendations.append({
            "priority": "OK",
            "title": "Pricing Strategy Covers All Logged Expenses",
            "detail": (
                f"Your floor (${curr_floor:.2f}) exceeds break-even (${avg_be:.2f}) and your projected inventory "
                f"(${total_rec_val:,.2f}) comfortably covers logged expenses (${total_exp:,.2f})."
            ),
            "suggested_patch": {},
        })

    return {
        "summary": summary,
        "recommendations": recommendations,
        "total_verified_market_value": total_verified_market_val,
        "total_projected_listing_value": total_rec_val,
        "comped_cards_count": comped_count,
        "uncomped_cards_count": uncomped_count,
        "last_recalculated_at": str(cfg.get("last_recalculated_at") or "").strip(),
        "last_recalc_trigger": str(cfg.get("last_recalc_trigger") or "").strip(),
    }


def recalculate_sales_strategy_from_cache(
    inv_df: Optional[pd.DataFrame] = None,
    cfg: Optional[dict] = None,
    save_inventory: bool = True,
    trigger_source: str = "manual",
    include_lots: bool = True,
) -> dict:
    """
    Offline / cache-only Sales Strategy recalculator:
      - Recomputes unit COGS & per-set COGS from Expenses.csv + current Inventory.csv.
      - Re-evaluates Raw_Price, Valuation_Source, Min_Sale_Price, Rec_Sale_Price, and
        grading EV/ROI using ONLY local cached market comps and cached grading tiers
        (zero external web requests).
      - Persists Inventory.csv, Collection_Value_History.csv, recommended_lots.json,
        and expenses_and_pricing_config.json atomically.
    """
    from Core.database import load_inventory_df, save_inventory_df
    from Core.market_engine import record_collection_value_snapshot

    if inv_df is None:
        inv_df = load_inventory_df()
    if cfg is None:
        cfg = load_expenses_and_pricing_config()

    updated_inv, summary = apply_pricing_strategy_to_inventory_df(inv_df, cfg=cfg)
    now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cfg["last_recalculated_at"] = now_ts
    cfg["last_recalc_trigger"] = str(trigger_source or "manual").strip()
    save_expenses_and_pricing_config(cfg)

    if save_inventory and updated_inv is not None:
        updated_inv = save_inventory_df(updated_inv)

    record_collection_value_snapshot(updated_inv, persist_to_disk=True)
    lots_df = generate_lot_and_set_recommendations(updated_inv) if include_lots else pd.DataFrame()
    strat_res = compute_expense_based_strategy_recommendations(updated_inv, cfg=cfg)

    return {
        "success": True,
        "updated_cards": int(len(updated_inv)) if updated_inv is not None else 0,
        "summary": strat_res["summary"],
        "recommendations": strat_res["recommendations"],
        "lots_count": int(len(lots_df)) if lots_df is not None else 0,
        "last_recalculated_at": now_ts,
        "last_recalc_trigger": cfg["last_recalc_trigger"],
        "total_verified_market_value": strat_res["total_verified_market_value"],
        "total_projected_listing_value": strat_res["total_projected_listing_value"],
        "comped_cards_count": strat_res["comped_cards_count"],
        "uncomped_cards_count": strat_res["uncomped_cards_count"],
        "inventory_df": updated_inv,
    }


# ==============================================================================
# 5. OUTBOUND LISTING UPLOAD IMAGE EXPORT (CENTERED SYMMETRICAL CROP ONLY)
# ==============================================================================
def _resolve_card_listing_geometry_context(
    sku: str,
    side: str = "front",
    target_type: str = "inventory",
    batch_name: str = "",
    front_file: str = "",
    source_path: Optional[Path] = None,
) -> tuple[Optional[dict], Optional[dict], str]:
    """
    Read-only lookup of `(batch_geometry_side, manual_geometry_side, holder_type)` for a card SKU
    from grading diagnostics / batch_geometry_manifest.json without mutating any archive files.
    """
    from Core.config import BATCHES_DIR
    from Core.vision_grader import (
        _load_batch_geometry_for_sku,
        get_grading_diagnostics_path,
        load_grading_diagnostics,
    )

    side_k = "back" if str(side or "front").strip().lower() == "back" else "front"
    t_type = str(target_type or "inventory").strip().lower()
    b_name = str(batch_name or "").strip()
    sku_s = str(sku or "").strip()

    manual_side: Optional[dict] = None
    batch_side: Optional[dict] = None
    holder_type = ""

    # 1. Check persisted grading diagnostics JSON (carries both overrides.manual_geometry and batch_geometry)
    try:
        diag_p = get_grading_diagnostics_path(
            sku=sku_s,
            target_type=t_type,
            batch_name=b_name,
            front_file=str(front_file or (source_path.name if source_path is not None else "")),
        )
        diag = load_grading_diagnostics(diag_p)
        if isinstance(diag, dict):
            ov = diag.get("overrides") if isinstance(diag.get("overrides"), dict) else {}
            man_geom = ov.get("manual_geometry") if isinstance(ov.get("manual_geometry"), dict) else {}
            if isinstance(man_geom.get(side_k), dict):
                manual_side = man_geom.get(side_k)
            bg = diag.get("batch_geometry") if isinstance(diag.get("batch_geometry"), dict) else {}
            if isinstance(bg.get(side_k), dict):
                batch_side = bg.get(side_k)
            if bg.get("holder_type"):
                holder_type = str(bg.get("holder_type")).strip().lower()
    except Exception:
        pass

    # 2. Check batch_geometry_manifest.json when target is a batch or source batch is known
    if batch_side is None and b_name and sku_s:
        try:
            bg_man = _load_batch_geometry_for_sku(BATCHES_DIR / b_name, sku_s)
            if isinstance(bg_man, dict):
                if isinstance(bg_man.get(side_k), dict):
                    batch_side = bg_man.get(side_k)
                if not holder_type and bg_man.get("holder_type"):
                    holder_type = str(bg_man.get("holder_type")).strip().lower()
        except Exception:
            pass

    if not holder_type and isinstance(batch_side, dict) and batch_side.get("holder_type"):
        holder_type = str(batch_side.get("holder_type")).strip().lower()
    if not holder_type and source_path is not None:
        try:
            from Core.batch_processor import detect_holder_type

            holder_type = detect_holder_type(source_path)
        except Exception:
            holder_type = "penny_sleeve"
    if not holder_type:
        holder_type = "penny_sleeve"

    return batch_side, manual_side, holder_type


def render_listing_upload_image_for_card(
    sku: str = "",
    side: str = "front",
    target_type: str = "inventory",
    batch_name: str = "",
    image_path: Optional[Path | str] = None,
    batch_geometry_side: Optional[dict] = None,
    manual_geometry_side: Optional[dict] = None,
    holder_type: Optional[str] = None,
    padding_pct: Optional[float] = None,
    image_format: str = "JPEG",
    quality: int = 94,
) -> tuple[bytes, str, dict]:
    """
    Renders an outbound marketplace listing upload image (eBay / CollX / Card Dealer Pro)
    strictly into an in-memory buffer. Never alters or overwrites archived card files on disk.
    Routes through `build_listing_upload_image(...)` whenever
    `RUNTIME_CONFIG["listing_upload_centered_crop"]` is True.
    """
    import io
    from PIL import Image, ImageOps
    from Core.card_geometry import build_listing_upload_image
    from Core.config import RUNTIME_CONFIG
    from Core.vision_grader import resolve_card_row_and_images

    side_k = "back" if str(side or "front").strip().lower() == "back" else "front"
    src_path: Optional[Path] = Path(image_path) if image_path is not None else None
    front_file = ""
    eff_batch = str(batch_name or "").strip()

    if src_path is None:
        resolved = resolve_card_row_and_images(target_type, sku, batch_name=eff_batch)
        if not resolved.get("success"):
            raise FileNotFoundError(resolved.get("error") or f"SKU {sku} not found")
        row_d = resolved.get("row") or {}
        front_file = str(row_d.get("Front_File") or "").strip()
        if not eff_batch:
            eff_batch = str(row_d.get("Source_Batch") or resolved.get("batch_name") or "").strip()
        src_path = resolved.get("back_path") if side_k == "back" else resolved.get("front_path")
        if src_path is None:
            src_path = resolved.get("front_path") or resolved.get("back_path")

    if src_path is None or not Path(src_path).exists():
        raise FileNotFoundError(f"Card {side_k} image not found for SKU {sku}")

    src_path = Path(src_path)
    with Image.open(src_path) as im_fh:
        rgb_im = ImageOps.exif_transpose(im_fh).convert("RGB")
        rgb_im.load()

    ctx_batch, ctx_manual, ctx_holder = _resolve_card_listing_geometry_context(
        sku=sku,
        side=side_k,
        target_type=target_type,
        batch_name=eff_batch,
        front_file=front_file,
        source_path=src_path,
    )
    eff_batch_side = batch_geometry_side if batch_geometry_side is not None else ctx_batch
    eff_manual_side = manual_geometry_side if manual_geometry_side is not None else ctx_manual
    eff_holder = str(holder_type or ctx_holder or "penny_sleeve").strip().lower()

    centered_enabled = bool(RUNTIME_CONFIG.get("listing_upload_centered_crop", True))
    if centered_enabled:
        out_im = build_listing_upload_image(
            rgb_im,
            batch_geometry_side=eff_batch_side,
            manual_geometry_side=eff_manual_side,
            holder_type=eff_holder,
            padding_pct=padding_pct,
        )
    else:
        out_im = rgb_im

    fmt_up = str(image_format or "JPEG").strip().upper()
    if fmt_up == "JPG":
        fmt_up = "JPEG"
    if fmt_up not in ("JPEG", "PNG"):
        fmt_up = "JPEG"

    buf = io.BytesIO()
    if fmt_up == "PNG":
        out_im.save(buf, format="PNG", compress_level=6)
        ctype = "image/png"
        ext = ".png"
    else:
        out_im.save(buf, format="JPEG", quality=max(75, min(98, int(quality))))
        ctype = "image/jpeg"
        ext = ".jpg"

    meta = {
        "sku": str(sku or "").strip(),
        "side": side_k,
        "holder_type": eff_holder,
        "centered_crop_applied": centered_enabled,
        "source_size": list(rgb_im.size),
        "output_size": list(out_im.size),
        "source_filename": src_path.name,
        "output_filename": f"{src_path.stem}_listing{ext}",
    }
    return buf.getvalue(), ctype, meta


def stage_listing_upload_images(
    sku: str,
    target_type: str = "inventory",
    batch_name: str = "",
    output_dir: Optional[Path | str] = None,
    image_format: str = "JPEG",
    quality: int = 94,
    padding_pct: Optional[float] = None,
) -> dict:
    """
    Stages outbound listing upload images (Front and Back) into an isolated staging directory
    (never inside `_My_Collection` / `_Cards` / `Batches`) so archived full-frame scans remain
    byte-for-byte untouched on disk.
    """
    import tempfile
    from Core.config import BATCHES_DIR, REVIEWED_CARDS_DIR, atomic_write_bytes
    from Core.vision_grader import resolve_card_row_and_images

    resolved = resolve_card_row_and_images(target_type, sku, batch_name=batch_name)
    if not resolved.get("success"):
        return {"success": False, "error": resolved.get("error") or f"SKU {sku} not found"}

    if output_dir is not None:
        stage_dir = Path(output_dir)
    else:
        stage_dir = Path(tempfile.gettempdir()) / "tabulas_listing_uploads"

    # Hard guardrail: never allow staging output to overwrite archived card or batch directories
    stage_resolved = stage_dir.resolve()
    for protected_root in (REVIEWED_CARDS_DIR, BATCHES_DIR):
        try:
            prot_res = Path(protected_root).resolve()
            if stage_resolved == prot_res or stage_resolved.is_relative_to(prot_res):
                raise ValueError(f"Refusing to stage listing exports inside protected archive directory: {stage_dir}")
        except ValueError:
            raise
        except Exception:
            pass

    stage_dir.mkdir(parents=True, exist_ok=True)
    row_d = resolved.get("row") or {}
    eff_batch = str(batch_name or row_d.get("Source_Batch") or resolved.get("batch_name") or "").strip()

    staged_files: dict[str, dict] = {}
    for side_k, path_key in (("front", "front_path"), ("back", "back_path")):
        src_p = resolved.get(path_key)
        if src_p is None or not Path(src_p).exists():
            continue
        raw_bytes, ctype, meta = render_listing_upload_image_for_card(
            sku=sku,
            side=side_k,
            target_type=target_type,
            batch_name=eff_batch,
            image_path=Path(src_p),
            padding_pct=padding_pct,
            image_format=image_format,
            quality=quality,
        )
        out_path = stage_dir / meta["output_filename"]
        atomic_write_bytes(out_path, lambda tmp_p, data=raw_bytes: Path(tmp_p).write_bytes(data))
        staged_files[side_k] = {
            **meta,
            "staged_path": str(out_path),
            "content_type": ctype,
            "bytes": len(raw_bytes),
        }

    return {
        "success": bool(staged_files),
        "sku": str(sku or "").strip(),
        "staging_dir": str(stage_dir),
        "files": staged_files,
    }


def _fetch_live_fallback_comp_candidates(source: dict, search_url: str, card_dict: dict, timeout: float = 6.0) -> list[dict]:
    """
    Polite, bounded-timeout live HTML candidate extractor for secondary comp providers
    (`ebay_sold`, `130point`, `psa_price_guide`) when live SportsCardsPro is uncomped.
    Never raises; every candidate is still strictly filtered through `validate_comp_candidate`.
    """
    src_id = str((source or {}).get("id") or "").strip().lower()
    if not search_url or src_id in ("sportscardspro", "card_ladder", "pwcc_fanatics"):
        return []
    try:
        import requests
        from bs4 import BeautifulSoup
    except Exception:
        return []

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        resp = requests.get(search_url, headers=headers, timeout=timeout)
    except Exception:
        return []
    if int(getattr(resp, "status_code", 0) or 0) != 200:
        return []
    html_text = str(getattr(resp, "text", "") or "")
    if not html_text.strip():
        return []

    soup = BeautifulSoup(html_text, "html.parser")
    out: list[dict] = []

    def _parse_first_usd(txt: str) -> float:
        m_p = re.search(r"\$\s*([0-9][0-9,]*(?:\.\d{1,2})?)", str(txt or ""))
        return _safe_float(m_p.group(1), 0.0) if m_p else 0.0

    # 1. eBay Sold listings (`.s-item` / `.s-card`)
    for item in soup.select("li.s-item, div.s-item__wrapper, div.s-card"):
        title_el = item.select_one(".s-item__title, .s-card__title, h3")
        price_el = item.select_one(".s-item__price, .s-card__price")
        if title_el is None or price_el is None:
            continue
        raw_t = re.sub(r"^\s*New\s+Listing\s*", "", title_el.get_text(" ", strip=True), flags=re.IGNORECASE).strip()
        if not raw_t or raw_t.lower() in ("shop on ebay", "results matching fewer words"):
            continue
        p_val = _parse_first_usd(price_el.get_text(" ", strip=True))
        if p_val <= 0.0:
            continue
        link_el = item.select_one("a.s-item__link[href], a[href]")
        date_el = item.select_one(".s-item__caption--signal, .s-item__ended-date, .POSITIVE")
        out.append({
            "title": raw_t,
            "price": p_val,
            "url": str(link_el.get("href") or "").split("?")[0] if link_el else "",
            "date": date_el.get_text(" ", strip=True) if date_el else "",
        })
        if len(out) >= 40:
            return out

    # 2. Generic completed-sales / auction price table rows (`130point`, `psa_price_guide`, custom)
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 2:
            continue
        row_txt = tr.get_text(" ", strip=True)
        p_val = _parse_first_usd(row_txt)
        if p_val <= 0.0:
            continue
        best_title = ""
        for td in tds:
            t_cand = td.get_text(" ", strip=True)
            if len(t_cand) > len(best_title) and not re.fullmatch(r"[\$\d,.\s\-/]+", t_cand):
                best_title = t_cand
        if len(best_title) < 6:
            continue
        a_el = tr.find("a", href=True)
        out.append({
            "title": best_title,
            "price": p_val,
            "url": str(a_el.get("href") or "").strip() if a_el else "",
            "date": "",
        })
        if len(out) >= 40:
            break

    return out


def refresh_single_card_valuation(
    card: dict,
    *,
    sources: Optional[list[dict]] = None,
    fetcher: Optional[Callable] = None,
    now: Optional[datetime] = None,
    allow_live_scp: bool = False,
    force_refresh: bool = False,
    rejected_urls: Optional[set[str]] = None,
    pinned_url: str = "",
) -> dict:
    """
    Refreshes valuation for a single card across enabled comp sources using an injectable
    `fetcher(source, search_url, card) -> list[dict]` (keeping HTTP calls 100% offline-testable),
    or invokes the hardened live SportsCardsPro fetcher when `fetcher is None` and
    `allow_live_scp=True`.

    Returns:
      {
        "raw_value": float | None,
        "psa_value": float | None,
        "bgs_value": float | None,
        "psa_9_value": float | None,
        "psa_10_value": float | None,
        "bgs_9_5_value": float | None,
        "active_value": float | None,
        "value_kind": "raw" | "graded",
        "source": str,
        "direct_url": str,
        "matched_title": str,
        "match_kind": str,
        "comps_used": list[dict],
        "source_quotes": dict[str, dict],
        "matched_comps": list[dict],
        "rejected_comps": list[dict],
        "sources_checked": list[dict],
        "refreshed_at": str,
      }
    """
    from Core.comp_provenance import upsert_card_provenance
    from Core.comp_sources import build_source_search_url, load_comp_sources
    from Core.comp_validator import validate_comp_candidate
    from Core.graded_cards import canonicalize_grading_company, clean_grade_string, is_card_graded
    from Core.market_engine import (
        build_comp_key,
        compute_trimmed_median_comp_price,
        fetch_card_market_comps,
    )
    from Core.valuation_store import build_values_card_key

    ref_now = (now or datetime.now()).replace(tzinfo=None)
    ref_iso = ref_now.isoformat(timespec="seconds")
    card_dict = dict(card or {})
    graded = is_card_graded(card_dict)
    value_kind = "graded" if graded else "raw"

    set_val = str(card_dict.get("Set") or card_dict.get("set_name") or card_dict.get("set") or "").strip()
    subset_val = str(card_dict.get("Subset") or card_dict.get("subset") or "Base").strip() or "Base"
    card_num_val = str(card_dict.get("Card Number") or card_dict.get("Card_Number") or card_dict.get("card_number") or "").strip()
    player_val = str(card_dict.get("Player") or card_dict.get("player") or "").strip()
    print_run_val = str(card_dict.get("Print Run") or card_dict.get("Print_Run") or card_dict.get("print_run") or "").strip()

    comp_key = build_comp_key(set_val, subset_val, card_num_val, player_val, print_run=print_run_val)
    card_key = build_values_card_key(card_dict)

    target_grader = canonicalize_grading_company(
        card_dict.get("Grading_Company") or card_dict.get("grading_company") or ""
    ).upper()
    target_grade = clean_grade_string(
        card_dict.get("Graded_Grade") or card_dict.get("graded_grade") or "",
        company=target_grader,
    )

    psa_target_grade = target_grade if (graded and target_grader == "PSA" and target_grade) else "10"
    bgs_target_grade = target_grade if (graded and target_grader == "BGS" and target_grade) else "9.5"

    source_list = list(sources) if sources is not None else load_comp_sources()
    enabled_sources = [s for s in source_list if isinstance(s, dict) and s.get("enabled", True)]
    enabled_sources.sort(key=lambda s: (int(s.get("priority", 9999)), str(s.get("id") or "")))

    raw_prices: list[float] = []
    psa_prices: list[float] = []
    bgs_prices: list[float] = []
    target_graded_prices: list[float] = []

    matched_comps: list[dict] = []
    rejected_comps: list[dict] = []
    sources_checked: list[dict] = []
    contributing_sources: list[str] = []
    per_source_prices: dict[str, dict[str, Any]] = {}
    scp_already_checked = False
    scp_direct_url_seed = ""
    scp_matched_title_seed = ""

    # Live hardened SportsCardsPro path when explicitly opted in and no custom fetcher injected
    if fetcher is None and allow_live_scp:
        scp_enabled = (sources is None) or any(
            str(s.get("id") or "").strip().lower() == "sportscardspro" for s in enabled_sources
        )
        if scp_enabled:
            scp_already_checked = True
            scp_kwargs: dict[str, Any] = {
                "set_name": set_val,
                "subset_name": subset_val,
                "card_number": card_num_val,
                "player_name": player_val,
                "print_run": print_run_val,
                "fallback_raw_price": 0.0,
            }
            if rejected_urls is not None:
                scp_kwargs["rejected_urls"] = set(rejected_urls)
            if pinned_url:
                scp_kwargs["pinned_url"] = str(pinned_url).strip()
            scp_res = fetch_card_market_comps(**scp_kwargs) or {}

            def _pos_float(val: Any) -> Optional[float]:
                v = _safe_float(val, 0.0)
                return round(v, 2) if v > 0.0 else None

            raw_value = _pos_float(scp_res.get("Ungraded"))
            psa_9_value = _pos_float(scp_res.get("Grade_9"))
            psa_10_value = _pos_float(scp_res.get("PSA_10"))
            bgs_9_5_value = _pos_float(scp_res.get("BGS_9_5"))
            bgs_10_value = _pos_float(scp_res.get("BGS_10"))

            if graded and target_grader == "PSA" and psa_target_grade == "9" and psa_9_value is not None:
                psa_value = psa_9_value
            else:
                psa_value = psa_10_value if psa_10_value is not None else psa_9_value

            if graded and target_grader == "BGS" and bgs_target_grade == "10" and bgs_10_value is not None:
                bgs_value = bgs_10_value
            else:
                bgs_value = bgs_9_5_value if bgs_9_5_value is not None else bgs_10_value

            if graded:
                if target_grader == "PSA":
                    active_value = psa_value if psa_value is not None else raw_value
                elif target_grader == "BGS":
                    active_value = bgs_value if bgs_value is not None else raw_value
                else:
                    active_value = psa_value or bgs_value or raw_value
            else:
                active_value = raw_value

            comps_used = [dict(c) for c in (scp_res.get("comps_used") or []) if isinstance(c, dict)]
            direct_url = str(
                scp_res.get("direct_url")
                or scp_res.get("Card_URL")
                or scp_res.get("Source_URL")
                or ""
            ).strip()
            matched_title = str(scp_res.get("matched_title") or "").strip()
            match_kind = str(scp_res.get("match_kind") or "").strip()
            source_quotes = dict(scp_res.get("source_quotes") or {}) if isinstance(scp_res.get("source_quotes"), dict) else {}

            if not source_quotes and (direct_url or raw_value is not None or psa_value is not None or bgs_value is not None):
                source_quotes["sportscardspro"] = {
                    "source_id": "sportscardspro",
                    "source_name": "SportsCardsPro",
                    "raw_value": raw_value,
                    "psa_value": psa_value,
                    "bgs_value": bgs_value,
                    "direct_url": direct_url,
                    "fetched_at": ref_iso,
                    "match_kind": match_kind or ("VERIFIED_MEDIAN" if comps_used else "PRICE_GUIDE"),
                    "comp_count": len(comps_used),
                }

            matched_comps_scp = [
                {
                    "source_id": "sportscardspro",
                    "source_name": str(c.get("source") or "SportsCardsPro"),
                    "title": str(c.get("title") or "").strip(),
                    "price": round(_safe_float(c.get("price"), 0.0), 2),
                    "url": str(c.get("url") or "").strip(),
                    "date": str(c.get("date") or "").strip(),
                    "bucket": str(c.get("grade_bucket") or c.get("bucket") or "Raw").strip(),
                    "grade_bucket": str(c.get("grade_bucket") or c.get("bucket") or "Raw").strip(),
                    "source": str(c.get("source") or "SportsCardsPro"),
                }
                for c in comps_used
            ]

            scp_src_cfg = next(
                (s for s in enabled_sources if str(s.get("id") or "").strip().lower() == "sportscardspro"),
                {"id": "sportscardspro", "name": "SportsCardsPro", "supports_raw": True, "supports_graded": True},
            )
            sources_checked_scp = [
                {
                    "id": "sportscardspro",
                    "name": str(scp_src_cfg.get("name") or "SportsCardsPro"),
                    "search_url": build_source_search_url(scp_src_cfg, card_dict),
                    "direct_url": direct_url,
                    "supports_raw": bool(scp_src_cfg.get("supports_raw", True)),
                    "supports_graded": bool(scp_src_cfg.get("supports_graded", True)),
                    "fetched_count": len(comps_used),
                    "matched_count": len(comps_used),
                    "rejected_count": 0,
                }
            ]

            if active_value is not None:
                if direct_url or comps_used or active_value is not None:
                    try:
                        upsert_card_provenance(
                            comp_key,
                            source_quotes,
                            comps_used,
                            card_key=card_key,
                            matched_title=matched_title,
                            direct_url=direct_url,
                            match_kind=match_kind,
                        )
                    except Exception:
                        pass
                primary_source = str(scp_res.get("Valuation_Source") or "").strip() or "SportsCardsPro"
                return {
                    "raw_value": raw_value,
                    "psa_value": psa_value,
                    "bgs_value": bgs_value,
                    "psa_9_value": psa_9_value,
                    "psa_10_value": psa_10_value,
                    "bgs_9_5_value": bgs_9_5_value,
                    "active_value": active_value,
                    "value_kind": value_kind,
                    "source": primary_source,
                    "direct_url": direct_url,
                    "matched_title": matched_title,
                    "match_kind": match_kind,
                    "comps_used": comps_used,
                    "source_quotes": source_quotes,
                    "matched_comps": matched_comps_scp,
                    "rejected_comps": [],
                    "sources_checked": sources_checked_scp,
                    "refreshed_at": ref_iso,
                }

            # SCP was uncomped for active_value — carry forward partial SCP telemetry and continue fallback chain
            sources_checked.extend(sources_checked_scp)
            matched_comps.extend(matched_comps_scp)
            per_source_prices.update(source_quotes)
            scp_direct_url_seed = direct_url
            scp_matched_title_seed = matched_title
            if raw_value is not None:
                raw_prices.append(raw_value)
            if psa_value is not None:
                psa_prices.append(psa_value)
            if bgs_value is not None:
                bgs_prices.append(bgs_value)

    for src in enabled_sources:
        src_id = str(src.get("id") or "").strip()
        if scp_already_checked and src_id.lower() == "sportscardspro":
            continue
        src_name = str(src.get("name") or src_id).strip()
        supports_raw = bool(src.get("supports_raw", True))
        supports_graded = bool(src.get("supports_graded", True))

        if graded and not supports_graded:
            continue
        if not graded and not supports_raw and not supports_graded:
            continue

        if fetcher is None and allow_live_scp:
            has_live_active = bool(
                (psa_prices if target_grader == "PSA" else bgs_prices if target_grader == "BGS" else target_graded_prices)
                if graded
                else raw_prices
            )
            if has_live_active:
                break

        search_url = build_source_search_url(src, card_dict)
        candidates: list[dict] = []
        fetch_error = ""
        if callable(fetcher):
            try:
                fetched = fetcher(src, search_url, card_dict)
                if isinstance(fetched, list):
                    candidates = [c for c in fetched if isinstance(c, dict)]
            except Exception as exc:
                fetch_error = str(exc)
        elif allow_live_scp:
            try:
                candidates = _fetch_live_fallback_comp_candidates(src, search_url, card_dict)
            except Exception as exc:
                fetch_error = str(exc)

        src_matched = 0
        src_rejected = 0
        src_raw_prices: list[float] = []
        src_psa_prices: list[float] = []
        src_bgs_prices: list[float] = []
        src_direct_url = ""

        for cand in candidates:
            title = str(cand.get("title") or cand.get("Title") or "").strip()
            price = _safe_float(cand.get("price") if "price" in cand else cand.get("Price"), 0.0)
            if price <= 0.0:
                src_rejected += 1
                rejected_comps.append({
                    "source_id": src_id,
                    "source_name": src_name,
                    "title": title,
                    "price": price,
                    "url": str(cand.get("url") or "").strip(),
                    "rejection_reasons": ["invalid_price"],
                })
                continue

            # Validate against raw, PSA, BGS, and active target bucket
            matched_bucket = ""
            best_res: Optional[dict] = None

            if supports_raw:
                res_raw = validate_comp_candidate(card_dict, title, {"target_mode": "raw"})
                if res_raw["is_valid"]:
                    raw_prices.append(price)
                    src_raw_prices.append(price)
                    matched_bucket = "raw"
                    best_res = res_raw

            if not matched_bucket and supports_graded:
                res_psa = validate_comp_candidate(
                    card_dict,
                    title,
                    {"target_mode": "graded", "expected_grader": "PSA", "expected_grade": psa_target_grade},
                )
                if res_psa["is_valid"]:
                    psa_prices.append(price)
                    src_psa_prices.append(price)
                    if graded and target_grader == "PSA":
                        target_graded_prices.append(price)
                    matched_bucket = f"PSA {psa_target_grade}"
                    best_res = res_psa

            if not matched_bucket and supports_graded:
                res_bgs = validate_comp_candidate(
                    card_dict,
                    title,
                    {"target_mode": "graded", "expected_grader": "BGS", "expected_grade": bgs_target_grade},
                )
                if res_bgs["is_valid"]:
                    bgs_prices.append(price)
                    src_bgs_prices.append(price)
                    if graded and target_grader == "BGS":
                        target_graded_prices.append(price)
                    matched_bucket = f"BGS {bgs_target_grade}"
                    best_res = res_bgs

            if not matched_bucket and supports_graded and graded and target_grader not in ("", "PSA", "BGS"):
                res_other = validate_comp_candidate(
                    card_dict,
                    title,
                    {"target_mode": "graded", "expected_grader": target_grader, "expected_grade": target_grade},
                )
                if res_other["is_valid"]:
                    target_graded_prices.append(price)
                    matched_bucket = f"{target_grader} {target_grade}".strip()
                    best_res = res_other

            if matched_bucket and best_res is not None:
                src_matched += 1
                if src_name not in contributing_sources:
                    contributing_sources.append(src_name)
                cand_url = str(cand.get("url") or "").strip()
                if not src_direct_url and cand_url:
                    src_direct_url = cand_url
                matched_comps.append({
                    "source_id": src_id,
                    "source_name": src_name,
                    "title": title,
                    "price": round(price, 2),
                    "url": cand_url,
                    "date": str(cand.get("date") or "").strip(),
                    "bucket": matched_bucket,
                    "match_score": best_res["match_score"],
                    "matched_tokens": best_res["matched_tokens"],
                })
            else:
                src_rejected += 1
                diag_res = validate_comp_candidate(card_dict, title)
                rejected_comps.append({
                    "source_id": src_id,
                    "source_name": src_name,
                    "title": title,
                    "price": round(price, 2),
                    "url": str(cand.get("url") or "").strip(),
                    "rejection_reasons": diag_res["rejection_reasons"] or ["unmatched_comp"],
                })

        if src_matched > 0:
            per_source_prices[src_id] = {
                "source_id": src_id,
                "source_name": src_name,
                "raw_value": compute_trimmed_median_comp_price(src_raw_prices)["price"],
                "psa_value": compute_trimmed_median_comp_price(src_psa_prices)["price"],
                "bgs_value": compute_trimmed_median_comp_price(src_bgs_prices)["price"],
                "direct_url": src_direct_url,
                "fetched_at": ref_iso,
                "match_kind": "VERIFIED_MEDIAN",
                "comp_count": src_matched,
            }

        sources_checked.append({
            "id": src_id,
            "name": src_name,
            "search_url": search_url,
            "supports_raw": supports_raw,
            "supports_graded": supports_graded,
            "fetched_count": len(candidates),
            "matched_count": src_matched,
            "rejected_count": src_rejected,
            **({"error": fetch_error} if fetch_error else {}),
        })

    raw_value = compute_trimmed_median_comp_price(raw_prices)["price"]
    psa_value = compute_trimmed_median_comp_price(psa_prices)["price"]
    bgs_value = compute_trimmed_median_comp_price(bgs_prices)["price"]

    if graded:
        if target_grader == "PSA":
            active_value = psa_value
        elif target_grader == "BGS":
            active_value = bgs_value
        else:
            active_value = compute_trimmed_median_comp_price(target_graded_prices)["price"]
    else:
        active_value = raw_value

    comps_used = [
        {
            "title": str(m.get("title") or "").strip(),
            "price": round(_safe_float(m.get("price"), 0.0), 2),
            "date": str(m.get("date") or "").strip(),
            "grade_bucket": "Raw" if str(m.get("bucket") or "").lower() == "raw" else str(m.get("bucket") or "Raw"),
            "url": str(m.get("url") or "").strip(),
            "source": str(m.get("source_name") or m.get("source_id") or "").strip(),
        }
        for m in matched_comps
    ]
    direct_url = next((q["direct_url"] for q in per_source_prices.values() if q.get("direct_url")), "") or scp_direct_url_seed
    match_kind = "VERIFIED_MEDIAN" if comps_used else ""

    if direct_url or comps_used or active_value is not None:
        try:
            upsert_card_provenance(
                comp_key,
                per_source_prices,
                comps_used,
                card_key=card_key,
                matched_title=scp_matched_title_seed,
                direct_url=direct_url,
                match_kind=match_kind,
            )
        except Exception:
            pass

    primary_source = contributing_sources[0] if contributing_sources else "Uncomped"
    return {
        "raw_value": raw_value,
        "psa_value": psa_value,
        "bgs_value": bgs_value,
        "psa_9_value": psa_value if (graded and target_grader == "PSA" and psa_target_grade == "9") else None,
        "psa_10_value": psa_value if (not graded or psa_target_grade == "10") else None,
        "bgs_9_5_value": bgs_value if (not graded or bgs_target_grade == "9.5") else None,
        "active_value": active_value,
        "value_kind": value_kind,
        "source": primary_source,
        "direct_url": direct_url,
        "matched_title": scp_matched_title_seed,
        "match_kind": match_kind,
        "comps_used": comps_used,
        "source_quotes": per_source_prices,
        "matched_comps": matched_comps,
        "rejected_comps": rejected_comps,
        "sources_checked": sources_checked,
        "refreshed_at": ref_iso,
    }
