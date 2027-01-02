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
