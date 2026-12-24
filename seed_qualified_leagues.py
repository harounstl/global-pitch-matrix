import os
import pandas as pd
import psycopg

CSV_PATH = os.getenv("LEDGER_CSV", "pitch_matrix_ledger.csv")
DATABASE_URL = os.environ["DATABASE_URL"]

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


def build_rows_from_df(df: pd.DataFrame) -> list[tuple]:
    ft = df[(df["status_short"] == "FT") & df["actual_ft_total"].notna()].copy()
    if ft.empty:
        return []

    grouped = (
        ft.groupby(["country", "league_name"], as_index=False)
        .agg(
            ft_matches=("game_id", "count"),
            avg_ft_goals=("actual_ft_total", "mean"),
            avg_h1_goals=("actual_h1_total", "mean"),
            over_25_count=("actual_ft_total", lambda s: (s > 2.5).sum()),
            h1_wins=("h1_result", lambda s: (s == "WIN").sum()),
            ft_wins=("ft_result", lambda s: (s == "WIN").sum()),
        )
    )
    grouped = grouped[grouped["ft_matches"] >= MIN_FT_MATCHES].copy()

    rows = []
    for _, r in grouped.iterrows():
        avg_ft = round(float(r["avg_ft_goals"]), 2)
        if MIN_AVG_GOALS <= avg_ft <= MAX_AVG_GOALS:
            tier = "BAND_1_2_TO_2_5"
        elif INCLUDE_OVER_25 and avg_ft > MAX_AVG_GOALS:
            tier = "HIGH_OVER_2_5"
        else:
            continue

        n = int(r["ft_matches"])
        rows.append((
            str(r["country"]),
            str(r["league_name"]),
            n,
            avg_ft,
            None if pd.isna(r["avg_h1_goals"]) else round(float(r["avg_h1_goals"]), 2),
            round(100.0 * float(r["over_25_count"]) / n, 1),
            round(100.0 * float(r["h1_wins"]) / n, 1),
            round(100.0 * float(r["ft_wins"]) / n, 1),
            tier,
        ))
    return rows


def refresh_qualified_leagues_from_db(conn) -> int:
    """Recomputes public.qualified_leagues from settled FT rows in Postgres ledger."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT
                country,
                league_name,
                COUNT(*)::int AS ft_matches,
                AVG(actual_ft_total)::double precision AS avg_ft_goals,
                AVG(actual_h1_total)::double precision AS avg_h1_goals,
                SUM(CASE WHEN actual_ft_total > 2.5 THEN 1 ELSE 0 END)::int AS over_25_count,
                SUM(CASE WHEN h1_result = 'WIN' THEN 1 ELSE 0 END)::int AS h1_wins,
                SUM(CASE WHEN ft_result = 'WIN' THEN 1 ELSE 0 END)::int AS ft_wins
            FROM public.pitch_matrix_ledger
            WHERE status_short = 'FT'
              AND actual_ft_total IS NOT NULL
            GROUP BY country, league_name
            HAVING COUNT(*) >= %s
        """, (MIN_FT_MATCHES,))
        cols = [d.name for d in cur.description]
        raw = cur.fetchall()

    if not raw:
        return 0

    df = pd.DataFrame(raw, columns=cols)
    df["status_short"] = "FT"
    df["game_id"] = range(len(df))
    # Expand grouped counts into weighted rows or compute directly
    rows = []
    for _, r in df.iterrows():
        avg_ft = round(float(r["avg_ft_goals"]), 2)
        if MIN_AVG_GOALS <= avg_ft <= MAX_AVG_GOALS:
            tier = "BAND_1_2_TO_2_5"
        elif INCLUDE_OVER_25 and avg_ft > MAX_AVG_GOALS:
            tier = "HIGH_OVER_2_5"
        else:
            continue

        n = int(r["ft_matches"])
        rows.append((
            str(r["country"]),
            str(r["league_name"]),
            n,
            avg_ft,
            None if pd.isna(r["avg_h1_goals"]) else round(float(r["avg_h1_goals"]), 2),
            round(100.0 * float(r["over_25_count"]) / n, 1),
            round(100.0 * float(r["h1_wins"]) / n, 1),
            round(100.0 * float(r["ft_wins"]) / n, 1),
            tier,
        ))

    with conn.cursor() as cur:
        cur.execute("DELETE FROM public.qualified_leagues")
        if rows:
            cur.executemany(UPSERT_SQL, rows)
    return len(rows)


def main():
    df = pd.read_csv(CSV_PATH)
    rows = build_rows_from_df(df)

    with psycopg.connect(DATABASE_URL) as conn:
        with conn.cursor() as cur:
            if rows:
                cur.executemany(UPSERT_SQL, rows)
        conn.commit()

    print(f"Upserted {len(rows)} qualified leagues into public.qualified_leagues.")


if __name__ == "__main__":
    main()
