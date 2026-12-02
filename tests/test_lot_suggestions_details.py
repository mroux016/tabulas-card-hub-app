from __future__ import annotations

import json
import math
from pathlib import Path

import pandas as pd
import pytest

import Core.sales_engine as sales_engine


REQUIRED_LEGACY_COLS = [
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
]

REQUIRED_NEW_COLS = [
    "Target_Total_Cards",
    "Included_Count",
    "Missing_Count",
    "Completion_Summary",
    "Included_Cards",
    "Missing_Cards",
]

INCLUDED_CARD_KEYS = {
    "sku",
    "set_name",
    "subset",
    "card_number",
    "player",
    "team",
    "est_grade",
    "raw_value",
    "rec_sale_price",
    "status",
}

MISSING_CARD_KEYS = {"card_number", "player", "team", "subset"}


@pytest.fixture
def isolated_sales_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    lots_file = tmp_path / "recommended_lots.json"
    targets_file = tmp_path / "card_level_targets.json"
    checklist_file = tmp_path / "Master_Checklist.csv"
    monkeypatch.setattr(sales_engine, "RECOMMENDED_LOTS_FILE", lots_file)
    monkeypatch.setattr(sales_engine, "CARD_LEVEL_TARGETS_FILE", targets_file)
    monkeypatch.setattr(sales_engine, "CHECKLIST_PATH", checklist_file)
    return {
        "lots_file": lots_file,
        "targets_file": targets_file,
        "checklist_file": checklist_file,
    }


def _make_inv_row(
    sku: str,
    set_name: str,
    subset: str,
    card_number: str,
    player: str,
    team: str,
    raw_price: float = 2.50,
    rec_sale_price: float = 3.25,
    est_grade: str = "9.5",
    hold_tag: str = "For Sale",
    status: str = "In Stock",
) -> dict:
    return {
        "SKU": sku,
        "Set": set_name,
        "Subset": subset,
        "Card Number": card_number,
        "Player": player,
        "Team": team,
        "Print Run": "",
        "Attributes": "",
        "Est_Grade": est_grade,
        "Est_PSA": est_grade,
        "Est_BGS": est_grade,
        "Raw_Price": str(raw_price),
        "Rec_Sale_Price": str(rec_sale_price),
        "Hold_Tag": hold_tag,
        "Status": status,
        "Valuation_Source": "Comps",
    }


def _add_surplus_card(
    rows: list[dict],
    sku_prefix: str,
    set_name: str,
    subset: str,
    card_number: str,
    player: str,
    team: str,
    copies: int = 2,
    raw_price: float = 2.00,
    rec_sale_price: float = 2.75,
) -> None:
    for idx in range(copies):
        rows.append(
            _make_inv_row(
                sku=f"{sku_prefix}-{idx + 1:02d}",
                set_name=set_name,
                subset=subset,
                card_number=card_number,
                player=player,
                team=team,
                raw_price=raw_price,
                rec_sale_price=rec_sale_price,
                est_grade="10" if idx == 0 else "9",
                hold_tag="Personal Collection" if idx == 0 else "For Sale",
            )
        )


def test_complete_base_set_zero_missing(isolated_sales_paths):
    set_name = "2024 Topps Chrome Test"
    chk_rows = [
        {"Set": set_name, "Subset": "Base", "Card Number": "10", "Player": "Player Ten", "Team": "Yankees"},
        {"Set": set_name, "Subset": "Base", "Card Number": "2", "Player": "Player Two", "Team": "Dodgers"},
        {"Set": set_name, "Subset": "Base", "Card Number": "1", "Player": "Player One", "Team": "Braves"},
    ]
    inv_rows: list[dict] = []
    for r in chk_rows:
        _add_surplus_card(
            inv_rows,
            sku_prefix=f"TC-{r['Card Number']}",
            set_name=set_name,
            subset="Base",
            card_number=r["Card Number"],
            player=r["Player"],
            team=r["Team"],
            copies=2,
            raw_price=4.00,
            rec_sale_price=5.00,
        )

    rec_df = sales_engine.generate_lot_and_set_recommendations(
        pd.DataFrame(inv_rows),
        master_chk_df=pd.DataFrame(chk_rows),
    )

    for col in REQUIRED_LEGACY_COLS + REQUIRED_NEW_COLS:
        assert col in rec_df.columns

    comp = rec_df[rec_df["Lot_Category"] == "Complete Base Set"]
    assert len(comp) == 1
    row = comp.iloc[0]
    assert row["Lot_ID"] == "LOT-001"
    assert row["Target_Total_Cards"] == 3
    assert row["Included_Count"] == 3
    assert row["Missing_Count"] == 0
    assert row["Completion_Summary"] == "Complete Base Set (3/3)"
    assert row["Missing_Cards"] == []

    inc = row["Included_Cards"]
    assert len(inc) == 3
    assert [c["card_number"] for c in inc] == ["1", "2", "10"]
    for card in inc:
        assert set(card.keys()) == INCLUDED_CARD_KEYS
        assert isinstance(card["raw_value"], float)
        assert isinstance(card["rec_sale_price"], float)


def test_base_set_builder_missing_cards_naturally_sorted(isolated_sales_paths):
    set_name = "2024 Topps Series 1 Test"
    # 19 checklist base cards: 1..17 plus BP-2 and BP-10; own surplus for 15 of them
    # Missing: #2, #10, BP-2, BP-10 -> verifies natural sort (#2 < #10 < BP-2 < BP-10)
    chk_rows = []
    for n in range(1, 18):
        chk_rows.append(
            {
                "Set": set_name,
                "Subset": "Base",
                "Card Number": str(n),
                "Player": f"Base Player {n}",
                "Team": f"Team {n % 5}",
            }
        )
    chk_rows.append({"Set": set_name, "Subset": "Base", "Card Number": "BP-10", "Player": "Prospect Ten", "Team": "Cubs"})
    chk_rows.append({"Set": set_name, "Subset": "Base", "Card Number": "BP-2", "Player": "Prospect Two", "Team": "Cubs"})

    missing_nums = {"2", "10", "BP-2", "BP-10"}
    inv_rows: list[dict] = []
    for r in chk_rows:
        if r["Card Number"] in missing_nums:
            continue
        _add_surplus_card(
            inv_rows,
            sku_prefix=f"S1-{r['Card Number']}",
            set_name=set_name,
            subset="Base",
            card_number=r["Card Number"],
            player=r["Player"],
            team=r["Team"],
            copies=2,
            raw_price=1.50,
            rec_sale_price=2.00,
        )

    rec_df = sales_engine.generate_lot_and_set_recommendations(
        pd.DataFrame(inv_rows),
        master_chk_df=pd.DataFrame(chk_rows),
    )

    builder = rec_df[rec_df["Lot_Category"] == "Base Set Builder Lot"]
    assert len(builder) == 1
    row = builder.iloc[0]
    assert row["Target_Total_Cards"] == 19
    assert row["Included_Count"] == 15
    assert row["Missing_Count"] == 4
    assert row["Completion_Summary"] == "4 cards missing from full base set"

    missing = row["Missing_Cards"]
    assert len(missing) == 4
    assert [m["card_number"] for m in missing] == ["2", "10", "BP-2", "BP-10"]
    for m in missing:
        assert set(m.keys()) == MISSING_CARD_KEYS

    inc = row["Included_Cards"]
    assert len(inc) == 15
    assert [c["card_number"] for c in inc][:4] == ["1", "3", "4", "5"]


def test_team_set_exact_two_missing_and_complete_team_set(isolated_sales_paths):
    set_name = "2024 Stadium Club Test"
    chk_rows = [
        # Yankees: 5 base cards in checklist, we have surplus of 3 -> 2 missing (#2, #10)
        {"Set": set_name, "Subset": "Base", "Card Number": "1", "Player": "Aaron Judge", "Team": "New York Yankees"},
        {"Set": set_name, "Subset": "Base", "Card Number": "2", "Player": "Juan Soto", "Team": "New York Yankees"},
        {"Set": set_name, "Subset": "Base", "Card Number": "5", "Player": "Gerrit Cole", "Team": "New York Yankees"},
        {"Set": set_name, "Subset": "Base", "Card Number": "10", "Player": "Anthony Volpe", "Team": "New York Yankees"},
        {"Set": set_name, "Subset": "Base", "Card Number": "12", "Player": "Giancarlo Stanton", "Team": "New York Yankees"},
        # Dodgers: 3 base cards in checklist, we have surplus of all 3 -> Complete Team Set (3/3)
        {"Set": set_name, "Subset": "Base", "Card Number": "20", "Player": "Shohei Ohtani", "Team": "Los Angeles Dodgers"},
        {"Set": set_name, "Subset": "Base", "Card Number": "21", "Player": "Mookie Betts", "Team": "Los Angeles Dodgers"},
        {"Set": set_name, "Subset": "Base", "Card Number": "22", "Player": "Freddie Freeman", "Team": "Los Angeles Dodgers"},
    ]

    inv_rows: list[dict] = []
    for r in chk_rows:
        if r["Card Number"] in {"2", "10"}:
            continue
        _add_surplus_card(
            inv_rows,
            sku_prefix=f"SC-{r['Card Number']}",
            set_name=set_name,
            subset="Base",
            card_number=r["Card Number"],
            player=r["Player"],
            team=r["Team"],
            copies=2,
            raw_price=3.50,
            rec_sale_price=4.50,
        )

    rec_df = sales_engine.generate_lot_and_set_recommendations(
        pd.DataFrame(inv_rows),
        master_chk_df=pd.DataFrame(chk_rows),
    )

    team_lots = rec_df[rec_df["Lot_Category"] == "Team Set / Lot"]
    assert len(team_lots) == 2

    nyy = team_lots[team_lots["Lot_Title"].str.contains("New York Yankees")].iloc[0]
    assert nyy["Target_Total_Cards"] == 5
    assert nyy["Included_Count"] == 3
    assert nyy["Missing_Count"] == 2
    assert nyy["Completion_Summary"] == "2 cards missing from full team set"
    assert [(m["card_number"], m["player"]) for m in nyy["Missing_Cards"]] == [
        ("2", "Juan Soto"),
        ("10", "Anthony Volpe"),
    ]
    assert [c["sku"] for c in nyy["Included_Cards"]] == ["SC-1-02", "SC-5-02", "SC-12-02"]
    assert all(c["raw_value"] == 3.50 and c["rec_sale_price"] == 4.50 for c in nyy["Included_Cards"])

    lad = team_lots[team_lots["Lot_Title"].str.contains("Los Angeles Dodgers")].iloc[0]
    assert lad["Target_Total_Cards"] == 3
    assert lad["Included_Count"] == 3
    assert lad["Missing_Count"] == 0
    assert lad["Missing_Cards"] == []
    assert lad["Completion_Summary"] == "Complete Team Set (3/3)"


def test_insert_lot_and_player_rainbow_lot_missing_details(isolated_sales_paths):
    set_name = "2024 Bowman Chrome Test"
    chk_rows = [
        # Insert set "Ascensions": 4 cards in checklist, we own surplus for 3 -> 1 missing
        {"Set": set_name, "Subset": "Ascensions", "Card Number": "A-1", "Player": "Jackson Holliday", "Team": "Orioles"},
        {"Set": set_name, "Subset": "Ascensions", "Card Number": "A-2", "Player": "Paul Skenes", "Team": "Pirates"},
        {"Set": set_name, "Subset": "Ascensions", "Card Number": "A-3", "Player": "Elly De La Cruz", "Team": "Reds"},
        {"Set": set_name, "Subset": "Ascensions", "Card Number": "A-10", "Player": "Wyatt Langford", "Team": "Rangers"},
        # Player Rainbow for #77 Bobby Witt Jr.: 4 parallels in checklist, we own surplus for 2 -> 2 missing
        {"Set": set_name, "Subset": "Base", "Card Number": "77", "Player": "Bobby Witt Jr.", "Team": "Royals"},
        {"Set": set_name, "Subset": "Refractor", "Card Number": "77", "Player": "Bobby Witt Jr.", "Team": "Royals"},
        {"Set": set_name, "Subset": "Gold Refractor", "Card Number": "77", "Player": "Bobby Witt Jr.", "Team": "Royals"},
        {"Set": set_name, "Subset": "Orange Refractor", "Card Number": "77", "Player": "Bobby Witt Jr.", "Team": "Royals"},
    ]

    inv_rows: list[dict] = []
    # Add 3 of 4 insert cards
    for r in chk_rows[:3]:
        _add_surplus_card(
            inv_rows,
            sku_prefix=f"INS-{r['Card Number']}",
            set_name=set_name,
            subset=r["Subset"],
            card_number=r["Card Number"],
            player=r["Player"],
            team=r["Team"],
            copies=2,
            raw_price=5.00,
            rec_sale_price=6.50,
        )
    # Add 2 of 4 rainbow parallels
    for r in chk_rows[4:6]:
        _add_surplus_card(
            inv_rows,
            sku_prefix=f"RB-{r['Subset'].replace(' ', '')}",
            set_name=set_name,
            subset=r["Subset"],
            card_number=r["Card Number"],
            player=r["Player"],
            team=r["Team"],
            copies=2,
            raw_price=8.00,
            rec_sale_price=10.00,
        )

    rec_df = sales_engine.generate_lot_and_set_recommendations(
        pd.DataFrame(inv_rows),
        master_chk_df=pd.DataFrame(chk_rows),
    )

    ins_lot = rec_df[rec_df["Lot_Category"] == "Parallel / Insert Lot"].iloc[0]
    assert ins_lot["Target_Total_Cards"] == 4
    assert ins_lot["Included_Count"] == 3
    assert ins_lot["Missing_Count"] == 1
    assert ins_lot["Completion_Summary"] == "1 card missing from full insert set"
    assert ins_lot["Missing_Cards"] == [
        {
            "card_number": "A-10",
            "player": "Wyatt Langford",
            "team": "Rangers",
            "subset": "Ascensions",
        }
    ]

    rb_lot = rec_df[rec_df["Lot_Category"] == "Player Rainbow Lot"].iloc[0]
    assert rb_lot["Target_Total_Cards"] == 4
    assert rb_lot["Included_Count"] == 2
    assert rb_lot["Missing_Count"] == 2
    assert rb_lot["Completion_Summary"] == "2 parallels missing from full rainbow"
    assert [m["subset"] for m in rb_lot["Missing_Cards"]] == [
        "Gold Refractor",
        "Orange Refractor",
    ]
    assert all(m["card_number"] == "77" and m["player"] == "Bobby Witt Jr." for m in rb_lot["Missing_Cards"])


def test_multi_copy_player_lot(isolated_sales_paths):
    set_name = "2024 Topps Update Test"
    inv_rows: list[dict] = []
    # 6 total copies -> 1 retained for PC, 5 surplus copies -> Multi-Copy Player Lot of 5
    _add_surplus_card(
        inv_rows,
        sku_prefix="UPD-50",
        set_name=set_name,
        subset="Base",
        card_number="US50",
        player="Paul Skenes",
        team="Pirates",
        copies=6,
        raw_price=6.00,
        rec_sale_price=7.50,
    )

    rec_df = sales_engine.generate_lot_and_set_recommendations(
        pd.DataFrame(inv_rows),
        master_chk_df=pd.DataFrame(),
    )

    mc = rec_df[rec_df["Lot_Category"] == "Multi-Copy Player Lot"]
    assert len(mc) == 1
    row = mc.iloc[0]
    assert row["Unique_Cards"] == 1
    assert row["Total_Cards"] == 5
    assert row["Target_Total_Cards"] == 5
    assert row["Included_Count"] == 5
    assert row["Missing_Count"] == 0
    assert row["Missing_Cards"] == []
    assert row["Completion_Summary"] == "Multi-copy bulk lot (5 copies)"
    assert len(row["Included_Cards"]) == 5
    assert [c["sku"] for c in row["Included_Cards"]] == [
        "UPD-50-02",
        "UPD-50-03",
        "UPD-50-04",
        "UPD-50-05",
        "UPD-50-06",
    ]


def test_empty_checklist_fallback_and_strict_json_roundtrip(isolated_sales_paths):
    set_name = "2024 Heritage Unlisted Test"
    inv_rows: list[dict] = []
    for n in range(1, 16):
        _add_surplus_card(
            inv_rows,
            sku_prefix=f"HER-{n}",
            set_name=set_name,
            subset="Base",
            card_number=str(n),
            player=f"Heritage Player {n}",
            team="Red Sox" if n <= 4 else f"Team {n}",
            copies=2,
            raw_price=1.25,
            rec_sale_price=1.75,
        )
    # Inject a NaN-like raw price on one card to verify JSON sanitization
    inv_rows[-1]["Raw_Price"] = float("nan")
    inv_rows[-1]["Rec_Sale_Price"] = ""

    rec_df = sales_engine.generate_lot_and_set_recommendations(
        pd.DataFrame(inv_rows),
        master_chk_df=pd.DataFrame(),
    )

    assert not rec_df.empty
    for _, row in rec_df.iterrows():
        assert row["Missing_Cards"] == []
        assert row["Missing_Count"] == 0
        assert row["Target_Total_Cards"] == row["Included_Count"]
        assert row["Completion_Summary"] == "No checklist reference"
        assert math.isfinite(row["Sum_Individual_Raw_USD"])
        assert math.isfinite(row["Recommended_Lot_Price_USD"])

    # Verify deterministic Lot_IDs
    assert list(rec_df["Lot_ID"]) == [f"LOT-{i:03d}" for i in range(1, len(rec_df) + 1)]

    # Verify JSON written to RECOMMENDED_LOTS_FILE is strictly valid RFC 8259 JSON (no NaN/Infinity)
    lots_path = isolated_sales_paths["lots_file"]
    assert lots_path.exists()
    raw_text = lots_path.read_text(encoding="utf-8")

    def _reject_constants(val: str):
        raise ValueError(f"Invalid JSON constant: {val}")

    parsed = json.loads(raw_text, parse_constant=_reject_constants)
    assert isinstance(parsed, list)
    assert len(parsed) == len(rec_df)
    for item in parsed:
        for col in REQUIRED_LEGACY_COLS + REQUIRED_NEW_COLS:
            assert col in item
        assert isinstance(item["Target_Total_Cards"], int)
        assert isinstance(item["Included_Count"], int)
        assert isinstance(item["Missing_Count"], int)
        assert isinstance(item["Included_Cards"], list)
        assert isinstance(item["Missing_Cards"], list)
