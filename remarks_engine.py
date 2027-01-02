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
