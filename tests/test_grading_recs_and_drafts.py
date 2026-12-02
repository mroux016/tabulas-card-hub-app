import pandas as pd
import pytest

from Core.sales_engine import (
    LISTING_DRAFTS_COLUMNS,
    delete_listing_draft,
    delete_listing_drafts_bulk,
    filter_grading_recommendations,
)


@pytest.fixture
def drafts(tmp_path):
    p = tmp_path / "Listing_Drafts.csv"
    rows = [{c: "" for c in LISTING_DRAFTS_COLUMNS} | {"Draft_ID": f"D{i}", "SEO_Title_80Char": f"t{i}"} for i in range(1, 5)]
    pd.DataFrame(rows).to_csv(p, index=False, encoding="utf-8-sig")
    return p


def _ids(p):
    return list(pd.read_csv(p, dtype=str, keep_default_na=False)["Draft_ID"])


def test_delete_single(drafts, tmp_path):
    inv = tmp_path / "Inventory.csv"
    inv.write_text("SKU\nA\n")
    before = inv.read_bytes()
    r = delete_listing_draft("D2", drafts_path=drafts)
    assert r == {"success": True, "deleted_id": "D2", "remaining_count": 3}
    assert _ids(drafts) == ["D1", "D3", "D4"]
    assert inv.read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))


def test_delete_single_missing(drafts):
    r = delete_listing_draft("NOPE", drafts_path=drafts)
    assert r["success"] is False and r["not_found"] is True
    assert r["deleted_id"] == "NOPE" and r["remaining_count"] == 4 and r["error"]
    assert _ids(drafts) == ["D1", "D2", "D3", "D4"]


def test_delete_missing_file(tmp_path):
    r = delete_listing_draft("X", drafts_path=tmp_path / "none.csv")
    assert r["not_found"] and r["remaining_count"] == 0


def test_bulk_delete(drafts):
    r = delete_listing_drafts_bulk(["D1", "D3", "D3", "ZZ"], drafts_path=drafts)
    assert r == {"success": True, "deleted_ids": ["D1", "D3"], "deleted_count": 2,
                 "missing_ids": ["ZZ"], "remaining_count": 2}
    assert _ids(drafts) == ["D2", "D4"]


def test_bulk_all_missing_and_empty(drafts):
    r = delete_listing_drafts_bulk(["A", "B"], drafts_path=drafts)
    assert r["success"] is False and r["deleted_count"] == 0 and r["missing_ids"] == ["A", "B"]
    assert delete_listing_drafts_bulk([], drafts_path=drafts)["remaining_count"] == 4
    assert _ids(drafts) == ["D1", "D2", "D3", "D4"]


RECS = [
    {"Player": "Mike Trout", "Set": "Topps", "Subset": "Base", "Est_Grade": "10.0", "Est_PSA": "10", "Est_BGS": "9.5",
     "Best_Grader": "PSA", "Max_Net_Gain": "50.0", "Raw_Price": "10"},
    {"Player": "Shohei Ohtani", "Set": "Bowman", "Subset": "Chrome", "Subset_Parallel": "Refractor", "Est_Grade": "9.5",
     "Est_PSA": "9", "Est_BGS": "9.5", "Best_Grader": "BGS", "Max_Net_Gain": "20", "Raw_Price": "20"},
    {"Player": "Mookie Betts", "Set": "Topps", "Subset": "Chrome", "Est_Grade": "9.0", "Est_PSA": "9", "Est_BGS": "9",
     "Best_Grader": "RAW", "Max_Net_Gain": "-3", "Raw_Price": "5"},
]


def names(res):
    return [r["Player"] for r in res["items"]]


def test_no_filters():
    res = filter_grading_recommendations(RECS)
    assert res["total_count"] == 3 and res["filtered_count"] == 3
    assert res["filter_options"]["sets"] == ["Bowman", "Topps"]
    assert res["filter_options"]["subsets"] == ["Base", "Chrome", "Refractor"]
    assert res["filter_options"]["grades"] == ["10.0", "9.5", "9.0"]
    assert res["filter_options"]["graders"] == ["BGS", "Hold Raw", "PSA"]
    assert filter_grading_recommendations([], None)["items"] == []


def test_player_set_subset():
    assert names(filter_grading_recommendations(RECS, {"player": "trOUT"})) == ["Mike Trout"]
    assert names(filter_grading_recommendations(RECS, {"set_name": "topps"})) == ["Mike Trout", "Mookie Betts"]
    assert filter_grading_recommendations(RECS, {"set_name": "All"})["filtered_count"] == 3
    assert names(filter_grading_recommendations(RECS, {"subset": "refractor"})) == ["Shohei Ohtani"]
    assert names(filter_grading_recommendations(RECS, {"subset": "chrome"})) == ["Shohei Ohtani", "Mookie Betts"]
    assert names(filter_grading_recommendations(RECS, {"set_name": "Topps", "subset": "Chrome"})) == ["Mookie Betts"]


@pytest.mark.parametrize("grade,expected", [
    ("all", 3),
    ("PSA 10", ["Mike Trout"]),
    ("PSA 9+", ["Mike Trout", "Shohei Ohtani", "Mookie Betts"]),
    ("BGS 9.5+", ["Mike Trout", "Shohei Ohtani"]),
    ("BGS 9+", ["Mike Trout", "Shohei Ohtani", "Mookie Betts"]),
    ("9.5", ["Shohei Ohtani"]),
    ("10.0", ["Mike Trout"]),
])
def test_est_grade(grade, expected):
    res = filter_grading_recommendations(RECS, {"est_grade": grade})
    if isinstance(expected, int):
        assert res["filtered_count"] == expected
    else:
        assert names(res) == expected


@pytest.mark.parametrize("grader,expected", [
    ("all", 3), ("PSA", ["Mike Trout"]), ("BGS", ["Shohei Ohtani"]), ("Hold Raw", ["Mookie Betts"]),
])
def test_grader(grader, expected):
    res = filter_grading_recommendations(RECS, {"grader": grader})
    assert res["filtered_count"] == expected if isinstance(expected, int) else names(res) == expected


def test_profit_and_roi():
    assert names(filter_grading_recommendations(RECS, {"min_net_profit": 20})) == ["Mike Trout", "Shohei Ohtani"]
    assert names(filter_grading_recommendations(RECS, {"min_net_profit": "21"})) == ["Mike Trout"]
    # ROI: 500%, 100%, -60%
    assert names(filter_grading_recommendations(RECS, {"min_roi_pct": 100})) == ["Mike Trout", "Shohei Ohtani"]
    assert names(filter_grading_recommendations(RECS, {"min_roi_pct": 101})) == ["Mike Trout"]


def test_combined_and_no_mutation():
    import copy
    snap = copy.deepcopy(RECS)
    res = filter_grading_recommendations(RECS, {
        "player": "o", "set_name": "Bowman", "subset": "Chrome", "est_grade": "BGS 9.5+",
        "grader": "BGS", "min_net_profit": 10, "min_roi_pct": 50})
    assert names(res) == ["Shohei Ohtani"] and res["total_count"] == 3
    none = filter_grading_recommendations(RECS, {"grader": "PSA", "set_name": "Bowman"})
    assert none["filtered_count"] == 0 and none["total_count"] == 3
    assert RECS == snap
