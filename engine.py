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
