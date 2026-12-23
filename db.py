import os
import re
import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "pitch_matrix.db"
DATABASE_URL = (
    os.getenv("DATABASE_URL")
    or os.getenv("SUPABASE_DB_URL")
    or ""
).strip()
DB_SCHEMA = re.sub(
    r"[^a-zA-Z0-9_]",
    "",
    os.getenv("DB_SCHEMA", "pitch_matrix").strip(),
) or "pitch_matrix"


def _adapt_sql(sql: str, is_postgres: bool) -> str:
    if not is_postgres:
        return sql
    adapted = sql.replace("?", "%s")
    adapted = adapted.replace("datetime('now')", "NOW()")
    adapted = re.sub(r":([a-zA-Z0-9_]+)", r"%(\1)s", adapted)
    return adapted


class _CursorWrapper:
    def __init__(self, cursor, is_postgres: bool):
        self._cursor = cursor
        self._is_postgres = is_postgres

    def execute(self, sql: str, params=()):
        q = _adapt_sql(sql, self._is_postgres)
        self._cursor.execute(q, params if params is not None else ())
        return self

    def executemany(self, sql: str, seq_of_params):
        q = _adapt_sql(sql, self._is_postgres)
        self._cursor.executemany(q, seq_of_params)
        return self

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is None or not self._is_postgres:
            return row
        cols = [d[0] for d in self._cursor.description]
        return dict(zip(cols, row))

    def fetchall(self):
        rows = self._cursor.fetchall()
        if not rows or not self._is_postgres:
            return rows
        cols = [d[0] for d in self._cursor.description]
        return [dict(zip(cols, r)) for r in rows]


class _ConnWrapper:
    def __init__(self, conn, is_postgres: bool, schema: str = "pitch_matrix"):
        self._conn = conn
        self.is_postgres = is_postgres
        self.schema = schema
        if not is_postgres:
            self._conn.row_factory = sqlite3.Row

    def cursor(self):
        return _CursorWrapper(self._conn.cursor(), self.is_postgres)

    def execute(self, sql: str, params=()):
        return self.cursor().execute(sql, params)

    def executemany(self, sql: str, seq_of_params):
        return self.cursor().executemany(sql, seq_of_params)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def _apply_postgres_schema(conn, schema: str):
    cur = conn.cursor()
    cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    cur.execute(f'SET search_path TO "{schema}", public')
    conn.commit()


def get_conn():
    if DATABASE_URL:
        try:
            import psycopg
            conn = psycopg.connect(DATABASE_URL)
            _apply_postgres_schema(conn, DB_SCHEMA)
            return _ConnWrapper(conn, True, DB_SCHEMA)
        except ImportError:
            import psycopg2
            conn = psycopg2.connect(DATABASE_URL)
            _apply_postgres_schema(conn, DB_SCHEMA)
            return _ConnWrapper(conn, True, DB_SCHEMA)
    conn = sqlite3.connect(DB_PATH)
    return _ConnWrapper(conn, False, DB_SCHEMA)


def init_db():
    conn = get_conn()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS games (
            game_id INTEGER PRIMARY KEY,
            league_id INTEGER,
            league_name TEXT,
            country TEXT,
            season TEXT,
            game_date TEXT,
            status_short TEXT,
            status_long TEXT,
            home_team_id INTEGER,
            home_team_name TEXT,
            away_team_id INTEGER,
            away_team_name TEXT,
            home_q1 INTEGER,
            home_q2 INTEGER,
            home_q3 INTEGER,
            home_q4 INTEGER,
            home_ot INTEGER,
            home_total INTEGER,
            away_q1 INTEGER,
            away_q2 INTEGER,
            away_q3 INTEGER,
            away_q4 INTEGER,
            away_ot INTEGER,
            away_total INTEGER,
            updated_at TEXT
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS predictions (
            game_id INTEGER PRIMARY KEY,
            league_name TEXT,
            country TEXT,
            home_team TEXT,
            away_team TEXT,
            game_date TEXT,
            status_short TEXT,
            h1_home_proj REAL,
            h1_away_proj REAL,
            h1_total_proj REAL,
            h1_line REAL,
            h1_pick TEXT,
            h1_conf REAL,
            h1_available INTEGER,
            ft_home_proj REAL,
            ft_away_proj REAL,
            ft_total_proj REAL,
            ft_line REAL,
            ft_pick TEXT,
            ft_conf REAL,
            overall_conf REAL,
            matrix_index REAL,
            prob_1 INTEGER,
            prob_x INTEGER,
            prob_2 INTEGER,
            calc_form_home REAL,
            calc_form_away REAL,
            team_power_home REAL,
            team_power_away REAL,
            total_line_default REAL,
            home_line_default REAL,
            away_line_default REAL,
            h2h_sample INTEGER,
            home_last5_sample INTEGER,
            away_last5_sample INTEGER,
            rank_tier TEXT
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS prediction_ledger (
            game_id INTEGER PRIMARY KEY,
            game_date TEXT,
            league_name TEXT,
            country TEXT,
            home_team TEXT,
            away_team TEXT,
            h1_line REAL,
            h1_pick TEXT,
            h1_conf REAL,
            ft_line REAL,
            ft_pick TEXT,
            home_potential_ft_over TEXT,
            away_potential_ft_over TEXT,
            ft_conf REAL,
            matrix_index REAL,
            prob_1 INTEGER,
            prob_x INTEGER,
            prob_2 INTEGER,
            actual_h1_total INTEGER,
            actual_ft_total INTEGER,
            actual_home_total INTEGER,
            actual_away_total INTEGER,
            h1_result TEXT DEFAULT 'PENDING',
            ft_result TEXT DEFAULT 'PENDING',
            status_short TEXT DEFAULT 'NS',
            captured_at TEXT,
            settled_at TEXT,
            remarks TEXT
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS remarks_cache (
            cache_key TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            fetched_at TEXT NOT NULL
        )
    """)

    if conn.is_postgres:
        conn.execute("""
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
        """)
    else:
        conn.execute("""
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
        """)

    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_inv_snapshots_period_bucket
        ON investigation_snapshots (period_year, period_month, period_week, bucket)
    """)

    conn.commit()
    conn.close()


def get_db_diagnostics() -> dict:
    conn = get_conn()
    try:
        tables = [
            "games",
            "predictions",
            "prediction_ledger",
            "remarks_cache",
            "investigation_snapshots",
        ]
        counts = {}
        for t in tables:
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {t}").fetchone()
            counts[t] = row["cnt"] if isinstance(row, dict) else row[0]
        return {
            "backend": "postgres" if conn.is_postgres else "sqlite",
            "schema": conn.schema if conn.is_postgres else "main",
            "counts": counts,
        }
    finally:
        conn.close()


def upsert_game(game: dict, conn=None):
    own_conn = conn is None
    if own_conn:
        conn = get_conn()

    conn.execute(
        """
        INSERT INTO games (
            game_id, league_id, league_name, country, season, game_date,
            status_short, status_long, home_team_id, home_team_name,
            away_team_id, away_team_name,
            home_q1, home_q2, home_q3, home_q4, home_ot, home_total,
            away_q1, away_q2, away_q3, away_q4, away_ot, away_total,
            updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(game_id) DO UPDATE SET
            league_id = EXCLUDED.league_id,
            league_name = EXCLUDED.league_name,
            country = EXCLUDED.country,
            season = EXCLUDED.season,
            game_date = EXCLUDED.game_date,
            status_short = EXCLUDED.status_short,
            status_long = EXCLUDED.status_long,
            home_team_id = EXCLUDED.home_team_id,
            home_team_name = EXCLUDED.home_team_name,
            away_team_id = EXCLUDED.away_team_id,
            away_team_name = EXCLUDED.away_team_name,
            home_q1 = EXCLUDED.home_q1,
            home_q2 = EXCLUDED.home_q2,
            home_q3 = EXCLUDED.home_q3,
            home_q4 = EXCLUDED.home_q4,
            home_ot = EXCLUDED.home_ot,
            home_total = EXCLUDED.home_total,
            away_q1 = EXCLUDED.away_q1,
            away_q2 = EXCLUDED.away_q2,
            away_q3 = EXCLUDED.away_q3,
            away_q4 = EXCLUDED.away_q4,
            away_ot = EXCLUDED.away_ot,
            away_total = EXCLUDED.away_total,
            updated_at = EXCLUDED.updated_at
        """,
        (
            game.get("game_id"),
            game.get("league_id"),
            game.get("league_name"),
            game.get("country"),
            game.get("season"),
            game.get("game_date"),
            game.get("status_short"),
            game.get("status_long"),
            game.get("home_team_id"),
            game.get("home_team_name"),
            game.get("away_team_id"),
            game.get("away_team_name"),
            game.get("home_q1"),
            game.get("home_q2"),
            game.get("home_q3"),
            game.get("home_q4"),
            game.get("home_ot"),
            game.get("home_total"),
            game.get("away_q1"),
            game.get("away_q2"),
            game.get("away_q3"),
            game.get("away_q4"),
            game.get("away_ot"),
            game.get("away_total"),
            game.get("updated_at"),
        ),
    )

    if own_conn:
        conn.commit()
        conn.close()
