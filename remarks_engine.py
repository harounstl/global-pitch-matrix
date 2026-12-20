from datetime import datetime, timedelta, timezone
import json
import os

CACHE_TTL_HOURS = int(os.getenv("REMARKS_CACHE_TTL_HOURS", "18"))

# Strict football matrix thresholds (env-tunable)
MIN_LAST3_GAP_MARGIN = float(os.getenv("MIN_LAST3_GAP_MARGIN", "-0.85"))
MIN_DIRECT_WIN_PROB = float(os.getenv("MIN_DIRECT_WIN_PROB", "48.0"))
MAX_DRAW_PROB = float(os.getenv("MAX_DRAW_PROB", "27.0"))
MIN_H1_OVER05_PROJ = float(os.getenv("MIN_H1_OVER05_PROJ", "0.95"))
MIN_FT_OVER25_PROJ = float(os.getenv("MIN_FT_OVER25_PROJ", "2.65"))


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
    _ensure_cache_table(conn)
    conn.execute(
        """
        INSERT INTO remarks_cache (cache_key, payload_json, fetched_at)
        VALUES (?, ?, ?)
        ON CONFLICT(cache_key) DO UPDATE SET
            payload_json = excluded.payload_json,
            fetched_at = excluded.fetched_at
        """,
        (cache_key, json.dumps(payload), _now_utc().isoformat()),
    )


def _season_for_date(game_date: str | None) -> str:
    """Expects the 4-digit start year of the season (e.g., '2026')."""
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
    }
    _write_cache(conn, cache_key, summary)
    return summary


def _parse_line(pot_str: str | None) -> float | None:
    if not pot_str:
        return None
    parts = pot_str.replace("O", "", 1).strip().split()
    if not parts:
        return None
    try:
        return float(parts[0])
    except ValueError:
        return None


def evaluate_fixture_gate(
    conn,
    row: dict,
    home_pot: str,
    away_pot: str,
    allow_api_lookup: bool = False,
) -> dict:
    """
    Analytical football matrix gate (no bookmaker odds or secondary API lookups):
    1) Over 0.5 HT viability (h1_total_proj >= MIN_H1_OVER05_PROJ)
    2) Direct lean viability (fav_prob >= MIN_DIRECT_WIN_PROB and prob_x <= MAX_DRAW_PROB)
    3) Over 2.5 FT viability (ft_total_proj >= MIN_FT_OVER25_PROJ)
    4) Last-3 FT form guard from stored fixtures
    """
    idx = float(row.get("matrix_index") or 0.0)
    p1 = float(row.get("prob_1") or 40.0)
    px = float(row.get("prob_x") or 25.0)
    p2 = float(row.get("prob_2") or 40.0)
    h1_total_proj = float(row.get("h1_total_proj") or 0.0)
    ft_total_proj = float(row.get("ft_total_proj") or 0.0)
    ft_line = float(row.get("ft_line") or 2.5)

    favor_home = p1 >= p2
    direct_win_side = "1" if favor_home else "2"
    fav_prob = p1 if favor_home else p2
    target_pot = home_pot if favor_home else away_pot
    target_line = _parse_line(target_pot) or (ft_line / 2.0)

    h_l3 = get_team_last3_record(conn, row.get("league_id"), row.get("home_team_id"), row.get("game_date"), False)
    a_l3 = get_team_last3_record(conn, row.get("league_id"), row.get("away_team_id"), row.get("game_date"), False)
    target_l3 = h_l3 if favor_home else a_l3

    reasons = []
    blocked = False

    # 1. Over 0.5 HT check
    if h1_total_proj < MIN_H1_OVER05_PROJ:
        blocked = True
        reasons.append(f"h1_low({h1_total_proj:.2f})")

    # 2. Direct lean check
    if fav_prob < MIN_DIRECT_WIN_PROB:
        blocked = True
        reasons.append(f"weak_lean({direct_win_side}:{fav_prob:.0f}%)")
    if px > MAX_DRAW_PROB:
        blocked = True
        reasons.append(f"draw_risk(X:{px:.0f}%)")

    # 3. Over 2.5 FT check
    if ft_total_proj < MIN_FT_OVER25_PROJ:
        blocked = True
        reasons.append(f"ft_low({ft_total_proj:.2f})")

    # 4. Last-3 FT form check
    l3_tag = "L3_NONE"
    if target_l3 and target_l3.get("n", 0) > 0:
        l3_avg = float(target_l3["avg_for"])
        l3_gap = round(l3_avg - target_line, 2)
        l3_tag = f"L3({l3_avg:.2f}/{target_l3['avg_ag']:.2f},gap={l3_gap:+.2f})"
        if l3_gap <= MIN_LAST3_GAP_MARGIN:
            blocked = True
            reasons.append("last3_below_target")

    decision = "BLOCKED" if blocked else "KEEP"
    side_label = "HOME" if favor_home else "AWAY"
    tier = "MATRIX_MODEL" if not blocked else "SKIP_MATRIX"
    reason_str = ",".join(reasons) if reasons else "passed_model_gate"
    remark = (
        f"{decision}[{tier}/{side_label}] | IDX {idx:+.2f} | "
        f"LEAN:{direct_win_side}({fav_prob:.0f}%) X:{px:.0f}% | "
        f"HT:{h1_total_proj:.2f} FT:{ft_total_proj:.2f} | "
        f"MODEL_ONLY | {l3_tag} | {reason_str}"
    )
    return {
        "blocked": blocked,
        "decision": decision,
        "direct_win_side": direct_win_side,
        "remarks": remark,
    }
