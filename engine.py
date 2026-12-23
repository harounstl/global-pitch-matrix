"""
Safe-side Halftime (1H Over 0.5), Direct Win (1 / 2), and Full-Time (Over 2.5 FT)
prediction engine for global football (men's only; Japan & Australia blocked).
Skips fixtures that fail the matrix requirements and captures passing records
immediately on sync.
Maintains a rolling 24h ACTIVE_24H slate and persistent ARCHIVE snapshots
(weekly, monthly, yearly) for football investigation.
Never treats missing/None half values as 0 goals.
"""
from datetime import datetime, timezone
import hashlib
import math
import os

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

# Fixed matrix lines
FIXED_H1_LINE = 0.5
FIXED_FT_LINE = 2.5

# Seeded/demo fixture ID range to exclude from live ledger & snapshots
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


def _half_step(val: float) -> float:
    return max(0.5, math.floor(val) + 0.5)


def compute_rank_score(row: dict, history_backed: bool = False) -> float:
    """
    Composite score for Top 5 / Top 10 / Overall ranking so ties in flat
    prematch ft_conf still separate fixtures by index, goal edge, and 1X2 spread.
    """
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

    adj_proj = base_side + (signed_idx * 0.035) + (prob_edge * 0.45)
    safe_line = 1.5 if adj_proj >= 1.85 else 0.5
    over_prob = 52.0 + (adj_proj - safe_line) * 24.0 + (prob_edge * 12.0)
    over_prob = round(max(38.0, min(88.0, over_prob)), 1)
    return f"O {safe_line:.1f} ({over_prob:.0f}%)"


def _team_recent(conn, team_id: int, before_date: str, limit: int = 8):
    rows = conn.execute(
        """
        SELECT * FROM games
        WHERE status_short = 'FT'
          AND game_date < ?
          AND (home_team_id = ? OR away_team_id = ?)
        ORDER BY game_date DESC
        LIMIT ?
        """,
        (before_date, team_id, team_id, limit),
    ).fetchall()

    h1_for, h1_ag = [], []
    ft_for, ft_ag = [], []
    margins = []
    recent_list = []

    for r in rows:
        if _is_demo_game_id(r["game_id"]) or is_restricted_fixture(
            r["country"], r["league_name"], r["home_team_name"], r["away_team_name"], r["league_id"]
        ):
            continue
        is_home = r["home_team_id"] == team_id
        hq1, hq2, htot = r["home_q1"], r["home_q2"], r["home_total"]
        aq1, aq2, atot = r["away_q1"], r["away_q2"], r["away_total"]

        goals_for = htot if is_home else atot
        goals_ag = atot if is_home else htot

        if goals_for is not None and goals_ag is not None:
            ft_for.append(goals_for)
            ft_ag.append(goals_ag)
            margins.append(goals_for - goals_ag)
            won = goals_for > goals_ag
            recent_list.append({
                "game_id": r["game_id"],
                "date_short": (r["game_date"] or "")[8:10] + "." + (r["game_date"] or "")[5:7] + ".",
                "venue": "H" if is_home else "A",
                "opponent": r["away_team_name"] if is_home else r["home_team_name"],
                "pts_for": goals_for,
                "pts_ag": goals_ag,
                "score_str": f"{goals_for}:{goals_ag}",
                "won": won,
            })

        if None not in (hq1, aq1):
            h_1h = hq1 + (hq2 or 0)
            a_1h = aq1 + (aq2 or 0)
            if is_home:
                h1_for.append(h_1h)
                h1_ag.append(a_1h)
            else:
                h1_for.append(a_1h)
                h1_ag.append(h_1h)

    return {
        "n": len(recent_list),
        "h1_for": h1_for,
        "h1_ag": h1_ag,
        "ft_for": ft_for,
        "ft_ag": ft_ag,
        "margins": margins,
        "recent_8": recent_list,
    }


def _h2h_last5(conn, home_id: int, away_id: int, before_date: str):
    rows = conn.execute(
        """
        SELECT * FROM games
        WHERE status_short = 'FT'
          AND game_date < ?
          AND ((home_team_id = ? AND away_team_id = ?)
            OR (home_team_id = ? AND away_team_id = ?))
        ORDER BY game_date DESC
        LIMIT 5
        """,
        (before_date, home_id, away_id, away_id, home_id),
    ).fetchall()

    h1_h, h1_a, ft_h, ft_a = [], [], [], []
    n_valid = 0
    for r in rows:
        if _is_demo_game_id(r["game_id"]) or is_restricted_fixture(
            r["country"], r["league_name"], r["home_team_name"], r["away_team_name"], r["league_id"]
        ):
            continue
        n_valid += 1
        hq1, hq2, htot = r["home_q1"], r["home_q2"], r["home_total"]
        aq1, aq2, atot = r["away_q1"], r["away_q2"], r["away_total"]

        if htot is not None and atot is not None:
            if r["home_team_id"] == home_id:
                ft_h.append(htot)
                ft_a.append(atot)
            else:
                ft_h.append(atot)
                ft_a.append(htot)

        if None not in (hq1, aq1):
            h_1h = hq1 + (hq2 or 0)
            a_1h = aq1 + (aq2 or 0)
            if r["home_team_id"] == home_id:
                h1_h.append(h_1h)
                h1_a.append(a_1h)
            else:
                h1_h.append(a_1h)
                h1_a.append(h_1h)

    return {"n": n_valid, "h1_h": h1_h, "h1_a": h1_a, "ft_h": ft_h, "ft_a": ft_a}


def _league_avg_totals(conn, league_id, league_name: str, before_date: str):
    rows = conn.execute(
        """
        SELECT game_id, country, league_id, league_name, home_team_name, away_team_name, home_total, away_total
        FROM games
        WHERE status_short = 'FT'
          AND game_date < ?
          AND (league_id = ? OR league_name = ?)
          AND home_total IS NOT NULL AND away_total IS NOT NULL
        ORDER BY game_date DESC
        LIMIT 80
        """,
        (before_date, league_id, league_name),
    ).fetchall()
    valid = [
        r for r in rows
        if not _is_demo_game_id(r["game_id"]) and not is_restricted_fixture(
            r["country"], r["league_name"], r["home_team_name"], r["away_team_name"], r["league_id"]
        )
    ]
    if not valid:
        return PREMATCH_BASE_GOALS, PREMATCH_BASE_GOALS, 0
    return (
        round(_mean([r["home_total"] for r in valid]), 2),
        round(_mean([r["away_total"] for r in valid]), 2),
        len(valid),
    )


def _team_prior_offset(team_name: str, scale: float = 0.25) -> float:
    digest = hashlib.md5((team_name or "").strip().lower().encode("utf-8")).digest()
    norm = (digest[0] / 255.0) * 2.0 - 1.0
    return round(norm * scale, 2)


def _clamp_baseline_probs(p_1: int, p_x: int, p_2: int):
    rem = max(0, 100 - p_x)
    c_1 = max(BASELINE_PROB_MIN, min(BASELINE_PROB_MAX, int(p_1)))
    c_2 = max(BASELINE_PROB_MIN, min(BASELINE_PROB_MAX, int(p_2)))
    total = c_1 + c_2
    if total != rem and total > 0:
        c_1 = int(round((c_1 / total) * rem))
        c_2 = max(1, rem - c_1)
        diff = rem - (c_1 + c_2)
        if c_1 >= c_2:
            c_1 += diff
        else:
            c_2 += diff
    return c_1, p_x, c_2


def _over_confidence(projected_total: float, line: float, std_val: float, sample_n: int, scale: float) -> float:
    cushion_edge = max(0.0, projected_total - line)
    base = 52.0 + (cushion_edge / max(std_val, 0.5)) * scale
    sample_penalty = max(0.0, (5 - sample_n) * 3.0)
    return round(max(45.0, min(94.0, base - sample_penalty)), 1)


def _project_side_ft(team_ft_for, opp_ft_ag, h2h_goals, is_home: bool, w_h2h: float):
    adv = HOME_ADV_FT if is_home else 0.0
    has_team = len(team_ft_for) > 0
    has_opp = len(opp_ft_ag) > 0
    has_h2h = len(h2h_goals) > 0
    if not has_team and not has_opp and not has_h2h:
        return None
    if has_team and has_opp:
        base_form = (_mean(team_ft_for) + _mean(opp_ft_ag)) / 2.0 + adv
    elif has_team:
        base_form = _mean(team_ft_for) + adv
    elif has_opp:
        base_form = _mean(opp_ft_ag) + adv
    else:
        return round(_mean(h2h_goals), 2)
    if not has_h2h:
        return round(base_form, 2)
    eff_w_h2h = max(w_h2h, 0.5) if not (has_team and has_opp) else w_h2h
    return round((1.0 - eff_w_h2h) * base_form + eff_w_h2h * _mean(h2h_goals), 2)


def _compute_matrix_metrics(h_data: dict, a_data: dict, ft_h_proj: float, ft_a_proj: float, h2h_data: dict | None = None):
    h2h_data = h2h_data or {"n": 0, "ft_h": [], "ft_a": []}
    h_margins = h_data["margins"][:5]
    a_margins = a_data["margins"][:5]
    h_form = round(_mean(h_margins) * 2.2, 2) if h_margins else 0.0
    a_form = round(_mean(a_margins) * 2.2, 2) if a_margins else 0.0
    h_power = round((ft_h_proj - 1.35) * 6.5 + h_form * 0.4, 2)
    a_power = round((ft_a_proj - 1.35) * 6.5 + a_form * 0.4, 2)

    raw_index = ((ft_h_proj - ft_a_proj) * 6.2) + ((h_form - a_form) * 0.85)
    matrix_index = round(max(-45.0, min(45.0, raw_index)), 2)

    goal_diff = ft_h_proj - ft_a_proj
    p_x = int(round(max(16.0, min(33.0, 31.0 - abs(goal_diff) * 7.5))))
    p_home_raw = _norm_cdf(goal_diff, mean=0.0, std=1.15)
    p_away_raw = 1.0 - p_home_raw

    rem = max(0, 100 - p_x)
    denom = max(1e-6, p_home_raw + p_away_raw)
    p_1 = int(round((p_home_raw / denom) * rem))
    p_2 = max(1, rem - p_1)
    diff_100 = 100 - (p_1 + p_x + p_2)
    if p_1 >= p_2:
        p_1 += diff_100
    else:
        p_2 += diff_100

    return {
        "matrix_index": matrix_index,
        "prob_1": p_1,
        "prob_x": p_x,
        "prob_2": p_2,
        "calc_form_home": h_form,
        "calc_form_away": a_form,
        "team_power_home": h_power,
        "team_power_away": a_power,
        "total_line_default": _half_step(ft_h_proj + ft_a_proj),
        "home_line_default": _half_step(ft_h_proj),
        "away_line_default": _half_step(ft_a_proj),
    }


def _baseline_prematch_metrics(conn, game_row, h8: dict, a8: dict, h2h: dict):
    league_h, league_a, league_n = _league_avg_totals(conn, game_row["league_id"], game_row["league_name"], game_row["game_date"])
    h_off = _team_prior_offset(game_row["home_team_name"], scale=0.25)
    a_off = _team_prior_offset(game_row["away_team_name"], scale=0.25)
    h_blend = min(1.0, h8["n"] / float(MIN_HISTORY_MATCHES))
    a_blend = min(1.0, a8["n"] / float(MIN_HISTORY_MATCHES))

    h_base = league_h + h_off + HOME_ADV_FT * 0.5
    a_base = league_a + a_off - HOME_ADV_FT * 0.25
    ft_h_proj = (
        (1.0 - h_blend) * h_base + h_blend * ((_mean(h8["ft_for"][:5]) + _mean(a8["ft_ag"][:5])) / 2.0 + HOME_ADV_FT * 0.6)
        if (h8["n"] > 0 and a8["n"] > 0) else h_base
    )
    ft_a_proj = (
        (1.0 - a_blend) * a_base + a_blend * ((_mean(a8["ft_for"][:5]) + _mean(h8["ft_ag"][:5])) / 2.0)
        if (h8["n"] > 0 and a8["n"] > 0) else a_base
    )
    ft_h_proj = round(max(0.45, min(3.40, ft_h_proj)), 2)
    ft_a_proj = round(max(0.45, min(3.40, ft_a_proj)), 2)

    metrics = _compute_matrix_metrics(
        {"margins": h8["margins"][:5] or [h_off * 1.4]},
        {"margins": a8["margins"][:5] or [a_off * 1.4]},
        ft_h_proj, ft_a_proj, h2h,
    )
    metrics["matrix_index"] = round(max(-BASELINE_INDEX_CAP, min(BASELINE_INDEX_CAP, metrics["matrix_index"])), 2)
    p_1, p_x, p_2 = _clamp_baseline_probs(metrics["prob_1"], metrics["prob_x"], metrics["prob_2"])
    metrics.update({"prob_1": p_1, "prob_x": p_x, "prob_2": p_2})

    ft_total = round(ft_h_proj + ft_a_proj, 2)
    ft_line = FIXED_FT_LINE
    h1_total = round(ft_total * 0.45, 2)
    h1_line = FIXED_H1_LINE
    sample_n = min(h8["n"], a8["n"])
    ft_conf = round(min(68.0, 50.0 + sample_n * 3.5), 1)
    h1_conf = round(max(45.0, ft_conf - 3.0), 1)

    home_pot = compute_side_potential_ft_over(ft_line, metrics["matrix_index"], p_1, p_2, is_home=True)
    away_pot = compute_side_potential_ft_over(ft_line, metrics["matrix_index"], p_2, p_1, is_home=False)
    dw_side = "1" if p_1 >= p_2 else "2"

    return {
        "h1_home_proj": round(ft_h_proj * 0.45, 2), "h1_away_proj": round(ft_a_proj * 0.45, 2),
        "h1_total_proj": h1_total, "h1_line": h1_line, "h1_pick": "Over 0.5 HT",
        "h1_conf": h1_conf, "h1_available": 0, "ft_home_proj": ft_h_proj, "ft_away_proj": ft_a_proj,
        "ft_total_proj": ft_total, "ft_line": ft_line, "ft_pick": f"DW {dw_side} & Over 2.5 FT",
        "ft_conf": ft_conf, "overall_conf": round(0.4 * h1_conf + 0.6 * ft_conf, 1),
        "home_potential_ft_over": home_pot, "away_potential_ft_over": away_pot,
        "h2h_sample": h2h["n"], "home_last5_sample": min(5, h8["n"]), "away_last5_sample": min(5, a8["n"]),
        "league_history_sample": league_n, **metrics,
    }


def _ensure_ledger_columns(conn):
    if getattr(conn, "is_postgres", False):
        for col_name in ("home_potential_ft_over", "away_potential_ft_over", "remarks"):
            conn.execute(
                f"ALTER TABLE prediction_ledger ADD COLUMN IF NOT EXISTS {col_name} TEXT"
            )
        return

    cols = {row[1] for row in conn.execute("PRAGMA table_info(prediction_ledger)").fetchall()}
    for col_name in ("home_potential_ft_over", "away_potential_ft_over", "remarks"):
        if col_name not in cols:
            conn.execute(f"ALTER TABLE prediction_ledger ADD COLUMN {col_name} TEXT")


def _ensure_snapshot_table(conn):
    if getattr(conn, "is_postgres", False):
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS investigation_snapshots (
                snapshot_id BIGSERIAL PRIMARY KEY,
                game_id BIGINT NOT NULL,
                captured_window_utc TEXT NOT NULL,
                period_week TEXT NOT NULL,
                period_month TEXT NOT NULL,
                period_year INTEGER NOT NULL,
                bucket TEXT NOT NULL DEFAULT 'ACTIVE_24H',
                game_date TEXT,
                league_name TEXT,
                country TEXT,
                home_team TEXT,
                away_team TEXT,
                h1_pick TEXT,
                ft_pick TEXT,
                matrix_index REAL,
                overall_conf REAL,
                remarks TEXT,
                status_short TEXT,
                actual_h1_total INTEGER,
                actual_ft_total INTEGER,
                h1_result TEXT DEFAULT 'PENDING',
                ft_result TEXT DEFAULT 'PENDING',
                settled_at TEXT,
                created_at TEXT NOT NULL,
                UNIQUE (game_id, captured_window_utc)
            )
            """
        )
    else:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS investigation_snapshots (
                snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                game_id INTEGER NOT NULL,
                captured_window_utc TEXT NOT NULL,
                period_week TEXT NOT NULL,
                period_month TEXT NOT NULL,
                period_year INTEGER NOT NULL,
                bucket TEXT NOT NULL DEFAULT 'ACTIVE_24H',
                game_date TEXT,
                league_name TEXT,
                country TEXT,
                home_team TEXT,
                away_team TEXT,
                h1_pick TEXT,
                ft_pick TEXT,
                matrix_index REAL,
                overall_conf REAL,
                remarks TEXT,
                status_short TEXT,
                actual_h1_total INTEGER,
                actual_ft_total INTEGER,
                h1_result TEXT DEFAULT 'PENDING',
                ft_result TEXT DEFAULT 'PENDING',
                settled_at TEXT,
                created_at TEXT NOT NULL,
                UNIQUE (game_id, captured_window_utc)
            )
            """
        )

    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_inv_snapshots_period_bucket
        ON investigation_snapshots (period_year, period_month, period_week, bucket)
        """
    )


def _sync_ledger(conn, rows_to_sync: list):
    _ensure_ledger_columns(conn)
    now_str = _now_iso()

    for r in rows_to_sync:
        if _is_demo_game_id(r.get("game_id")) or is_restricted_fixture(
            r.get("country"), r.get("league_name"), r.get("home_team"), r.get("away_team"), r.get("league_id")
        ):
            continue

        home_pot = r.get("home_potential_ft_over") or compute_side_potential_ft_over(
            r.get("ft_line"), r.get("matrix_index"), r.get("prob_1"), r.get("prob_2"), is_home=True
        )
        away_pot = r.get("away_potential_ft_over") or compute_side_potential_ft_over(
            r.get("ft_line"), r.get("matrix_index"), r.get("prob_2"), r.get("prob_1"), is_home=False
        )
        remark = r.get("remarks") or ""

        existing = conn.execute(
            "SELECT game_id, ft_result FROM prediction_ledger WHERE game_id = ?",
            (r["game_id"],),
        ).fetchone()
        if not existing:
            conn.execute(
                """
                INSERT INTO prediction_ledger (
                    game_id, game_date, league_name, country, home_team, away_team,
                    h1_line, h1_pick, h1_conf, ft_line, ft_pick,
                    home_potential_ft_over, away_potential_ft_over, ft_conf,
                    matrix_index, prob_1, prob_x, prob_2,
                    h1_result, ft_result, status_short, captured_at, remarks
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 'PENDING', ?, ?, ?)
                """,
                (
                    r["game_id"], r["game_date"], r["league_name"], r["country"],
                    r["home_team"], r["away_team"], r["h1_line"], r["h1_pick"], r["h1_conf"],
                    r["ft_line"], r["ft_pick"], home_pot, away_pot, r["ft_conf"],
                    r["matrix_index"], r["prob_1"], r["prob_x"], r["prob_2"],
                    r["status_short"], now_str, remark,
                ),
            )
        elif existing["ft_result"] == "PENDING":
            conn.execute(
                """
                UPDATE prediction_ledger
                SET h1_line = ?, h1_pick = ?, h1_conf = ?, ft_line = ?, ft_pick = ?,
                    home_potential_ft_over = ?, away_potential_ft_over = ?, ft_conf = ?,
                    matrix_index = ?, prob_1 = ?, prob_x = ?, prob_2 = ?, status_short = ?, remarks = ?
                WHERE game_id = ?
                """,
                (
                    r["h1_line"], r["h1_pick"], r["h1_conf"], r["ft_line"], r["ft_pick"],
                    home_pot, away_pot, r["ft_conf"], r["matrix_index"], r["prob_1"],
                    r["prob_x"], r["prob_2"], r["status_short"], remark, r["game_id"],
                ),
            )

    pending = conn.execute(
        """
        SELECT l.game_id, l.h1_line, l.ft_line,
               g.home_q1, g.home_q2, g.away_q1, g.away_q2,
               g.home_total, g.away_total
        FROM prediction_ledger l
        JOIN games g ON g.game_id = l.game_id
        WHERE g.status_short = 'FT'
          AND l.ft_result = 'PENDING'
        """
    ).fetchall()

    for p in pending:
        if _is_demo_game_id(p["game_id"]):
            continue
        ft_tot = (
            p["home_total"] + p["away_total"]
            if None not in (p["home_total"], p["away_total"])
            else None
        )
        h1_tot = (
            p["home_q1"] + (p["home_q2"] or 0) + p["away_q1"] + (p["away_q2"] or 0)
            if None not in (p["home_q1"], p["away_q1"])
            else None
        )
        ft_res = "PENDING"
        if ft_tot is not None and p["ft_line"] is not None:
            ft_res = "WIN" if ft_tot > p["ft_line"] else ("PUSH" if ft_tot == p["ft_line"] else "LOSS")

        h1_res = "PENDING"
        if h1_tot is not None and p["h1_line"] is not None:
            h1_res = "WIN" if h1_tot > p["h1_line"] else ("PUSH" if h1_tot == p["h1_line"] else "LOSS")

        conn.execute(
            """
            UPDATE prediction_ledger
            SET actual_h1_total = ?,
                actual_ft_total = ?,
                actual_home_total = ?,
                actual_away_total = ?,
                h1_result = ?,
                ft_result = ?,
                status_short = 'FT',
                settled_at = ?
            WHERE game_id = ?
            """,
            (h1_tot, ft_tot, p["home_total"], p["away_total"], h1_res, ft_res, now_str, p["game_id"]),
        )


def _sync_snapshots(conn, rows_to_sync: list):
    _ensure_snapshot_table(conn)
    now_dt = datetime.now(timezone.utc)
    now_str = _now_iso()
    window_day = now_dt.strftime("%Y-%m-%d")

    for r in rows_to_sync:
        if _is_demo_game_id(r.get("game_id")) or is_restricted_fixture(
            r.get("country"), r.get("league_name"), r.get("home_team"), r.get("away_team"), r.get("league_id")
        ):
            continue

        game_dt = _parse_utc_dt(r.get("game_date")) or now_dt
        iso_year, iso_week, _ = game_dt.isocalendar()
        period_week = f"{iso_year}-W{iso_week:02d}"
        period_month = game_dt.strftime("%Y-%m")
        period_year = int(iso_year)

        age_hours = abs((now_dt - game_dt).total_seconds()) / 3600.0
        status_short = r.get("status_short") or "NS"
        bucket = "ARCHIVE" if (age_hours > 24.0 or status_short == "FT") else "ACTIVE_24H"

        params = (
            r["game_id"], window_day, period_week, period_month, period_year, bucket,
            r.get("game_date"), r.get("league_name"), r.get("country"),
            r.get("home_team"), r.get("away_team"), r.get("h1_pick"), r.get("ft_pick"),
            r.get("matrix_index"), r.get("overall_conf"), r.get("remarks") or "",
            status_short, now_str,
        )

        if getattr(conn, "is_postgres", False):
            conn.execute(
                """
                INSERT INTO investigation_snapshots (
                    game_id, captured_window_utc, period_week, period_month, period_year, bucket,
                    game_date, league_name, country, home_team, away_team, h1_pick, ft_pick,
                    matrix_index, overall_conf, remarks, status_short, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (game_id, captured_window_utc) DO UPDATE SET
                    bucket = EXCLUDED.bucket,
                    status_short = EXCLUDED.status_short,
                    remarks = EXCLUDED.remarks
                """,
                params,
            )
        else:
            conn.execute(
                """
                INSERT INTO investigation_snapshots (
                    game_id, captured_window_utc, period_week, period_month, period_year, bucket,
                    game_date, league_name, country, home_team, away_team, h1_pick, ft_pick,
                    matrix_index, overall_conf, remarks, status_short, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(game_id, captured_window_utc) DO UPDATE SET
                    bucket = excluded.bucket,
                    status_short = excluded.status_short,
                    remarks = excluded.remarks
                """,
                params,
            )

    cutoff_ts = now_dt.timestamp() - 86400
    stale_rows = conn.execute(
        "SELECT snapshot_id, game_date, status_short FROM investigation_snapshots WHERE bucket = 'ACTIVE_24H'"
    ).fetchall()
    for s in stale_rows:
        s_dt = _parse_utc_dt(s["game_date"])
        if s["status_short"] == "FT" or (s_dt and s_dt.timestamp() < cutoff_ts):
            conn.execute(
                "UPDATE investigation_snapshots SET bucket = 'ARCHIVE' WHERE snapshot_id = ?",
                (s["snapshot_id"],),
            )

    settled = conn.execute(
        """
        SELECT game_id, actual_h1_total, actual_ft_total, h1_result, ft_result, settled_at
        FROM prediction_ledger
        WHERE ft_result != 'PENDING'
        """
    ).fetchall()
    for row in settled:
        if _is_demo_game_id(row["game_id"]):
            continue
        conn.execute(
            """
            UPDATE investigation_snapshots
            SET status_short = 'FT',
                actual_h1_total = COALESCE(actual_h1_total, ?),
                actual_ft_total = COALESCE(actual_ft_total, ?),
                h1_result = CASE WHEN h1_result = 'PENDING' THEN ? ELSE h1_result END,
                ft_result = CASE WHEN ft_result = 'PENDING' THEN ? ELSE ft_result END,
                settled_at = COALESCE(settled_at, ?)
            WHERE game_id = ?
            """,
            (
                row["actual_h1_total"], row["actual_ft_total"],
                row["h1_result"], row["ft_result"], row["settled_at"] or now_str,
                row["game_id"],
            ),
        )


def compute_predictions() -> list:
    init_db()
    conn = get_conn()
    try:
        fixtures = conn.execute("SELECT * FROM games WHERE status_short != 'FT' ORDER BY game_date ASC").fetchall()
        allow_api = os.getenv("REMARKS_API_LOOKUP", "0") == "1"

        history_backed, baseline_rows, ledger_candidates = [], [], []
        for f in fixtures:
            if _is_demo_game_id(f["game_id"]) or is_restricted_fixture(
                f["country"], f["league_name"], f["home_team_name"], f["away_team_name"], f["league_id"]
            ):
                continue

            hid, aid = f["home_team_id"], f["away_team_id"]
            h8 = _team_recent(conn, hid, f["game_date"], limit=8)
            a8 = _team_recent(conn, aid, f["game_date"], limit=8)
            h2h = _h2h_last5(conn, hid, aid, f["game_date"])
            has_full_history = h8["n"] >= MIN_HISTORY_MATCHES and a8["n"] >= MIN_HISTORY_MATCHES
            w_h2h = 0.40 if h2h["n"] >= 3 else (0.25 if h2h["n"] >= 1 else 0.0)
            ft_h_proj = _project_side_ft(h8["ft_for"][:5], a8["ft_ag"][:5], h2h["ft_h"], True, w_h2h)
            ft_a_proj = _project_side_ft(a8["ft_for"][:5], h8["ft_ag"][:5], h2h["ft_a"], False, w_h2h)

            if not has_full_history or ft_h_proj is None or ft_a_proj is None:
                baseline_metrics = _baseline_prematch_metrics(conn, f, h8, a8, h2h)
                row = {
                    "game_id": f["game_id"], "league_id": f["league_id"],
                    "league_name": f["league_name"], "country": f["country"],
                    "home_team_id": hid, "away_team_id": aid,
                    "home_team": f["home_team_name"], "away_team": f["away_team_name"],
                    "game_date": f["game_date"], "status_short": f["status_short"],
                    "rank_tier": "PREMATCH", **baseline_metrics,
                }
                gate = evaluate_fixture_gate(
                    conn, row, row["home_potential_ft_over"], row["away_potential_ft_over"], allow_api_lookup=allow_api
                )
                row["blocked"] = gate["blocked"]
                row["remarks"] = gate["remarks"]
                row["_rank_score"] = compute_rank_score(row, history_backed=False)
                ledger_candidates.append(row)
                if not gate["blocked"]:
                    baseline_rows.append(row)
                continue

            ft_total = round(ft_h_proj + ft_a_proj, 2)
            ft_line = FIXED_FT_LINE
            ft_conf = _over_confidence(ft_total, ft_line, (_std(h8["ft_for"][:5]) + _std(a8["ft_ag"][:5])) / 2.0, min(h8["n"], a8["n"]), 14.0)
            h1_available = int(len(h8["h1_for"][:5]) >= 3 and len(a8["h1_for"][:5]) >= 3)
            h1_total = round(ft_total * 0.45, 2)
            h1_line = FIXED_H1_LINE
            h1_conf = round(max(45.0, ft_conf - 6.0), 1)
            matrix_metrics = _compute_matrix_metrics(h8, a8, ft_h_proj, ft_a_proj, h2h)
            dw_side = "1" if matrix_metrics["prob_1"] >= matrix_metrics["prob_2"] else "2"
            home_pot = compute_side_potential_ft_over(ft_line, matrix_metrics["matrix_index"], matrix_metrics["prob_1"], matrix_metrics["prob_2"], True)
            away_pot = compute_side_potential_ft_over(ft_line, matrix_metrics["matrix_index"], matrix_metrics["prob_2"], matrix_metrics["prob_1"], False)

            row = {
                "game_id": f["game_id"], "league_id": f["league_id"],
                "league_name": f["league_name"], "country": f["country"],
                "home_team_id": hid, "away_team_id": aid,
                "home_team": f["home_team_name"], "away_team": f["away_team_name"],
                "game_date": f["game_date"], "status_short": f["status_short"],
                "h1_home_proj": round(ft_h_proj * 0.45, 2), "h1_away_proj": round(ft_a_proj * 0.45, 2),
                "h1_total_proj": h1_total, "h1_line": h1_line, "h1_pick": "Over 0.5 HT",
                "h1_conf": h1_conf, "h1_available": h1_available,
                "ft_home_proj": round(ft_h_proj, 2), "ft_away_proj": round(ft_a_proj, 2),
                "ft_total_proj": ft_total, "ft_line": ft_line,
                "ft_pick": f"DW {dw_side} & Over 2.5 FT", "ft_conf": ft_conf,
                "overall_conf": round(0.45 * h1_conf + 0.55 * ft_conf, 1),
                "home_potential_ft_over": home_pot, "away_potential_ft_over": away_pot,
                "h2h_sample": h2h["n"], "home_last5_sample": min(5, h8["n"]), "away_last5_sample": min(5, a8["n"]),
                **matrix_metrics,
            }
            gate = evaluate_fixture_gate(conn, row, home_pot, away_pot, allow_api_lookup=allow_api)
            row["blocked"] = gate["blocked"]
            row["remarks"] = gate["remarks"]
            row["_rank_score"] = compute_rank_score(row, history_backed=True)
            ledger_candidates.append(row)
            if not gate["blocked"]:
                history_backed.append(row)

        history_backed.sort(key=lambda x: x.get("_rank_score", 0.0), reverse=True)
        baseline_rows.sort(key=lambda x: x.get("_rank_score", 0.0), reverse=True)

        results = history_backed + baseline_rows
        for idx, r in enumerate(results):
            r["rank_tier"] = "TOP_5" if idx < 5 else ("TOP_10" if idx < 10 else "OVERALL")

        conn.execute("DELETE FROM predictions")
        if results:
            conn.executemany(
                """
                INSERT INTO predictions (
                    game_id, league_name, country, home_team, away_team, game_date, status_short,
                    h1_home_proj, h1_away_proj, h1_total_proj, h1_line, h1_pick, h1_conf, h1_available,
                    ft_home_proj, ft_away_proj, ft_total_proj, ft_line, ft_pick, ft_conf,
                    overall_conf, matrix_index, prob_1, prob_x, prob_2,
                    calc_form_home, calc_form_away, team_power_home, team_power_away,
                    total_line_default, home_line_default, away_line_default,
                    h2h_sample, home_last5_sample, away_last5_sample, rank_tier
                ) VALUES (
                    :game_id, :league_name, :country, :home_team, :away_team, :game_date, :status_short,
                    :h1_home_proj, :h1_away_proj, :h1_total_proj, :h1_line, :h1_pick, :h1_conf, :h1_available,
                    :ft_home_proj, :ft_away_proj, :ft_total_proj, :ft_line, :ft_pick, :ft_conf,
                    :overall_conf, :matrix_index, :prob_1, :prob_x, :prob_2,
                    :calc_form_home, :calc_form_away, :team_power_home, :team_power_away,
                    :total_line_default, :home_line_default, :away_line_default,
                    :h2h_sample, :home_last5_sample, :away_last5_sample, :rank_tier
                )
                """,
                results,
            )
        _sync_ledger(conn, ledger_candidates)
        _sync_snapshots(conn, ledger_candidates)
        conn.commit()
        return results
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_match_detail(game_id: int) -> dict | None:
    init_db()
    conn = get_conn()
    game = conn.execute("SELECT * FROM games WHERE game_id = ?", (game_id,)).fetchone()
    if not game:
        conn.close()
        return None

    pred = conn.execute("SELECT * FROM predictions WHERE game_id = ?", (game_id,)).fetchone()
    h8 = _team_recent(conn, game["home_team_id"], game["game_date"], limit=8)
    a8 = _team_recent(conn, game["away_team_id"], game["game_date"], limit=8)
    h2h = _h2h_last5(conn, game["home_team_id"], game["away_team_id"], game["game_date"])

    has_full_history = h8["n"] >= MIN_HISTORY_MATCHES and a8["n"] >= MIN_HISTORY_MATCHES
    history_sample_min = min(h8["n"], a8["n"])
    w_h2h = 0.40 if h2h["n"] >= 3 else (0.25 if h2h["n"] >= 1 else 0.0)

    if has_full_history:
        ft_h_proj = pred["ft_home_proj"] if pred and pred["rank_tier"] != "PREMATCH" else _project_side_ft(
            h8["ft_for"][:5], a8["ft_ag"][:5], h2h["ft_h"], True, w_h2h
        )
        ft_a_proj = pred["ft_away_proj"] if pred and pred["rank_tier"] != "PREMATCH" else _project_side_ft(
            a8["ft_for"][:5], h8["ft_ag"][:5], h2h["ft_a"], False, w_h2h
        )
        fallback_metrics = _compute_matrix_metrics(h8, a8, ft_h_proj, ft_a_proj, h2h)
        h_std = max(0.65, _std(h8["ft_for"] or h2h["ft_h"]))
        a_std = max(0.65, _std(a8["ft_for"] or h2h["ft_a"]))
        tot_std = math.sqrt(h_std ** 2 + a_std ** 2)
        under_over = {
            "total": {
                "line": FIXED_FT_LINE,
                "mean": round(ft_h_proj + ft_a_proj, 2),
                "std": round(tot_std, 2),
            },
            "home": {
                "label": game["home_team_name"],
                "line": pred["home_line_default"] if pred and pred["home_line_default"] is not None else fallback_metrics["home_line_default"],
                "mean": round(ft_h_proj, 2),
                "std": round(h_std, 2),
            },
            "away": {
                "label": game["away_team_name"],
                "line": pred["away_line_default"] if pred and pred["away_line_default"] is not None else fallback_metrics["away_line_default"],
                "mean": round(ft_a_proj, 2),
                "std": round(a_std, 2),
            },
        }
        out_index = pred["matrix_index"] if pred and pred["matrix_index"] is not None else fallback_metrics["matrix_index"]
        out_p1 = pred["prob_1"] if pred and pred["prob_1"] is not None else fallback_metrics["prob_1"]
        out_px = pred["prob_x"] if pred and pred["prob_x"] is not None else fallback_metrics["prob_x"]
        out_p2 = pred["prob_2"] if pred and pred["prob_2"] is not None else fallback_metrics["prob_2"]
        out_fh = pred["calc_form_home"] if pred and pred["calc_form_home"] is not None else fallback_metrics["calc_form_home"]
        out_fa = pred["calc_form_away"] if pred and pred["calc_form_away"] is not None else fallback_metrics["calc_form_away"]
        out_ph = pred["team_power_home"] if pred and pred["team_power_home"] is not None else fallback_metrics["team_power_home"]
        out_pa = pred["team_power_away"] if pred and pred["team_power_away"] is not None else fallback_metrics["team_power_away"]
        out_h1_pick = pred["h1_pick"] if pred else "Over 0.5 HT"
        out_h1_conf = pred["h1_conf"] if pred else None
        out_ft_line = FIXED_FT_LINE
        out_ft_pick = pred["ft_pick"] if pred else None
        out_ft_conf = pred["ft_conf"] if pred else None
        out_ov_conf = pred["overall_conf"] if pred else None
        league_n = 0
    else:
        baseline = _baseline_prematch_metrics(conn, game, h8, a8, h2h)
        out_index = baseline["matrix_index"]
        out_p1 = baseline["prob_1"]
        out_px = baseline["prob_x"]
        out_p2 = baseline["prob_2"]
        out_fh = baseline["calc_form_home"]
        out_fa = baseline["calc_form_away"]
        out_ph = baseline["team_power_home"]
        out_pa = baseline["team_power_away"]
        out_h1_pick = baseline["h1_pick"]
        out_h1_conf = baseline["h1_conf"]
        out_ft_line = FIXED_FT_LINE
        out_ft_pick = baseline["ft_pick"]
        out_ft_conf = baseline["ft_conf"]
        out_ov_conf = baseline["overall_conf"]
        league_n = baseline["league_history_sample"]
        under_over = {
            "total": {"line": FIXED_FT_LINE, "mean": baseline["ft_total_proj"], "std": PREMATCH_BASE_STD},
            "home": {"label": game["home_team_name"], "line": baseline["home_line_default"], "mean": baseline["ft_home_proj"], "std": PREMATCH_BASE_STD},
            "away": {"label": game["away_team_name"], "line": baseline["away_line_default"], "mean": baseline["ft_away_proj"], "std": PREMATCH_BASE_STD},
        }

    conn.close()

    home_pot = compute_side_potential_ft_over(out_ft_line, out_index, out_p1, out_p2, is_home=True)
    away_pot = compute_side_potential_ft_over(out_ft_line, out_index, out_p2, out_p1, is_home=False)

    return {
        "game_id": game["game_id"],
        "league_name": game["league_name"],
        "country": game["country"],
        "game_date": game["game_date"],
        "status_short": game["status_short"],
        "status_long": game["status_long"],
        "home_team_id": game["home_team_id"],
        "home_team": game["home_team_name"],
        "away_team_id": game["away_team_id"],
        "away_team": game["away_team_name"],
        "home_total": game["home_total"],
        "away_total": game["away_total"],
        "has_history": has_full_history,
        "history_sample_min": history_sample_min,
        "league_history_sample": league_n,
        "matrix_index": out_index,
        "prob_1": out_p1,
        "prob_x": out_px,
        "prob_2": out_p2,
        "calc_form_home": out_fh,
        "calc_form_away": out_fa,
        "team_power_home": out_ph,
        "team_power_away": out_pa,
        "h1_pick": out_h1_pick,
        "h1_conf": out_h1_conf,
        "ft_line": out_ft_line,
        "ft_pick": out_ft_pick,
        "ft_conf": out_ft_conf,
        "overall_conf": out_ov_conf,
        "home_potential_ft_over": home_pot,
        "away_potential_ft_over": away_pot,
        "under_over": under_over,
        "home_form_dots": [r["won"] for r in h8["recent_8"][:5]],
        "away_form_dots": [r["won"] for r in a8["recent_8"][:5]],
        "home_last8": h8["recent_8"],
        "away_last8": a8["recent_8"],
    }


if __name__ == "__main__":
    preds = compute_predictions()
    print(f"Computed {len(preds)} qualifying Over 0.5 HT / Direct Win / Over 2.5 FT predictions.")
