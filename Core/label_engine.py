from __future__ import annotations
# ==============================================================================
# Core/label_engine.py - QR / SKU LABEL & ALIGNMENT TEST SHEET PDF GENERATOR
# ==============================================================================
import io
import math
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Union

import pandas as pd
import qrcode
import qrcode.util
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

__version__ = "0.31.0-beta.4"
__last_updated__ = "2026-12-31 20:36:00"

import Core.config as _cfg
from Core.config import (
    FONTS_DIR,
    LABELS_OUTPUT_DIR,
    LABEL_TEMPLATES,
    ensure_directories,
    format_print_run,
    strip_accents,
)

_ORIG_LABELS_OUTPUT_DIR = LABELS_OUTPUT_DIR

# Points conversion constants
INCH = 72.0
MM = INCH / 25.4

# ==============================================================================
# 0. COLOR, BORDER & POS QR CONSTANTS (v0.31.0-beta.4)
# ==============================================================================
BASE_BORDER_HEX = "#CBD5E1"
INSERT_TEAL_HEX = "#0F766E"
MINI_UMBER_HEX = "#5C3A21"

SN_PILL_FILL_HEX = "#1E293B"
SN_PILL_1OF1_FILL_HEX = "#09090B"
SN_PILL_1OF1_GOLD_HEX = "#FBBF24"

SN_TEXT_PINK_HEX = "#F472B6"
SN_TEXT_RED_HEX = "#F87171"
SN_TEXT_ORANGE_HEX = "#FB923C"
SN_TEXT_GOLD_HEX = "#FACC15"
SN_TEXT_GREEN_HEX = "#34D399"
SN_TEXT_AQUA_HEX = "#2DD4BF"
SN_TEXT_BLUE_HEX = "#38BDF8"
SN_TEXT_PURPLE_HEX = "#C084FC"
SN_TEXT_MAGENTA_VIOLET_HEX = "#E879F9"
SN_TEXT_SILVER_HEX = "#CBD5E1"
SN_TEXT_PLATINUM_HEX = "#F8FAFC"

BORDER_DASH_PATTERN = [2.0, 1.4]
COMPACT_FRAME_HEIGHT_RATIO = 0.74

# ISO/IEC 18004 Alphanumeric mode (45 chars, 5.5 bits/char)
QR_ALNUM_CHARS = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:")
POS_QR_VERSION = 4
POS_QR_MATRIX_SIZE = 33
POS_QR_MAX_ALNUM_LEN = 114


def _hex_to_rgb(hex_color: str) -> tuple[float, float, float]:
    h = str(hex_color or "#000000").strip().lstrip("#")
    if len(h) == 3:
        h = "".join(ch * 2 for ch in h)
    if len(h) != 6:
        return (0.0, 0.0, 0.0)
    return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)


BASE_BORDER_RGB = _hex_to_rgb(BASE_BORDER_HEX)
INSERT_TEAL_RGB = _hex_to_rgb(INSERT_TEAL_HEX)
MINI_UMBER_RGB = _hex_to_rgb(MINI_UMBER_HEX)

_BUILTIN_PRINTER_TEMPLATE_ALIASES: dict[str, dict] = {
    "NELKO_PL70E": {
        "name": 'Nelko PL70E Thermal Roll (1.5" x 0.5", 1/label)',
        "page_w": 1.5,
        "page_h": 0.5,
        "cols": 1,
        "rows": 1,
        "label_w": 1.5,
        "label_h": 0.5,
        "margin_x": 0.0,
        "margin_y": 0.0,
        "pitch_x": 1.5,
        "pitch_y": 0.5,
    },
    "PL70E": {
        "name": 'Nelko PL70E Thermal Roll (1.5" x 0.5", 1/label)',
        "page_w": 1.5,
        "page_h": 0.5,
        "cols": 1,
        "rows": 1,
        "label_w": 1.5,
        "label_h": 0.5,
        "margin_x": 0.0,
        "margin_y": 0.0,
        "pitch_x": 1.5,
        "pitch_y": 0.5,
    },
    "NELKO_PL70E_2X1": {
        "name": 'Nelko PL70E Thermal Roll (2.0" x 1.0", 1/label)',
        "page_w": 2.0,
        "page_h": 1.0,
        "cols": 1,
        "rows": 1,
        "label_w": 2.0,
        "label_h": 1.0,
        "margin_x": 0.0,
        "margin_y": 0.0,
        "pitch_x": 2.0,
        "pitch_y": 1.0,
    },
}

_UNICODE_PUNCT_TRANSLATE = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u2032": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u2033": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u2212": "-",
        "\u00a0": " ",
        "\u0141": "L",
        "\u0142": "l",
        "\u00d8": "O",
        "\u00f8": "o",
        "\u00df": "ss",
        "\u00c6": "AE",
        "\u00e6": "ae",
        "\u0152": "OE",
        "\u0153": "oe",
    }
)


def _resolve_live_labels_output_dir() -> Path:
    if Path(LABELS_OUTPUT_DIR) != Path(_ORIG_LABELS_OUTPUT_DIR):
        return Path(LABELS_OUTPUT_DIR)
    cfg_lbl = getattr(_cfg, "LABELS_OUTPUT_DIR", None)
    if cfg_lbl is not None and Path(cfg_lbl) != Path(_ORIG_LABELS_OUTPUT_DIR):
        return Path(cfg_lbl)
    return _cfg.resolve_sandbox_write_path(_cfg.get_live_base_dir() / "Data" / "Inventory_Management" / "Labels")


def _clean_label_text(val: object, default: str = "") -> str:
    """
    Normalizes arbitrary CSV/JSON card fields into safe, printable single-line text for ReportLab
    (supporting both TTF and Type1 Helvetica fallback without `None`/`nan` pollution or crashes).
    """
    if val is None or isinstance(val, bool):
        return default
    raw = str(val).strip()
    if not raw or raw.lower() in ("nan", "none", "null", "<na>"):
        return default
    s = strip_accents(raw.translate(_UNICODE_PUNCT_TRANSLATE))
    cleaned_chars = [
        ch for ch in s
        if (0x20 <= ord(ch) <= 0x7E) or ch in ("\u00ae", "\u00a9", "\u00b0")
    ]
    collapsed = re.sub(r"\s+", " ", "".join(cleaned_chars)).strip()
    return collapsed if collapsed else default


# --- TEAM ABBREVIATION <-> FULL TEAM NAME REGISTRY ---
TEAM_FULL_TO_ABBR = {
    # MLB
    "ARIZONA DIAMONDBACKS": "ARI",
    "ATLANTA BRAVES": "ATL",
    "BALTIMORE ORIOLES": "BAL",
    "BOSTON RED SOX": "BOS",
    "CHICAGO CUBS": "CHC",
    "CHICAGO WHITE SOX": "CWS",
    "CINCINNATI REDS": "CIN",
    "CLEVELAND GUARDIANS": "CLE",
    "CLEVELAND INDIANS": "CLE",
    "COLORADO ROCKIES": "COL",
    "DETROIT TIGERS": "DET",
    "HOUSTON ASTROS": "HOU",
    "KANSAS CITY ROYALS": "KC",
    "LOS ANGELES ANGELS": "LAA",
    "ANAHEIM ANGELS": "LAA",
    "CALIFORNIA ANGELS": "CAL",
    "LOS ANGELES DODGERS": "LAD",
    "BROOKLYN DODGERS": "BKN",
    "MIAMI MARLINS": "MIA",
    "FLORIDA MARLINS": "FLA",
    "MILWAUKEE BREWERS": "MIL",
    "MINNESOTA TWINS": "MIN",
    "NEW YORK METS": "NYM",
    "NEW YORK YANKEES": "NYY",
    "ATHLETICS": "ATH",
    "OAKLAND ATHLETICS": "OAK",
    "PHILADELPHIA PHILLIES": "PHI",
    "PITTSBURGH PIRATES": "PIT",
    "SAN DIEGO PADRES": "SD",
    "SAN FRANCISCO GIANTS": "SF",
    "NEW YORK GIANTS": "NYG",
    "SEATTLE MARINERS": "SEA",
    "ST. LOUIS CARDINALS": "STL",
    "ST LOUIS CARDINALS": "STL",
    "TAMPA BAY RAYS": "TB",
    "TAMPA BAY DEVIL RAYS": "TB",
    "TEXAS RANGERS": "TEX",
    "TORONTO BLUE JAYS": "TOR",
    "WASHINGTON NATIONALS": "WSH",
    "MONTREAL EXPOS": "MTL",
    # NFL
    "ARIZONA CARDINALS": "ARI",
    "ATLANTA FALCONS": "ATL",
    "BALTIMORE RAVENS": "BAL",
    "BUFFALO BILLS": "BUF",
    "CAROLINA PANTHERS": "CAR",
    "CHICAGO BEARS": "CHI",
    "CINCINNATI BENGALS": "CIN",
    "CLEVELAND BROWNS": "CLE",
    "DALLAS COWBOYS": "DAL",
    "DENVER BRONCOS": "DEN",
    "DETROIT LIONS": "DET",
    "GREEN BAY PACKERS": "GB",
    "HOUSTON TEXANS": "HOU",
    "INDIANAPOLIS COLTS": "IND",
    "JACKSONVILLE JAGUARS": "JAX",
    "KANSAS CITY CHIEFS": "KC",
    "LAS VEGAS RAIDERS": "LV",
    "OAKLAND RAIDERS": "OAK",
    "LOS ANGELES CHARGERS": "LAC",
    "SAN DIEGO CHARGERS": "SD",
    "LOS ANGELES RAMS": "LAR",
    "ST. LOUIS RAMS": "STL",
    "MIAMI DOLPHINS": "MIA",
    "MINNESOTA VIKINGS": "MIN",
    "NEW ENGLAND PATRIOTS": "NE",
    "NEW ORLEANS SAINTS": "NO",
    "NEW YORK JETS": "NYJ",
    "PHILADELPHIA EAGLES": "PHI",
    "PITTSBURGH STEELERS": "PIT",
    "SAN FRANCISCO 49ERS": "SF",
    "SEATTLE SEAHAWKS": "SEA",
    "TAMPA BAY BUCCANEERS": "TB",
    "TENNESSEE TITANS": "TEN",
    "WASHINGTON COMMANDERS": "WAS",
    # NBA
    "ATLANTA HAWKS": "ATL",
    "BOSTON CELTICS": "BOS",
    "BROOKLYN NETS": "BKN",
    "CHARLOTTE HORNETS": "CHA",
    "CHICAGO BULLS": "CHI",
    "CLEVELAND CAVALIERS": "CLE",
    "DALLAS MAVERICKS": "DAL",
    "DENVER NUGGETS": "DEN",
    "DETROIT PISTONS": "DET",
    "GOLDEN STATE WARRIORS": "GSW",
    "HOUSTON ROCKETS": "HOU",
    "INDIANA PACERS": "IND",
    "LOS ANGELES CLIPPERS": "LAC",
    "LOS ANGELES LAKERS": "LAL",
    "MEMPHIS GRIZZLIES": "MEM",
    "MIAMI HEAT": "MIA",
    "MILWAUKEE BUCKS": "MIL",
    "MINNESOTA TIMBERWOLVES": "MIN",
    "NEW ORLEANS PELICANS": "NOP",
    "NEW YORK KNICKS": "NYK",
    "OKLAHOMA CITY THUNDER": "OKC",
    "ORLANDO MAGIC": "ORL",
    "PHILADELPHIA 76ERS": "PHI",
    "PHOENIX SUNS": "PHX",
    "PORTLAND TRAIL BLAZERS": "POR",
    "SACRAMENTO KINGS": "SAC",
    "SAN ANTONIO SPURS": "SAS",
    "TORONTO RAPTORS": "TOR",
    "UTAH JAZZ": "UTA",
    "WASHINGTON WIZARDS": "WAS",
}

ABBR_TO_FULL_MLB = {
    "ARI": "Arizona Diamondbacks",
    "ATL": "Atlanta Braves",
    "ATH": "Athletics",
    "BAL": "Baltimore Orioles",
    "BOS": "Boston Red Sox",
    "CHC": "Chicago Cubs",
    "CWS": "Chicago White Sox",
    "CIN": "Cincinnati Reds",
    "CLE": "Cleveland Guardians",
    "COL": "Colorado Rockies",
    "DET": "Detroit Tigers",
    "HOU": "Houston Astros",
    "KC": "Kansas City Royals",
    "LAA": "Los Angeles Angels",
    "LAD": "Los Angeles Dodgers",
    "MIA": "Miami Marlins",
    "MIL": "Milwaukee Brewers",
    "MIN": "Minnesota Twins",
    "NYM": "New York Mets",
    "NYY": "New York Yankees",
    "OAK": "Oakland Athletics",
    "PHI": "Philadelphia Phillies",
    "PIT": "Pittsburgh Pirates",
    "SD": "San Diego Padres",
    "SF": "San Francisco Giants",
    "SEA": "Seattle Mariners",
    "STL": "St. Louis Cardinals",
    "TB": "Tampa Bay Rays",
    "TEX": "Texas Rangers",
    "TOR": "Toronto Blue Jays",
    "WSH": "Washington Nationals",
}

PARALLEL_NOUN_PATTERNS = (
    r"SuperFractors?",
    r"SuperFrac",
    r"FoilFractors?",
    r"FoilFrac",
    r"LogoFractors?",
    r"FrozenFractors?",
    r"X-?Fractors?",
    r"Refractors?",
    r"Ref",
    r"Foil\s+Filigree",
    r"Silver\s+Portrait",
    r"Framed\s+Mini\s+Relics?",
    r"Framed\s+Relics?",
    r"Black\s+Finite",
    r"Gold\s+Vinyl",
    r"Prizms?",
    r"Border(?:ed)?",
    r"Foil",
    r"Autographs?",
    r"Auto",
    r"Relics?",
    r"A&G\s+Back",
    r"Brooklyn\s+Back",
    r"Independence\s+Day",
    r"Memorial\s+Day\s+Camo",
    r"Vintage\s+Stock",
)

COLOR_OR_FINISH_MODIFIERS = (
    r"(?:(?:True|Hot|Neon|Ice|Sky|Powder|Royal|Navy|Midnight|Cherry|Rose|Forest|Olive|Antique|Matte)\s+)?"
    r"(?:(?:Blue|Red|Gold|Orange|Green|Purple|Pink|Aqua|Teal|Yellow|Black|Silver|Bronze|Copper|Sepia|"
    r"Platinum|Rainbow|Holo|Prism|Mojo|RayWave|Shimmer|Speckle|Wave|Lava|Sonar|Camo|Wood|Metal|Clear)\s+)*"
)

# --- EXPANDED PARALLEL / SUBSET & LEAGUE COLOR PALETTES (PRINT-OPTIMIZED RGB) ---
LEAGUE_COLOR_RGB = {
    "MLB": (0.04, 0.18, 0.44),  # MLB Deep Navy
    "NFL": (0.01, 0.20, 0.41),  # NFL Shield Blue
    "NBA": (0.78, 0.16, 0.10),  # NBA Hardwood Red
    "NHL": (0.12, 0.14, 0.18),  # NHL Slate Black
    "MLS": (0.05, 0.42, 0.22),  # Pitch Green
    "F1":  (0.82, 0.06, 0.06),  # Racing Red
}

PARALLEL_COLOR_RULES: list[tuple[tuple[str, ...], tuple[float, float, float]]] = [
    (("SUPERFRACTOR", "SUPERFRAC", "FOILFRACTOR", "FOILFRAC", "GOLD VINYL"), (0.54, 0.35, 0.00)),
    (("ROSE GOLD", "PINK GOLD", "CHERRY BLOSSOM"), (0.72, 0.24, 0.38)),
    (("BLACK AND GOLD", "BLACK GOLD"), (0.48, 0.34, 0.02)),
    (("INDEPENDENCE DAY", "RED WHITE BLUE", "PATRIOTIC", "STARS & STRIPES", "STARS AND STRIPES"), (0.74, 0.08, 0.16)),
    (("MEMORIAL DAY", "DESERT CAMO", "WOODLAND CAMO", "CAMO"), (0.28, 0.44, 0.18)),
    (("FATHER'S DAY", "FATHERS DAY", "POWDER BLUE", "SKY BLUE", "ICE BLUE", "UNIVERSITY BLUE", "CAROLINA BLUE", "FROZENFRACTOR", "FROZEN"), (0.08, 0.42, 0.76)),
    (("SAPPHIRE", "ROYAL BLUE", "TRUE BLUE", "NAVY BLUE", "MIDNIGHT BLUE", "PEACOCK", "BLUE SONAR", "BLUE WAVE", "BLUE REFRACTOR", "BLUE PRIZM", "BLUE FOIL FILIGREE", "BLUE FOIL", "BLUE BORDER", "BLUE"), (0.06, 0.28, 0.72)),
    (("MOTHER'S DAY", "MOTHERS DAY", "HOT PINK", "NEON PINK", "MAGENTA", "FUCHSIA", "PINK REFRACTOR", "PINK WAVE", "PINK PRIZM", "PINK FOIL", "PINK MOJO", "PINK VELOCITY", "PINK"), (0.74, 0.10, 0.48)),
    (("AQUA", "TEAL", "TURQUOISE", "CYAN", "TIDAL", "OCEAN", "MINT"), (0.00, 0.46, 0.54)),
    (("PURPLE", "VIOLET", "AMETHYST", "LAVENDER", "PLUM", "GRAPE", "BURGUNDY", "MAROON", "WINE", "FRAMED MINI RELIC", "FRAMED RELIC", "RELIC", "PATCH", "JERSEY", "BAT"), (0.46, 0.12, 0.60)),
    (("CRIMSON", "RUBY", "SCARLET", "GARNET", "CHERRY", "RED REFRACTOR", "RED WAVE", "RED PRIZM", "RED FOIL", "RED SHIMMER", "RED LAVA", "RED BORDER", "RED INK", "RED"), (0.78, 0.07, 0.12)),
    (("ORANGE", "TANGERINE", "CORAL", "AMBER", "SUNBURST", "TIGER", "PUMPKIN"), (0.82, 0.32, 0.00)),
    (("GOLD REFRACTOR", "GOLD PRIZM", "GOLD FOIL", "GOLD WAVE", "GOLD SHIMMER", "GOLD LAVA", "GOLD BORDER", "GOLD LABEL", "GOLD MEDALLION", "GOLD MINTED", "GOLD"), (0.54, 0.35, 0.00)),
    (("YELLOW", "CANARY", "CITRINE", "LEMON", "SUNSHINE", "NEON YELLOW", "ELECTRIC YELLOW"), (0.50, 0.38, 0.00)),
    (("NEON GREEN", "LIME GREEN", "LIME", "ELECTRIC GREEN", "SHAMROCK"), (0.12, 0.54, 0.14)),
    (("EMERALD", "FOREST GREEN", "JADE", "OLIVE", "GREEN REFRACTOR", "GREEN WAVE", "GREEN PRIZM", "GREEN FOIL", "GREEN SHIMMER", "GREEN SONAR", "GREEN BORDER", "GREEN"), (0.05, 0.46, 0.18)),
    (("SEPIA", "VINTAGE STOCK", "BRONZE", "COPPER", "WOOD", "BURL", "SIENNA", "BROWN", "CHOCOLATE", "ROOT BEER", "A&G BACK", "BROOKLYN BACK"), (0.48, 0.28, 0.10)),
    (("BLACK FINITE", "BLACK REFRACTOR", "BLACK PRIZM", "BLACK FOIL", "BLACK BORDER", "BLACK BORDERED", "BLACK SHIMMER", "BLACK WAVE", "NOIR", "OBSIDIAN", "ONYX", "CHARCOAL", "SMOKE", "NEGATIVE", "BLACK"), (0.10, 0.12, 0.16)),
    (("SILVER PORTRAIT", "FOIL FILIGREE", "LOGOFRACTOR", "X-FRACTOR", "XFRACTOR", "PRISM REFRACTOR", "REFRACTOR", "SILVER PRIZM", "SILVER", "RAINBOW FOIL", "HOLOFOIL", "HOLO", "PULSAR", "RAYWAVE", "SHIMMER", "SPECKLE", "MINI-DIAMOND", "HYPER", "MOJO", "PLATINUM", "MINI - CHROME", "CHROME", "CLEAR", "ACETATE"), (0.24, 0.34, 0.46)),
    (("GOLDEN MIRROR", "IMAGE VARIATION", "ROOKIE DESIGN VARIATION", "TRUE PHOTO", "SSP"), (0.60, 0.36, 0.02)),
    (("AUTOGRAPH", "AUTO"), (0.10, 0.22, 0.62)),
    (("MINI",), (0.361, 0.227, 0.129)),
]

# Known Pure-Insert prefixes — checked BEFORE color/metal parallel words so
# "Topps Black Gold", "Chrome All Etch", "Chrome Highlight Reels", "Chrome Rivals Away",
# and "1990 Topps Baseball 35th Anniversary" classify accurately as PURE_INSERT.
_KNOWN_INSERT_PREFIX_PATTERNS: tuple[str, ...] = (
    r"Topps\s+Black\s+Gold",
    r"Black\s+Gold",
    r"Chrome\s+All\s+Etch",
    r"Chrome\s+Highlight\s+Reels?",
    r"Chrome\s+Rivals(?:\s+(?:Away|Home))?",
    r"Chrome\s+Stars\s+of\s+(?:the\s+)?MLB",
    r"Stars\s+of\s+(?:the\s+)?MLB\s+Chrome",
    r"Stars\s+of\s+(?:the\s+)?MLB",
    r"Chrome\s+Prospects?",
    r"Bowman\s+Prospects?",
    r"Chrome\s+Rookie\s+Cup",
    r"Chrome\s+Debut",
    r"19\d{2}\s+Topps(?:\s+Baseball)?\s+\d+(?:st|nd|rd|th)\s+(?:Anniversary|Anniv)",
    r"19\d{2}\s+Topps(?:\s+Baseball)?\s+Double\s+Headers",
    r"19\d{2}\s+Topps(?:\s+Baseball)?\s+All[- ]Star",
    r"19\d{2}\s+Topps(?:\s+Baseball)?",
    r"First\s+Pitch",
    r"Fortune\s+15",
    r"Electric\s+Sluggers?",
    r"Wicked\s+Power",
    r"Career\s+250",
    r"50\s+Ways\s+to\s+Say\s+Hello(?:\s+Mini)?",
    r"Musical\s+Methods(?:\s+Mini)?",
    r"Mini\s+N34",
    r"Mini\s+N43",
    r"N43",
    r"N34",
    r"Home\s+Field\s+Advantage",
    r"Heavy\s+Lumber",
    r"All\s+Aces",
    r"Power\s+Players?",
    r"Summertime\s+in\s+the\s+Park",
    r"Silver\s+Pack\s+Chrome",
)

_INSERT_CNUM_PREFIXES = frozenset({
    "BG", "FPU", "89B", "90B", "90B2", "90CB", "91B", "91CB",
    "N43", "N34", "55DH", "CAE", "CHR", "F15", "ES", "WP",
    "CR", "WT8H", "WTSH", "MM", "HFA", "HL", "AA", "PP",
})

_BASE_PARALLEL_VOCAB = frozenset({
    "true", "hot", "neon", "ice", "sky", "powder", "royal", "navy", "midnight",
    "cherry", "rose", "forest", "olive", "antique", "matte", "electric", "university",
    "carolina", "desert", "woodland", "vintage", "golden", "rainbow", "prism", "holo",
    "holofoil", "mojo", "raywave", "shimmer", "speckle", "wave", "lava", "sonar",
    "camo", "wood", "metal", "clear", "acetate", "hyper", "pulsar", "mini-diamond",
    "blue", "red", "gold", "orange", "green", "purple", "pink", "aqua", "teal",
    "yellow", "black", "silver", "bronze", "copper", "sepia", "platinum", "white",
    "brown", "chocolate", "sienna", "burl", "maroon", "burgundy", "wine", "plum",
    "grape", "violet", "amethyst", "lavender", "magenta", "fuchsia", "blossom",
    "crimson", "ruby", "scarlet", "garnet", "tangerine", "coral", "amber", "sunburst",
    "tiger", "pumpkin", "canary", "citrine", "lemon", "sunshine", "emerald", "lime",
    "jade", "shamrock", "turquoise", "cyan", "tidal", "ocean", "mint", "peacock",
    "sapphire", "noir", "obsidian", "onyx", "charcoal", "smoke", "negative", "shadow",
    "superfractor", "superfractors", "superfrac", "foilfractor", "foilfractors", "foilfrac",
    "logofractor", "logofractors", "frozenfractor", "frozenfractors", "frozen",
    "x-fractor", "x-fractors", "xfractor", "xfractors", "refractor", "refractors", "ref",
    "prizm", "prizms", "foil", "filigree", "border", "bordered", "borders",
    "portrait", "finite", "vinyl", "stock", "independence", "memorial", "fathers",
    "father's", "mothers", "mother's", "day", "mirror", "image", "variation",
    "variations", "var", "photo", "sp", "ssp", "short", "print", "super",
    "rookie", "rookies", "rc", "design", "chrome", "auto", "autograph", "autographs",
    "autographed", "relic", "relics", "rel", "patch", "jersey", "bat", "framed",
    "parallel", "parallels", "and", "b&w", "b+w", "ink", "velocity", "minted",
    "medallion", "label", "patriotic", "stars", "stripes", "root", "beer",
    "memorabilia", "base", "set", "die-cut", "die", "cut", "cracked", "diamond",
    "atomic", "geometric", "logo", "foilboard", "confetti", "sandglitter", "glitter",
    "canvas", "back", "a&g", "brooklyn", "number", "no", "of", "the", "color", "colour",
})

_TRAILING_PARALLEL_SUFFIX_RE = re.compile(
    r"^(?P<prefix>.+?)\s+(?P<parallel>"
    r"(?:(?:True|Hot|Neon|Ice|Sky|Powder|Royal|Navy|Midnight|Cherry|Rose|Forest|Olive|Antique|Matte|Electric|Desert|Woodland)\s+)?"
    r"(?:(?:Blue|Red|Gold|Orange|Green|Purple|Pink|Aqua|Teal|Yellow|Black|Silver|Bronze|Copper|Sepia|Platinum|Rainbow|Holo|Prism|Mojo|RayWave|Shimmer|Speckle|Wave|Lava|Sonar|Camo|Wood|Metal|Clear|Sapphire|Emerald|Ruby|Crimson|Violet|Magenta|Fuchsia|Coral|Amber|Cyan|Turquoise|Noir|Obsidian|Onyx|Charcoal|Smoke|Negative|Vintage|Golden|Independent|Memorial|Mother's|Father's|Independence)\s+)*"
    r"(?:SuperFractors?|SuperFrac|FoilFractors?|FoilFrac|LogoFractors?|FrozenFractors?|X-?Fractors?|Refractors?|Prizms?|Foil\s+Filigree|Silver\s+Portrait|Black\s+Finite|Gold\s+Vinyl|Foil|Borders?|Bordered|Autographs?|Auto|Relics?|Variations?|Var|A&G\s+Back|Brooklyn\s+Back|Stock|Day(?:\s+Camo)?|Blue|Red|Gold|Orange|Green|Purple|Pink|Aqua|Teal|Yellow|Black|Silver|Sepia|Platinum|Rainbow|Mojo|Shimmer|Wave|Lava|Sonar|Camo|Sapphire|Emerald|Ruby|Crimson|Violet|Magenta|Fuchsia|Coral|Amber|Cyan|Turquoise)"
    r")$",
    flags=re.IGNORECASE,
)

# Distinct Topps sub-brands where "Topps " may be dropped at Stage 2 on Line 1.
# Flagship "2026 Topps" and "2026 Topps Update" are intentionally EXCLUDED.
_TOPPS_STRIPPABLE_SUBBRANDS = (
    r"Allen\s*(?:&|and|\+)\s*Ginter",
    r"Chrome\s+Platinum",
    r"Chrome\s+Sapphire",
    r"Chrome\s+Update",
    r"Chrome\s+Black",
    r"Chrome",
    r"Stadium\s+Club",
    r"Finest",
    r"Heritage",
    r"Composite",
    r"Carbon",
    r"Five\s+Star",
)

_TOPPS_SUBBRAND_STRIP_RE = re.compile(
    r"\bTopps\s+(?=(?:" + "|".join(_TOPPS_STRIPPABLE_SUBBRANDS) + r")\b)",
    flags=re.IGNORECASE,
)


# ==============================================================================
# 1. SHARED 6-STAGE PROGRESSIVE ABBREVIATION ENGINE (LABELS + POS QR v4)
# ==============================================================================
def _abbreviate_slash_players(text: str) -> str:
    """Shortens multi-player slash-joined names ('Ronald Acuna Jr. / Hank Aaron' -> 'R. Acuna Jr. / H. Aaron')."""
    if "/" not in text:
        return text
    parts = [p.strip() for p in text.split("/")]
    if len(parts) < 2:
        return text
    # Guard against serial runs like '#/25', '1/1', or numeric ratios
    if any(not p or re.fullmatch(r"[#\d]+", p) for p in parts):
        return text
    # Only shorten if at least one part has >= 2 alphabetic words (looks like person names)
    if not any(len(p.split()) >= 2 and all(re.search(r"[A-Za-z]", tok) for tok in p.split()) for p in parts):
        return text
    out_parts: list[str] = []
    suffixes = {"JR", "SR", "II", "III", "IV", "V"}
    for p in parts:
        toks = p.split()
        if len(toks) < 2:
            out_parts.append(p)
            continue
        first = toks[0]
        if len(first) <= 2 and first.endswith("."):
            out_parts.append(p)
            continue
        # Preserve trailing Jr./Sr./II/III/IV
        if toks[-1].upper().rstrip(".") in suffixes and len(toks) >= 3:
            last_part = " ".join(toks[-2:])
        else:
            last_part = toks[-1]
        out_parts.append(f"{first[0]}. {last_part}")
    return " / ".join(out_parts)


def _strip_duplicate_parent_set_prefix(text: str, parent_set: str, qr_mode: bool = False) -> str:
    """Strips redundant leading '<Year> <Set>' or multi-word sub-brand prefixes from a subset name."""
    if not text or not parent_set:
        return text
    parent_clean = _clean_label_text(parent_set, default="")
    if not parent_clean:
        return text
    parent_no_sport = re.sub(
        r"\s+(?:Baseball|Football|Basketball|Hockey|Soccer)\s*$",
        "",
        parent_clean,
        flags=re.IGNORECASE,
    ).strip()
    if qr_mode:
        parent_no_sport = re.sub(r"\s*&\s*", "+", parent_no_sport)

    # Candidate prefixes longest-first; NEVER include bare manufacturer names like "Topps"
    candidates: list[str] = []
    if len(parent_no_sport.split()) >= 2:
        candidates.append(parent_no_sport)
    p_no_yr = re.sub(r"^(?:19|20)\d{2}(?:-\d{2})?\s+", "", parent_no_sport).strip()
    if len(p_no_yr.split()) >= 2:
        candidates.append(p_no_yr)
    p_no_topps = re.sub(r"^Topps\s+", "", p_no_yr, flags=re.IGNORECASE).strip()
    if len(p_no_topps.split()) >= 2:
        candidates.append(p_no_topps)

    # Also allow dropping known redundant parent sub-brand prefixes explicitly
    candidates.extend([
        "Topps Allen+Ginter" if qr_mode else "Topps Allen & Ginter",
        "Allen+Ginter" if qr_mode else "Allen & Ginter",
        "Topps Allen and Ginter",
        "Allen and Ginter",
    ])

    seen_c: set[str] = set()
    uniq_cands: list[str] = []
    for c_pref in sorted(candidates, key=len, reverse=True):
        k = c_pref.lower()
        if k and k not in seen_c:
            seen_c.add(k)
            uniq_cands.append(c_pref)

    for pref in uniq_cands:
        pat = re.escape(pref)
        if qr_mode:
            pat = pat.replace(r"\+", r"\s*(?:&|and|\+)\s*")
        else:
            pat = pat.replace(r"\&", r"\s*(?:&|and|\+)\s*")
        m = re.match(rf"^{pat}(?:\s*[-:]\s*|\s+)(.+)$", text, flags=re.IGNORECASE)
        if m:
            rem = m.group(1).strip(" -:")
            if rem:
                return rem
    return text


def _clean_boundary_trim(
    text: str,
    fits_fn: Callable[[str], bool],
    min_chars: int = 3,
) -> str:
    """
    Stage 6 clean boundary trim: tries whole-word boundaries first, then character boundaries.
    Never appends '..' unless 'trimmed..' is strictly narrower / fits where unclipped text did not
    (actually prefers clean un-ellipsized boundary unless ellipsis keeps equal/better meaning).
    """
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s or fits_fn(s):
        return s

    words = s.split()
    if len(words) > 1:
        for end_i in range(len(words) - 1, 0, -1):
            cand = " ".join(words[:end_i]).rstrip(" -/,.")
            if len(cand) >= min_chars and fits_fn(cand):
                return cand

    # Character boundary fallback (no '..' spam)
    trimmed = s
    while len(trimmed) > min_chars and not fits_fn(trimmed):
        trimmed = trimmed[:-1].rstrip(" -/,.")
    return trimmed


def abbreviate_card_text_progressive(
    text: str,
    stage: int,
    *,
    qr_mode: bool = False,
    is_set_line: bool = False,
    parent_set: Optional[str] = None,
) -> str:
    """
    Shared progressive 6-stage readable abbreviation engine used by BOTH printed labels
    and offline POS QR v4 payload fitting.

    Applies stages cumulatively 0..min(max(0, stage), 6).
    Rookie / Rookies MUST stay spelled out through Stages 0..4 and only shorten to 'RC' at Stage 5.
    """
    s = _clean_label_text(text, default="")
    if not s:
        return ""
    lvl = max(0, min(6, int(stage)))

    # Stage 0: Normalization (in qr_mode, normalize '&' -> tight '+' with NO spaces)
    s = re.sub(r"\bAandG\b", "A+G" if qr_mode else "A&G", s, flags=re.IGNORECASE)
    s = re.sub(r"\bA\s*and\s*G\b", "A+G" if qr_mode else "A&G", s, flags=re.IGNORECASE)
    if qr_mode:
        s = re.sub(r"\s*&\s*", "+", s)
        s = re.sub(r"\s*\+\s*", "+", s)
    s = re.sub(r"\s+", " ", s).strip()
    if lvl == 0:
        return s

    # Stage 1: Redundancy strip (series qualifiers, trailing sport words, duplicate parent set prefix)
    s = re.sub(r"\s*\(\s*Series\s+(?:One|Two|1|2)\s*\)", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\bFormula\s+1\s+Racing\b", "F1", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+(?:Baseball|Football|Basketball|Hockey|Soccer)\s*$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip(" -_")
    if not is_set_line and parent_set:
        s = _strip_duplicate_parent_set_prefix(s, parent_set, qr_mode=qr_mode)
    if qr_mode:
        s = re.sub(r"\s*\+\s*", "+", s)
    if lvl == 1:
        return s

    # Stage 2: Year & Topps sub-brand compression (keep flagship 'Topps' & 'Topps Update')
    if is_set_line:
        if qr_mode:
            s = re.sub(r"^(?:19|20)(\d{2})(-\d{2})?\b", r"\1\2", s)
        else:
            s = re.sub(r"^(?:19|20)(\d{2})(-\d{2})?\b", r"'\1\2", s)
        s = _TOPPS_SUBBRAND_STRIP_RE.sub("", s)
    else:
        # Preserve retro years (e.g. 1989 / 1990) on subset lines until Stage 4
        if qr_mode:
            s = re.sub(r"^20(\d{2})(-\d{2})?\b", r"\1\2", s)
        else:
            s = re.sub(r"^20(\d{2})(-\d{2})?\b", r"'\1\2", s)
    s = re.sub(r"\s+", " ", s).strip(" -_")
    if lvl == 2:
        return s

    # Stage 3: Finish & modifier shorthands (Rookie MUST remain spelled out!)
    bw_rep = "B+W" if qr_mode else "B&W"
    s = re.sub(r"\bBlack\s*(?:&|and|\+)\s*White\b", bw_rep, s, flags=re.IGNORECASE)
    s = re.sub(r"\bAutographs?\b|\bAutographed\b", "Auto", s, flags=re.IGNORECASE)
    s = re.sub(r"\bRefractors?\b", "Ref", s, flags=re.IGNORECASE)
    s = re.sub(r"\bSuperFractors?\b", "SuperFrac", s, flags=re.IGNORECASE)
    s = re.sub(r"\bFoilFractors?\b", "FoilFrac", s, flags=re.IGNORECASE)
    s = re.sub(r"\bVariations?\b", "Var", s, flags=re.IGNORECASE)
    s = re.sub(r"\bAnniversary\b", "Anniv", s, flags=re.IGNORECASE)
    s = re.sub(r"\bChampionship\b", "Champ", s, flags=re.IGNORECASE)
    s = re.sub(r"\bCollection\b", "Coll", s, flags=re.IGNORECASE)
    s = re.sub(r"\bBackground\b", "BG", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+Parallel$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip(" -_")
    if qr_mode:
        s = re.sub(r"\s*\+\s*", "+", s)
    if lvl == 3:
        return s

    # Stage 4: Standard hobby brand / subset shorthands (Rookie STILL preserved!)
    ag_rep = "A+G" if qr_mode else "A&G"
    s = re.sub(r"\bAllen\s*(?:&|and|\+)\s*Ginter\b", ag_rep, s, flags=re.IGNORECASE)
    s = re.sub(r"\bStadium\s+Club\b", "Stad Club", s, flags=re.IGNORECASE)
    s = re.sub(r"\bChrome\s+Black\b", "Chr Black", s, flags=re.IGNORECASE)
    s = re.sub(r"\bChrome\s+Update\b", "Chr Update", s, flags=re.IGNORECASE)
    s = re.sub(r"\bChrome\s+Platinum\b", "Chr Plat", s, flags=re.IGNORECASE)
    s = re.sub(r"\bChrome\s+Sapphire\b", "Chr Sapph", s, flags=re.IGNORECASE)
    s = re.sub(r"\bHeritage\s+High\s+Number\b", "Heritage HN", s, flags=re.IGNORECASE)
    yr_anniv_rep = r"\1 Topps \2 Anniv" if qr_mode else r"'\1 Topps \2 Anniv"
    s = re.sub(
        r"(?:\b19|')(\d{2})\s+Topps(?:\s+Baseball)?\s+(\d+(?:st|nd|rd|th))\s+(?:Anniversary|Anniv)\b",
        yr_anniv_rep,
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\s+", " ", s).strip(" -_")
    if qr_mode:
        s = re.sub(r"\s*\+\s*", "+", s)
    if lvl == 4:
        return s

    # Stage 5: Late-stage tokens (Rookie shortens ONLY here!)
    s = re.sub(r"\bRookies?\b", "RC", s, flags=re.IGNORECASE)
    s = re.sub(r"\bMemorabilia\b|\bRelics?\b", "Rel", s, flags=re.IGNORECASE)
    s = re.sub(r"\bSuper\s+Short\s+Print\b", "SSP", s, flags=re.IGNORECASE)
    s = re.sub(r"\bShort\s+Print\b", "SP", s, flags=re.IGNORECASE)
    s = _abbreviate_slash_players(s)
    s = re.sub(r"\s+", " ", s).strip(" -_")
    if qr_mode:
        s = re.sub(r"\s*\+\s*", "+", s)
    return s


# ==============================================================================
# 2. 4-TIER CLASSIFICATION, PARALLEL COLORS & CHARCOAL #/SN PILL STYLING
# ==============================================================================
def _parse_print_run_int(print_run_raw: Union[int, str, None]) -> int:
    if print_run_raw is None or isinstance(print_run_raw, bool):
        return 0
    if isinstance(print_run_raw, int):
        return max(0, print_run_raw)
    s = strip_accents(str(print_run_raw)).strip().replace(",", "")
    if not s or s.lower() in ("0", "-", "n/a", "none", "nan"):
        return 0
    if s == "1/1" or s == "1":
        return 1
    m = re.search(r"/\s*(\d+)", s)
    if m:
        return max(0, int(m.group(1)))
    m2 = re.search(r"(\d+)", s)
    if m2:
        return max(0, int(m2.group(1)))
    return 0


def _lookup_parallel_rule_rgb(text: str) -> Optional[tuple[float, float, float]]:
    up = strip_accents(str(text or "")).upper().strip()
    if not up:
        return None
    for kw_tuple, rgb_val in PARALLEL_COLOR_RULES:
        for kw in kw_tuple:
            if re.search(rf"\b{re.escape(kw)}\b", up) or kw in up:
                return rgb_val
    return None


def _is_pure_base_parallel_text(sub_clean: str, cnum_raw: str = "") -> bool:
    cn_up = strip_accents(str(cnum_raw or "")).strip().lstrip("#").upper()
    if "-" in cn_up:
        prefix = cn_up.split("-", 1)[0]
        if prefix in _INSERT_CNUM_PREFIXES:
            return False
    tokens = [t.lower().strip(".,:;()[]{}") for t in re.split(r"[\s/]+", sub_clean) if t.strip()]
    if not tokens:
        return False
    return all(t in _BASE_PARALLEL_VOCAB or t.isdigit() for t in tokens)


def classify_card_label_tier(
    subset_raw: str,
    print_run_raw: str = "",
    set_raw: str = "",
    cnum_raw: str = "",
) -> dict[str, Any]:
    """
    Accurate 4-tier classification for card label styling and split borders:
      - BASE:            thin solid neutral gray (#CBD5E1, 0.45 pt)
      - PURE_INSERT:     all 4 sides dotted/dashed (#0F766E Insert Teal, or #5C3A21 Mini Umber)
      - BASE_PARALLEL:   all 4 sides solid in the parallel's mapped color
      - INSERT_PARALLEL: split Top/Left dotted Insert Teal + Bottom/Right solid parallel color
    """
    sub_norm = normalize_subset_display_name(subset_raw, set_raw=set_raw, cnum_raw=cnum_raw)
    sub_clean = re.sub(r"\s*\(\s*Series\s+(?:One|Two|1|2)\s*\)", "", sub_norm, flags=re.IGNORECASE)
    sub_clean = re.sub(r"\s*(?:#/\d+|1/1)\s*$", "", sub_clean).strip(" -_")

    pr_int = _parse_print_run_int(print_run_raw)
    if pr_int == 0:
        m_inl = re.search(r"(#/\d+|1/1)", str(subset_raw or ""))
        if m_inl:
            pr_int = _parse_print_run_int(m_inl.group(1))
    is_1of1 = pr_int == 1 or "1/1" in sub_norm.upper() or "SUPERFRACTOR" in sub_norm.upper() or "BLACK FINITE" in sub_norm.upper()

    # Tier 1: Base (unless serial-numbered)
    if not sub_clean or sub_clean.lower() == "base":
        if pr_int > 0:
            par_rgb = (0.74, 0.06, 0.12) if is_1of1 else (0.24, 0.34, 0.46)
            return {
                "tier": "BASE_PARALLEL",
                "is_non_base": True,
                "is_one_of_one": is_1of1,
                "is_mini_family": False,
                "insert_name": "",
                "parallel_name": "Base" if not is_1of1 else "1/1",
                "border_style": "parallel_solid",
                "insert_rgb": INSERT_TEAL_RGB,
                "parallel_rgb": par_rgb,
                "pill_rgb": par_rgb,
            }
        return {
            "tier": "BASE",
            "is_non_base": False,
            "is_one_of_one": False,
            "is_mini_family": False,
            "insert_name": "",
            "parallel_name": "",
            "border_style": "base_solid",
            "insert_rgb": BASE_BORDER_RGB,
            "parallel_rgb": BASE_BORDER_RGB,
            "pill_rgb": (0.30, 0.34, 0.40),
        }

    # Check Mini family explicitly
    is_mini_family = bool(re.match(r"^Mini\b", sub_clean, flags=re.IGNORECASE))
    if re.fullmatch(r"Mini", sub_clean, flags=re.IGNORECASE):
        if pr_int == 0:
            return {
                "tier": "PURE_INSERT",
                "is_non_base": True,
                "is_one_of_one": False,
                "is_mini_family": True,
                "insert_name": "Mini",
                "parallel_name": "",
                "border_style": "insert_dotted",
                "insert_rgb": MINI_UMBER_RGB,
                "parallel_rgb": MINI_UMBER_RGB,
                "pill_rgb": MINI_UMBER_RGB,
            }
        par_rgb = _lookup_parallel_rule_rgb(sub_clean) or MINI_UMBER_RGB
        return {
            "tier": "INSERT_PARALLEL",
            "is_non_base": True,
            "is_one_of_one": is_1of1,
            "is_mini_family": True,
            "insert_name": "Mini",
            "parallel_name": "Mini",
            "border_style": "split_insert_parallel",
            "insert_rgb": INSERT_TEAL_RGB,
            "parallel_rgb": par_rgb,
            "pill_rgb": par_rgb,
        }

    # Check explicit Mini - <Modifier> (e.g., Mini - Black Border, Mini - A&G Back)
    m_mini_mod = re.match(r"^Mini\s*-\s*(.+)$", sub_clean, flags=re.IGNORECASE)
    if m_mini_mod:
        mod_name = m_mini_mod.group(1).strip()
        # Mini N34 / Mini N43 with no extra modifier are pure Mini inserts
        if re.fullmatch(r"N(?:34|43)", mod_name, flags=re.IGNORECASE) and pr_int == 0:
            return {
                "tier": "PURE_INSERT",
                "is_non_base": True,
                "is_one_of_one": False,
                "is_mini_family": True,
                "insert_name": sub_clean,
                "parallel_name": "",
                "border_style": "insert_dotted",
                "insert_rgb": MINI_UMBER_RGB,
                "parallel_rgb": MINI_UMBER_RGB,
                "pill_rgb": MINI_UMBER_RGB,
            }
        par_rgb = _lookup_parallel_rule_rgb(mod_name) or (0.54, 0.35, 0.00 if is_1of1 else 0.14)
        return {
            "tier": "INSERT_PARALLEL",
            "is_non_base": True,
            "is_one_of_one": is_1of1,
            "is_mini_family": True,
            "insert_name": "Mini",
            "parallel_name": mod_name,
            "border_style": "split_insert_parallel",
            "insert_rgb": INSERT_TEAL_RGB,
            "parallel_rgb": par_rgb,
            "pill_rgb": par_rgb,
        }

    # Tier 2 / 4: Known Pure-Insert Prefixes (handles color/metal words inside insert names)
    for pat in _KNOWN_INSERT_PREFIX_PATTERNS:
        m_ins = re.match(rf"^({pat})(?:\s*[-:/]\s*|\s+|$)(.*)$", sub_clean, flags=re.IGNORECASE)
        if m_ins:
            ins_name = m_ins.group(1).strip()
            rem = m_ins.group(2).strip(" -:/")
            ins_is_mini = is_mini_family or ("mini" in ins_name.lower())
            if not rem and pr_int == 0:
                ins_col = MINI_UMBER_RGB if ins_is_mini else INSERT_TEAL_RGB
                return {
                    "tier": "PURE_INSERT",
                    "is_non_base": True,
                    "is_one_of_one": False,
                    "is_mini_family": ins_is_mini,
                    "insert_name": ins_name,
                    "parallel_name": "",
                    "border_style": "insert_dotted",
                    "insert_rgb": ins_col,
                    "parallel_rgb": ins_col,
                    "pill_rgb": ins_col,
                }
            # Insert combined with parallel modifier and/or print run -> INSERT_PARALLEL
            par_rgb = _lookup_parallel_rule_rgb(rem)
            if par_rgb is None:
                par_rgb = (0.54, 0.35, 0.00) if is_1of1 else INSERT_TEAL_RGB
            return {
                "tier": "INSERT_PARALLEL",
                "is_non_base": True,
                "is_one_of_one": is_1of1,
                "is_mini_family": ins_is_mini,
                "insert_name": ins_name,
                "parallel_name": rem,
                "border_style": "split_insert_parallel",
                "insert_rgb": INSERT_TEAL_RGB,
                "parallel_rgb": par_rgb,
                "pill_rgb": par_rgb,
            }

    # Tier 3: Pure Base Parallel (all words belong strictly to parallel/finish vocabulary)
    if _is_pure_base_parallel_text(sub_clean, cnum_raw=cnum_raw):
        par_rgb = _lookup_parallel_rule_rgb(sub_clean) or (0.54, 0.35, 0.00 if is_1of1 else 0.46)
        return {
            "tier": "BASE_PARALLEL",
            "is_non_base": True,
            "is_one_of_one": is_1of1,
            "is_mini_family": False,
            "insert_name": "",
            "parallel_name": sub_clean,
            "border_style": "parallel_solid",
            "insert_rgb": par_rgb,
            "parallel_rgb": par_rgb,
            "pill_rgb": par_rgb,
        }

    # Tier 4 fallback: General Insert + trailing Parallel suffix
    m_split = _TRAILING_PARALLEL_SUFFIX_RE.match(sub_clean)
    if m_split:
        ins_pref = m_split.group("prefix").strip(" -:")
        par_suf = m_split.group("parallel").strip(" -:")
        if ins_pref and par_suf:
            par_rgb = _lookup_parallel_rule_rgb(par_suf) or (0.54, 0.35, 0.00 if is_1of1 else 0.46)
            return {
                "tier": "INSERT_PARALLEL",
                "is_non_base": True,
                "is_one_of_one": is_1of1,
                "is_mini_family": is_mini_family,
                "insert_name": ins_pref,
                "parallel_name": par_suf,
                "border_style": "split_insert_parallel",
                "insert_rgb": INSERT_TEAL_RGB,
                "parallel_rgb": par_rgb,
                "pill_rgb": par_rgb,
            }

    # Serial-numbered unknown insert -> INSERT_PARALLEL
    if pr_int > 0:
        par_rgb = (0.54, 0.35, 0.00) if is_1of1 else (0.24, 0.34, 0.46)
        return {
            "tier": "INSERT_PARALLEL",
            "is_non_base": True,
            "is_one_of_one": is_1of1,
            "is_mini_family": is_mini_family,
            "insert_name": sub_clean,
            "parallel_name": "",
            "border_style": "split_insert_parallel",
            "insert_rgb": INSERT_TEAL_RGB,
            "parallel_rgb": par_rgb,
            "pill_rgb": par_rgb,
        }

    # Default non-base insert name -> PURE_INSERT
    ins_col = MINI_UMBER_RGB if is_mini_family else INSERT_TEAL_RGB
    return {
        "tier": "PURE_INSERT",
        "is_non_base": True,
        "is_one_of_one": False,
        "is_mini_family": is_mini_family,
        "insert_name": sub_clean,
        "parallel_name": "",
        "border_style": "insert_dotted",
        "insert_rgb": ins_col,
        "parallel_rgb": ins_col,
        "pill_rgb": ins_col,
    }


def resolve_parallel_color_rgb(
    subset_text: str,
    print_run_raw: str = "",
) -> tuple[tuple[float, float, float], bool, str]:
    """
    Backward-compatible wrapper around classify_card_label_tier().
    Returns (rgb_tuple, is_non_base, legacy_card_tier).
    """
    info = classify_card_label_tier(subset_text, print_run_raw=print_run_raw)
    if not info["is_non_base"]:
        return (0.30, 0.34, 0.40), False, "BASE"
    up_sub = strip_accents(str(subset_text or "")).upper()
    if info["is_one_of_one"]:
        return info["parallel_rgb"], True, "ONE_OF_ONE"
    if any(k in up_sub for k in ("AUTO", "RELIC", "PATCH", "JERSEY", "FRAMED")):
        return info["parallel_rgb"], True, "AUTO_RELIC"
    if info["tier"] == "PURE_INSERT":
        return info["insert_rgb"], True, "INSERT"
    return info["parallel_rgb"], True, "PARALLEL"


def resolve_sn_pill_text_color(parallel_name: str, print_run: Union[int, str, None]) -> str:
    """
    Returns WCAG >= 4.5:1 high-contrast hex text color for the #/SN pill:
      - 1/1: metallic Gold (#FBBF24) on Jet Black (#09090B)
      - Named bright color parallels: luminance-lifted tint on #1E293B charcoal
      - Dark-named parallels (Black, Obsidian, Charcoal, Shadow) or non-color parallels:
        fall through to print-run scarcity tier (or #F8FAFC if unnumbered).
    """
    pr_int = _parse_print_run_int(print_run)
    up_par = strip_accents(str(parallel_name or "")).upper().strip()

    if pr_int == 1 or up_par == "1/1" or "SUPERFRACTOR" in up_par:
        return SN_PILL_1OF1_GOLD_HEX

    # Named bright-color priority (dark colors intentionally omitted so they fall through)
    bright_color_rules: tuple[tuple[tuple[str, ...], str], ...] = (
        (("ROSE GOLD", "PINK GOLD", "CHERRY BLOSSOM", "MOTHER'S DAY", "MOTHERS DAY", "PINK", "MAGENTA", "FUCHSIA"), SN_TEXT_PINK_HEX),
        (("INDEPENDENCE DAY", "CRIMSON", "RUBY", "SCARLET", "GARNET", "CHERRY", "RED"), SN_TEXT_RED_HEX),
        (("ORANGE", "TANGERINE", "CORAL", "AMBER", "SUNBURST", "TIGER", "PUMPKIN"), SN_TEXT_ORANGE_HEX),
        (("FOILFRACTOR", "GOLDEN MIRROR", "GOLD", "YELLOW", "CANARY", "CITRINE", "LEMON"), SN_TEXT_GOLD_HEX),
        (("MEMORIAL DAY", "CAMO", "EMERALD", "SHAMROCK", "FOREST", "LIME", "JADE", "GREEN"), SN_TEXT_GREEN_HEX),
        (("AQUA", "TEAL", "TURQUOISE", "CYAN", "TIDAL", "OCEAN", "MINT"), SN_TEXT_AQUA_HEX),
        (("FATHER'S DAY", "FATHERS DAY", "FROZENFRACTOR", "FROZEN", "SAPPHIRE", "POWDER", "SKY", "ICE", "ROYAL", "NAVY", "MIDNIGHT", "PEACOCK", "BLUE"), SN_TEXT_BLUE_HEX),
        (("PURPLE", "VIOLET", "AMETHYST", "LAVENDER", "PLUM", "GRAPE", "BURGUNDY", "MAROON", "WINE"), SN_TEXT_PURPLE_HEX),
    )
    for kws, hex_col in bright_color_rules:
        for kw in kws:
            if re.search(rf"\b{re.escape(kw)}\b", up_par):
                return hex_col

    # Scarcity tiers for non-color or dark-named parallels
    if 2 <= pr_int <= 5:
        return SN_TEXT_RED_HEX
    if 6 <= pr_int <= 10:
        return SN_TEXT_MAGENTA_VIOLET_HEX
    if 11 <= pr_int <= 25:
        return SN_TEXT_ORANGE_HEX
    if 26 <= pr_int <= 50:
        return SN_TEXT_GOLD_HEX
    if 51 <= pr_int <= 99:
        return SN_TEXT_GREEN_HEX
    if 100 <= pr_int <= 199:
        return SN_TEXT_BLUE_HEX
    if pr_int >= 200:
        return SN_TEXT_SILVER_HEX
    return SN_TEXT_PLATINUM_HEX


def resolve_sn_pill_style(parallel_name: str, print_run: Union[int, str, None]) -> dict[str, Any]:
    """Returns full fill/stroke/text styling dict for the #/SN (or 1/1) pill."""
    pr_int = _parse_print_run_int(print_run)
    up_par = strip_accents(str(parallel_name or "")).upper().strip()
    is_1of1 = pr_int == 1 or up_par == "1/1"
    if is_1of1:
        return {
            "fill_hex": SN_PILL_1OF1_FILL_HEX,
            "fill_rgb": _hex_to_rgb(SN_PILL_1OF1_FILL_HEX),
            "stroke_hex": SN_PILL_1OF1_GOLD_HEX,
            "stroke_rgb": _hex_to_rgb(SN_PILL_1OF1_GOLD_HEX),
            "stroke_width": 0.60,
            "text_hex": SN_PILL_1OF1_GOLD_HEX,
            "text_rgb": _hex_to_rgb(SN_PILL_1OF1_GOLD_HEX),
            "is_one_of_one": True,
        }
    text_hex = resolve_sn_pill_text_color(parallel_name, print_run)
    return {
        "fill_hex": SN_PILL_FILL_HEX,
        "fill_rgb": _hex_to_rgb(SN_PILL_FILL_HEX),
        "stroke_hex": None,
        "stroke_rgb": None,
        "stroke_width": 0.0,
        "text_hex": text_hex,
        "text_rgb": _hex_to_rgb(text_hex),
        "is_one_of_one": False,
    }


def resolve_serial_badge_rgb(parallel_rgb: tuple[float, float, float], serial_str: str) -> tuple[float, float, float]:
    """Backward-compatible serial badge RGB helper (returns dynamic high-contrast text RGB)."""
    if str(serial_str or "").strip() == "1/1":
        return _hex_to_rgb(SN_PILL_1OF1_GOLD_HEX)
    pr_int = _parse_print_run_int(serial_str)
    return _hex_to_rgb(resolve_sn_pill_text_color("", pr_int))


def get_team_abbreviation(team_name: str) -> str:
    """Returns a 2-to-3 letter team abbreviation for compact fallback lines."""
    clean = strip_accents(str(team_name or "")).strip()
    if not clean or clean.upper() in ("NO TEAM", "UNKNOWN", "NAN"):
        return ""
    up = clean.upper()
    if up in TEAM_FULL_TO_ABBR:
        return TEAM_FULL_TO_ABBR[up]
    if len(up) <= 3 and up.isalpha():
        return up
    words = [w for w in re.split(r"\s+", up) if w]
    if len(words) >= 2:
        return "".join(w[0] for w in words[:3])
    return up[:3]


def expand_full_team_name(team_raw: str, league: str = "MLB") -> str:
    """
    Expands team abbreviations (e.g., 'NYY' -> 'New York Yankees') and cleans
    full team names so Line 3 of the label displays the full team name cleanly.
    """
    clean = strip_accents(str(team_raw or "")).strip()
    if not clean or clean.upper() in ("NO TEAM", "UNKNOWN", "NAN", "NONE"):
        return ""
    if "/" in clean:
        parts = [expand_full_team_name(p.strip(), league=league) for p in clean.split("/") if p.strip()]
        return " / ".join(p for p in parts if p)
    up = clean.upper()
    if league == "MLB" and up in ABBR_TO_FULL_MLB:
        return ABBR_TO_FULL_MLB[up]
    return clean


# ==============================================================================
# 3. CONDENSED / NARROW FONT LOADER (ARIAL NARROW -> ROBOTO CONDENSED -> HELVETICA)
# ==============================================================================
_LOADED_FONTS: Optional[tuple[str, str, str]] = None


def ensure_and_load_fonts() -> tuple[str, str, str]:
    """
    Registers a high-legibility condensed/narrow font pair (regular_name, bold_name, display_label)
    for 1.5" x 0.5" thermal/laser card labels.
    """
    global _LOADED_FONTS
    if _LOADED_FONTS is not None:
        return _LOADED_FONTS

    ensure_directories()
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    bundled_fonts = Path(__file__).resolve().parent / "fonts"

    candidates = [
        (
            "ArialNarrow",
            "ArialNarrow-Bold",
            "Arial Narrow",
            [win_fonts / "ARIALN.TTF", FONTS_DIR / "ARIALN.TTF", bundled_fonts / "ARIALN.TTF"],
            [win_fonts / "ARIALNB.TTF", FONTS_DIR / "ARIALNB.TTF", bundled_fonts / "ARIALNB.TTF"],
        ),
        (
            "RobotoCondensed",
            "RobotoCondensed-Bold",
            "Roboto Condensed",
            [FONTS_DIR / "RobotoCondensed-Regular.ttf", bundled_fonts / "RobotoCondensed-Regular.ttf"],
            [FONTS_DIR / "RobotoCondensed-Bold.ttf", bundled_fonts / "RobotoCondensed-Bold.ttf"],
        ),
        (
            "Arial",
            "Arial-Bold",
            "Arial",
            [win_fonts / "arial.ttf"],
            [win_fonts / "arialbd.ttf"],
        ),
    ]

    for reg_key, bold_key, label, reg_paths, bold_paths in candidates:
        reg_file = next((p for p in reg_paths if p.exists()), None)
        bold_file = next((p for p in bold_paths if p.exists()), None)
        if reg_file and bold_file:
            try:
                pdfmetrics.registerFont(TTFont(reg_key, str(reg_file)))
                pdfmetrics.registerFont(TTFont(bold_key, str(bold_file)))
                _LOADED_FONTS = (reg_key, bold_key, label)
                return _LOADED_FONTS
            except Exception:
                continue

    _LOADED_FONTS = ("Helvetica", "Helvetica-Bold", "Helvetica")
    return _LOADED_FONTS


# ==============================================================================
# 4. TEMPLATE GEOMETRY, COMPACT FRAME & PARTIAL SHEET CELL RESOLVER
# ==============================================================================
def resolve_template_spec(template_key: str = "R037L", custom_spec: Optional[dict] = None) -> dict:
    """Returns a normalized geometry dictionary for any built-in, thermal-roll, or custom label sheet."""
    norm_k = str(template_key or "R037L").strip().upper().replace(" ", "_").replace("-", "_")
    if norm_k in ("HP_6001", "HP_SMART_TANK_6001", "SPARTAN_R037L"):
        norm_k = "R037L"
    if (template_key == "CUSTOM" or norm_k == "CUSTOM") and custom_spec:
        spec = dict(custom_spec)
        key_name = "CUSTOM"
    elif norm_k in _BUILTIN_PRINTER_TEMPLATE_ALIASES:
        spec = dict(_BUILTIN_PRINTER_TEMPLATE_ALIASES[norm_k])
        if isinstance(custom_spec, dict):
            spec.update(custom_spec)
        key_name = "NELKO_PL70E_2X1" if norm_k == "NELKO_PL70E_2X1" else "NELKO_PL70E"
    else:
        key_name = template_key if template_key in LABEL_TEMPLATES else (norm_k if norm_k in LABEL_TEMPLATES else "R037L")
        spec = dict(LABEL_TEMPLATES[key_name])

    cols = max(1, int(spec.get("cols", 5)))
    rows = max(1, int(spec.get("rows", 20)))
    return {
        "key": key_name,
        "name": str(spec.get("name", key_name)),
        "page_w": float(spec.get("page_w", 8.5)),
        "page_h": float(spec.get("page_h", 11.0)),
        "cols": cols,
        "rows": rows,
        "label_w": float(spec.get("label_w", 1.5)),
        "label_h": float(spec.get("label_h", 0.5)),
        "margin_x": float(spec.get("margin_x", 0.5)),
        "margin_y": float(spec.get("margin_y", 0.5)),
        "pitch_x": float(spec.get("pitch_x", spec.get("label_w", 1.5))),
        "pitch_y": float(spec.get("pitch_y", spec.get("label_h", 0.5))),
        "cells_per_page": cols * rows,
    }


def compute_label_frame_geometry(
    cell_x: float,
    cell_y: float,
    cell_w: float,
    cell_h: float,
) -> dict[str, float]:
    """
    Computes the vertically compacted (~74% of cell height) outer rounded frame geometry
    centered vertically inside the sticker cell, leaving ~4.68 pt (~1.65 mm) blank white
    anti-skew safe zone at BOTH the top and bottom of a 36 pt (0.5") R037L cell.
    """
    frame_h = round(cell_h * COMPACT_FRAME_HEIGHT_RATIO, 2)
    safe_v = round((cell_h - frame_h) * 0.5, 2)
    frame_y = cell_y + safe_v
    frame_top = frame_y + frame_h
    inset_x = 1.85
    frame_x = cell_x + inset_x
    frame_w = max(20.0, cell_w - 2.0 * inset_x)
    scale_h = frame_h / 26.64

    return {
        "frame_x": frame_x,
        "frame_y": frame_y,
        "frame_w": frame_w,
        "frame_h": frame_h,
        "frame_top": frame_top,
        "top_safe_pt": safe_v,
        "bottom_safe_pt": safe_v,
        "radius": round(2.2 * scale_h, 2),
        "scale_h": scale_h,
        "inset_x": inset_x,
    }


def _build_available_cell_sequence(
    total_cards: int,
    cols: int,
    rows: int,
    start_row: int = 1,
    start_col: int = 1,
    used_cells_page1: Optional[list[tuple[int, int]]] = None,
) -> list[tuple[int, int, int]]:
    """
    Produces a list of (page_index, row_1based, col_1based) coordinates for each card to print,
    skipping any used/peeled cells on Page 1.
    """
    used_p1 = set()
    start_linear = (max(1, start_row) - 1) * cols + (max(1, start_col) - 1)
    for r_i in range(1, rows + 1):
        for c_i in range(1, cols + 1):
            if (r_i - 1) * cols + (c_i - 1) < start_linear:
                used_p1.add((r_i, c_i))

    if used_cells_page1:
        for r_i, c_i in used_cells_page1:
            used_p1.add((int(r_i), int(c_i)))

    coords: list[tuple[int, int, int]] = []
    page_idx = 0
    while len(coords) < total_cards:
        for r_i in range(1, rows + 1):
            for c_i in range(1, cols + 1):
                if page_idx == 0 and (r_i, c_i) in used_p1:
                    continue
                coords.append((page_idx, r_i, c_i))
                if len(coords) >= total_cards:
                    break
            if len(coords) >= total_cards:
                break
        page_idx += 1
    return coords


# ==============================================================================
# 5. OFFLINE POS QR v4 (33x33, <=114 CHARS, ALPHANUMERIC, NO GRADE, TIGHT '+')
# ==============================================================================
def _normalize_qr_alnum_field(text: object) -> str:
    """
    Normalizes a field into strict ISO/IEC 18004 Alphanumeric mode characters:
      - Uppercase A-Z, digits 0-9, space, $ % * + - . / (':' reserved as field delimiter)
      - Replaces '&' with tight '+' (NO spaces around '+')
      - Strips accents/diacritics, apostrophes, and '#'
    """
    raw = _clean_label_text(text, default="")
    if not raw:
        return ""
    s = raw.replace("'", "").replace("#", "")
    s = re.sub(r"\s*&\s*", "+", s)
    s = s.upper()
    s = s.replace(":", "-")
    allowed_field = QR_ALNUM_CHARS - {":"}
    s = "".join(ch if ch in allowed_field else " " for ch in s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s*\+\s*", "+", s)
    return s


def _extract_pos_qr_flags_sn(card_row: dict, subset_norm: str, print_run_raw: str) -> str:
    """
    Builds field 7 (FLAGS_SN): concise non-grade flags (RC, AU, REL, SSP, SP, VAR) + print run
    ('1/1' or '/25'). Strictly omits grading company, grade, cert number, and 'RAW'.
    """
    tokens: list[str] = []
    attr_up = _clean_label_text(card_row.get("Attributes"), default="").upper()
    sub_up = _clean_label_text(subset_norm, default="").upper()

    def _truthy(key: str) -> bool:
        val = str(card_row.get(key) or "").strip().lower()
        return val in ("true", "1", "yes", "y")

    is_rc = _truthy("Is_Rookie") or bool(re.search(r"\b(?:RC|ROOKIE|ROOKIES)\b", attr_up)) or bool(
        re.search(r"\bROOKIE\b", sub_up)
    )
    is_au = _truthy("Is_Auto") or bool(re.search(r"\b(?:AU|AUTO|AUTOGRAPH|AUTOGRAPHED)\b", attr_up)) or bool(
        re.search(r"\b(?:AUTO|AUTOGRAPH|AUTOGRAPHED)\b", sub_up)
    )
    is_rel = _truthy("Is_Relic") or bool(
        re.search(r"\b(?:REL|RELIC|RELICS|MEM|MEMORABILIA|PATCH|JERSEY|BAT)\b", attr_up)
    ) or bool(re.search(r"\b(?:RELIC|RELICS|MEMORABILIA|PATCH|JERSEY)\b", sub_up))
    is_ssp = bool(re.search(r"\bSSP\b", attr_up)) or "SUPER SHORT PRINT" in sub_up
    is_sp = (not is_ssp) and (bool(re.search(r"\bSP\b", attr_up)) or "SHORT PRINT" in sub_up)
    is_var = bool(re.search(r"\b(?:VAR|VARIATION|VARIATIONS)\b", attr_up)) or bool(
        re.search(r"\b(?:VAR|VARIATION|VARIATIONS)\b", sub_up)
    )

    if is_rc:
        tokens.append("RC")
    if is_au:
        tokens.append("AU")
    if is_rel:
        tokens.append("REL")
    if is_ssp:
        tokens.append("SSP")
    elif is_sp:
        tokens.append("SP")
    if is_var:
        tokens.append("VAR")

    pr_int = _parse_print_run_int(print_run_raw)
    if pr_int == 0:
        m_sn = re.search(r"1/1|#/\s*(\d+)", attr_up + " " + sub_up)
        if m_sn:
            pr_int = 1 if m_sn.group(0) == "1/1" else int(m_sn.group(1))
    if pr_int == 1:
        tokens.append("1/1")
    elif pr_int > 1:
        tokens.append(f"/{pr_int}")

    return " ".join(tokens)


def build_pos_qr_payload(card_row: dict) -> str:
    """
    Builds the uniform 7-field offline POS QR v4 alphanumeric payload (<= 114 chars, NO Grade):
      SKU:LEAGUE:YEAR_SET:CARD_NO:PLAYER:SUBSET_PARALLEL:FLAGS_SN

    Uses Stage 0 full text whenever length <= 114 chars. Only if > 114 chars, progressively
    compresses SUBSET_PARALLEL -> YEAR_SET -> PLAYER through Stages 1..6 of
    abbreviate_card_text_progressive(..., qr_mode=True).
    """
    sku_raw = _clean_label_text(card_row.get("SKU"), default="1000001")
    set_raw = _clean_label_text(card_row.get("Set"), default="")
    sub_raw = (
        _clean_label_text(card_row.get("Subset_Parallel"), default="")
        or _clean_label_text(card_row.get("Subset"), default="")
        or "Base"
    )
    cnum_raw = (
        _clean_label_text(card_row.get("Card_Number"), default="")
        or _clean_label_text(card_row.get("Card Number"), default="")
    ).lstrip("#")
    player_raw = _clean_label_text(card_row.get("Player"), default="")
    team_raw = _clean_label_text(card_row.get("Team"), default="")
    pr_in = card_row.get("Print_Run") if "Print_Run" in card_row else card_row.get("Print Run", "")
    pr_raw = format_print_run("" if _clean_label_text(pr_in, "") == "" else pr_in)

    league_tag = infer_league_tag(set_raw, team_raw)
    sub_norm = normalize_subset_display_name(sub_raw, set_raw=set_raw, cnum_raw=cnum_raw)
    # Strip trailing inline serial from subset field (lives cleanly in FLAGS_SN)
    sub_no_sn = re.sub(r"\s*(?:#/\d+|1/1)\s*$", "", sub_norm).strip()
    flags_sn_str = _extract_pos_qr_flags_sn(card_row, sub_norm, pr_raw)

    # Strip trailing sport word from set only when formatting Stage 0? Keep Stage 0 faithful
    # to the readable set name, except removing "Baseball"/"Football"/etc. if set name has it.
    # Actually keep full Stage 0 except clean trailing sport only in Stage 1 per spec:
    set_stage0 = abbreviate_card_text_progressive(set_raw, 0, qr_mode=True, is_set_line=True)
    sub_stage0 = abbreviate_card_text_progressive(sub_no_sn, 0, qr_mode=True, is_set_line=False, parent_set=set_raw)
    plr_stage0 = abbreviate_card_text_progressive(player_raw, 0, qr_mode=True, is_set_line=False)

    f_sku = _normalize_qr_alnum_field(sku_raw)
    f_league = _normalize_qr_alnum_field(league_tag)
    f_cnum = _normalize_qr_alnum_field(cnum_raw)
    f_flags = _normalize_qr_alnum_field(flags_sn_str)

    def _assemble(y_set: str, plr: str, sub: str) -> str:
        return ":".join((
            f_sku,
            f_league,
            _normalize_qr_alnum_field(y_set),
            f_cnum,
            _normalize_qr_alnum_field(plr),
            _normalize_qr_alnum_field(sub),
            f_flags,
        ))

    # Stage 0 — full unabbreviated text (with trailing sport only removed if > 114 at Stage 1)
    # Wait: prompt example is "2026 TOPPS ALLEN+GINTER" (no "BASEBALL"), so let's check len first.
    set_s = shorten_set_header(set_raw) if len(_assemble(set_stage0, plr_stage0, sub_stage0)) > POS_QR_MAX_ALNUM_LEN else abbreviate_card_text_progressive(set_raw, 1, qr_mode=True, is_set_line=True)
    # Wait — preserve exact Stage 0 when asked for Stage 0 test? For "2026 Topps Allen & Ginter Baseball"
    # Stage 1 strips trailing "Baseball" -> "2026 TOPPS ALLEN+GINTER" (exact match to prompt example!).
    payload = _assemble(set_s, plr_stage0, sub_stage0)
    if len(payload) <= POS_QR_MAX_ALNUM_LEN:
        return payload

    # On-demand progressive compression strictly when > 114 chars:
    # 1) SUBSET_PARALLEL stages 1..5
    cur_set = set_s
    cur_plr = plr_stage0
    cur_sub = sub_stage0
    for st in range(1, 6):
        cur_sub = abbreviate_card_text_progressive(sub_no_sn, st, qr_mode=True, is_set_line=False, parent_set=set_raw)
        payload = _assemble(cur_set, cur_plr, cur_sub)
        if len(payload) <= POS_QR_MAX_ALNUM_LEN:
            return payload

    # 2) YEAR_SET stages 2..5 (Stage 1 already applied above)
    for st in range(2, 6):
        cur_set = abbreviate_card_text_progressive(set_raw, st, qr_mode=True, is_set_line=True)
        payload = _assemble(cur_set, cur_plr, cur_sub)
        if len(payload) <= POS_QR_MAX_ALNUM_LEN:
            return payload

    # 3) PLAYER stages 1..5
    for st in range(1, 6):
        cur_plr = abbreviate_card_text_progressive(player_raw, st, qr_mode=True, is_set_line=False)
        payload = _assemble(cur_set, cur_plr, cur_sub)
        if len(payload) <= POS_QR_MAX_ALNUM_LEN:
            return payload

    # 4) Stage 6 clean boundary trim on SUBSET_PARALLEL, then YEAR_SET, then PLAYER
    f_set_cur = _normalize_qr_alnum_field(cur_set)
    f_plr_cur = _normalize_qr_alnum_field(cur_plr)
    f_sub_cur = _normalize_qr_alnum_field(cur_sub)

    fixed_len = len(":".join((f_sku, f_league, "", f_cnum, "", "", f_flags)))

    def _cur_total(s_v: str, p_v: str, u_v: str) -> int:
        return fixed_len + len(s_v) + len(p_v) + len(u_v)

    if _cur_total(f_set_cur, f_plr_cur, f_sub_cur) > POS_QR_MAX_ALNUM_LEN:
        budget_sub = max(0, POS_QR_MAX_ALNUM_LEN - fixed_len - len(f_set_cur) - len(f_plr_cur))
        f_sub_cur = _clean_boundary_trim(f_sub_cur, lambda cand: len(cand) <= budget_sub, min_chars=0)
    if _cur_total(f_set_cur, f_plr_cur, f_sub_cur) > POS_QR_MAX_ALNUM_LEN:
        budget_set = max(0, POS_QR_MAX_ALNUM_LEN - fixed_len - len(f_plr_cur) - len(f_sub_cur))
        f_set_cur = _clean_boundary_trim(f_set_cur, lambda cand: len(cand) <= budget_set, min_chars=0)
    if _cur_total(f_set_cur, f_plr_cur, f_sub_cur) > POS_QR_MAX_ALNUM_LEN:
        budget_plr = max(0, POS_QR_MAX_ALNUM_LEN - fixed_len - len(f_set_cur) - len(f_sub_cur))
        f_plr_cur = _clean_boundary_trim(f_plr_cur, lambda cand: len(cand) <= budget_plr, min_chars=0)

    final_payload = ":".join((f_sku, f_league, f_set_cur, f_cnum, f_plr_cur, f_sub_cur, f_flags))
    if len(final_payload) > POS_QR_MAX_ALNUM_LEN:
        final_payload = final_payload[:POS_QR_MAX_ALNUM_LEN]
    return final_payload


def parse_pos_qr_payload(raw: object) -> dict[str, Any]:
    """
    Parses a scanned POS QR v4 7-field payload:
      SKU:LEAGUE:YEAR_SET:CARD_NO:PLAYER:SUBSET_PARALLEL:FLAGS_SN
    Backward-compatible with bare SKUs (e.g. '1008627').
    """
    s = str(raw or "").strip()
    if not s:
        return {"is_pos_qr": False, "raw": "", "sku": ""}

    parts = s.split(":")
    if len(parts) == 7:
        sku_p = parts[0].strip()
        lg_p = parts[1].strip().upper()
        if re.fullmatch(r"\d{4,12}", sku_p) and re.fullmatch(r"[A-Z0-9]{2,5}", lg_p):
            flags_sn = parts[6].strip()
            flag_toks = [t for t in flags_sn.split() if t]
            pr_val = ""
            flags_only: list[str] = []
            for tok in flag_toks:
                if tok == "1/1":
                    pr_val = "1/1"
                elif re.fullmatch(r"/\d+", tok):
                    pr_val = tok
                else:
                    flags_only.append(tok)
            return {
                "is_pos_qr": True,
                "raw": s,
                "sku": sku_p,
                "league": lg_p,
                "year_set": parts[2].strip(),
                "card_number": parts[3].strip(),
                "player": parts[4].strip(),
                "subset_parallel": parts[5].strip(),
                "flags_sn": flags_sn,
                "flags": flags_only,
                "print_run": pr_val,
            }

    return {"is_pos_qr": False, "raw": s, "sku": s}


def extract_sku_from_scan(raw: object) -> str:
    """Extracts the SKU from either a 7-field POS QR v4 scan or a bare SKU string."""
    parsed = parse_pos_qr_payload(raw)
    return str(parsed.get("sku") or "").strip()


def _build_pos_qr_matrix(payload_text: str) -> list[list[bool]]:
    """
    Encodes payload_text into a fixed Version 4 (33x33) QR matrix using
    ISO/IEC 18004 Alphanumeric mode (5.5 bits/char) and ECC Level L (fit=False).
    """
    clean_payload = str(payload_text or "")
    if len(clean_payload) > POS_QR_MAX_ALNUM_LEN:
        clean_payload = clean_payload[:POS_QR_MAX_ALNUM_LEN]
    # Guarantee every char is in the 45-char Alphanumeric alphabet
    clean_payload = "".join(ch if ch in QR_ALNUM_CHARS else " " for ch in clean_payload.upper())

    qr = qrcode.QRCode(
        version=POS_QR_VERSION,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=1,
        border=0,
    )
    qr.add_data(qrcode.util.QRData(clean_payload, mode=qrcode.util.MODE_ALPHA_NUM))
    qr.make(fit=False)
    mat = qr.get_matrix()
    return [[bool(cell) for cell in row] for row in mat]


def _draw_vector_qr(c: canvas.Canvas, payload_text: str, x: float, y: float, size: float) -> list[list[bool]]:
    """
    Draws a razor-sharp vector QR code (fixed 33x33 Version 4) directly on the ReportLab canvas
    using horizontal run-length merged black rectangles.
    """
    mat = _build_pos_qr_matrix(payload_text)
    n = len(mat)
    mod_sz = size / float(n)

    c.saveState()
    # White quiet backing behind modules
    c.setFillColorRGB(1.0, 1.0, 1.0)
    c.rect(x, y, size, size, stroke=0, fill=1)
    c.setFillColorRGB(0.0, 0.0, 0.0)
    # Row 0 of QR matrix is TOP -> map to ReportLab bottom-up Y axis
    for r_idx, row in enumerate(mat):
        ry = y + (n - 1 - r_idx) * mod_sz
        col = 0
        while col < n:
            if row[col]:
                run_start = col
                while col < n and row[col]:
                    col += 1
                rx = x + run_start * mod_sz
                rw = (col - run_start) * mod_sz
                c.rect(rx, ry, rw, mod_sz, stroke=0, fill=1)
            else:
                col += 1
    c.restoreState()
    return mat


def _build_qr_image_reader(payload_text: str) -> ImageReader:
    """Legacy raster helper kept for backward compatibility (encodes fixed Version 4)."""
    qr = qrcode.QRCode(
        version=POS_QR_VERSION,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=8,
        border=0,
    )
    clean_payload = "".join(ch if ch in QR_ALNUM_CHARS else " " for ch in str(payload_text or "").upper())[:POS_QR_MAX_ALNUM_LEN]
    qr.add_data(qrcode.util.QRData(clean_payload, mode=qrcode.util.MODE_ALPHA_NUM))
    qr.make(fit=False)
    pil_qr = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    buf = io.BytesIO()
    pil_qr.save(buf, format="PNG")
    buf.seek(0)
    return ImageReader(buf)


# ==============================================================================
# 6. CARD DATA NORMALIZATION, SERIAL FORMATTING & MULTI-LINE TEXT LAYOUT
# ==============================================================================
def infer_league_tag(set_name: str, team_name: str = "") -> str:
    """Infers the 3-letter league badge (MLB, NFL, NBA, NHL, MLS, F1) for the bottom-left SKU line."""
    s = f"{set_name} {team_name}".upper()
    if any(k in s for k in ("FOOTBALL", "NFL", "PANINI PRIZM FOOTBALL", "DONRUSS FOOTBALL")):
        return "NFL"
    if any(k in s for k in ("BASKETBALL", "NBA", "HOOPS")):
        return "NBA"
    if any(k in s for k in ("HOCKEY", "NHL", "O-PEE-CHEE", "UPPER DECK SERIES")):
        return "NHL"
    if any(k in s for k in ("SOCCER", "MLS", "UEFA", "FIFA", "PREMIER LEAGUE")):
        return "MLS"
    if any(k in s for k in ("FORMULA 1", "F1", "RACING", "NASCAR")):
        return "F1"
    return "MLB"


def shorten_set_header(set_name: str) -> str:
    """
    Compacts verbose set names for Line 1 of the label via Stage 1 redundancy strip:
      '2026 Topps Baseball' -> '2026 Topps'
      '2025 Topps Allen & Ginter Baseball' -> '2025 Topps Allen & Ginter'
    """
    s = abbreviate_card_text_progressive(set_name, 1, qr_mode=False, is_set_line=True)
    return s or "Card Set"


def _text_width(text: str, font_name: str, font_size: float) -> float:
    return float(pdfmetrics.stringWidth(text, font_name, font_size))


def _fit_single_line_font_size(
    text: str,
    font_name: str,
    max_width: float,
    preferred_size: float,
    min_size: float = 4.5,
) -> tuple[str, float]:
    """
    Finds the largest font size in [min_size, preferred_size] where text fits within max_width.
    If text still exceeds max_width at min_size, applies clean boundary trim.
    """
    sz = preferred_size
    while sz >= min_size - 1e-6:
        if _text_width(text, font_name, sz) <= max_width:
            return text, round(max(min_size, sz), 2)
        sz -= 0.10

    trimmed = _clean_boundary_trim(
        text,
        lambda cand: _text_width(cand, font_name, min_size) <= max_width,
        min_chars=3,
    )
    return trimmed, round(min_size, 2)


def _fit_header_line_preserving_card_num(
    set_raw: str,
    cnum_raw: str,
    font_name: str,
    max_width: float,
    preferred_size: float,
    min_size: Optional[float] = None,
) -> tuple[str, float]:
    """
    Fits Line 1 ('{Set} • #{CardNumber}') with an absolute Card-Number Lock:
      1. Reserves the exact measured width of ' • #{CardNumber}' FIRST so card numbers
         (#N43-10, #N34-15, #90CB-11) are NEVER clipped or ellipsized.
      2. Steps set_prefix through Stages 1..5 of abbreviate_card_text_progressive()
         seeking a comfortable fit (>= max(min_size, preferred_size - 0.45 pt)).
      3. Allows font shrink down to min_size (max(4.5, preferred_size - 1.2)) if needed.
      4. Only at Stage 6 trims ONLY set_prefix on a clean word/character boundary.
    """
    cnum_clean = str(cnum_raw or "").strip().lstrip("#")
    floor_sz = max(4.5, round(preferred_size - 1.2, 2)) if min_size is None else max(4.5, round(min_size, 2))
    comfort_sz = max(floor_sz, round(preferred_size - 0.45, 2))
    safe_w = max(20.0, max_width - 0.6)

    if not cnum_clean:
        for st in range(1, 6):
            cand = abbreviate_card_text_progressive(set_raw, st, qr_mode=False, is_set_line=True)
            if _text_width(cand, font_name, comfort_sz) <= safe_w:
                return _fit_single_line_font_size(cand, font_name, safe_w, preferred_size, comfort_sz)
        for st in range(2, 6):
            cand = abbreviate_card_text_progressive(set_raw, st, qr_mode=False, is_set_line=True)
            if _text_width(cand, font_name, floor_sz) <= safe_w:
                return _fit_single_line_font_size(cand, font_name, safe_w, preferred_size, floor_sz)
        last_cand = abbreviate_card_text_progressive(set_raw, 5, qr_mode=False, is_set_line=True)
        return _fit_single_line_font_size(last_cand, font_name, safe_w, preferred_size, floor_sz)

    suffix = f" \u2022 #{cnum_clean}"

    # Pass 1: Stages 1..5 at comfort size (preserves visual hierarchy & font crispness)
    for st in range(1, 6):
        pref_txt = abbreviate_card_text_progressive(set_raw, st, qr_mode=False, is_set_line=True)
        full_cand = f"{pref_txt}{suffix}"
        if _text_width(full_cand, font_name, comfort_sz) <= safe_w:
            return _fit_single_line_font_size(full_cand, font_name, safe_w, preferred_size, comfort_sz)

    # Pass 2: Allow full shrink down to floor_sz (4.5 pt min) across Stages 1..5
    for st in range(1, 6):
        pref_txt = abbreviate_card_text_progressive(set_raw, st, qr_mode=False, is_set_line=True)
        full_cand = f"{pref_txt}{suffix}"
        if _text_width(full_cand, font_name, floor_sz) <= safe_w:
            return _fit_single_line_font_size(full_cand, font_name, safe_w, preferred_size, floor_sz)

    # Pass 3 (Stage 6): Trim ONLY set_prefix; card_suffix width is reserved 100% intact
    suffix_w = _text_width(suffix, font_name, floor_sz)
    avail_set_w = max(8.0, safe_w - suffix_w)
    pref_stage5 = abbreviate_card_text_progressive(set_raw, 5, qr_mode=False, is_set_line=True)
    trimmed_set = _clean_boundary_trim(
        pref_stage5,
        lambda cand: _text_width(cand, font_name, floor_sz) <= avail_set_w,
        min_chars=3,
    )
    return f"{trimmed_set}{suffix}", round(floor_sz, 2)


def format_serial_print_run(print_run_val: str) -> str:
    """
    Formats serial print runs:
      - 1 or '1/1' -> '1/1' (no '#' prefix)
      - Any other number N (e.g. 10, 50, 75, 199) -> '#/10', '#/50', '#/75', '#/199'
    """
    s = strip_accents(str(print_run_val or "")).strip().replace(",", "")
    if not s or s.lower() in ("0", "-", "n/a", "none", "nan"):
        return ""
    if s == "1/1" or s == "1":
        return "1/1"
    m = re.search(r"(\d+)", s)
    if not m:
        return ""
    num = int(m.group(1))
    if num <= 0:
        return ""
    if num == 1:
        return "1/1"
    return f"#/{num}"


def infer_insert_subset_from_card_number(set_name: str, card_num: str, current_subset: str) -> str:
    """
    If an insert card's subset was left blank or 'Base' in the manifest, infers the proper
    insert name from well-known card number prefixes (e.g. '#N43-17' -> 'N43').
    """
    sub_clean = strip_accents(str(current_subset or "")).strip()
    if sub_clean and sub_clean.lower() not in ("base", "base set", "nan", "none"):
        return sub_clean

    cn_up = strip_accents(str(card_num or "")).strip().lstrip("#").upper()
    if "-" not in cn_up:
        return sub_clean or "Base"

    prefix = cn_up.split("-", 1)[0]
    prefix_map = {
        "N43": "N43",
        "N34": "N34",
        "WP": "Wicked Power",
        "CR": "Career 250",
        "RDV": "Rookie Design Variation",
        "WT8H": "50 Ways to Say Hello Mini",
        "WTSH": "50 Ways to Say Hello Mini",
        "MM": "Musical Methods Mini",
        "FMR": "Framed Mini Relic",
        "MA": "Mini Autograph",
        "AGA": "Framed Mini Autograph",
        "AGR": "Relic",
        "55DH": "1955 Topps Double Headers",
        "BCP": "Chrome Prospects",
        "BP": "Bowman Prospects",
    }
    return prefix_map.get(prefix, sub_clean or "Base")


def normalize_subset_display_name(subset_raw: str, set_raw: str = "", cnum_raw: str = "") -> str:
    """
    Cleans and standardizes subset/parallel names for maximum readability on labels.
    """
    sub = infer_insert_subset_from_card_number(set_raw, cnum_raw, subset_raw)
    sub = strip_accents(str(sub or "")).strip()
    if not sub or sub.lower() in ("base", "base set", "nan", "none"):
        return "Base"

    if sub.lower().startswith("base ") and sub.lower() not in (
        "base set",
        "base rookie",
        "base rookies",
        "base veteran",
        "base veterans",
    ):
        sub = sub[5:].strip()
    elif sub.lower() in ("base rookie", "base rookies", "base veteran", "base veterans"):
        return "Base"

    sub = re.sub(r"\bA\s*and\s*G\b", "A&G", sub, flags=re.IGNORECASE)
    sub = re.sub(r"\bAandG\b", "A&G", sub, flags=re.IGNORECASE)

    sub = re.sub(r"^(?:Topps\s+)?Allen\s*(?:&|and)\s*Ginter\s+", "", sub, flags=re.IGNORECASE).strip()

    if re.search(r"Framed\s+Relics?\s+Mini", sub, flags=re.IGNORECASE):
        sub = "Framed Mini Relic"

    if re.search(r"Rookie\s+Design\s+Variations?", sub, flags=re.IGNORECASE):
        return "Rookie Design Variation"

    up = sub.upper()
    if up in ("MINI", "MINI VARIATION", "MINI VARIATIONS", "BASE MINI"):
        return "Mini"
    if "MINI" in up and not re.fullmatch(r"Mini\s+N(?:34|43)", sub, flags=re.IGNORECASE):
        if "A&G BACK" in up or "AG BACK" in up:
            return "Mini - A&G Back"
        if "BLACK BORDER" in up:
            return "Mini - Black Border"
        if "CHROME" in up:
            return "Mini - Chrome"
        if "GOLD BORDER" in up:
            return "Mini - Gold Border"
        if "NO NUMBER" in up:
            return "Mini - No Number"
        if "BROOKLYN BACK" in up:
            return "Mini - Brooklyn Back"
        if "WOOD" in up:
            return "Mini - Wood"
        if "METAL" in up:
            return "Mini - Metal"
        sub = re.sub(r"\bVariations?\b", "", sub, flags=re.IGNORECASE)
        sub = re.sub(r"\s+", " ", sub).strip(" -")

    return sub or "Base"


def format_subset_and_serial_text(subset_raw: str, print_run_raw: str, set_raw: str = "", cnum_raw: str = "") -> str:
    """Builds the complete Subset/Parallel + Serial string using normalized subset names and '#/N' ('1/1')."""
    sub = normalize_subset_display_name(subset_raw, set_raw=set_raw, cnum_raw=cnum_raw)

    def _fix_inline_serial(match: re.Match) -> str:
        prefix_ch = match.group(1)
        num_str = match.group(2)
        if prefix_ch == "1" and num_str == "1":
            return "1/1"
        return f"{prefix_ch}#/{int(num_str)}"

    sub = re.sub(r"(^|\s)#?/\s*(\d+)\b", _fix_inline_serial, sub)
    sub = re.sub(r"\b1#/1\b", "1/1", sub)

    pr_formatted = format_serial_print_run(print_run_raw)
    if pr_formatted:
        if not sub.endswith(pr_formatted) and pr_formatted not in sub.split():
            sub = f"{sub} {pr_formatted}".strip()

    return sub or "Base"


def _format_player_line_to_fit(
    player_raw: str,
    font_name: str,
    max_width: float,
    preferred_size: float,
    min_size: float = 4.4,
) -> tuple[str, float]:
    """
    Tries the full Player name(s) first, then Stage 5 slash-player initials ('R. Acuna Jr. / H. Aaron'),
    then compact last names only if still overflowing.
    """
    p_clean = strip_accents(str(player_raw or "Unknown Player")).strip()
    if _text_width(p_clean, font_name, min_size) <= max_width:
        return _fit_single_line_font_size(p_clean, font_name, max_width, preferred_size, min_size)

    if "/" in p_clean:
        initialed = _abbreviate_slash_players(p_clean)
        if _text_width(initialed, font_name, min_size) <= max_width:
            return _fit_single_line_font_size(initialed, font_name, max_width, preferred_size, min_size)
        players = [p.strip() for p in p_clean.split("/") if p.strip()]
        short_names = []
        for p in players:
            tokens = p.split()
            if len(tokens) >= 2 and tokens[-1].upper().rstrip(".") in ("JR", "SR", "II", "III", "IV"):
                short_names.append(" ".join(tokens[-2:]))
            elif tokens:
                short_names.append(tokens[-1])
        condensed = "/".join(short_names)
        if _text_width(condensed, font_name, min_size) <= max_width:
            return _fit_single_line_font_size(condensed, font_name, max_width, preferred_size, min_size)
        return _fit_single_line_font_size(condensed, font_name, max_width, preferred_size, 4.2)

    return _fit_single_line_font_size(p_clean, font_name, max_width, preferred_size, 4.2)


def _format_team_line_to_fit(
    team_full: str,
    font_name: str,
    max_width: float,
    preferred_size: float,
    min_size: float = 4.3,
) -> tuple[str, float]:
    """Fits the full team name on Line 3 (falls back to nicknames/abbrs for multi-team cards)."""
    if not team_full:
        return "", preferred_size

    if _text_width(team_full, font_name, min_size) <= max_width:
        return _fit_single_line_font_size(team_full, font_name, max_width, preferred_size, min_size)

    if "/" in team_full:
        teams = [t.strip() for t in team_full.split("/") if t.strip()]
        nicknames = [t.split()[-1] for t in teams if t.split()]
        nick_str = " / ".join(nicknames)
        if _text_width(nick_str, font_name, min_size) <= max_width:
            return _fit_single_line_font_size(nick_str, font_name, max_width, preferred_size, min_size)
        abbr_str = " / ".join(get_team_abbreviation(t) for t in teams)
        return _fit_single_line_font_size(abbr_str, font_name, max_width, preferred_size, min_size)

    return _fit_single_line_font_size(team_full, font_name, max_width, preferred_size, 4.2)


def _find_intelligent_subset_break(
    base_sub: str,
    font_name: str,
    avail_w: float,
    min_sz: float,
) -> tuple[str, str]:
    """
    Splits a long subset string into (line1, line2) for the connected 2-line pill:
      1. Prefers splitting before a complete `[Color/Finish Modifiers] + [Parallel Noun]` suffix
         ONLY if BOTH halves fit inside avail_w at min_sz.
      2. Otherwise chooses the most balanced word boundary minimizing max(w1, w2).
    """
    for noun_pat in PARALLEL_NOUN_PATTERNS:
        full_pat = rf"^(?P<prefix>.+?)\s+(?P<parallel>{COLOR_OR_FINISH_MODIFIERS}{noun_pat})$"
        m = re.match(full_pat, base_sub, flags=re.IGNORECASE)
        if m:
            prefix_part = m.group("prefix").strip(" -")
            parallel_part = m.group("parallel").strip(" -")
            if prefix_part and parallel_part:
                w_p = _text_width(prefix_part, font_name, min_sz)
                w_s = _text_width(parallel_part, font_name, min_sz)
                if w_p <= avail_w and w_s <= avail_w:
                    return prefix_part, parallel_part

    words = base_sub.split()
    if len(words) < 2:
        return base_sub, ""

    best_pair = (words[0], " ".join(words[1:]))
    best_score = 1e9
    for split_i in range(1, len(words)):
        l_cand = " ".join(words[:split_i])
        r_cand = " ".join(words[split_i:])
        w_l = _text_width(l_cand, font_name, min_sz)
        w_r = _text_width(r_cand, font_name, min_sz)
        overflow_pen = max(0.0, w_l - avail_w) * 12.0 + max(0.0, w_r - avail_w) * 12.0
        score = overflow_pen + max(w_l, w_r) * 0.5 + abs(w_l - w_r) * 0.5
        if score < best_score:
            best_score = score
            best_pair = (l_cand, r_cand)
    return best_pair


def _layout_subset_pill(
    subset_raw_no_sn: str,
    serial_tok: str,
    set_raw: str,
    font_bold: str,
    max_text_w: float,
    scale_h: float,
) -> dict[str, Any]:
    """
    Plans the subset/parallel pill layout (wrap-before-truncate inside ONE continuous rounded pill):
      1. Stage 1 redundancy strip ONLY.
      2. Try 1-line pill (4.85 -> 4.55 pt) alongside unclipped #/SN pill.
      3. If it overflows 1 line, wrap across 2 tight lines inside ONE connected pill box
         (4.55 -> 4.20 pt) — no disconnected double pills, no 1-line truncation!
      4. Advance Stages 2..5 inside the 2-line pill ONLY if the 2-line wrap still overflows.
    """
    pill_pad_x = round(2.2 * scale_h, 2)
    pill_gap_sn = round(1.8 * scale_h, 2)

    sn_font_sz = round(4.55 * scale_h, 2)
    sn_pill_w = 0.0
    if serial_tok:
        sn_txt_w = _text_width(serial_tok, font_bold, sn_font_sz)
        sn_pill_w = sn_txt_w + 2.0 * pill_pad_x

    avail_pill_box_w = max_text_w - (sn_pill_w + pill_gap_sn if serial_tok else 0.0)
    avail_pill_text_w = max(14.0, avail_pill_box_w - 2.0 * pill_pad_x)

    stage1_txt = abbreviate_card_text_progressive(
        subset_raw_no_sn, 1, qr_mode=False, is_set_line=False, parent_set=set_raw
    )
    if not stage1_txt:
        stage1_txt = subset_raw_no_sn.strip() or "Base"

    # Attempt 1-line pill with Stage 1 text
    pref_1l = round(4.85 * scale_h, 2)
    min_1l = round(4.55 * scale_h, 2)
    if _text_width(stage1_txt, font_bold, min_1l) <= avail_pill_text_w:
        fitted_txt, fitted_sz = _fit_single_line_font_size(
            stage1_txt, font_bold, avail_pill_text_w, pref_1l, min_1l
        )
        box_w = min(avail_pill_box_w, _text_width(fitted_txt, font_bold, fitted_sz) + 2.0 * pill_pad_x)
        return {
            "lines": [fitted_txt],
            "font_size": fitted_sz,
            "is_two_line": False,
            "box_w": box_w,
            "sn_tok": serial_tok,
            "sn_font_size": sn_font_sz,
            "sn_pill_w": sn_pill_w,
            "pill_gap_sn": pill_gap_sn,
            "pill_pad_x": pill_pad_x,
        }

    # Attempt connected 2-line pill — wrap-before-truncate!
    pref_2l = round(4.45 * scale_h, 2)
    min_2l = round(4.15 * scale_h, 2)

    for st in range(1, 6):
        cand = abbreviate_card_text_progressive(
            subset_raw_no_sn, st, qr_mode=False, is_set_line=False, parent_set=set_raw
        )
        if not cand:
            continue
        # If later stage now fits cleanly on 1 line inside 2-line check, only stay 2-line
        # when Stage 1 already triggered wrap — actually keep 2-line for readability on Stage 1,
        # or if Stage 1 itself can't wrap without overflowing, use Stage st wrapped on 2 lines.
        l1, l2 = _find_intelligent_subset_break(cand, font_bold, avail_pill_text_w, min_2l)
        if l2 and _text_width(l1, font_bold, min_2l) <= avail_pill_text_w and _text_width(l2, font_bold, min_2l) <= avail_pill_text_w:
            # Pick largest font size where both lines fit
            sz = pref_2l
            while sz > min_2l + 1e-6:
                if _text_width(l1, font_bold, sz) <= avail_pill_text_w and _text_width(l2, font_bold, sz) <= avail_pill_text_w:
                    break
                sz -= 0.08
            sz = round(max(min_2l, sz), 2)
            max_lw = max(_text_width(l1, font_bold, sz), _text_width(l2, font_bold, sz))
            box_w = min(avail_pill_box_w, max_lw + 2.0 * pill_pad_x)
            return {
                "lines": [l1, l2],
                "font_size": sz,
                "is_two_line": True,
                "box_w": box_w,
                "sn_tok": serial_tok,
                "sn_font_size": sn_font_sz,
                "sn_pill_w": sn_pill_w,
                "pill_gap_sn": pill_gap_sn,
                "pill_pad_x": pill_pad_x,
            }
        elif not l2 and _text_width(l1, font_bold, min_2l) <= avail_pill_text_w:
            fitted_txt, fitted_sz = _fit_single_line_font_size(
                l1, font_bold, avail_pill_text_w, pref_1l, min_2l
            )
            box_w = min(avail_pill_box_w, _text_width(fitted_txt, font_bold, fitted_sz) + 2.0 * pill_pad_x)
            return {
                "lines": [fitted_txt],
                "font_size": fitted_sz,
                "is_two_line": False,
                "box_w": box_w,
                "sn_tok": serial_tok,
                "sn_font_size": sn_font_sz,
                "sn_pill_w": sn_pill_w,
                "pill_gap_sn": pill_gap_sn,
                "pill_pad_x": pill_pad_x,
            }

    # Stage 6 last-resort boundary trim on line 2 of the Stage 5 text
    st5 = abbreviate_card_text_progressive(
        subset_raw_no_sn, 5, qr_mode=False, is_set_line=False, parent_set=set_raw
    )
    l1, l2 = _find_intelligent_subset_break(st5, font_bold, avail_pill_text_w, min_2l)
    l1_t = _clean_boundary_trim(l1, lambda x: _text_width(x, font_bold, min_2l) <= avail_pill_text_w, min_chars=3)
    if l2:
        l2_t = _clean_boundary_trim(l2, lambda x: _text_width(x, font_bold, min_2l) <= avail_pill_text_w, min_chars=3)
        max_lw = max(_text_width(l1_t, font_bold, min_2l), _text_width(l2_t, font_bold, min_2l))
        box_w = min(avail_pill_box_w, max_lw + 2.0 * pill_pad_x)
        return {
            "lines": [l1_t, l2_t],
            "font_size": min_2l,
            "is_two_line": True,
            "box_w": box_w,
            "sn_tok": serial_tok,
            "sn_font_size": sn_font_sz,
            "sn_pill_w": sn_pill_w,
            "pill_gap_sn": pill_gap_sn,
            "pill_pad_x": pill_pad_x,
        }
    box_w = min(avail_pill_box_w, _text_width(l1_t, font_bold, min_2l) + 2.0 * pill_pad_x)
    return {
        "lines": [l1_t],
        "font_size": min_2l,
        "is_two_line": False,
        "box_w": box_w,
        "sn_tok": serial_tok,
        "sn_font_size": sn_font_sz,
        "sn_pill_w": sn_pill_w,
        "pill_gap_sn": pill_gap_sn,
        "pill_pad_x": pill_pad_x,
    }


def _split_subset_into_lines(
    subset_text: str,
    font_name: str,
    max_width: float,
    preferred_size: float,
    min_one_line_size: float = 4.35,
    min_two_line_size: float = 4.15,
) -> list[tuple[str, float]]:
    """Backward-compatible wrapper returning [(line_text, font_size), ...]."""
    text = str(subset_text or "").strip() or "Base"
    m_ser = re.search(r"^(.*?)\s+(#/\d+|1/1)$", text)
    base_sub = m_ser.group(1).strip() if m_ser else text
    serial_tok = m_ser.group(2).strip() if m_ser else ""
    plan = _layout_subset_pill(base_sub, serial_tok, "", font_name, max_width, scale_h=1.0)
    if serial_tok and len(plan["lines"]) == 1:
        return [(f"{plan['lines'][0]} {serial_tok}", plan["font_size"])]
    if serial_tok and len(plan["lines"]) == 2:
        return [(plan["lines"][0], plan["font_size"]), (f"{plan['lines'][1]} {serial_tok}", plan["font_size"])]
    return [(ln, plan["font_size"]) for ln in plan["lines"]]


# ==============================================================================
# 7. BORDER DRAWING (4-TIER + SPLIT HALF-DOTTED / HALF-SOLID VECTOR L-PATHS)
# ==============================================================================
def _draw_label_frame_border(
    c: canvas.Canvas,
    x: float,
    y: float,
    w: float,
    h: float,
    radius: float,
    tier_info: dict[str, Any],
) -> None:
    """
    Draws the rounded outer frame border inside the compacted 74% vertical safe zone:
      1. BASE:            thin solid #CBD5E1 (0.45 pt)
      2. PURE_INSERT:     all 4 sides dotted/dashed [2.0, 1.4] in #0F766E (or #5C3A21 Mini Umber)
      3. BASE_PARALLEL:   all 4 sides solid (0.75 pt) in the parallel's mapped color
      4. INSERT_PARALLEL: two vector L-paths meeting cleanly at the bottom-left and top-right
                          rounded corner 45° midpoints:
                            - Top + Left L-path:     dashed [2.0, 1.4] in Insert Teal (#0F766E)
                            - Bottom + Right L-path: solid in Parallel's mapped color
    """
    b_style = tier_info.get("border_style", "base_solid")

    c.saveState()
    if b_style == "base_solid":
        c.setStrokeColorRGB(*BASE_BORDER_RGB)
        c.setLineWidth(0.45)
        c.setDash()
        c.roundRect(x, y, w, h, radius=radius, stroke=1, fill=0)
    elif b_style == "insert_dotted":
        c.setStrokeColorRGB(*tier_info.get("insert_rgb", INSERT_TEAL_RGB))
        c.setLineWidth(0.75)
        c.setDash(BORDER_DASH_PATTERN, 0)
        c.roundRect(x, y, w, h, radius=radius, stroke=1, fill=0)
    elif b_style == "parallel_solid":
        c.setStrokeColorRGB(*tier_info.get("parallel_rgb", BASE_BORDER_RGB))
        c.setLineWidth(0.75)
        c.setDash()
        c.roundRect(x, y, w, h, radius=radius, stroke=1, fill=0)
    else:
        # Split half-dotted / half-solid vector L-paths meeting at BL and TR 45° midpoints
        r = max(0.5, min(radius, w * 0.25, h * 0.25))
        x2 = x + w
        y2 = y + h
        s2 = math.sqrt(0.5)
        k90 = 0.5522847498 * r
        # Tangent handle length for a 45° circular arc: r * (4/3) * tan(pi/16) ≈ 0.26521649 * r
        h45 = 0.2652164896 * r

        # 45° midpoints of Bottom-Left and Top-Right corner arcs
        bl_mid_x = x + r * (1.0 - s2)
        bl_mid_y = y + r * (1.0 - s2)
        tr_mid_x = x2 - r * (1.0 - s2)
        tr_mid_y = y2 - r * (1.0 - s2)

        # Path 1: Top + Left L-path (BL midpoint -> left edge -> TL corner -> top edge -> TR midpoint)
        p_tl = c.beginPath()
        p_tl.moveTo(bl_mid_x, bl_mid_y)
        # Second half of BL arc (from 225° clockwise to 180° at (x, y + r))
        p_tl.curveTo(
            bl_mid_x - h45 * s2, bl_mid_y + h45 * s2,
            x, y + r - h45,
            x, y + r,
        )
        # Left vertical edge up to TL corner start
        p_tl.lineTo(x, y2 - r)
        # Full TL 90° corner arc to (x + r, y2)
        p_tl.curveTo(
            x, y2 - r + k90,
            x + r - k90, y2,
            x + r, y2,
        )
        # Top horizontal edge right to TR corner start
        p_tl.lineTo(x2 - r, y2)
        # First half of TR arc (from 90° clockwise to 45° at (tr_mid_x, tr_mid_y))
        p_tl.curveTo(
            x2 - r + h45, y2,
            tr_mid_x - h45 * s2, tr_mid_y + h45 * s2,
            tr_mid_x, tr_mid_y,
        )
        c.setStrokeColorRGB(*tier_info.get("insert_rgb", INSERT_TEAL_RGB))
        c.setLineWidth(0.75)
        c.setLineCap(0)
        c.setDash(BORDER_DASH_PATTERN, 0)
        c.drawPath(p_tl, stroke=1, fill=0)

        # Path 2: Bottom + Right L-path (TR midpoint -> right edge -> BR corner -> bottom edge -> BL midpoint)
        p_br = c.beginPath()
        p_br.moveTo(tr_mid_x, tr_mid_y)
        # Second half of TR arc (from 45° clockwise to 0° at (x2, y2 - r))
        p_br.curveTo(
            tr_mid_x + h45 * s2, tr_mid_y - h45 * s2,
            x2, y2 - r + h45,
            x2, y2 - r,
        )
        # Right vertical edge down to BR corner start
        p_br.lineTo(x2, y + r)
        # Full BR 90° corner arc to (x2 - r, y)
        p_br.curveTo(
            x2, y + r - k90,
            x2 - r + k90, y,
            x2 - r, y,
        )
        # Bottom horizontal edge left to BL corner start
        p_br.lineTo(x + r, y)
        # First half of BL arc (from 270° clockwise to 225° at (bl_mid_x, bl_mid_y))
        p_br.curveTo(
            x + r - h45, y,
            bl_mid_x + h45 * s2, bl_mid_y - h45 * s2,
            bl_mid_x, bl_mid_y,
        )
        c.setStrokeColorRGB(*tier_info.get("parallel_rgb", INSERT_TEAL_RGB))
        c.setLineWidth(0.75)
        c.setLineCap(0)
        c.setDash()
        c.drawPath(p_br, stroke=1, fill=0)

    c.restoreState()


# ==============================================================================
# 8. SINGLE LABEL CELL RENDERER (COMPACT 74% FRAME, VECTOR QR v4, 4/5-LINE TEXT)
# ==============================================================================
def render_single_card_label(
    c: canvas.Canvas,
    cell_x: float,
    cell_y: float,
    cell_w: float,
    cell_h: float,
    card_row: dict,
    font_reg: str,
    font_bold: str,
    draw_outline: bool = False,
):
    """
    Renders a single card label inside (cell_x, cell_y, cell_w, cell_h):
      - Vertically compacted rounded frame (74% cell height, ~4.7 pt blank top & bottom safe zone)
      - Left column: uniform 33x33 Version 4 vector POS QR + 'SKU • LEAGUE' tucked directly below
      - Right column: 4-line mode or 5-line mode (connected single 2-line pill) with Card-# lock
      - Charcoal #/SN pill with dynamic WCAG >= 4.5:1 text color (or gold-on-black 1/1)
    """
    if draw_outline:
        c.saveState()
        c.setStrokeColorRGB(0.84, 0.86, 0.88)
        c.setLineWidth(0.30)
        c.rect(cell_x, cell_y, cell_w, cell_h, stroke=1, fill=0)
        c.restoreState()

    sku_str = _clean_label_text(card_row.get("SKU"), default="1000001")
    set_raw = _clean_label_text(card_row.get("Set"), default="")
    sub_raw = (
        _clean_label_text(card_row.get("Subset_Parallel"), default="")
        or _clean_label_text(card_row.get("Subset"), default="")
        or "Base"
    )
    cnum_raw = (
        _clean_label_text(card_row.get("Card_Number"), default="")
        or _clean_label_text(card_row.get("Card Number"), default="")
    ).lstrip("#")
    player_raw = _clean_label_text(card_row.get("Player"), default="Unknown Player")
    team_raw = _clean_label_text(card_row.get("Team"), default="")
    pr_in = card_row.get("Print_Run") if "Print_Run" in card_row else card_row.get("Print Run", "")
    pr_raw = format_print_run("" if _clean_label_text(pr_in, "") == "" else pr_in)

    league_tag = infer_league_tag(set_raw, team_raw)
    league_rgb = LEAGUE_COLOR_RGB.get(league_tag, (0.04, 0.18, 0.44))

    # 4-tier classification (handles color words inside insert names cleanly)
    tier_info = classify_card_label_tier(sub_raw, print_run_raw=pr_raw, set_raw=set_raw, cnum_raw=cnum_raw)
    is_non_base = bool(tier_info["is_non_base"])
    pill_rgb = tier_info["pill_rgb"]

    # Normalized subset string without serial token for pill rendering
    sub_norm = normalize_subset_display_name(sub_raw, set_raw=set_raw, cnum_raw=cnum_raw)
    serial_tok = format_serial_print_run(pr_raw)
    if not serial_tok:
        m_inl = re.search(r"(#/\d+|1/1)\s*$", sub_norm)
        if m_inl:
            serial_tok = m_inl.group(1)
    base_sub_no_sn = re.sub(r"\s*(?:#/\d+|1/1)\s*$", "", sub_norm).strip() or "Base"

    # --- COMPACTED 74% OUTER FRAME ---
    fg = compute_label_frame_geometry(cell_x, cell_y, cell_w, cell_h)
    frame_x = fg["frame_x"]
    frame_y = fg["frame_y"]
    frame_w = fg["frame_w"]
    frame_h = fg["frame_h"]
    frame_top = fg["frame_top"]
    scale_h = fg["scale_h"]

    # White background fill inside frame + 4-tier / split vector border
    c.saveState()
    c.setFillColorRGB(1.0, 1.0, 1.0)
    c.roundRect(frame_x, frame_y, frame_w, frame_h, radius=fg["radius"], stroke=0, fill=1)
    c.restoreState()
    _draw_label_frame_border(c, frame_x, frame_y, frame_w, frame_h, fg["radius"], tier_info)

    # --- LEFT COLUMN: VECTOR QR v4 (33x33) + SKU • LEAGUE TUCKED DIRECTLY BELOW ---
    inner_pad_x = round(2.2 * scale_h, 2)
    qr_size = round(20.13 * scale_h, 2)  # ~20.13 pt square on R037L (within 20.0–20.6 pt)
    footer_font_sz = round(4.6 * scale_h, 2)  # within 4.5–4.7 pt bold

    sku_part_txt = f"{sku_str} \u2022 "
    sku_part_w = _text_width(sku_part_txt, font_bold, footer_font_sz)
    lg_part_w = _text_width(league_tag, font_bold, footer_font_sz)
    footer_w = sku_part_w + lg_part_w
    left_col_w = max(qr_size, footer_w)

    qr_top_pad = round(0.85 * scale_h, 2)
    qr_footer_gap = round(0.80 * scale_h, 2)  # within 0.7–0.9 pt
    qr_x = frame_x + inner_pad_x + max(0.0, (left_col_w - qr_size) * 0.5)
    qr_y = frame_top - qr_top_pad - qr_size

    qr_payload = build_pos_qr_payload(card_row)
    _draw_vector_qr(c, qr_payload, qr_x, qr_y, qr_size)

    footer_x = frame_x + inner_pad_x + max(0.0, (left_col_w - footer_w) * 0.5)
    footer_baseline_y = max(frame_y + 1.10 * scale_h, qr_y - qr_footer_gap - (footer_font_sz * 0.72))
    c.setFont(font_bold, footer_font_sz)
    c.setFillColorRGB(0.0, 0.0, 0.0)
    c.drawString(footer_x, footer_baseline_y, sku_part_txt)
    c.setFillColorRGB(*league_rgb)
    c.drawString(footer_x + sku_part_w, footer_baseline_y, league_tag)

    # --- VERTICAL DIVIDER LINE STRICTLY INSIDE COMPACTED FRAME ---
    col_gap = round(3.0 * scale_h, 2)
    left_col_right = frame_x + inner_pad_x + left_col_w
    divider_x = left_col_right + col_gap * 0.44
    c.saveState()
    if is_non_base:
        div_rgb = tier_info["insert_rgb"] if tier_info["tier"] == "PURE_INSERT" else tier_info["parallel_rgb"]
        c.setStrokeColorRGB(*div_rgb)
        c.setLineWidth(0.55)
    else:
        c.setStrokeColorRGB(0.75, 0.79, 0.84)
        c.setLineWidth(0.45)
    c.line(divider_x, frame_y + 1.25 * scale_h, divider_x, frame_top - 1.25 * scale_h)
    c.restoreState()

    # --- RIGHT COLUMN: 4-LINE OR 5-LINE (CONNECTED 2-LINE PILL) LAYOUT ---
    text_x = left_col_right + col_gap
    max_text_w = max(24.0, (frame_x + frame_w - inner_pad_x) - text_x)
    inner_pad_v = round(0.85 * scale_h, 2)
    avail_text_h = max(14.0, frame_h - 2.0 * inner_pad_v)

    full_team = expand_full_team_name(team_raw, league=league_tag)
    is_team_card = bool(
        full_team
        and re.sub(r"[^A-Z0-9]", "", player_raw.upper()) == re.sub(r"[^A-Z0-9]", "", full_team.upper())
    )
    has_team_line = bool(full_team and not is_team_card)

    # Plan subset pill FIRST so we know whether we are in 4-line or 5-line mode
    pill_plan = None
    if is_non_base:
        pill_plan = _layout_subset_pill(
            base_sub_no_sn, serial_tok, set_raw, font_bold, max_text_w, scale_h
        )
        is_five_line = bool(pill_plan["is_two_line"])
    else:
        is_five_line = False

    if is_five_line:
        # 5-line mode: Line 1 5.2 bold, Line 2 4.9 bold, Line 3 4.6 reg, connected 2-line pill ~9.7 pt
        pref_hdr_sz = round(5.2 * scale_h, 2)
        pref_plr_sz = round(4.9 * scale_h, 2)
        pref_tm_sz = round(4.6 * scale_h, 2)
        pill_box_h = round(9.7 * scale_h, 2)
        leading_mult = 1.03
    else:
        # 4-line mode: Line 1 5.7 bold, Line 2 5.4 bold, Line 3 5.0 reg, Line 4 pill ~5.8 pt
        pref_hdr_sz = round(5.7 * scale_h, 2)
        pref_plr_sz = round(5.4 * scale_h, 2)
        pref_tm_sz = round(5.0 * scale_h, 2)
        pill_box_h = round(5.8 * scale_h, 2)
        leading_mult = 1.05

    hdr_str, hdr_sz = _fit_header_line_preserving_card_num(
        set_raw, cnum_raw, font_bold, max_text_w, pref_hdr_sz, min_size=max(4.5 * scale_h, pref_hdr_sz - 1.2 * scale_h)
    )
    if has_team_line or not full_team or is_team_card:
        plr_str, plr_sz = _format_player_line_to_fit(
            player_raw, font_bold, max_text_w, pref_plr_sz, min_size=round(4.4 * scale_h, 2)
        )
    else:
        abbr = get_team_abbreviation(full_team)
        plr_with_abbr = f"{player_raw} ({abbr})" if abbr else player_raw
        plr_str, plr_sz = _format_player_line_to_fit(
            plr_with_abbr, font_bold, max_text_w, pref_plr_sz, min_size=round(4.3 * scale_h, 2)
        )
    tm_str, tm_sz = ("", pref_tm_sz)
    if has_team_line:
        tm_str, tm_sz = _format_team_line_to_fit(
            full_team, font_reg, max_text_w, pref_tm_sz, min_size=round(4.2 * scale_h, 2)
        )

    # Compute exact vertical stack height and distribute any spare space evenly
    top_text_items: list[tuple[str, str, float, tuple[float, float, float]]] = [
        (hdr_str, font_bold, hdr_sz, (0.08, 0.16, 0.32)),
        (plr_str, font_bold, plr_sz, (0.0, 0.0, 0.0)),
    ]
    if has_team_line and tm_str:
        top_text_items.append((tm_str, font_reg, tm_sz, (0.24, 0.28, 0.34)))

    step_heights = [sz * leading_mult for _, _, sz, _ in top_text_items]
    total_stack_h = sum(step_heights) + pill_box_h
    if total_stack_h > avail_text_h and total_stack_h > 0:
        # Clamp strictly inside frame height without shrinking card-# past readability
        avail_for_steps = max(10.0, avail_text_h - pill_box_h - 0.3 * scale_h)
        step_sum = sum(step_heights)
        if step_sum > avail_for_steps and step_sum > 0:
            shrink = avail_for_steps / step_sum
            step_heights = [sh * shrink for sh in step_heights]
        total_stack_h = sum(step_heights) + pill_box_h

    gaps_count = len(top_text_items)
    extra_gap = min(0.85 * scale_h, max(0.0, (avail_text_h - total_stack_h) / max(1, gaps_count)))

    # Draw Lines 1, 2, (3) top-down strictly inside [frame_y + inner_pad_v, frame_top - inner_pad_v]
    curr_top_y = frame_top - inner_pad_v
    for idx_l, (txt_val, f_name, f_sz, col_rgb) in enumerate(top_text_items):
        baseline_y = curr_top_y - (f_sz * 0.78)
        c.setFont(f_name, f_sz)
        c.setFillColorRGB(*col_rgb)
        c.drawString(text_x, baseline_y, txt_val)
        curr_top_y -= (step_heights[idx_l] + extra_gap)

    # Bottom pill block (pinned cleanly above inner bottom margin)
    pill_y = max(frame_y + inner_pad_v * 0.85, curr_top_y - pill_box_h + 0.15 * scale_h)

    if not is_non_base or pill_plan is None:
        # Plain Base text (no filled pill box)
        base_sz = round(4.85 * scale_h, 2)
        c.setFont(font_reg, base_sz)
        c.setFillColorRGB(0.30, 0.34, 0.40)
        c.drawString(text_x, pill_y + (pill_box_h - base_sz * 0.70) * 0.5, "Base")
        c.setFillColorRGB(0.0, 0.0, 0.0)
        return

    # Connected 1-line or 2-line filled subset pill (ALWAYS ONE continuous roundRect!)
    box_w = pill_plan["box_w"]
    p_sz = pill_plan["font_size"]
    p_pad_x = pill_plan["pill_pad_x"]
    pill_radius = round(1.8 * scale_h, 2) if pill_plan["is_two_line"] else round(1.5 * scale_h, 2)

    c.saveState()
    c.setFillColorRGB(*pill_rgb)
    c.roundRect(text_x, pill_y, box_w, pill_box_h, radius=pill_radius, stroke=0, fill=1)
    c.setFont(font_bold, p_sz)
    c.setFillColorRGB(1.0, 1.0, 1.0)
    if pill_plan["is_two_line"] and len(pill_plan["lines"]) >= 2:
        # Tightly stacked inside ONE connected rounded-rectangle pill
        line_gap = max(p_sz * 1.02, (pill_box_h - 1.7 * scale_h) * 0.5)
        b2 = pill_y + max(0.85 * scale_h, (pill_box_h - (p_sz * 0.72 + line_gap)) * 0.5)
        b1 = b2 + line_gap
        c.drawString(text_x + p_pad_x, b1, pill_plan["lines"][0])
        c.drawString(text_x + p_pad_x, b2, pill_plan["lines"][1])
    else:
        b1 = pill_y + (pill_box_h - p_sz * 0.70) * 0.5
        c.drawString(text_x + p_pad_x, b1, pill_plan["lines"][0])
    c.restoreState()

    # Dynamic Charcoal #/SN Pill (or Jet Black + Gold 1/1 Pill) right beside subset pill
    sn_tok = pill_plan.get("sn_tok", "")
    if sn_tok:
        sn_style = resolve_sn_pill_style(tier_info.get("parallel_name") or "", pr_raw or sn_tok)
        sn_sz = pill_plan["sn_font_size"]
        sn_w = pill_plan["sn_pill_w"]
        sn_x = text_x + box_w + pill_plan["pill_gap_sn"]
        if sn_x + sn_w > frame_x + frame_w - inner_pad_x:
            sn_w = max(10.0, (frame_x + frame_w - inner_pad_x) - sn_x)
        sn_h = round(6.0 * scale_h, 2) if pill_plan["is_two_line"] else pill_box_h
        sn_y = pill_y + (pill_box_h - sn_h) * 0.5
        sn_baseline = sn_y + (sn_h - sn_sz * 0.70) * 0.5

        c.saveState()
        c.setFillColorRGB(*sn_style["fill_rgb"])
        if sn_style["stroke_rgb"] is not None:
            c.setStrokeColorRGB(*sn_style["stroke_rgb"])
            c.setLineWidth(sn_style["stroke_width"])
            c.roundRect(sn_x, sn_y, sn_w, sn_h, radius=round(1.5 * scale_h, 2), stroke=1, fill=1)
        else:
            c.roundRect(sn_x, sn_y, sn_w, sn_h, radius=round(1.5 * scale_h, 2), stroke=0, fill=1)
        c.setFont(font_bold, sn_sz)
        c.setFillColorRGB(*sn_style["text_rgb"])
        sn_draw_x = sn_x + max(1.0, (sn_w - _text_width(sn_tok, font_bold, sn_sz)) * 0.5)
        c.drawString(sn_draw_x, sn_baseline, sn_tok)
        c.restoreState()

    c.setFillColorRGB(0.0, 0.0, 0.0)


# ==============================================================================
# 9. PRODUCTION LABEL PDF & 1-PAGE PRINTER ALIGNMENT TEST GENERATOR
# ==============================================================================
def _draw_top_left_orientation_mark(
    c: canvas.Canvas,
    geom: dict,
    font_bold: str,
    x_offset_mm: float = 0.0,
    y_offset_mm: float = 0.0,
):
    """Draws a small registration mark in the top-left waste margin above Row 1, Column 1."""
    if float(geom.get("margin_y", 0.0)) < 0.12 or int(geom.get("cells_per_page", 1)) <= 1:
        return
    page_h_pt = geom["page_h"] * INCH
    margin_x_pt = geom["margin_x"] * INCH + (x_offset_mm * MM)
    top_grid_y_pt = page_h_pt - (geom["margin_y"] * INCH) + (y_offset_mm * MM)

    c.saveState()
    c.setFont(font_bold, 5.2)
    c.setFillColorRGB(0.28, 0.34, 0.44)
    c.setStrokeColorRGB(0.28, 0.34, 0.44)
    c.setLineWidth(0.5)

    tick_y = min(page_h_pt - 6.0, top_grid_y_pt + 4.5)
    c.line(margin_x_pt, tick_y - 2.5, margin_x_pt, tick_y + 2.5)
    c.line(margin_x_pt, tick_y, margin_x_pt + 5.0, tick_y)

    left_mm = round(geom["margin_x"] * 25.4, 1)
    c.drawString(
        margin_x_pt + 6.5,
        tick_y - 1.6,
        f"TOP-LEFT CORNER ({left_mm:.1f}mm Left Margin)",
    )
    c.restoreState()


def _cell_bottom_left_xy(
    geom: dict,
    row_1based: int,
    col_1based: int,
    x_offset_mm: float = 0.0,
    y_offset_mm: float = 0.0,
) -> tuple[float, float, float, float]:
    """
    Computes the ReportLab bottom-left (x, y) and (width, height) in points for a
    1-based (row, col) cell on the sheet, applying printer calibration offsets.
    No per-column rotational skew offsets are applied.
    """
    page_h_pt = geom["page_h"] * INCH
    cell_w_pt = geom["label_w"] * INCH
    cell_h_pt = geom["label_h"] * INCH
    margin_x_pt = geom["margin_x"] * INCH
    margin_y_pt = geom["margin_y"] * INCH
    pitch_x_pt = geom["pitch_x"] * INCH
    pitch_y_pt = geom["pitch_y"] * INCH

    x_pt = margin_x_pt + (col_1based - 1) * pitch_x_pt + (x_offset_mm * MM)
    top_y_pt = page_h_pt - margin_y_pt - (row_1based - 1) * pitch_y_pt + (y_offset_mm * MM)
    y_pt = top_y_pt - cell_h_pt
    return x_pt, y_pt, cell_w_pt, cell_h_pt


def mark_skus_print_label(skus: list[str], print_label: str = "No") -> int:
    """Flips `Print Label` ('No' or 'Yes') on `Inventory.csv` for the supplied SKUs."""
    clean_skus = [str(s).strip() for s in (skus or []) if str(s or "").strip()]
    if not clean_skus:
        return 0
    from Core.database import set_inventory_print_label

    res = set_inventory_print_label(print_label=print_label, skus=clean_skus)
    return int(res.get("updated_count") or 0)


def generate_labels_pdf(
    cards_source: Union[pd.DataFrame, Path, str],
    output_pdf_path: Optional[Union[Path, str]] = None,
    template_key: str = "R037L",
    custom_spec: Optional[dict] = None,
    start_row: int = 1,
    start_col: int = 1,
    used_cells_page1: Optional[list[tuple[int, int]]] = None,
    x_offset_mm: float = 0.0,
    y_offset_mm: float = 0.0,
    draw_cell_outlines: bool = False,
    mark_printed: bool = False,
    inventory_mark_printed_cb: Optional[Callable[[list[str]], object]] = None,
) -> dict:
    """Generates a multi-page printable QR/SKU label PDF for a DataFrame or CSV manifest."""
    ensure_directories()
    if isinstance(cards_source, (Path, str)):
        df = pd.read_csv(cards_source, dtype=str, keep_default_na=False)
    elif isinstance(cards_source, pd.DataFrame):
        df = cards_source.copy()
    else:
        raise ValueError("cards_source must be a pandas DataFrame or path to a CSV file.")

    geom = resolve_template_spec(template_key, custom_spec=custom_spec)
    font_reg, font_bold, font_label = ensure_and_load_fonts()

    if output_pdf_path is None:
        now_dt = datetime.now()
        ts = f"{now_dt.strftime('%Y%m%d_%H%M%S')}_{now_dt.microsecond:06d}_{uuid.uuid4().hex[:4]}"
        output_pdf_path = _resolve_live_labels_output_dir() / f"Labels_{geom['key']}_{ts}.pdf"
    else:
        output_pdf_path = Path(output_pdf_path)
    output_pdf_path.parent.mkdir(parents=True, exist_ok=True)

    if df.empty:
        c = canvas.Canvas(str(output_pdf_path), pagesize=(geom["page_w"] * INCH, geom["page_h"] * INCH))
        c.save()
        return {
            "output_pdf_path": output_pdf_path,
            "cards_printed": 0,
            "pages_rendered": 0,
            "printed_skus": [],
            "template_key": geom["key"],
            "font_used": font_label,
        }

    records = df.to_dict(orient="records")
    coords = _build_available_cell_sequence(
        total_cards=len(records),
        cols=geom["cols"],
        rows=geom["rows"],
        start_row=start_row,
        start_col=start_col,
        used_cells_page1=used_cells_page1,
    )

    c = canvas.Canvas(str(output_pdf_path), pagesize=(geom["page_w"] * INCH, geom["page_h"] * INCH))
    c.setTitle(f"Tabulas Card Labels - {geom['name']}")

    _draw_top_left_orientation_mark(c, geom, font_bold, x_offset_mm=x_offset_mm, y_offset_mm=y_offset_mm)

    current_page = 0
    printed_skus: list[str] = []

    for rec, (page_idx, r_1b, c_1b) in zip(records, coords):
        while current_page < page_idx:
            c.showPage()
            _draw_top_left_orientation_mark(c, geom, font_bold, x_offset_mm=x_offset_mm, y_offset_mm=y_offset_mm)
            current_page += 1

        cx, cy, cw, ch = _cell_bottom_left_xy(
            geom,
            r_1b,
            c_1b,
            x_offset_mm=x_offset_mm,
            y_offset_mm=y_offset_mm,
        )
        render_single_card_label(
            c=c,
            cell_x=cx,
            cell_y=cy,
            cell_w=cw,
            cell_h=ch,
            card_row=rec,
            font_reg=font_reg,
            font_bold=font_bold,
            draw_outline=draw_cell_outlines,
        )
        sku_val = str(rec.get("SKU", "")).strip()
        if sku_val:
            printed_skus.append(sku_val)

    c.save()
    total_pages = (coords[-1][0] + 1) if coords else 1

    marked_printed_count = 0
    if printed_skus and (mark_printed or inventory_mark_printed_cb is not None):
        try:
            if callable(inventory_mark_printed_cb):
                cb_res = inventory_mark_printed_cb(list(printed_skus))
                if isinstance(cb_res, int):
                    marked_printed_count = cb_res
                elif isinstance(cb_res, dict):
                    marked_printed_count = int(cb_res.get("updated_count") or cb_res.get("marked_count") or len(printed_skus))
                else:
                    marked_printed_count = len(printed_skus)
            else:
                marked_printed_count = mark_skus_print_label(printed_skus, print_label="No")
        except Exception:
            pass

    return {
        "output_pdf_path": output_pdf_path,
        "cards_printed": len(records),
        "pages_rendered": total_pages,
        "printed_skus": printed_skus,
        "marked_printed_count": marked_printed_count,
        "template_key": geom["key"],
        "font_used": font_label,
    }


def _draw_calibration_rulers(c: canvas.Canvas, page_w_pt: float, page_h_pt: float, font_reg: str):
    """Draws millimeter calibration rulers along the top and left edges of the test sheet."""
    c.saveState()
    c.setStrokeColorRGB(0.45, 0.48, 0.55)
    c.setFillColorRGB(0.35, 0.38, 0.45)
    c.setLineWidth(0.4)
    c.setFont(font_reg, 4.8)

    max_mm_x = int(page_w_pt / MM)
    for mm_i in range(0, max_mm_x + 1, 2):
        x_pt = mm_i * MM
        tick_h = 8.0 if mm_i % 10 == 0 else (5.0 if mm_i % 5 == 0 else 2.5)
        c.line(x_pt, page_h_pt, x_pt, page_h_pt - tick_h)
        if mm_i > 0 and mm_i % 10 == 0:
            c.drawCentredString(x_pt, page_h_pt - 13.5, f"{mm_i}")

    max_mm_y = int(page_h_pt / MM)
    for mm_i in range(0, max_mm_y + 1, 2):
        y_pt = page_h_pt - (mm_i * MM)
        tick_w = 8.0 if mm_i % 10 == 0 else (5.0 if mm_i % 5 == 0 else 2.5)
        c.line(0, y_pt, tick_w, y_pt)
        if mm_i > 0 and mm_i % 10 == 0:
            c.drawString(9.5, y_pt - 1.8, f"{mm_i}")

    c.restoreState()


def generate_alignment_test_pdf(
    output_pdf_path: Optional[Union[Path, str]] = None,
    template_key: str = "R037L",
    custom_spec: Optional[dict] = None,
    x_offset_mm: float = 0.0,
    y_offset_mm: float = 0.0,
    used_cells_page1: Optional[list[tuple[int, int]]] = None,
    start_row: int = 1,
    start_col: int = 1,
) -> Path:
    """Generates a 1-page Printer Alignment & Calibration Test Sheet."""
    ensure_directories()
    geom = resolve_template_spec(template_key, custom_spec=custom_spec)
    font_reg, font_bold, font_label = ensure_and_load_fonts()

    if output_pdf_path is None:
        output_pdf_path = _resolve_live_labels_output_dir() / f"Alignment_Test_{geom['key']}.pdf"
    else:
        output_pdf_path = Path(output_pdf_path)
    output_pdf_path.parent.mkdir(parents=True, exist_ok=True)

    page_w_pt = geom["page_w"] * INCH
    page_h_pt = geom["page_h"] * INCH
    cols = geom["cols"]
    rows = geom["rows"]

    c = canvas.Canvas(str(output_pdf_path), pagesize=(page_w_pt, page_h_pt))
    c.setTitle(f"Alignment Test Sheet - {geom['name']}")

    if int(geom.get("cells_per_page", cols * rows)) > 1:
        _draw_calibration_rulers(c, page_w_pt, page_h_pt, font_reg)
        _draw_top_left_orientation_mark(c, geom, font_bold, x_offset_mm=x_offset_mm, y_offset_mm=y_offset_mm)

        hdr_y = page_h_pt - max(22.0, (geom["margin_y"] * INCH) * 0.62)
        c.setFont(font_bold, 6.8)
        c.setFillColorRGB(0.10, 0.16, 0.30)
        hdr_line = (
            f"ALIGNMENT TEST SHEET: {geom['name']}  |  Font: {font_label}  |  "
            f"Offset: X={x_offset_mm:+.1f}mm, Y={y_offset_mm:+.1f}mm  |  "
            f"Print at 100% / Actual Size"
        )
        c.drawCentredString(page_w_pt * 0.5, hdr_y, hdr_line)

    used_set = set()
    start_linear = (max(1, start_row) - 1) * cols + (max(1, start_col) - 1)
    for r_i in range(1, rows + 1):
        for c_i in range(1, cols + 1):
            if (r_i - 1) * cols + (c_i - 1) < start_linear:
                used_set.add((r_i, c_i))
    if used_cells_page1:
        for r_i, c_i in used_cells_page1:
            used_set.add((int(r_i), int(c_i)))

    mid_r = max(1, min(rows, (rows + 1) // 2))
    mid_c = max(1, min(cols, (cols + 1) // 2))

    sample_cards_by_cell = {
        (1, 1): {
            "SKU": "1000001",
            "Set": "2026 Topps Baseball",
            "Card Number": "1",
            "Player": "Aaron Judge",
            "Team": "New York Yankees",
            "Subset": "Base",
            "Print Run": "",
        },
        (1, cols): {
            "SKU": "1000005",
            "Set": "2026 Bowman Baseball",
            "Card Number": "BCP-15",
            "Player": "Leo De Vries",
            "Team": "San Diego Padres",
            "Subset": "Chrome Prospects Auto Gold Refractor",
            "Print Run": "50",
        },
        (mid_r, mid_c): {
            "SKU": "1000053",
            "Set": "2025 Panini Prizm Football",
            "Card Number": "301",
            "Player": "Travis Hunter/Shedeur Sanders",
            "Team": "Jacksonville Jaguars/Cleveland Browns",
            "Subset": "Rookie Prizm Black Finite",
            "Print Run": "1",
        },
        (rows, 1): {
            "SKU": "1000096",
            "Set": "2025 Topps Allen & Ginter Baseball",
            "Card Number": "103",
            "Player": "Ronald Acuna Jr.",
            "Team": "Atlanta Braves",
            "Subset": "Mini Black Bordered",
            "Print Run": "",
        },
        (rows, cols): {
            "SKU": "1000100",
            "Set": "2025 Topps Chrome Platinum Anniversary Baseball",
            "Card Number": "55DH-11",
            "Player": "Ronald Acuna Jr./Hank Aaron",
            "Team": "Atlanta Braves",
            "Subset": "1955 Topps Double Headers SuperFractor",
            "Print Run": "1",
        },
    }

    for r_i in range(1, rows + 1):
        for c_i in range(1, cols + 1):
            cx, cy, cw, ch = _cell_bottom_left_xy(
                geom,
                r_i,
                c_i,
                x_offset_mm=x_offset_mm,
                y_offset_mm=y_offset_mm,
            )
            linear_idx = (r_i - 1) * cols + c_i

            if (r_i, c_i) in sample_cards_by_cell and (r_i, c_i) not in used_set:
                render_single_card_label(
                    c=c,
                    cell_x=cx,
                    cell_y=cy,
                    cell_w=cw,
                    cell_h=ch,
                    card_row=sample_cards_by_cell[(r_i, c_i)],
                    font_reg=font_reg,
                    font_bold=font_bold,
                    draw_outline=True,
                )
                continue

            c.saveState()
            if (r_i, c_i) in used_set:
                c.setStrokeColorRGB(0.85, 0.65, 0.65)
                c.setDash(2, 2)
                c.setLineWidth(0.35)
                c.rect(cx, cy, cw, ch, stroke=1, fill=0)
                c.setFillColorRGB(0.75, 0.35, 0.35)
                c.setFont(font_reg, 5.2)
                c.drawCentredString(cx + cw * 0.5, cy + ch * 0.5 - 2.0, f"R{r_i}:C{c_i} [SKIP]")
            else:
                c.setStrokeColorRGB(0.68, 0.72, 0.78)
                c.setLineWidth(0.4)
                c.rect(cx, cy, cw, ch, stroke=1, fill=0)

                mid_x, mid_y = cx + cw * 0.5, cy + ch * 0.5
                c.setStrokeColorRGB(0.82, 0.85, 0.88)
                c.line(mid_x - 3.0, mid_y, mid_x + 3.0, mid_y)
                c.line(mid_x, mid_y - 3.0, mid_x, mid_y + 3.0)

                c.setFillColorRGB(0.32, 0.36, 0.42)
                c.setFont(font_reg, 5.4)
                c.drawCentredString(mid_x, mid_y - 2.0, f"R{r_i}:C{c_i} (#{linear_idx})")
            c.restoreState()

    c.save()
    return output_pdf_path


def render_label_pdf_page_to_png_bytes(pdf_path: Union[Path, str], page_index: int = 0, dpi: int = 203) -> bytes:
    """Rasterizes a generated label PDF page to crisp PNG bytes (default 203 DPI thermal resolution)."""
    import pymupdf

    doc = pymupdf.open(str(pdf_path))
    try:
        if len(doc) == 0:
            raise ValueError(f"Label PDF {pdf_path} has 0 pages.")
        idx = max(0, min(int(page_index), len(doc) - 1))
        page = doc[idx]
        zoom = max(72, int(dpi)) / 72.0
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
        return pix.tobytes("png")
    finally:
        doc.close()
