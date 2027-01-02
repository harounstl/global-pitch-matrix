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
