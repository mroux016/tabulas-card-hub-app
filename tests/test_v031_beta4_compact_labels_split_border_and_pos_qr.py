from __future__ import annotations

import io
import json
import math
import re
from pathlib import Path

import cv2
import numpy as np
import pandas as pd
import pymupdf
import pytest
from PIL import Image

import Core.label_engine as le
import launch_tabulas_hub as hub


# ==============================================================================
# TEST DATA — REAL EDGE-CASE SKUs FROM DELIVERABLE SPEC
# ==============================================================================
EDGE_CASE_CARDS = [
    {
        "SKU": "1007048",
        "Set": "2026 Topps Allen & Ginter Baseball",
        "Subset": "Base",
        "Card Number": "160",
        "Player": "Otto Kemp",
        "Team": "Philadelphia Phillies",
        "Print Run": "",
        "Attributes": "RC",
        "Is_Graded": "FALSE",
        "Grading_Company": "",
        "Graded_Grade": "",
    },
    {
        "SKU": "1008627",
        "Set": "2026 Topps Allen & Ginter Baseball",
        "Subset": "N43",
        "Card Number": "N43-10",
        "Player": "Bryce Eldridge",
        "Team": "San Francisco Giants",
        "Print Run": "",
        "Attributes": "",
        "Is_Graded": "FALSE",
    },
    {
        "SKU": "1007015",
        "Set": "2026 Topps Allen & Ginter Baseball",
        "Subset": "Mini N34",
        "Card Number": "N34-15",
        "Player": "Kevin McGonigle",
        "Team": "Detroit Tigers",
        "Print Run": "",
        "Attributes": "",
        "Is_Graded": "FALSE",
    },
    {
        "SKU": "1007075",
        "Set": "2026 Topps Chrome Black Baseball",
        "Subset": "Orange Refractors",
        "Card Number": "44b",
        "Player": "C.J. Kayfus",
        "Team": "Cleveland Guardians",
        "Print Run": "25",
        "Attributes": "VAR, #/25, SN",
        "Is_Graded": "FALSE",
    },
    {
        "SKU": "1007076",
        "Set": "2026 Topps Update Baseball",
        "Subset": "Topps Black Gold",
        "Card Number": "BG-15",
        "Player": "Samuel Basallo",
        "Team": "Baltimore Orioles",
        "Print Run": "",
        "Attributes": "",
        "Is_Graded": "FALSE",
    },
    {
        "SKU": "1007077",
        "Set": "2026 Topps Update Baseball",
        "Subset": "First Pitch FoilFractor",
        "Card Number": "FPU-3",
        "Player": "Michael Kelly",
        "Team": "Atlanta Braves",
        "Print Run": "1",
        "Attributes": "1/1, SN",
        "Is_Graded": "FALSE",
    },
    {
        "SKU": "1007080",
        "Set": "2026 Topps Chrome Black Baseball",
        "Subset": "Refractors",
        "Card Number": "7",
        "Player": "Julio Rodriguez",
        "Team": "Seattle Mariners",
        "Print Run": "199",
        "Attributes": "#/199, SN",
        "Is_Graded": "FALSE",
    },
    {
        "SKU": "1007111",
        "Set": "2024 Topps Baseball",
        "Subset": "1989 Topps Baseball 35th Anniversary Blue (Series One)",
        "Card Number": "89B-53",
        "Player": "Mark McGwire",
        "Team": "Oakland Athletics",
        "Print Run": "150",
        "Attributes": "#/150, SN",
        "Is_Graded": "FALSE",
    },
    {
        "SKU": "1007112",
        "Set": "2025 Topps Baseball",
        "Subset": "1990 Topps Baseball 35th Anniversary (Series Two)",
        "Card Number": "90B2-50",
        "Player": "Randy Johnson",
        "Team": "Arizona Diamondbacks",
        "Print Run": "",
        "Attributes": "",
        "Is_Graded": "FALSE",
    },
    {
        "SKU": "1007116",
        "Set": "2025 Topps Chrome Baseball",
        "Subset": "1990 Topps Baseball 35th Anniversary",
        "Card Number": "90CB-11",
        "Player": "Aaron Judge",
        "Team": "New York Yankees",
        "Print Run": "",
        "Attributes": "",
        "Is_Graded": "FALSE",
    },
    {
        "SKU": "1007136",
        "Set": "2026 Topps Chrome Baseball",
        "Subset": "1991 Topps Baseball 35th Anniversary",
        "Card Number": "91CB-2",
        "Player": "Aaron Judge",
        "Team": "New York Yankees",
        "Print Run": "",
        "Attributes": "",
        "Is_Graded": "FALSE",
    },
]


def _relative_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    rgb = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _wcag_contrast(hex_fg: str, hex_bg: str) -> float:
    l1 = _relative_luminance(hex_fg)
    l2 = _relative_luminance(hex_bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def _rgb_close(a: tuple[float, float, float] | None, b: tuple[float, float, float], tol: float = 0.03) -> bool:
    if a is None or len(a) != 3:
        return False
    return all(abs(a[i] - b[i]) <= tol for i in range(3))


# ==============================================================================
# 1. LINE 1 CARD-NUMBER LOCK & SET CASCADE
# ==============================================================================
def test_line1_card_number_lock_and_flagship_guards():
    _, font_bold, _ = le.ensure_and_load_fonts()
    # Realistic right-column text width on R037L compacted 74% frame (~74 pt)
    right_col_w = 73.5

    hdr_n43, sz_n43 = le._fit_header_line_preserving_card_num(
        "2026 Topps Allen & Ginter Baseball", "N43-10", font_bold, right_col_w, 5.7
    )
    assert hdr_n43 == "'26 Allen & Ginter \u2022 #N43-10"
    assert sz_n43 >= 4.5

    hdr_n34, sz_n34 = le._fit_header_line_preserving_card_num(
        "2026 Topps Allen & Ginter Baseball", "N34-15", font_bold, right_col_w, 5.7
    )
    assert hdr_n34 == "'26 Allen & Ginter \u2022 #N34-15"
    assert sz_n34 >= 4.5

    # Flagship 2026 Topps & 2026 Topps Update MUST keep "Topps"
    hdr_flag, _ = le._fit_header_line_preserving_card_num(
        "2026 Topps Baseball", "1", font_bold, right_col_w, 5.7
    )
    assert "Topps" in hdr_flag and hdr_flag.endswith("#1")

    hdr_flag_long, _ = le._fit_header_line_preserving_card_num(
        "2026 Topps Baseball", "VERY-LONG-CARD-NUM-99", font_bold, right_col_w, 5.7
    )
    assert "Topps" in hdr_flag_long and hdr_flag_long.endswith("#VERY-LONG-CARD-NUM-99")

    hdr_upd, _ = le._fit_header_line_preserving_card_num(
        "2026 Topps Update Baseball", "BG-15", font_bold, right_col_w, 5.7
    )
    assert "Topps Update" in hdr_upd and hdr_upd.endswith("#BG-15")

    # Non-Topps manufacturers MUST never be stripped even at Stage 5
    for mfr_set, expected_mfr in [
        ("2026 Bowman Chrome Baseball", "Bowman"),
        ("2025 Panini Prizm Football", "Panini"),
        ("2025 Donruss Football", "Donruss"),
        ("2025 Upper Deck Series 1 Hockey", "Upper Deck"),
    ]:
        out_s5 = le.abbreviate_card_text_progressive(mfr_set, 5, is_set_line=True)
        assert expected_mfr in out_s5


# ==============================================================================
# 2. SHARED 6-STAGE PROGRESSIVE ABBREVIATION ENGINE
# ==============================================================================
def test_progressive_abbreviation_stages_and_rookie_preservation():
    # Stage 0: Full text; QR mode converts '&' to tight '+' (no spaces)
    assert le.abbreviate_card_text_progressive("2026 Topps Allen & Ginter", 0, qr_mode=False) == "2026 Topps Allen & Ginter"
    assert le.abbreviate_card_text_progressive("2026 Topps Allen & Ginter", 0, qr_mode=True) == "2026 Topps Allen+Ginter"

    # Stage 1: Strips (Series One)/(Series Two) and trailing sport words; keeps mid-string "Baseball"
    assert le.abbreviate_card_text_progressive(
        "1989 Topps Baseball 35th Anniversary Blue (Series One)", 1
    ) == "1989 Topps Baseball 35th Anniversary Blue"
    assert le.abbreviate_card_text_progressive(
        "1990 Topps Baseball 35th Anniversary (Series Two)", 1
    ) == "1990 Topps Baseball 35th Anniversary"
    assert le.abbreviate_card_text_progressive("2026 Topps Chrome Formula 1 Racing", 1, is_set_line=True) == "2026 Topps Chrome F1"

    # Stage 2: Year & Topps sub-brand compression (guarding flagship Topps / Topps Update)
    assert le.abbreviate_card_text_progressive("2026 Topps Allen & Ginter Baseball", 2, is_set_line=True) == "'26 Allen & Ginter"
    assert le.abbreviate_card_text_progressive("2026 Topps Allen & Ginter Baseball", 2, qr_mode=True, is_set_line=True) == "26 Allen+Ginter"
    assert le.abbreviate_card_text_progressive("2026 Topps Baseball", 2, is_set_line=True) == "'26 Topps"
    assert le.abbreviate_card_text_progressive("2026 Topps Update Baseball", 2, is_set_line=True) == "'26 Topps Update"
    assert le.abbreviate_card_text_progressive("2024-25 Topps Chrome Basketball", 2, is_set_line=True) == "'24-25 Chrome"

    # Stage 3: Finish & modifier shorthands — Rookie MUST stay spelled out!
    sample = "Rookie Black & White Autograph Refractor Variation Anniversary Parallel"
    st3_lbl = le.abbreviate_card_text_progressive(sample, 3, qr_mode=False)
    st3_qr = le.abbreviate_card_text_progressive(sample, 3, qr_mode=True)
    assert "Rookie" in st3_lbl and "RC" not in st3_lbl.split()
    assert "B&W" in st3_lbl and "Auto" in st3_lbl and "Ref" in st3_lbl and "Var" in st3_lbl and "Anniv" in st3_lbl
    assert not st3_lbl.endswith("Parallel")
    assert "B+W" in st3_qr and "Rookie" in st3_qr

    # Stage 4: Hobby brand / retro shorthand — Rookie STILL preserved!
    st4_ag = le.abbreviate_card_text_progressive("Rookie Allen & Ginter Stadium Club Chrome Platinum", 4, qr_mode=False)
    assert "Rookie" in st4_ag
    assert "A&G" in st4_ag and "Stad Club" in st4_ag and "Chr Plat" in st4_ag
    assert "A+G" in le.abbreviate_card_text_progressive("Allen & Ginter", 4, qr_mode=True)
    assert le.abbreviate_card_text_progressive("1990 Topps Baseball 35th Anniversary", 4, qr_mode=False) == "'90 Topps 35th Anniv"
    assert le.abbreviate_card_text_progressive("1990 Topps Baseball 35th Anniversary", 4, qr_mode=True) == "90 Topps 35th Anniv"

    # Stage 5: Rookie -> RC, Relic -> Rel, SSP, and multi-player initials
    st5 = le.abbreviate_card_text_progressive("Rookie Relic Super Short Print", 5)
    assert "RC" in st5 and "Rel" in st5 and "SSP" in st5
    assert le.abbreviate_card_text_progressive("Ronald Acuna Jr. / Hank Aaron", 5) == "R. Acuna Jr. / H. Aaron"


# ==============================================================================
# 3. 4-TIER CLASSIFICATION, SPLIT BORDERS, SINGLE 2-LINE PILL & 74% SAFE ZONES
# ==============================================================================
def test_four_tier_classification():
    assert le.classify_card_label_tier("Base")["tier"] == "BASE"

    for pure_ins in (
        "Topps Black Gold",
        "Chrome All Etch",
        "Chrome Highlight Reels",
        "Chrome Rivals Away",
        "1990 Topps Baseball 35th Anniversary",
        "1990 Topps Baseball 35th Anniversary (Series Two)",
        "1991 Topps Baseball 35th Anniversary",
        "N43",
    ):
        info = le.classify_card_label_tier(pure_ins)
        assert info["tier"] == "PURE_INSERT", f"Expected PURE_INSERT for {pure_ins}, got {info}"
        assert info["border_style"] == "insert_dotted"

    # Mini N34 pure insert uses Mini Umber family
    mini_n34 = le.classify_card_label_tier("Mini N34", cnum_raw="N34-15")
    assert mini_n34["tier"] == "PURE_INSERT"
    assert mini_n34["is_mini_family"] is True
    assert mini_n34["insert_rgb"] == le.MINI_UMBER_RGB

    for base_par, pr in [("Orange Refractors", "25"), ("Refractors", "199"), ("Gold Foil", "50")]:
        info = le.classify_card_label_tier(base_par, print_run_raw=pr)
        assert info["tier"] == "BASE_PARALLEL", f"Expected BASE_PARALLEL for {base_par}, got {info}"
        assert info["border_style"] == "parallel_solid"

    for ins_par, pr in [
        ("1989 Topps Baseball 35th Anniversary Blue (Series One)", "150"),
        ("Fortune 15 Refractor", ""),
        ("Electric Sluggers Mojo Refractors", ""),
        ("Mini - Black Border", ""),
        ("Mini - A&G Back", ""),
        ("First Pitch FoilFractor", "1"),
    ]:
        info = le.classify_card_label_tier(ins_par, print_run_raw=pr)
        assert info["tier"] == "INSERT_PARALLEL", f"Expected INSERT_PARALLEL for {ins_par}, got {info}"
        assert info["border_style"] == "split_insert_parallel"


def test_compact_74pct_frame_split_border_and_connected_2line_pill(tmp_path: Path):
    pdf_path = tmp_path / "edge_cases_verify.pdf"
    res = le.generate_labels_pdf(
        pd.DataFrame(EDGE_CASE_CARDS),
        output_pdf_path=pdf_path,
        template_key="R037L",
        draw_cell_outlines=False,
    )
    assert res["cards_printed"] == len(EDGE_CASE_CARDS)
    assert pdf_path.is_file()

    geom = le.resolve_template_spec("R037L")
    doc = pymupdf.open(str(pdf_path))
    try:
        page = doc[0]
        drawings = page.get_drawings()
        page_h_pt = page.rect.height

        def _cell_rect_topdown(row_1b: int, col_1b: int) -> pymupdf.Rect:
            cx, cy, cw, ch = le._cell_bottom_left_xy(geom, row_1b, col_1b)
            # Convert ReportLab bottom-up to PyMuPDF top-down
            return pymupdf.Rect(cx, page_h_pt - (cy + ch), cx + cw, page_h_pt - cy)

        # Verify 74% vertical frame bounds (>= 4.5 pt top & bottom blank safe zone) for EVERY edge-case card
        for idx, card in enumerate(EDGE_CASE_CARDS):
            r_1b = (idx // geom["cols"]) + 1
            c_1b = (idx % geom["cols"]) + 1
            cell = _cell_rect_topdown(r_1b, c_1b)
            # All stroked frame paths inside this cell must stay >= 4.5 pt away from cell top & bottom
            cell_strokes = [
                d for d in drawings
                if d.get("color") is not None and cell.contains(pymupdf.Point((d["rect"].x0 + d["rect"].x1) / 2, (d["rect"].y0 + d["rect"].y1) / 2))
                and d["rect"].width > 80.0
            ]
            assert cell_strokes, f"No outer border drawing found for SKU {card['SKU']}"
            min_y0 = min(d["rect"].y0 for d in cell_strokes)
            max_y1 = max(d["rect"].y1 for d in cell_strokes)
            top_safe = min_y0 - cell.y0
            bot_safe = cell.y1 - max_y1
            frame_h = max_y1 - min_y0
            assert 25.5 <= frame_h <= 27.6, f"SKU {card['SKU']} frame_h={frame_h:.2f} not ~74% of 36pt"
            assert top_safe >= 4.5, f"SKU {card['SKU']} top safe zone too small: {top_safe:.2f}pt"
            assert bot_safe >= 4.5, f"SKU {card['SKU']} bottom safe zone too small: {bot_safe:.2f}pt"

            # SKU 1007111 (idx 7) & 1007077 (idx 5) MUST have BOTH dashed Insert Teal AND solid Parallel path
            if card["SKU"] in ("1007111", "1007077"):
                has_dashed_teal = any(
                    _rgb_close(d.get("color"), le.INSERT_TEAL_RGB) and d.get("dashes") and "[]" not in str(d.get("dashes"))
                    for d in cell_strokes
                )
                has_solid_par = any(
                    (not d.get("dashes") or "[]" in str(d.get("dashes"))) and not _rgb_close(d.get("color"), le.BASE_BORDER_RGB)
                    for d in cell_strokes
                )
                assert has_dashed_teal, f"SKU {card['SKU']} missing dashed Insert Teal border L-path"
                assert has_solid_par, f"SKU {card['SKU']} missing solid Parallel border L-path"

            # SKU 1007111, 1007112, 1007116, 1007136: exactly ONE connected tall 2-line subset pill (no disconnected double pills)
            if card["SKU"] in ("1007111", "1007112", "1007116", "1007136"):
                text_x_min = cell.x0 + 22.0
                subset_pills = [
                    d for d in drawings
                    if d.get("fill") is not None
                    and d["rect"].x0 >= text_x_min
                    and cell.contains(pymupdf.Point((d["rect"].x0 + d["rect"].x1) / 2, (d["rect"].y0 + d["rect"].y1) / 2))
                    and not _rgb_close(d.get("fill"), (1.0, 1.0, 1.0))
                    and not _rgb_close(d.get("fill"), (0.0, 0.0, 0.0))
                    and not _rgb_close(d.get("fill"), le._hex_to_rgb(le.SN_PILL_FILL_HEX))
                    and d["rect"].width > 18.0
                ]
                assert len(subset_pills) == 1, f"SKU {card['SKU']} expected 1 connected pill, found {len(subset_pills)}"
                assert 9.0 <= subset_pills[0]["rect"].height <= 10.6, (
                    f"SKU {card['SKU']} 2-line pill height {subset_pills[0]['rect'].height:.2f} out of range"
                )

        # Verify no truncation '..' on 1007116 / 1007136 subset text
        extracted = page.get_text("text")
        assert ".." not in extracted
    finally:
        doc.close()


# ==============================================================================
# 4. CHARCOAL #/SN PILL DYNAMIC HIGH-CONTRAST COLORS
# ==============================================================================
def test_sn_pill_dynamic_colors_and_wcag_contrast():
    bg_charcoal = le.SN_PILL_FILL_HEX

    assert le.resolve_sn_pill_text_color("Orange Refractors", 25) == "#FB923C"
    assert le.resolve_sn_pill_text_color("1989 Topps Baseball 35th Anniversary Blue", 150) == "#38BDF8"

    # Generic / non-color scarcity tiers
    assert le.resolve_sn_pill_text_color("Refractors", 5) == "#F87171"
    assert le.resolve_sn_pill_text_color("Refractors", 10) == "#E879F9"
    assert le.resolve_sn_pill_text_color("Refractors", 25) == "#FB923C"
    assert le.resolve_sn_pill_text_color("Base", 50) == "#FACC15"
    assert le.resolve_sn_pill_text_color("X-Fractors", 75) == "#34D399"
    assert le.resolve_sn_pill_text_color("Vintage Stock", 99) == "#34D399"
    assert le.resolve_sn_pill_text_color("Refractors", 199) == "#38BDF8"
    assert le.resolve_sn_pill_text_color("Base", 250) == "#CBD5E1"

    # Dark-named parallels MUST fall through to scarcity / platinum white (never dark-on-dark!)
    black_10 = le.resolve_sn_pill_text_color("Black", 10)
    assert black_10 == "#E879F9"
    assert _wcag_contrast(black_10, bg_charcoal) >= 4.5
    assert le.resolve_sn_pill_text_color("Black", None) == "#F8FAFC"

    # Every named & scarcity tint must achieve WCAG contrast >= 4.5:1 against #1E293B
    for fg in ("#F87171", "#FB923C", "#FACC15", "#34D399", "#2DD4BF", "#38BDF8", "#C084FC", "#F472B6", "#E879F9", "#CBD5E1", "#F8FAFC"):
        assert _wcag_contrast(fg, bg_charcoal) >= 4.5, f"{fg} failed 4.5:1 contrast on {bg_charcoal}"

    # 1/1 jet black + metallic gold
    st_1 = le.resolve_sn_pill_style("First Pitch FoilFractor", 1)
    assert st_1["fill_hex"] == "#09090B"
    assert st_1["stroke_hex"] == "#FBBF24"
    assert st_1["text_hex"] == "#FBBF24"
    assert st_1["is_one_of_one"] is True


# ==============================================================================
# 5. UNIFORM POS QR v4 (33x33, <= 114 CHARS, NO GRADE, TIGHT '+', ROUND-TRIP)
# ==============================================================================
def test_pos_qr_v4_payload_matrix_compression_and_roundtrip():
    # Graded card MUST NOT include grading company, grade, cert, or RAW
    graded_row = {
        "SKU": "1008627",
        "Set": "2026 Topps Allen & Ginter Baseball",
        "Subset": "N43",
        "Card Number": "N43-10",
        "Player": "Bryce Eldridge",
        "Team": "San Francisco Giants",
        "Print Run": "",
        "Attributes": "RC",
        "Is_Graded": "True",
        "Grading_Company": "PSA",
        "Graded_Grade": "10",
        "Cert_Number": "99887766",
    }
    p_ag = le.build_pos_qr_payload(graded_row)
    assert "ALLEN+GINTER" in p_ag
    assert " + " not in p_ag
    assert "PSA" not in p_ag and "RAW" not in p_ag and "99887766" not in p_ag
    assert len(p_ag) <= 114
    assert all(ch in le.QR_ALNUM_CHARS for ch in p_ag)

    parsed = le.parse_pos_qr_payload(p_ag)
    assert parsed["is_pos_qr"] is True
    assert parsed["sku"] == "1008627"
    assert parsed["league"] == "MLB"
    assert parsed["year_set"] == "2026 TOPPS ALLEN+GINTER"
    assert parsed["card_number"] == "N43-10"
    assert parsed["player"] == "BRYCE ELDRIDGE"
    assert parsed["subset_parallel"] == "N43"
    assert "RC" in parsed["flags"]

    # Both short Base and ultra-long Insert-Parallel produce EXACT 33x33 Version 4 matrix
    long_row = {
        "SKU": "1009999",
        "Set": "2025 Topps Chrome Platinum Anniversary Baseball",
        "Subset": "1990 Topps Baseball 35th Anniversary Black & White Autograph SuperFractor Parallel",
        "Card Number": "90CB-11",
        "Player": "Ronald Acuna Jr. / Hank Aaron",
        "Team": "Atlanta Braves",
        "Print Run": "1",
        "Attributes": "RC, AU, 1/1, SN",
    }
    p_short = le.build_pos_qr_payload(EDGE_CASE_CARDS[0])
    p_long = le.build_pos_qr_payload(long_row)
    assert len(p_short) <= 114 and all(ch in le.QR_ALNUM_CHARS for ch in p_short)
    assert len(p_long) <= 114 and all(ch in le.QR_ALNUM_CHARS for ch in p_long)
    assert p_long.startswith("1009999:MLB:")
    assert p_long.endswith("1/1")

    for pl in (p_short, p_ag, p_long):
        mat = le._build_pos_qr_matrix(pl)
        assert len(mat) == 33 and all(len(r) == 33 for r in mat)


def test_qr_scan_parsing_in_backend_and_app_jsx():
    qr_sample = "1008627:MLB:2026 TOPPS ALLEN+GINTER:N43-10:BRYCE ELDRIDGE:N43:"
    assert le.extract_sku_from_scan(qr_sample) == "1008627"
    assert le.extract_sku_from_scan("1008627") == "1008627"

    # _expand_sku_tokens MUST NOT split spaces inside a POS QR v4 payload
    assert hub._expand_sku_tokens([qr_sample]) == ["1008627"]
    assert hub._expand_sku_tokens([f"{qr_sample}, 1007048, 0000101-0000103"]) == [
        "1008627", "1007048", "0000101", "0000102", "0000103"
    ]

    # Verify App.jsx defines and wires parsePosQrPayload / extractSkuFromScanInput cleanly
    app_jsx_txt = (Path(__file__).resolve().parent.parent / "App.jsx").read_text(encoding="utf-8")
    assert "function parsePosQrPayload(" in app_jsx_txt
    assert "function extractSkuFromScanInput(" in app_jsx_txt
    assert "const qrParsed = parsePosQrPayload(trimmed);" in app_jsx_txt
    assert "const qrParsed = parsePosQrPayload(chunk);" in app_jsx_txt
    assert "extractSkuFromScanInput(labelQueueSearch)" in app_jsx_txt
    assert "extractSkuFromScanInput(sVal)" in app_jsx_txt
    assert "extractSkuFromScanInput(queueSearch)" in app_jsx_txt
    assert "extractSkuFromScanInput(invEditorSearchQ)" in app_jsx_txt


# ==============================================================================
# 6. END-TO-END RASTERIZATION & OPENCV QR DECODE ON RENDERED 20.13 PT V4 QR
# ==============================================================================
def test_rendered_pdf_png_and_qr_decode(tmp_path: Path):
    pdf_path = tmp_path / "qr_decode_sample.pdf"
    sample = EDGE_CASE_CARDS[:9]
    le.generate_labels_pdf(
        pd.DataFrame(sample),
        output_pdf_path=pdf_path,
        template_key="R037L",
        draw_cell_outlines=True,
    )
    png_bytes = le.render_label_pdf_page_to_png_bytes(pdf_path, page_index=0, dpi=400)
    assert len(png_bytes) > 5000
    im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    arr = np.array(im)

    # Crop cell (1,1) = SKU 1007048 and cell (1,2) = SKU 1008627 left QR region and decode via OpenCV
    geom = le.resolve_template_spec("R037L")
    px_per_pt = 400.0 / 72.0
    det = cv2.QRCodeDetector()
    for col_i, expected_card in [(1, sample[0]), (2, sample[1])]:
        cx, cy, cw, ch = le._cell_bottom_left_xy(geom, 1, col_i)
        page_h_pt = geom["page_h"] * 72.0
        top_pt = page_h_pt - (cy + ch)
        x0 = int((cx + 1.0) * px_per_pt)
        x1 = int((cx + 30.0) * px_per_pt)
        y0 = int((top_pt + 2.5) * px_per_pt)
        y1 = int((top_pt + ch - 5.0) * px_per_pt)
        crop = arr[y0:y1, x0:x1]
        # Pad white quiet zone for detector
        padded = cv2.copyMakeBorder(crop, 24, 24, 24, 24, cv2.BORDER_CONSTANT, value=(255, 255, 255))
        gray = cv2.cvtColor(padded, cv2.COLOR_RGB2GRAY)
        decoded, _, _ = det.detectAndDecode(gray)
        assert decoded, f"OpenCV failed to decode QR for SKU {expected_card['SKU']}"
        assert le.extract_sku_from_scan(decoded) == expected_card["SKU"]
