from __future__ import annotations

"""
Core/player_thesaurus.py — Position-Locked Player Comps Thesaurus & 3-Tier Fallback.

Implements:
  - SQLite persistence (`player_thesaurus_clusters`, `player_benchmark_medians`)
    in `valuation_cache.sqlite3` plus user-editable `Data/Settings/player_thesaurus_overrides.json`.
  - Strict 3-Tier Fallback Hierarchy:
      1. `Exact_Card`: >= 3 verified 90d sold comps (or >= 1 clean recent comp with confidence scaling).
      2. `Intra_Player_Ladder`: same player's `/10`, `/25`, `/50` in exact same set & brand tier
         (or prior year of equivalent brand tier), scaled via power-law serial curve.
      3. `Thesaurus_Cross_Player`: invoked ONLY when Tiers 1 & 2 are empty, enforcing 4 hard boundaries:
           - Strict positional silos (NFL WR != QB != RB; MLB Hitter != Pitcher; NBA/NHL/F1/Soccer)
           - Career-stage & card-role parity (NEVER comp Veteran Auto Relic to RPA)
           - Autograph & swatch tier parity (On-Card vs Sticker; Game-Used vs Player-Worn/Unassociated)
           - Brand-tier parity (never mix low-tier brands with Chrome/Prizm/National Treasures)
         Normalized via liquid benchmark anchors:
           Adjusted_USD = Comp_Sale * (Target_Anchor / Comp_Anchor) ** beta * Cond_Adj * Attr_Adj
           with anchor ratio clamped to [0.20, 5.00].
"""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import statistics
from typing import Any, Mapping, Optional, Sequence

import Core.config as _cfg
from Core.pricing_policy import (
    DEFAULT_PRICING_POLICY,
    extract_print_run_int,
    load_pricing_policy,
)
import Core.valuation_store as _valuation_store

__version__ = "0.30.0-beta.1"

_ORIG_BASE_DIR = Path(getattr(_cfg, "_INITIAL_BASE_DIR", Path(r"C:\Tabulas Card Hub")))

_NFL_QB_RE = re.compile(r"\b(?:qb|quarterback)\b", re.I)
_NFL_WR_RE = re.compile(r"\b(?:wr|wide\s+receiver)\b", re.I)
_NFL_RB_RE = re.compile(r"\b(?:rb|running\s+back|hb|fb)\b", re.I)
_NFL_TE_RE = re.compile(r"\b(?:te|tight\s+end)\b", re.I)
_NFL_DEF_RE = re.compile(r"\b(?:lb|cb|de|dt|dl|db|olb|ilb|edge|safety|cornerback|linebacker|defensive)\b", re.I)

_MLB_PITCHER_RE = re.compile(r"\b(?:p|sp|rp|rhp|lhp|cl|pitcher|closer)\b", re.I)
_MLB_HITTER_RE = re.compile(r"\b(?:c|1b|2b|3b|ss|lf|cf|rf|of|dh|if|ut|inf|hitter|batter|outfield|infield|catcher)\b", re.I)

_NBA_GUARD_RE = re.compile(r"\b(?:pg|sg|g|guard|point\s+guard|shooting\s+guard)\b", re.I)
_NBA_WING_RE = re.compile(r"\b(?:sf|f|wing|small\s+forward|g-f)\b", re.I)
_NBA_BIG_RE = re.compile(r"\b(?:pf|c|center|power\s+forward|big)\b", re.I)

_NHL_GOALIE_RE = re.compile(r"\b(?:g|goalie|goaltender)\b", re.I)
_NHL_DEF_RE = re.compile(r"\b(?:d|ld|rd|defense|defenseman)\b", re.I)
_NHL_FWD_RE = re.compile(r"\b(?:c|lw|rw|f|forward|center|winger)\b", re.I)

_SOCCER_GK_RE = re.compile(r"\b(?:gk|goalkeeper|keeper)\b", re.I)
_SOCCER_DEF_RE = re.compile(r"\b(?:cb|lb|rb|lwb|rwb|def|defender)\b", re.I)
_SOCCER_MID_RE = re.compile(r"\b(?:cm|cdm|cam|lm|rm|mid|midfielder)\b", re.I)
_SOCCER_ATT_RE = re.compile(r"\b(?:st|cf|lw|rw|fw|att|attacker|striker|forward)\b", re.I)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    return "" if s.lower() in ("nan", "none", "null", "na", "n/a", "<na>") else s


def _to_float(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace("$", "").replace(",", "")
    try:
        return float(s) if s else default
    except (TypeError, ValueError):
        return default


def normalize_player_key(name: str) -> str:
    """Normalizes a player display name into a deterministic lookup key."""
    raw = _clean_str(name).lower()
    raw = re.sub(r"\b(?:jr|sr|ii|iii|iv)\b\.?", "", raw)
    return re.sub(r"[^a-z0-9]+", " ", raw).strip()


def normalize_sport(sport_or_set: str) -> str:
    """Normalizes sport or set name into canonical sport silo."""
    txt = _clean_str(sport_or_set).lower()
    if not txt:
        return "MLB"
    if any(k in txt for k in ("nfl", "football", "prizm football", "optic football", "mosaic football", "select football", "national treasures football", "score")):
        return "NFL"
    if any(k in txt for k in ("nba", "basketball", "hoops", "prizm basketball", "optic basketball", "select basketball", "court kings")):
        return "NBA"
    if any(k in txt for k in ("nhl", "hockey", "upper deck series", "sp authentic", "young guns", "opc", "o-pee-chee")):
        return "NHL"
    if any(k in txt for k in ("f1", "formula 1", "topps chrome f1", "dynasty f1")):
        return "F1"
    if any(k in txt for k in ("soccer", "fifa", "uefa", "premier league", "merlin", "mls", "world cup", "champions league")):
        return "SOCCER"
    if any(k in txt for k in ("mlb", "baseball", "topps", "bowman", "allen & ginter", "allen and ginter", "heritage", "stadium club", "gypsy queen")):
        return "MLB"
    return "OTHER"


def normalize_position_group(sport: str, position: str) -> str:
    """Enforces strict sport-specific positional silos."""
    sp = normalize_sport(sport)
    pos = _clean_str(position)
    pos_low = pos.lower()
    if not pos_low:
        if sp == "F1":
            return "DRIVER"
        return f"{sp}_UNKNOWN"

    if sp == "NFL":
        if _NFL_QB_RE.search(pos_low):
            return "QB"
        if _NFL_WR_RE.search(pos_low):
            return "WR"
        if _NFL_RB_RE.search(pos_low):
            return "RB"
        if _NFL_TE_RE.search(pos_low):
            return "TE"
        if _NFL_DEF_RE.search(pos_low):
            return "DEF"
        return pos_low.upper()

    if sp == "MLB":
        if _MLB_PITCHER_RE.search(pos_low):
            return "PITCHER"
        if _MLB_HITTER_RE.search(pos_low):
            return "HITTER"
        return "HITTER" if "bat" in pos_low else pos_low.upper()

    if sp == "NBA":
        if _NBA_GUARD_RE.search(pos_low):
            return "GUARD"
        if _NBA_WING_RE.search(pos_low):
            return "WING"
        if _NBA_BIG_RE.search(pos_low):
            return "BIG"
        return pos_low.upper()

    if sp == "NHL":
        if _NHL_GOALIE_RE.search(pos_low):
            return "GOALIE"
        if _NHL_DEF_RE.search(pos_low):
            return "DEFENSE"
        if _NHL_FWD_RE.search(pos_low):
            return "FORWARD"
        return pos_low.upper()

    if sp == "F1":
        return "DRIVER"

    if sp == "SOCCER":
        if _SOCCER_GK_RE.search(pos_low):
            return "KEEPER"
        if _SOCCER_DEF_RE.search(pos_low):
            return "DEFENDER"
        if _SOCCER_MID_RE.search(pos_low):
            return "MIDFIELDER"
        if _SOCCER_ATT_RE.search(pos_low):
            return "ATTACKER"
        return pos_low.upper()

    return pos_low.upper()


def classify_brand_tier(set_name: str, subset: str = "") -> str:
    """Groups products into non-mixable brand tiers."""
    blob = f"{_clean_str(set_name)} {_clean_str(subset)}".lower()
    if any(k in blob for k in ("national treasures", "flawless", "immaculate", "dynasty", "eminence", "transcendent", "definitive", "five star")):
        return "ULTRA_HIGH"
    if any(k in blob for k in ("prizm", "topps chrome", "bowman chrome", "sapphire", "optic", "select", "bowman draft", "finest", "cosmic chrome", "stadium club chrome", "mosaic")):
        return "FLAGSHIP_CHROME"
    if any(k in blob for k in ("score", "chronicles", "nba hoops", "hoops", "big league", "opening day", "prestige", "leaf", "sage", "wild card", "draft picks", "collegiate")):
        return "BUDGET_TIER"
    return "FLAGSHIP_PAPER"


def classify_card_role_and_attributes(card: Mapping[str, Any]) -> dict[str, str]:
    """
    Extracts canonical `(sport, position_group, career_stage, card_role, auto_type, relic_tier, brand_tier)`
    from a card/record mapping so cross-player boundaries are strictly enforced.
    """
    set_name = _clean_str(card.get("Set") or card.get("set"))
    subset = _clean_str(card.get("Subset") or card.get("Subset_Parallel") or card.get("subset") or "Base")
    attrs = _clean_str(card.get("Attributes") or card.get("attributes"))
    sport_raw = _clean_str(card.get("Sport") or card.get("sport")) or set_name
    sport = normalize_sport(sport_raw)
    pos_raw = _clean_str(card.get("Position") or card.get("position") or card.get("position_group"))
    position_group = normalize_position_group(sport, pos_raw)

    blob = f"{set_name} {subset} {attrs} {_clean_str(card.get('card_role'))} {_clean_str(card.get('career_stage'))}".lower()

    explicit_auto = _clean_str(card.get("auto_type")).upper()
    if explicit_auto in ("ON_CARD", "STICKER", "NONE"):
        auto_type = explicit_auto
    elif re.search(r"\b(?:on[-\s]?card|hard\s+signed)\b", blob):
        auto_type = "ON_CARD"
    elif re.search(r"\b(?:sticker\s+auto|sticker)\b", blob):
        auto_type = "STICKER"
    elif re.search(r"\b(?:auto|autograph|autographs|ink|signature)\b", blob):
        auto_type = "ON_CARD" if any(k in blob for k in ("heritage", "stadium club", "gypsy queen", "bowman chrome", "topps chrome", "dynasty", "flawless")) else "STICKER"
    else:
        auto_type = "NONE"

    explicit_relic = _clean_str(card.get("relic_tier")).upper()
    if explicit_relic in ("GAME_USED", "PLAYER_WORN", "UNASSOCIATED", "NONE"):
        relic_tier = explicit_relic
    elif re.search(r"\b(?:game[-\s]?used|game[-\s]?worn|match[-\s]?worn)\b", blob):
        relic_tier = "GAME_USED"
    elif re.search(r"\b(?:player[-\s]?worn|event[-\s]?worn)\b", blob):
        relic_tier = "PLAYER_WORN"
    elif re.search(r"\b(?:not\s+from\s+any\s+specific|unassociated|napkin)\b", blob):
        relic_tier = "UNASSOCIATED"
    elif re.search(r"\b(?:patch|relic|jersey|memorabilia|swatch|bat|rpa)\b", blob):
        relic_tier = "GAME_USED" if sport == "MLB" and "veteran" in blob else "PLAYER_WORN"
    else:
        relic_tier = "NONE"

    explicit_stage = _clean_str(card.get("career_stage")).upper()
    is_rc = bool(re.search(r"\b(?:rc|rookie|rpa|1st\s+bowman|prospect)\b", blob))
    if explicit_stage in ("PROSPECT", "ROOKIE", "PRIME_STAR", "VETERAN", "HOF_LEGEND"):
        career_stage = explicit_stage
    elif "hof" in blob or "hall of fame" in blob or "legend" in blob:
        career_stage = "HOF_LEGEND"
    elif "prospect" in blob or "1st bowman" in blob:
        career_stage = "PROSPECT"
    elif is_rc:
        career_stage = "ROOKIE"
    else:
        career_stage = "VETERAN"

    explicit_role = _clean_str(card.get("card_role")).upper()
    if explicit_role in ("RPA", "ROOKIE_AUTO", "ROOKIE_BASE_PARALLEL", "VETERAN_AUTO_RELIC", "VETERAN_AUTO", "VETERAN_RELIC", "VETERAN_BASE_PARALLEL", "INSERT"):
        card_role = explicit_role
    elif "rpa" in blob or (career_stage in ("ROOKIE", "PROSPECT") and auto_type != "NONE" and relic_tier != "NONE"):
        card_role = "RPA"
    elif career_stage in ("ROOKIE", "PROSPECT") and auto_type != "NONE":
        card_role = "ROOKIE_AUTO"
    elif career_stage in ("ROOKIE", "PROSPECT"):
        card_role = "ROOKIE_BASE_PARALLEL"
    elif auto_type != "NONE" and relic_tier != "NONE":
        card_role = "VETERAN_AUTO_RELIC"
    elif auto_type != "NONE":
        card_role = "VETERAN_AUTO"
    elif relic_tier != "NONE":
        card_role = "VETERAN_RELIC"
    else:
        card_role = "VETERAN_BASE_PARALLEL"

    brand_tier = _clean_str(card.get("brand_tier")).upper() or classify_brand_tier(set_name, subset)
    return {
        "sport": sport,
        "position_group": position_group,
        "career_stage": career_stage,
        "card_role": card_role,
        "auto_type": auto_type,
        "relic_tier": relic_tier,
        "brand_tier": brand_tier,
    }


def check_cross_player_boundaries(
    target_profile: Mapping[str, Any],
    peer_profile: Mapping[str, Any],
) -> tuple[bool, list[str]]:
    """
    Enforces the 4 hard cross-player comp boundaries:
      1. Strict positional silos (NFL WR != QB != RB; MLB Hitter != Pitcher; NBA/NHL/F1/Soccer)
      2. Career-stage & card-role parity (NEVER comp Veteran Auto Relic to RPA)
      3. Autograph & swatch tier parity (On-Card vs Sticker; Game-Used vs Player-Worn/Unassociated)
      4. Brand-tier parity (never mix Budget Tier with Flagship Chrome/Ultra High)
    """
    reasons: list[str] = []

    t_sport = normalize_sport(str(target_profile.get("sport") or ""))
    p_sport = normalize_sport(str(peer_profile.get("sport") or t_sport))
    t_pos = _clean_str(target_profile.get("position_group")).upper()
    p_pos = _clean_str(peer_profile.get("position_group")).upper()
    if t_sport != p_sport or not t_pos or not p_pos or t_pos != p_pos or t_pos.endswith("_UNKNOWN"):
        reasons.append(f"positional_silo_mismatch:{t_sport}/{t_pos}!={p_sport}/{p_pos}")

    t_role = _clean_str(target_profile.get("card_role")).upper()
    p_role = _clean_str(peer_profile.get("card_role")).upper()
    t_stage = _clean_str(target_profile.get("career_stage")).upper()
    p_stage = _clean_str(peer_profile.get("career_stage")).upper()

    rookie_stages = {"PROSPECT", "ROOKIE"}
    vet_stages = {"PRIME_STAR", "VETERAN", "HOF_LEGEND"}
    if t_role != p_role:
        reasons.append(f"card_role_mismatch:{t_role}!={p_role}")
    elif (t_stage in rookie_stages and p_stage in vet_stages) or (t_stage in vet_stages and p_stage in rookie_stages):
        reasons.append(f"career_stage_mismatch:{t_stage}!={p_stage}")

    t_auto = _clean_str(target_profile.get("auto_type") or "NONE").upper()
    p_auto = _clean_str(peer_profile.get("auto_type") or "NONE").upper()
    t_relic = _clean_str(target_profile.get("relic_tier") or "NONE").upper()
    p_relic = _clean_str(peer_profile.get("relic_tier") or "NONE").upper()
    if t_auto != p_auto:
        reasons.append(f"auto_tier_mismatch:{t_auto}!={p_auto}")
    if t_relic != p_relic:
        reasons.append(f"swatch_tier_mismatch:{t_relic}!={p_relic}")

    t_brand = _clean_str(target_profile.get("brand_tier")).upper()
    p_brand = _clean_str(peer_profile.get("brand_tier")).upper()
    if t_brand and p_brand and t_brand != p_brand:
        reasons.append(f"brand_tier_mismatch:{t_brand}!={p_brand}")

    return (len(reasons) == 0, reasons)


def normalize_peer_sale_to_target(
    comp_sale_usd: float,
    *,
    target_anchor_usd: float,
    comp_anchor_usd: float,
    beta: float = 0.85,
    cond_adj: float = 1.0,
    attr_adj: float = 1.0,
    min_ratio: float = 0.20,
    max_ratio: float = 5.00,
) -> dict[str, Any]:
    """
    Normalizes a peer realized sale back to the target player via liquid benchmark anchors:
      Adjusted_USD = Comp_Sale * (Target_Anchor / Comp_Anchor) ** beta * Cond_Adj * Attr_Adj
    with anchor ratio clamped to [0.20, 5.00].
    """
    sale = max(float(comp_sale_usd or 0.0), 0.0)
    t_anc = float(target_anchor_usd or 0.0)
    c_anc = float(comp_anchor_usd or 0.0)
    if sale <= 0.0 or t_anc <= 0.0 or c_anc <= 0.0:
        return {
            "adjusted_usd": round(sale, 2),
            "raw_ratio": 1.0,
            "clamped_ratio": 1.0,
            "was_clamped": False,
        }
    raw_ratio = t_anc / c_anc
    clamped_ratio = max(float(min_ratio), min(float(max_ratio), raw_ratio))
    adjusted = sale * (clamped_ratio ** float(beta)) * float(cond_adj) * float(attr_adj)
    return {
        "adjusted_usd": round(max(adjusted, 0.05), 2),
        "raw_ratio": round(raw_ratio, 4),
        "clamped_ratio": round(clamped_ratio, 4),
        "was_clamped": abs(clamped_ratio - raw_ratio) > 1e-9,
    }


def get_player_thesaurus_overrides_path(overrides_path: Optional[Path | str] = None) -> Path:
    if overrides_path is not None:
        return Path(overrides_path)
    test_vault = _clean_str(os.environ.get("TABULAS_TEST_VAULT_DIR"))
    if test_vault:
        return Path(test_vault) / "player_thesaurus_overrides.json"
    live_base = _cfg.get_live_base_dir()
    return _cfg.resolve_sandbox_write_path(live_base / "Data" / "Settings" / "player_thesaurus_overrides.json")


def load_player_thesaurus_overrides(overrides_path: Optional[Path | str] = None) -> dict[str, Any]:
    path = _cfg.resolve_sandbox_read_path(get_player_thesaurus_overrides_path(overrides_path))
    if not path.is_file():
        return {"players": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            players = raw.get("players")
            return {"players": dict(players) if isinstance(players, dict) else {}}
    except Exception:
        pass
    return {"players": {}}


def save_player_thesaurus_overrides(
    data: Mapping[str, Any],
    overrides_path: Optional[Path | str] = None,
) -> Path:
    path = get_player_thesaurus_overrides_path(overrides_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"players": dict(data.get("players") or {}), "updated_at": _now_iso()}
    _cfg.atomic_write_text(path, json.dumps(payload, indent=2), encoding="utf-8")
    return path


def upsert_player_thesaurus_cluster(
    player_name: str,
    *,
    sport: str,
    position_group: str,
    career_stage: str,
    cluster_id: str,
    hobby_tier: str = "Star",
    liquid_anchor_usd: float = 0.0,
    peers: Sequence[Mapping[str, Any]] = (),
    source: str = "local_inventory",
    db_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    p_norm = normalize_player_key(player_name)
    if not p_norm:
        raise ValueError("player_name is required")
    sp = normalize_sport(sport)
    pos = normalize_position_group(sp, position_group)
    stage = _clean_str(career_stage).upper() or "VETERAN"
    now_s = _now_iso()
    peers_list = [dict(p) for p in peers if isinstance(p, Mapping)]

    def _write_cluster() -> None:
        with _valuation_store._connect_valuation_cache(db_path) as conn:
            conn.execute(
                """
                INSERT INTO player_thesaurus_clusters (
                    player_norm, display_name, sport, position_group, career_stage,
                    cluster_id, hobby_tier, liquid_anchor_usd, peers_json, source, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(player_norm) DO UPDATE SET
                    display_name = excluded.display_name,
                    sport = excluded.sport,
                    position_group = excluded.position_group,
                    career_stage = excluded.career_stage,
                    cluster_id = excluded.cluster_id,
                    hobby_tier = excluded.hobby_tier,
                    liquid_anchor_usd = excluded.liquid_anchor_usd,
                    peers_json = excluded.peers_json,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    p_norm,
                    _clean_str(player_name),
                    sp,
                    pos,
                    stage,
                    _clean_str(cluster_id) or f"{sp}_{pos}_{stage}",
                    _clean_str(hobby_tier) or "Star",
                    round(max(float(liquid_anchor_usd or 0.0), 0.0), 2),
                    json.dumps(peers_list),
                    _clean_str(source) or "local_inventory",
                    now_s,
                ),
            )

    _valuation_store._run_sqlite_write_with_retry(_write_cluster)
    return {"player_norm": p_norm, "sport": sp, "position_group": pos, "career_stage": stage}


def upsert_player_benchmark_median(
    player_name: str,
    *,
    sport: str,
    brand_tier: str,
    card_class: str,
    serial_bucket: str,
    median_usd: float,
    p25_usd: Optional[float] = None,
    p75_usd: Optional[float] = None,
    sample_count: int = 1,
    db_path: Optional[Path | str] = None,
) -> str:
    p_norm = normalize_player_key(player_name)
    if not p_norm:
        raise ValueError("player_name is required")
    sp = normalize_sport(sport)
    b_tier = _clean_str(brand_tier).upper() or "FLAGSHIP_CHROME"
    c_cls = _clean_str(card_class).upper() or "VETERAN_BASE_PARALLEL"
    s_bkt = _clean_str(serial_bucket) or "base"
    bench_key = f"{p_norm}|{sp}|{b_tier}|{c_cls}|{s_bkt}"
    now_s = _now_iso()

    def _write_bench() -> None:
        with _valuation_store._connect_valuation_cache(db_path) as conn:
            conn.execute(
                """
                INSERT INTO player_benchmark_medians (
                    benchmark_key, player_norm, sport, brand_tier, card_class,
                    serial_bucket, median_usd, p25_usd, p75_usd, sample_count, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(benchmark_key) DO UPDATE SET
                    median_usd = excluded.median_usd,
                    p25_usd = excluded.p25_usd,
                    p75_usd = excluded.p75_usd,
                    sample_count = excluded.sample_count,
                    updated_at = excluded.updated_at
                """,
                (
                    bench_key,
                    p_norm,
                    sp,
                    b_tier,
                    c_cls,
                    s_bkt,
                    round(max(float(median_usd or 0.0), 0.01), 2),
                    round(float(p25_usd), 2) if p25_usd is not None else None,
                    round(float(p75_usd), 2) if p75_usd is not None else None,
                    max(int(sample_count or 1), 1),
                    now_s,
                ),
            )

    _valuation_store._run_sqlite_write_with_retry(_write_bench)
    return bench_key


def _parse_serial_bucket_int(serial_bucket: str) -> Optional[int]:
    m = re.search(r"/\s*(\d+)", str(serial_bucket or ""))
    if m:
        v = int(m.group(1))
        return v if v > 0 else None
    if str(serial_bucket or "").strip() == "1/1":
        return 1
    return None


def _get_player_cluster_and_benchmarks(
    player_norm: str,
    sport: str,
    *,
    db_path: Optional[Path | str] = None,
    overrides_path: Optional[Path | str] = None,
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]]]:
    ovr = load_player_thesaurus_overrides(overrides_path)
    ovr_players = ovr.get("players") or {}
    cluster: Optional[dict[str, Any]] = None
    for k, v in ovr_players.items():
        if normalize_player_key(k) == player_norm and isinstance(v, Mapping):
            cluster = dict(v)
            cluster["player_norm"] = player_norm
            cluster["source"] = "user_override"
            break

    benchmarks: list[dict[str, Any]] = []
    target_db = _valuation_store.get_valuation_cache_db_path(db_path)
    if target_db.is_file() and target_db.stat().st_size > 0:
        try:
            with _valuation_store._connect_valuation_cache(target_db, read_only=True) as conn:
                if cluster is None:
                    row = conn.execute(
                        "SELECT * FROM player_thesaurus_clusters WHERE player_norm = ?",
                        (player_norm,),
                    ).fetchone()
                    if row:
                        cluster = dict(row)
                        try:
                            cluster["peers"] = json.loads(cluster.get("peers_json") or "[]")
                        except Exception:
                            cluster["peers"] = []
                b_rows = conn.execute(
                    "SELECT * FROM player_benchmark_medians WHERE player_norm = ? AND sport = ?",
                    (player_norm, sport),
                ).fetchall()
                benchmarks = [dict(r) for r in b_rows]
        except Exception:
            pass

    return cluster, benchmarks


def resolve_three_tier_comp_fallback(
    card: Mapping[str, Any],
    *,
    sold_comps: Sequence[Mapping[str, Any]] = (),
    reference_now: Optional[datetime] = None,
    db_path: Optional[Path | str] = None,
    overrides_path: Optional[Path | str] = None,
    policy: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """
    Executes the strict 3-Tier Comp Fallback Hierarchy:
      1. `Exact_Card`: >= 3 verified 90d sold comps (or >= 1 clean recent comp with confidence scaling).
      2. `Intra_Player_Ladder`: same player's `/10`, `/25`, `/50` in same brand tier via power-law curve.
      3. `Thesaurus_Cross_Player`: invoked ONLY when Tiers 1 & 2 are empty, enforcing all 4 hard boundaries.
    """
    pol = policy if isinstance(policy, Mapping) else load_pricing_policy()
    iv_cfg = pol.get("ival_model", DEFAULT_PRICING_POLICY["ival_model"])
    alpha = max(_to_float(iv_cfg.get("scarcity_alpha"), 0.65), 0.20)
    beta = max(_to_float(pol.get("thesaurus_beta"), 0.85), 0.20)

    clean_sold = [dict(c) for c in sold_comps if isinstance(c, Mapping) and _to_float(c.get("item_price") or c.get("price"), 0.0) > 0]
    if clean_sold:
        n_c = len(clean_sold)
        conf = "high" if n_c >= 3 else ("medium" if n_c == 2 else "low_sample")
        prices = [_to_float(c.get("item_price") if c.get("item_price") is not None else c.get("price"), 0.0) for c in clean_sold]
        return {
            "fallback_tier": "Exact_Card",
            "confidence": conf,
            "anchor_usd": round(float(statistics.median(prices)), 2),
            "synthesized_comps": clean_sold,
            "rejected_peers": [],
        }

    player_name = _clean_str(card.get("Player") or card.get("player"))
    p_norm = normalize_player_key(player_name)
    profile = classify_card_role_and_attributes(card)
    target_pr = extract_print_run_int(card)

    if not p_norm:
        return {
            "fallback_tier": "Model_Scarcity",
            "confidence": "model_estimate",
            "anchor_usd": None,
            "synthesized_comps": [],
            "rejected_peers": [],
        }

    cluster, player_benchmarks = _get_player_cluster_and_benchmarks(
        p_norm,
        profile["sport"],
        db_path=db_path,
        overrides_path=overrides_path,
    )

    # Tier 2: Intra-Player Ladder (strict brand-tier & card-role parity)
    ladder_candidates: list[dict[str, Any]] = []
    for bm in player_benchmarks:
        if _clean_str(bm.get("brand_tier")).upper() != profile["brand_tier"]:
            continue
        if _clean_str(bm.get("card_class")).upper() != profile["card_role"]:
            continue
        bm_pr = _parse_serial_bucket_int(str(bm.get("serial_bucket") or ""))
        med_p = _to_float(bm.get("median_usd"), 0.0)
        if med_p <= 0.0:
            continue
        if target_pr and bm_pr and bm_pr > 0:
            ratio = max(0.15, min(8.0, float(bm_pr) / float(target_pr)))
            scaled = round(med_p * (ratio ** alpha), 2)
        elif not target_pr and bm_pr is None:
            scaled = round(med_p, 2)
        else:
            continue
        ladder_candidates.append(
            {
                "title": f"{player_name} {profile['brand_tier']} {bm.get('serial_bucket')} (Intra-Player Ladder)",
                "item_price": scaled,
                "shipping_price": 0.0,
                "source": "intra_player_ladder",
                "anchor_bucket": bm.get("serial_bucket"),
                "anchor_median_usd": med_p,
            }
        )

    if ladder_candidates:
        anchor_val = round(float(statistics.median(c["item_price"] for c in ladder_candidates)), 2)
        return {
            "fallback_tier": "Intra_Player_Ladder",
            "confidence": "ladder_medium",
            "anchor_usd": anchor_val,
            "synthesized_comps": ladder_candidates,
            "rejected_peers": [],
        }

    # Tier 3: Cross-Player Position-Locked Thesaurus (ONLY when Tiers 1 & 2 are empty)
    target_anchor_usd = _to_float((cluster or {}).get("liquid_anchor_usd"), 0.0)
    if target_anchor_usd <= 0.0:
        for bm in player_benchmarks:
            if _clean_str(bm.get("brand_tier")).upper() == profile["brand_tier"]:
                target_anchor_usd = _to_float(bm.get("median_usd"), 0.0)
                if target_anchor_usd > 0.0:
                    break

    peer_entries = list((cluster or {}).get("peers") or [])
    if not peer_entries and cluster is not None:
        target_db = _valuation_store.get_valuation_cache_db_path(db_path)
        if target_db.is_file() and target_db.stat().st_size > 0:
            try:
                with _valuation_store._connect_valuation_cache(target_db, read_only=True) as conn:
                    c_rows = conn.execute(
                        """
                        SELECT * FROM player_thesaurus_clusters
                        WHERE sport = ? AND position_group = ? AND player_norm != ?
                        """,
                        (profile["sport"], profile["position_group"], p_norm),
                    ).fetchall()
                    for r in c_rows:
                        peer_entries.append(dict(r))
            except Exception:
                pass

    accepted_synth: list[dict[str, Any]] = []
    rejected_peers: list[dict[str, Any]] = []

    for peer in peer_entries:
        if not isinstance(peer, Mapping):
            continue
        peer_name = _clean_str(peer.get("display_name") or peer.get("player") or peer.get("player_norm"))
        peer_norm = normalize_player_key(peer_name)
        if not peer_norm or peer_norm == p_norm:
            continue

        peer_prof = {
            "sport": _clean_str(peer.get("sport")) or profile["sport"],
            "position_group": _clean_str(peer.get("position_group") or peer.get("position")),
            "career_stage": _clean_str(peer.get("career_stage")) or profile["career_stage"],
            "card_role": _clean_str(peer.get("card_role")) or profile["card_role"],
            "auto_type": _clean_str(peer.get("auto_type")) or profile["auto_type"],
            "relic_tier": _clean_str(peer.get("relic_tier")) or profile["relic_tier"],
            "brand_tier": _clean_str(peer.get("brand_tier")) or profile["brand_tier"],
        }
        peer_prof["position_group"] = normalize_position_group(peer_prof["sport"], peer_prof["position_group"])
        ok_bound, bound_reasons = check_cross_player_boundaries(profile, peer_prof)
        if not ok_bound:
            rejected_peers.append({"player": peer_name, "reasons": bound_reasons})
            continue

        peer_sale = _to_float(peer.get("comp_sale_usd") or peer.get("sale_usd"), 0.0)
        peer_anchor = _to_float(peer.get("liquid_anchor_usd") or peer.get("anchor_usd"), 0.0)

        if peer_sale <= 0.0 or peer_anchor <= 0.0:
            _, p_bms = _get_player_cluster_and_benchmarks(peer_norm, profile["sport"], db_path=db_path, overrides_path=overrides_path)
            for p_bm in p_bms:
                if _clean_str(p_bm.get("brand_tier")).upper() == profile["brand_tier"] and _clean_str(p_bm.get("card_class")).upper() == profile["card_role"]:
                    peer_sale = peer_sale or _to_float(p_bm.get("median_usd"), 0.0)
                if peer_anchor <= 0.0 and _to_float(p_bm.get("median_usd"), 0.0) > 0:
                    peer_anchor = _to_float(p_bm.get("median_usd"), 0.0)

        if peer_sale <= 0.0:
            rejected_peers.append({"player": peer_name, "reasons": ["no_peer_sale_data"]})
            continue

        eff_target_anc = target_anchor_usd if target_anchor_usd > 0 else peer_anchor
        eff_peer_anc = peer_anchor if peer_anchor > 0 else eff_target_anc
        norm_res = normalize_peer_sale_to_target(
            peer_sale,
            target_anchor_usd=eff_target_anc,
            comp_anchor_usd=eff_peer_anc,
            beta=beta,
            cond_adj=_to_float(peer.get("cond_adj"), 1.0),
            attr_adj=_to_float(peer.get("attr_adj"), 1.0),
        )
        accepted_synth.append(
            {
                "title": f"{peer_name} {peer_prof['card_role']} (Thesaurus Peer)",
                "item_price": norm_res["adjusted_usd"],
                "shipping_price": 0.0,
                "source": "thesaurus_cross_player",
                "peer_player": peer_name,
                "raw_peer_sale_usd": round(peer_sale, 2),
                "anchor_ratio": norm_res["clamped_ratio"],
            }
        )

    if accepted_synth:
        anchor_val = round(float(statistics.median(c["item_price"] for c in accepted_synth)), 2)
        return {
            "fallback_tier": "Thesaurus_Cross_Player",
            "confidence": "thesaurus_low",
            "anchor_usd": anchor_val,
            "synthesized_comps": accepted_synth,
            "rejected_peers": rejected_peers,
        }

    return {
        "fallback_tier": "Model_Scarcity",
        "confidence": "model_estimate",
        "anchor_usd": None,
        "synthesized_comps": [],
        "rejected_peers": rejected_peers,
    }


def refresh_player_thesaurus_from_records(
    records: Sequence[Mapping[str, Any]],
    *,
    db_path: Optional[Path | str] = None,
    overrides_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Builds/updates `player_thesaurus_clusters` grouped by `(sport, position_group, career_stage)`."""
    by_player: dict[str, dict[str, Any]] = {}
    for rec in records or ():
        if not isinstance(rec, Mapping):
            continue
        p_name = _clean_str(rec.get("Player") or rec.get("player"))
        p_norm = normalize_player_key(p_name)
        if not p_norm:
            continue
        prof = classify_card_role_and_attributes(rec)
        price = 0.0
        for k in ("Raw_Price", "Market_Value", "Est_Value", "Rec_Sale_Price"):
            v = _to_float(rec.get(k), 0.0)
            if v > 0:
                price = v
                break
        entry = by_player.setdefault(
            p_norm,
            {
                "display_name": p_name,
                "sport": prof["sport"],
                "position_group": prof["position_group"],
                "career_stage": prof["career_stage"],
                "prices": [],
            },
        )
        if price > 0:
            entry["prices"].append(price)

    clusters_written = 0
    for p_norm, info in by_player.items():
        anc = round(float(statistics.median(info["prices"])), 2) if info["prices"] else 0.0
        upsert_player_thesaurus_cluster(
            info["display_name"],
            sport=info["sport"],
            position_group=info["position_group"],
            career_stage=info["career_stage"],
            cluster_id=f"{info['sport']}_{info['position_group']}_{info['career_stage']}",
            liquid_anchor_usd=anc,
            db_path=db_path,
        )
        clusters_written += 1

    return {"ok": True, "clusters_written": clusters_written, "overrides_loaded": len(load_player_thesaurus_overrides(overrides_path).get("players") or {})}


def refresh_player_benchmark_medians(
    records: Sequence[Mapping[str, Any]],
    *,
    db_path: Optional[Path | str] = None,
    reference_now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Aggregates median liquid prices into `player_benchmark_medians`."""
    buckets: dict[tuple[str, str, str, str, str], list[float]] = {}
    display_map: dict[str, str] = {}

    for rec in records or ():
        if not isinstance(rec, Mapping):
            continue
        p_name = _clean_str(rec.get("Player") or rec.get("player"))
        p_norm = normalize_player_key(p_name)
        if not p_norm:
            continue
        display_map[p_norm] = p_name
        prof = classify_card_role_and_attributes(rec)
        pr = extract_print_run_int(rec)
        s_bucket = "1/1" if pr == 1 else (f"/{pr}" if pr else "base")
        price = 0.0
        for k in ("Raw_Price", "Market_Value", "Est_Value", "Rec_Sale_Price"):
            v = _to_float(rec.get(k), 0.0)
            if v > 0:
                price = v
                break
        if price <= 0.0:
            continue
        bkey = (p_norm, prof["sport"], prof["brand_tier"], prof["card_role"], s_bucket)
        buckets.setdefault(bkey, []).append(price)

    benchmarks_written = 0
    for (p_norm, sp, b_tier, c_role, s_bucket), vals in buckets.items():
        s_vals = sorted(vals)
        med = round(float(statistics.median(s_vals)), 2)
        p25 = round(s_vals[max(0, int(0.25 * (len(s_vals) - 1)))], 2)
        p75 = round(s_vals[min(len(s_vals) - 1, int(0.75 * (len(s_vals) - 1)))], 2)
        upsert_player_benchmark_median(
            display_map.get(p_norm, p_norm),
            sport=sp,
            brand_tier=b_tier,
            card_class=c_role,
            serial_bucket=s_bucket,
            median_usd=med,
            p25_usd=p25,
            p75_usd=p75,
            sample_count=len(s_vals),
            db_path=db_path,
        )
        benchmarks_written += 1

    return {"ok": True, "benchmarks_written": benchmarks_written}


__all__ = [
    "check_cross_player_boundaries",
    "classify_brand_tier",
    "classify_card_role_and_attributes",
    "get_player_thesaurus_overrides_path",
    "load_player_thesaurus_overrides",
    "normalize_peer_sale_to_target",
    "normalize_player_key",
    "normalize_position_group",
    "normalize_sport",
    "refresh_player_benchmark_medians",
    "refresh_player_thesaurus_from_records",
    "resolve_three_tier_comp_fallback",
    "save_player_thesaurus_overrides",
    "upsert_player_benchmark_median",
    "upsert_player_thesaurus_cluster",
]
