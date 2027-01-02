from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass

from filters import is_restricted_fixture

REQUIRED_COLUMNS = [
    "game_id",
    "game_date",
    "league_name",
    "country",
    "home_team",
    "away_team",
    "ft_line",
    "ft_pick",
    "ft_conf",
    "matrix_index",
    "prob_1",
    "prob_x",
    "prob_2",
    "status_short",
]

EXCLUDED_LEAGUE_KEYWORDS = (
    "u17",
    "u18",
    "u19",
    "u20",
    "u21",
    "u23",
    "youth",
    "reserve",
    "reserves",
    "friendly",
    "friendlies",
)


@dataclass
class LabWeights:
    matrix_weight: float = 0.45
    spread_weight: float = 0.35
    draw_penalty: float = 0.20
    exclude_countries: tuple[str, ...] = ("Ivory-Coast", "Côte d'Ivoire", "Cote d'Ivoire")
    min_score: float = 0.0
    min_o15_prob: float = 70.0
    min_o25_prob: float = 55.0


def _to_float(value: str | None, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _is_excluded_youth_or_friendly(league_name: str, home_team: str, away_team: str) -> bool:
    combined = f"{league_name} {home_team} {away_team}".lower()
    return any(kw in combined for kw in EXCLUDED_LEAGUE_KEYWORDS)


def poisson_over_prob(lam: float, line: float) -> float:
    """Probability (0-100) of scoring strictly more than `line` goals under Poisson(lam)."""
    lam_safe = max(0.05, float(lam))
    k_max = max(0, int(math.floor(line)))
    cdf = sum((lam_safe ** k) * math.exp(-lam_safe) / math.factorial(k) for k in range(k_max + 1))
    return round(max(1.0, min(99.0, (1.0 - cdf) * 100.0)), 1)


def estimate_goals_from_probs(p1: float, px: float, p2: float, matrix_idx: float = 0.0) -> tuple[float, float, float]:
    """Derives expected total goals (lambda) and Poisson O1.5 / O2.5 probabilities."""
    spread = abs(p1 - p2) / 100.0
    draw_factor = max(0.0, 1.0 - (px / 100.0) * 2.2)
    lam = 2.05 + (spread * 0.85) + (draw_factor * 0.45) + max(-0.35, min(0.55, matrix_idx * 0.03))
    lam = round(max(1.2, min(4.2, lam)), 2)
    return lam, poisson_over_prob(lam, 1.5), poisson_over_prob(lam, 2.5)


def classify_goals_band(
    o15_prob: float,
    o25_prob: float,
    min_o15_prob: float = 70.0,
    min_o25_prob: float = 55.0,
) -> tuple[str, bool]:
    """Returns (band_label, passes_goals_gate) for Over 1.5 to Over 2.5 goals."""
    if o25_prob >= min_o25_prob:
        return "O2.5 STRONG", True
    if o25_prob >= 50.0 and o15_prob >= min_o15_prob:
        return "O1.5-O2.5 LEAN", True
    if o15_prob >= min_o15_prob:
        return "O1.5 LEAN", True
    return "SKIP", False


def analyze_csv_bytes(csv_bytes: bytes, weights: LabWeights | None = None) -> dict:
    cfg = weights or LabWeights()
    excluded = {c.strip().lower() for c in cfg.exclude_countries}

    reader = csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig")))
    fieldnames = reader.fieldnames or []
    missing_columns = [col for col in REQUIRED_COLUMNS if col not in fieldnames]

    rows: list[dict] = []
    skipped_countries = 0
    ft_conf_values: list[float] = []

    for raw in reader:
        country = (raw.get("country") or "").strip()
        home_team = (raw.get("home_team") or "").strip()
        away_team = (raw.get("away_team") or "").strip()
        league_name = (raw.get("league_name") or "").strip()

        if (
            country.lower() in excluded
            or is_restricted_fixture(country, league_name, home_team, away_team)
            or _is_excluded_youth_or_friendly(league_name, home_team, away_team)
        ):
            skipped_countries += 1
            continue

        matrix_idx = _to_float(raw.get("matrix_index"))
        p1 = _to_float(raw.get("prob_1"))
        px = _to_float(raw.get("prob_x"))
        p2 = _to_float(raw.get("prob_2"))
        ft_conf = _to_float(raw.get("ft_conf"))
        ft_conf_values.append(ft_conf)

        has_odds = (p1 + px + p2) > 0.0
        if not has_odds:
            lam_est = 0.0
            o15_prob = 0.0
            o25_prob = 0.0
            goals_band = "PENDING ODDS"
            lab_score = 0.0
            passes_threshold = False
            ft_pick = "Pending Odds (0 / 0 / 0)"
        else:
            lam_est, o15_prob, o25_prob = estimate_goals_from_probs(p1, px, p2, matrix_idx)
            goals_band, goals_pass = classify_goals_band(
                o15_prob=o15_prob,
                o25_prob=o25_prob,
                min_o15_prob=cfg.min_o15_prob,
                min_o25_prob=cfg.min_o25_prob,
            )

            decisive_spread = abs(p1 - p2)
            base_score = (
                (matrix_idx * cfg.matrix_weight)
                + (decisive_spread * cfg.spread_weight)
                - (px * cfg.draw_penalty)
            )
            goals_bonus = (o25_prob * 0.08) + (o15_prob * 0.04)
            lab_score = round(base_score + goals_bonus, 2)

            passes_threshold = (lab_score >= cfg.min_score) and goals_pass
            ft_pick = (
                f"O2.5 ~{o25_prob:.1f}% | O1.5 ~{o15_prob:.1f}%"
                if goals_band == "O2.5 STRONG"
                else (
                    f"O1.5-O2.5 Lean (~{o15_prob:.1f}% / ~{o25_prob:.1f}%)"
                    if goals_pass
                    else f"Skip (O1.5 ~{o15_prob:.1f}%, O2.5 ~{o25_prob:.1f}%)"
                )
            )

        rows.append(
            {
                "game_id": raw.get("game_id", ""),
                "game_date": raw.get("game_date", ""),
                "country": country,
                "league_name": league_name,
                "fixture": f"{home_team} vs {away_team}",
                "status_short": raw.get("status_short", ""),
                "ft_line": raw.get("ft_line", "O1.5-O2.5"),
                "ft_pick": ft_pick,
                "goals_band": goals_band,
                "proj_goals": lam_est,
                "o15_prob": o15_prob,
                "o25_prob": o25_prob,
                "ft_conf": ft_conf,
                "matrix_index": matrix_idx,
                "prob_1": p1,
                "prob_x": px,
                "prob_2": p2,
                "lab_score": lab_score,
                "passes_threshold": passes_threshold,
            }
        )

    rows.sort(key=lambda r: (r["passes_threshold"], r["lab_score"]), reverse=True)
    qualified = [r for r in rows if r["passes_threshold"]]
    non_zero_conf = [v for v in ft_conf_values if v > 0]
    flat_confidence_warning = (
        len(set(non_zero_conf)) <= 1 if non_zero_conf else False
    )

    return {
        "missing_columns": missing_columns,
        "flat_confidence_warning": flat_confidence_warning,
        "total_parsed": len(rows) + skipped_countries,
        "skipped_by_region": skipped_countries,
        "evaluated": len(rows),
        "qualified_count": len(qualified),
        "rows": rows,
    }
```[cite: 9]

### `filters.py`
```python
import re

BLOCKED_COUNTRIES = {
    # Prior exclusions
    "japan", "australia",
    # All African nations
    "algeria", "angola", "benin", "botswana", "burkina faso", "burundi",
    "cabo verde", "cape verde", "cameroon", "central african republic", "chad",
    "comoros", "congo", "congo-dr", "dr congo", "democratic republic of the congo",
    "ivory coast", "cote d'ivoire", "côte d'ivoire", "djibouti", "egypt",
    "equatorial guinea", "eritrea", "eswatini", "swaziland", "ethiopia",
    "gabon", "gambia", "ghana", "guinea", "guinea-bissau", "kenya", "lesotho",
    "liberia", "libya", "madagascar", "malawi", "mali", "mauritania",
    "mauritius", "morocco", "mozambique", "namibia", "niger", "nigeria",
    "rwanda", "sao tome and principe", "são tomé and príncipe", "senegal",
    "seychelles", "sierra leone", "somalia", "south africa", "south sudan",
    "sudan", "tanzania", "togo", "tunisia", "uganda", "zambia", "zimbabwe",
    # Additional restricted regions
    "wales", "cambodia", "hong kong", "hong-kong", "bangladesh",
    "thailand", "vietnam", "bahrain", "jordan", "israel", "oman",
    "syria", "jamaica", "iraq", "india", "iran", "azerbaijan", "azibeijan",
}

WOMEN_KEYWORDS = (
    "women", "woman", "female", "ladies", "wnba", "wbla",
    "femenina", "femenino", "femminile", "féminin", "feminino",
    "femmes", "frauen", "dames", "kadinlar", "kadınlar",
)

WOMEN_LEAGUE_IDS: set[int] = set()
_WOMEN_TAG_RE = re.compile(r"(\s|\(|\[|/|-)(w|w\.)(\s|\)|\]|/|-|$)")


def is_blocked_country(country: str | None = "") -> bool:
    return (country or "").strip().lower() in BLOCKED_COUNTRIES


def is_women_fixture(
    league_name: str | None = "",
    home_team: str | None = "",
    away_team: str | None = "",
    league_id: int | None = None,
) -> bool:
    if league_id is not None and int(league_id) in WOMEN_LEAGUE_IDS:
        return True
    combined = f" {(league_name or '').strip().lower()}  {(home_team or '').strip().lower()}  {(away_team or '').strip().lower()} "
    if any(kw in combined for kw in WOMEN_KEYWORDS):
        return True
    return bool(_WOMEN_TAG_RE.search(combined))


def is_restricted_fixture(
    country: str | None = "",
    league_name: str | None = "",
    home_team: str | None = "",
    away_team: str | None = "",
    league_id: int | None = None,
) -> bool:
    return is_blocked_country(country) or is_women_fixture(
        league_name, home_team, away_team, league_id
    )
```[cite: 8]

### `remarks_engine.py`
```python
from datetime import datetime, timedelta, timezone
import json
import os

CACHE_TTL_HOURS = int(os.getenv("REMARKS_CACHE_TTL_HOURS", "0"))

# Over 1.5 to Over 2.5 goals matrix defaults
MIN_FT_OVER25_PROJ = float(os.getenv("MIN_FT_OVER25_PROJ", "2.60"))
MIN_FT_OVER15_PROJ = float(os.getenv("MIN_FT_OVER15_PROJ", "2.05"))
MIN_FT_OVER25_CONF = float(os.getenv("MIN_FT_OVER25_CONF", "55.0"))
MIN_FT_OVER15_CONF = float(os.getenv("MIN_FT_OVER15_CONF", "70.0"))
MIN_LAST3_GAP_MARGIN = float(os.getenv("MIN_LAST3_GAP_MARGIN", "-0.45"))


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_cache_table(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS remarks_cache (
            cache_key TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            fetched_at TEXT NOT NULL
        )
        """
    )


def _read_cache(conn, cache_key: str):
    if CACHE_TTL_HOURS <= 0:
        return None
    _ensure_cache_table(conn)
    row = conn.execute(
        "SELECT payload_json, fetched_at FROM remarks_cache WHERE cache_key = ?",
        (cache_key,),
    ).fetchone()
    if not row:
        return None
    try:
        fetched = datetime.fromisoformat(row["fetched_at"])
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=timezone.utc)
        if _now_utc() - fetched <= timedelta(hours=CACHE_TTL_HOURS):
            return json.loads(row["payload_json"])
    except Exception:
        return None
    return None


def _write_cache(conn, cache_key: str, payload: dict):
    if CACHE_TTL_HOURS <= 0:
        return
    _ensure_cache_table(conn)
    conn.execute(
        """
        INSERT INTO remarks_cache (cache_key, payload_json, fetched_at)
        VALUES (?, ?, ?)
        ON CONFLICT(cache_key) DO UPDATE SET
            payload_json = EXCLUDED.payload_json,
            fetched_at = EXCLUDED.fetched_at
        """,
        (cache_key, json.dumps(payload), _now_utc().isoformat()),
    )


def _season_for_date(game_date: str | None) -> str:
    year = _now_utc().year
    month = _now_utc().month
    if game_date and len(game_date) >= 7:
        try:
            year = int(game_date[:4])
            month = int(game_date[5:7])
        except ValueError:
            pass
    start_year = year if month >= 7 else year - 1
    return str(start_year)


def get_team_last3_record(conn, league_id, team_id, game_date: str | None, allow_api: bool = False) -> dict | None:
    if not team_id:
        return None
    season = _season_for_date(game_date)
    cutoff = (game_date or "9999-12-31")[:10]
    cache_key = f"team_l3:{league_id}:{team_id}:{season}:{cutoff}"
    cached = _read_cache(conn, cache_key)
    if cached is not None:
        return cached

    rows = conn.execute(
        """
        SELECT home_team_id, away_team_id, home_total, away_total
        FROM games
        WHERE status_short = 'FT'
          AND game_date < ?
          AND (home_team_id = ? OR away_team_id = ?)
          AND home_total IS NOT NULL AND away_total IS NOT NULL
        ORDER BY game_date DESC
        LIMIT 3
        """,
        (game_date or "9999-12-31", team_id, team_id),
    ).fetchall()

    if not rows:
        return None

    goals_for = [r["home_total"] if r["home_team_id"] == team_id else r["away_total"] for r in rows]
    goals_ag = [r["away_total"] if r["home_team_id"] == team_id else r["home_total"] for r in rows]
    summary = {
        "source": "db_ft",
        "n": len(rows),
        "avg_for": round(sum(goals_for) / len(goals_for), 2),
        "avg_ag": round(sum(goals_ag) / len(goals_ag), 2),
        "avg_total": round(sum(f + a for f, a in zip(goals_for, goals_ag)) / len(rows), 2),
    }
    _write_cache(conn, cache_key, summary)
    return summary


def evaluate_fixture_gate(
    conn,
    row: dict,
    home_pot: str,
    away_pot: str,
    allow_api_lookup: bool = False,
) -> dict:
    """
    Goals Matrix Gate supporting Over 2.5 FT and Over 1.5-2.5 Lean bands.
    """
    idx = float(row.get("matrix_index") or 0.0)
    p1 = float(row.get("prob_1") or 40.0)
    px = float(row.get("prob_x") or 25.0)
    p2 = float(row.get("prob_2") or 40.0)
    ft_total_proj = float(row.get("ft_total_proj") or 0.0)
    o15_prob = float(row.get("o15_prob") or 0.0)
    o25_prob = float(row.get("o25_prob") or row.get("ft_conf") or 0.0)
    ft_line = float(row.get("ft_line") or 2.5)

    favor_home = p1 >= p2
    side_label = "HOME" if favor_home else "AWAY"

    h_l3 = get_team_last3_record(conn, row.get("league_id"), row.get("home_team_id"), row.get("game_date"), False)
    a_l3 = get_team_last3_record(conn, row.get("league_id"), row.get("away_team_id"), row.get("game_date"), False)

    l3_tag = "L3_NONE"
    l3_pace_ok = True
    if h_l3 and a_l3 and h_l3.get("n", 0) > 0 and a_l3.get("n", 0) > 0:
        combined_l3_pace = round((h_l3["avg_total"] + a_l3["avg_total"]) / 2.0, 2)
        l3_gap = round(combined_l3_pace - ft_line, 2)
        l3_tag = f"L3_PACE({combined_l3_pace:.2f},gap={l3_gap:+.2f})"
        if l3_gap <= MIN_LAST3_GAP_MARGIN:
            l3_pace_ok = False

    reasons = []
    if ft_total_proj >= MIN_FT_OVER25_PROJ and o25_prob >= MIN_FT_OVER25_CONF and l3_pace_ok:
        tier = "OVER25_MATRIX"
        blocked = False
        reasons.append("passed_over25_gate")
    elif ft_total_proj >= MIN_FT_OVER15_PROJ and o15_prob >= MIN_FT_OVER15_CONF:
        tier = "OVER15_LEAN"
        blocked = False
        reasons.append("passed_over15_lean_gate")
    else:
        tier = "SKIP_MATRIX"
        blocked = True
        if ft_total_proj < MIN_FT_OVER15_PROJ:
            reasons.append(f"ft_proj_low({ft_total_proj:.2f}<{MIN_FT_OVER15_PROJ:.2f})")
        if o15_prob < MIN_FT_OVER15_CONF and o25_prob < MIN_FT_OVER25_CONF:
            reasons.append(f"goals_prob_low(O1.5:{o15_prob:.1f}%,O2.5:{o25_prob:.1f}%)")
        if not l3_pace_ok:
            reasons.append("last3_pace_low")

    decision = "BLOCKED" if blocked else "KEEP"
    reason_str = ",".join(reasons)
    remark = (
        f"{decision}[{tier}/{side_label}] | IDX {idx:+.2f} | "
        f"1:{p1:.0f}% X:{px:.0f}% 2:{p2:.0f}% | "
        f"PROJ_FT:{ft_total_proj:.2f} (O1.5 {o15_prob:.1f}%, O2.5 {o25_prob:.1f}%) | "
        f"{l3_tag} | {reason_str}"
    )
    return {
        "blocked": blocked,
        "decision": decision,
        "tier": tier,
        "direct_win_side": "1" if favor_home else "2",
        "remarks": remark,
    }
```[cite: 7]

### `engine.py`
```python
"""
Safe-side Halftime (1H Over 0.5), Goals (Over 1.5 to Over 2.5 FT), and Direct Win (1 / 2)
prediction engine for global football (men's only; strict regional exclusions).
"""
from datetime import datetime, timezone
import hashlib
import math

from db import get_conn, init_db
from filters import is_restricted_fixture
from remarks_engine import evaluate_fixture_gate

HOME_ADV_FT = 0.28
HOME_ADV_H1 = 0.14
PREMATCH_BASE_GOALS = 1.35
PREMATCH_BASE_STD = 1.15
MIN_HISTORY_MATCHES = 4
BASELINE_INDEX_CAP = 12.0
BASELINE_PROB_MIN = 12
BASELINE_PROB_MAX = 78

FIXED_H1_LINE = 0.5
FIXED_FT_LINE = 2.5

DEMO_GAME_ID_MIN = 800000
DEMO_GAME_ID_MAX = 899999


def _is_demo_game_id(game_id) -> bool:
    try:
        gid = int(game_id)
    except (TypeError, ValueError):
        return False
    return DEMO_GAME_ID_MIN <= gid <= DEMO_GAME_ID_MAX


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _parse_utc_dt(raw_date: str | None):
    if not raw_date:
        return None
    try:
        dt = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _mean(vals):
    return sum(vals) / len(vals) if vals else 0.0


def _std(vals):
    if len(vals) < 2:
        return 0.85
    m = _mean(vals)
    return math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals))


def _norm_cdf(x: float, mean: float = 0.0, std: float = 1.0) -> float:
    z = (x - mean) / max(std, 1e-6)
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def poisson_over_prob(lam: float, line: float) -> float:
    lam_safe = max(0.05, float(lam))
    k_max = max(0, int(math.floor(line)))
    cdf = sum((lam_safe ** k) * math.exp(-lam_safe) / math.factorial(k) for k in range(k_max + 1))
    return round(max(1.0, min(99.0, (1.0 - cdf) * 100.0)), 1)


def select_goals_pick(ft_total_proj: float, dw_side: str) -> tuple[float, str, float, float, float]:
    o15_prob = poisson_over_prob(ft_total_proj, 1.5)
    o25_prob = poisson_over_prob(ft_total_proj, 2.5)
    if o25_prob >= 55.0:
        return 2.5, f"DW {dw_side} & Over 2.5 FT", o25_prob, o15_prob, o25_prob
    if o15_prob >= 70.0:
        return 1.5, f"Over 1.5-2.5 Lean (O1.5 {o15_prob:.0f}%)", o15_prob, o15_prob, o25_prob
    return 1.5, f"Watch O1.5 ({o15_prob:.0f}%)", o15_prob, o15_prob, o25_prob


def _half_step(val: float) -> float:
    return max(0.5, math.floor(val) + 0.5)


def compute_rank_score(row: dict, history_backed: bool = False) -> float:
    overall = float(row.get("overall_conf") or 0.0)
    idx_mag = min(abs(float(row.get("matrix_index") or 0.0)), 25.0)
    ft_edge = max(-1.5, min(2.5, float(row.get("ft_total_proj") or 0.0) - FIXED_FT_LINE))
    p1 = float(row.get("prob_1") or 0.0)
    px = float(row.get("prob_x") or 0.0)
    p2 = float(row.get("prob_2") or 0.0)
    decisive_spread = max(0.0, max(p1, p2) - px)
    history_bonus = 12.0 if history_backed else 0.0
    return round(
        overall
        + history_bonus
        + (idx_mag * 0.85)
        + (ft_edge * 4.5)
        + (decisive_spread * 0.15),
        4,
    )


def compute_side_potential_ft_over(
    ft_line: float | None,
    matrix_index: float | None,
    prob_own: float | None,
    prob_opp: float | None,
    is_home: bool,
) -> str:
    if ft_line is None:
        return ""
    base_side = float(ft_line) / 2.0
    idx = float(matrix_index or 0.0)
    p_own = float(prob_own or 40.0)
    p_opp = float(prob_opp or 40.0)
    prob_edge = (p_own - p_opp) / 100.0
    signed_idx = idx if is_home else -idx
    adj_proj = max(0.4, base_side + (signed_idx * 0.035) + (prob_edge * 0.45))
    safe_line = 1.5 if adj_proj >= 1.85 else 0.5
    over_prob = poisson_over_prob(adj_proj * 2.0, safe_line + 1.0) if safe_line == 1.5 else poisson_over_prob(adj_proj, safe_line)
    return f"O {safe_line:.1f} ({over_prob:.0f}%)"
```[cite: 6]

### `adapters/football_data_org.py`
```python
import csv
import io
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

FOOTBALL_DATA_BASE_URL = "https://api.football-data.org/v4"

CSV_HEADERS = [
    "game_id", "game_date", "country", "league_name", "fixture",
    "home_team", "away_team", "status_short", "matrix_index",
    "prob_1", "prob_x", "prob_2", "ft_line", "ft_pick", "ft_conf",
]


def _map_status(fd_status: str) -> str:
    s = (fd_status or "").upper()
    return {"SCHEDULED": "NS", "TIMED": "NS", "FINISHED": "FT", "IN_PLAY": "LIVE", "PAUSED": "LIVE"}.get(s, s or "NS")


def _fetch_matches(token: str, date_from: str | None = None, date_to: str | None = None, status: str | None = None, competitions: str | None = None) -> dict[str, Any]:
    params: dict[str, str] = {}
    if date_from: params["dateFrom"] = date_from
    if date_to: params["dateTo"] = date_to
    if status: params["status"] = status
    if competitions: params["competitions"] = competitions
    url = f"{FOOTBALL_DATA_BASE_URL}/matches"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"X-Auth-Token": token, "Accept": "application/json", "User-Agent": "global-pitch-matrix-lab/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"football-data.org HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')}") from exc


def fetch_football_data_csv(token: str | None = None, days_ahead: int = 2, status: str = "SCHEDULED,TIMED", competitions: str | None = None) -> tuple[bytes, int]:
    api_token = (token or os.getenv("FOOTBALL_DATA_TOKEN", "")).strip()
    if not api_token:
        raise ValueError("Missing FOOTBALL_DATA_TOKEN environment variable.")
    now_utc = datetime.now(timezone.utc).date()
    data = _fetch_matches(api_token, now_utc.isoformat(), (now_utc + timedelta(days=max(1, days_ahead) + 1)).isoformat(), status, competitions)
    matches = data.get("matches") or []
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_HEADERS)
    writer.writeheader()
    for m in matches:
        home = (m.get("homeTeam") or {}).get("shortName") or (m.get("homeTeam") or {}).get("name") or "Home"
        away = (m.get("awayTeam") or {}).get("shortName") or (m.get("awayTeam") or {}).get("name") or "Away"
        writer.writerow({
            "game_id": m.get("id", ""),
            "game_date": (m.get("utcDate") or "")[:10],
            "country": (m.get("area") or {}).get("name") or "Unknown",
            "league_name": (m.get("competition") or {}).get("name") or "Unknown",
            "fixture": f"{home} vs {away}",
            "home_team": home,
            "away_team": away,
            "status_short": _map_status(m.get("status", "")),
            "matrix_index": "0.00",
            "prob_1": "34",
            "prob_x": "33",
            "prob_2": "33",
            "ft_line": "O1.5-O2.5",
            "ft_pick": "Pending Odds",
            "ft_conf": "0",
        })
    return buf.getvalue().encode("utf-8"), len(matches)
```[cite: 12]

### `seed_qualified_leagues.py`
```python
import os
from collections import defaultdict
import psycopg

CSV_PATH = os.getenv("LEDGER_CSV", "pitch_matrix_ledger.csv")
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DB_SCHEMA = os.getenv("DB_SCHEMA", "pitch_matrix").strip() or "pitch_matrix"

MIN_FT_MATCHES = int(os.getenv("MIN_FT_MATCHES", "2"))
MIN_AVG_GOALS = float(os.getenv("MIN_AVG_GOALS", "1.2"))
MAX_AVG_GOALS = float(os.getenv("MAX_AVG_GOALS", "2.5"))
INCLUDE_OVER_25 = os.getenv("INCLUDE_OVER_25", "true").lower() == "true"

UPSERT_SQL = """
    INSERT INTO public.qualified_leagues (
        country, league_name, ft_matches, avg_ft_goals, avg_h1_goals,
        over_25_rate, h1_win_rate, ft_win_rate, matrix_tier, updated_at
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
    ON CONFLICT (country, league_name) DO UPDATE SET
        ft_matches = EXCLUDED.ft_matches,
        avg_ft_goals = EXCLUDED.avg_ft_goals,
        avg_h1_goals = EXCLUDED.avg_h1_goals,
        over_25_rate = EXCLUDED.over_25_rate,
        h1_win_rate = EXCLUDED.h1_win_rate,
        ft_win_rate = EXCLUDED.ft_win_rate,
        matrix_tier = EXCLUDED.matrix_tier,
        updated_at = NOW();
"""


def _classify_tier(avg_ft: float) -> str | None:
    if MIN_AVG_GOALS <= avg_ft <= MAX_AVG_GOALS:
        return "BAND_1_2_TO_2_5"
    if INCLUDE_OVER_25 and avg_ft > MAX_AVG_GOALS:
        return "HIGH_OVER_2_5"
    return None


def _build_rows_from_stats(stats_iter) -> list[tuple]:
    rows = []
    for (country, league_name), s in stats_iter:
        n = s["ft_matches"]
        if n < MIN_FT_MATCHES:
            continue
        avg_ft = round(s["ft_goal_sum"] / n, 2)
        tier = _classify_tier(avg_ft)
        if not tier:
            continue
        avg_h1 = round(s["h1_goal_sum"] / s["h1_count"], 2) if s["h1_count"] > 0 else None
        rows.append((
            country, league_name, n, avg_ft, avg_h1,
            round(100.0 * s["over_25_count"] / n, 1),
            round(100.0 * s["h1_wins"] / n, 1),
            round(100.0 * s["ft_wins"] / n, 1),
            tier,
        ))
    return rows


def refresh_qualified_leagues_from_db(conn) -> int:
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT
                country, league_name,
                COUNT(*)::int AS ft_matches,
                COALESCE(SUM(actual_ft_total), 0)::double precision AS ft_goal_sum,
                COALESCE(SUM(actual_h1_total), 0)::double precision AS h1_goal_sum,
                COUNT(actual_h1_total)::int AS h1_count,
                SUM(CASE WHEN actual_ft_total > 2.5 THEN 1 ELSE 0 END)::int AS over_25_count,
                SUM(CASE WHEN h1_result = 'WIN' THEN 1 ELSE 0 END)::int AS h1_wins,
                SUM(CASE WHEN ft_result = 'WIN' THEN 1 ELSE 0 END)::int AS ft_wins
            FROM {DB_SCHEMA}.prediction_ledger
            WHERE status_short = 'FT' AND actual_ft_total IS NOT NULL
            GROUP BY country, league_name
            HAVING COUNT(*) >= %s
        """, (MIN_FT_MATCHES,))
        raw = cur.fetchall()
    buckets = {
        (c, l): {
            "ft_matches": int(n), "ft_goal_sum": float(fs), "h1_goal_sum": float(hs),
            "h1_count": int(hc), "over_25_count": int(o25), "h1_wins": int(h1w), "ft_wins": int(ftw),
        }
        for c, l, n, fs, hs, hc, o25, h1w, ftw in raw
    }
    rows = _build_rows_from_stats(buckets.items())
    with conn.cursor() as cur:
        cur.execute("DELETE FROM public.qualified_leagues")
        if rows:
            cur.executemany(UPSERT_SQL, rows)
    return len(rows)
