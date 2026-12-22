"""
Real-time & scheduled data fetcher for football-data.org API v4.
Fetches both recent finished results (for Over 2.5 FT team history) and upcoming
fixtures in minimal API calls (10 calls/min, unlimited daily quota on free tier).
Normalizes stored game_date timestamps to UTC ISO-8601 (+00:00).
"""
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests
from dotenv import load_dotenv

from db import get_conn, init_db, upsert_game
from filters import is_blocked_country, is_restricted_fixture
from mock_data import generate_mock_games

load_dotenv()

EAT_TZ = ZoneInfo("Africa/Dar_es_Salaam")
API_BASE = (
    os.getenv("FOOTBALL_DATA_BASE_URL", "https://football-data.org")
    .strip()
    .rstrip("/")
)
# Auto-correct if root domain was entered without api. subdomain or /v4 path
if API_BASE in ("https://football-data.org", "http://football-data.org"):
    API_BASE = "https://football-data.org"

API_KEY = os.getenv("FOOTBALL_DATA_KEY", "").strip()
USE_MOCK = os.getenv("USE_MOCK_DATA", "false").lower() in ("1", "true", "yes")

# football-data.org free tier allows 10 requests/minute (unlimited daily).
SYNC_DAILY_QUOTA_LIMIT = int(os.getenv("SYNC_DAILY_QUOTA_LIMIT", "5000"))
SYNC_QUOTA_STOP_PCT = float(os.getenv("SYNC_QUOTA_STOP_PCT", "90"))
QUOTA_STOP_RATIO = max(0.0, min(1.0, SYNC_QUOTA_STOP_PCT / 100.0))

EXCLUDED_COUNTRIES = {"japan", "australia"}
EXCLUDED_LEAGUE_KEYWORDS = (
    "u17", "u18", "u19", "u20", "u21", "u23",
    "youth", "reserve", "reserves", "friendly", "friendlies",
    "women", "feminine", "femenina", "frauen",
)

STATUS_MAP = {
    "FINISHED": ("FT", "Match Finished"),
    "IN_PLAY": ("LIVE", "In Play"),
    "PAUSED": ("HT", "Halftime"),
    "HALFTIME": ("HT", "Halftime"),
    "TIMED": ("NS", "Not Started"),
    "SCHEDULED": ("NS", "Not Started"),
    "POSTPONED": ("PST", "Postponed"),
    "SUSPENDED": ("SUSP", "Suspended"),
    "CANCELLED": ("CANC", "Cancelled"),
}


class QuotaGuardError(RuntimeError):
    """Raised if daily request safety threshold is exceeded."""


def _ensure_quota_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS api_quota_daily (
            day_utc TEXT PRIMARY KEY,
            calls_used INTEGER NOT NULL DEFAULT 0,
            daily_limit INTEGER NOT NULL DEFAULT 5000,
            updated_at TEXT NOT NULL
        )
        """
    )


def get_quota_status() -> dict:
    init_db()
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = get_conn()
    try:
        _ensure_quota_table(conn)
        row = conn.execute(
            "SELECT calls_used, daily_limit, updated_at FROM api_quota_daily WHERE day_utc = ?",
            (day,),
        ).fetchone()
    finally:
        conn.close()

    used = int(row["calls_used"] if row else 0)
    limit = max(int(row["daily_limit"] if row else 0), SYNC_DAILY_QUOTA_LIMIT)
    updated_at = row["updated_at"] if row else None
    ratio = (used / limit) if limit > 0 else 0.0
    pct_used = round(ratio * 100.0, 1)
    blocked = ratio >= QUOTA_STOP_RATIO
    remaining_before_guard = max(0, int(limit * QUOTA_STOP_RATIO) - used)

    return {
        "provider": "football-data.org",
        "base_url": API_BASE,
        "key_configured": bool(API_KEY),
        "day_utc": day,
        "calls_used": used,
        "daily_limit": limit,
        "pct_used": pct_used,
        "stop_pct": SYNC_QUOTA_STOP_PCT,
        "remaining_before_guard": remaining_before_guard,
        "blocked": blocked,
        "updated_at": updated_at,
    }


def _assert_quota_available() -> dict:
    status = get_quota_status()
    if status["blocked"]:
        raise QuotaGuardError(
            f"Daily API safety guard triggered ({status['calls_used']}/{status['daily_limit']})."
        )
    return status


def _record_api_call() -> dict:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    now = datetime.now(timezone.utc).isoformat()
    conn = get_conn()
    try:
        _ensure_quota_table(conn)
        row = conn.execute(
            "SELECT calls_used FROM api_quota_daily WHERE day_utc = ?",
            (day,),
        ).fetchone()
        used = int(row["calls_used"] if row else 0) + 1
        limit = SYNC_DAILY_QUOTA_LIMIT
        conn.execute(
            """
            INSERT INTO api_quota_daily (day_utc, calls_used, daily_limit, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(day_utc) DO UPDATE SET
                calls_used = EXCLUDED.calls_used,
                daily_limit = EXCLUDED.daily_limit,
                updated_at = EXCLUDED.updated_at
            """,
            (day, used, limit, now),
        )
        conn.commit()
    finally:
        conn.close()
    return get_quota_status()


def is_excluded_league(league_name: str, country: str = "") -> bool:
    c_norm = (country or "").strip().lower()
    if c_norm in EXCLUDED_COUNTRIES or is_blocked_country(c_norm):
        return True
    name_l = (league_name or "").strip().lower()
    if any(k in name_l for k in EXCLUDED_LEAGUE_KEYWORDS):
        return True
    return False


def _to_utc_iso(raw_date: str) -> str:
    if not raw_date:
        return ""
    try:
        normalized = raw_date.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except ValueError:
        return raw_date


def _parse_football_data_match(item: dict) -> dict | None:
    home_team = item.get("homeTeam") or {}
    away_team = item.get("awayTeam") or {}
    if not home_team.get("id") or not away_team.get("id"):
        return None

    comp = item.get("competition") or {}
    area = item.get("area") or {}
    season = item.get("season") or {}
    score = item.get("score") or {}
    ht = score.get("halfTime") or {}
    ft = score.get("fullTime") or {}
    et = score.get("extraTime") or {}

    raw_status = item.get("status", "SCHEDULED")
    norm_short, norm_long = STATUS_MAP.get(raw_status, (raw_status, raw_status))

    home_ft = ft.get("home")
    away_ft = ft.get("away")
    home_ht = ht.get("home")
    away_ht = ht.get("away")

    home_2h = (home_ft - home_ht) if (home_ft is not None and home_ht is not None) else None
    away_2h = (away_ft - away_ht) if (away_ft is not None and away_ht is not None) else None

    season_start = (season.get("startDate") or "")[:4]

    return {
        "game_id": int(item["id"]),
        "league_id": int(comp.get("id") or 0),
        "league_name": comp.get("name", "Unknown"),
        "country": area.get("name", ""),
        "season": season_start,
        "game_date": _to_utc_iso(item.get("utcDate", "")),
        "status_short": norm_short,
        "status_long": norm_long,
        "home_team_id": int(home_team["id"]),
        "home_team_name": home_team.get("shortName") or home_team.get("name", "Home"),
        "away_team_id": int(away_team["id"]),
        "away_team_name": away_team.get("shortName") or away_team.get("name", "Away"),
        "home_q1": home_ht,
        "home_q2": 0 if home_ht is not None else None,
        "home_q3": home_2h,
        "home_q4": 0 if home_2h is not None else None,
        "home_ot": et.get("home") or 0,
        "home_total": home_ft,
        "away_q1": away_ht,
        "away_q2": 0 if away_ht is not None else None,
        "away_q3": away_2h,
        "away_q4": 0 if away_2h is not None else None,
        "away_ot": et.get("away") or 0,
        "away_total": away_ft,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def fetch_matches_range(date_from: str, date_to: str) -> list[dict]:
    """
    Fetches all free-tier competition matches between date_from and date_to (inclusive, max 10 days)
    in ONE single API request using header X-Auth-Token.
    """
    if not API_KEY:
        raise RuntimeError("FOOTBALL_DATA_KEY is not set")
    _assert_quota_available()

    headers = {"X-Auth-Token": API_KEY}
    resp = requests.get(
        f"{API_BASE}/matches",
        headers=headers,
        params={"dateFrom": date_from, "dateTo": date_to},
        timeout=25,
    )
    if resp.status_code == 429:
        raise RuntimeError("football-data.org rate limit reached (10 calls/min). Wait 60s and retry.")
    if not resp.ok:
        raise RuntimeError(f"football-data.org HTTP {resp.status_code}: {resp.text[:300]}")
    _record_api_call()

    data = resp.json()
    parsed = []
    for item in data.get("matches", []):
        game = _parse_football_data_match(item)
        if not game:
            continue
        if is_excluded_league(game["league_name"], game["country"]):
            continue
        if is_restricted_fixture(
            game["country"],
            game["league_name"],
            game["home_team_name"],
            game["away_team_name"],
            game["league_id"],
        ):
            continue
        parsed.append(game)
    return parsed


def _purge_stale_other_api_games(valid_league_ids: set[int]) -> None:
    """Removes leftover non-FT fixtures from previous API providers so live cards stay clean."""
    if not valid_league_ids:
        return
    conn = get_conn()
    try:
        placeholders = ",".join("?" for _ in valid_league_ids)
        conn.execute(
            f"DELETE FROM games WHERE status_short != 'FT' AND league_id NOT IN ({placeholders})",
            tuple(valid_league_ids),
        )
        conn.commit()
    finally:
        conn.close()


def _capture_matrix_immediately() -> int:
    from engine import compute_predictions
    preds = compute_predictions()
    return len(preds)


def sync_all(date_str: str | None = None, days_span: int = 2, history_days: int = 7) -> dict:
    """
    Pulls past `history_days` of finished matches + upcoming `days_span` fixtures
    in 1 single API request (max 10-day window allowed by football-data.org).
    """
    init_db()
    base_dt = (
        datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=EAT_TZ)
        if date_str
        else datetime.now(EAT_TZ)
    )
    safe_history = min(max(1, history_days), 7)
    safe_future = min(max(1, days_span), 2)
    date_from = (base_dt - timedelta(days=safe_history)).strftime("%Y-%m-%d")
    date_to = (base_dt + timedelta(days=safe_future)).strftime("%Y-%m-%d")

    if USE_MOCK:
        games = [
            g for g in generate_mock_games()
            if not is_restricted_fixture(
                g.get("country"),
                g.get("league_name"),
                g.get("home_team_name"),
                g.get("away_team_name"),
                g.get("league_id"),
            )
        ]
        for g in games:
            upsert_game(g)
        matrix_captured = _capture_matrix_immediately()
        return {
            "mode": "mock",
            "date_range": f"{date_from}..{date_to}",
            "games_upserted": len(games),
            "matrix_captured": matrix_captured,
            "quota": get_quota_status(),
        }

    if not API_KEY:
        raise RuntimeError("USE_MOCK_DATA is false, but FOOTBALL_DATA_KEY is missing")

    quota_before = _assert_quota_available()
    games = fetch_matches_range(date_from, date_to)
    valid_leagues = {g["league_id"] for g in games if g.get("league_id")}
    _purge_stale_other_api_games(valid_leagues)

    for g in games:
        upsert_game(g)

    matrix_captured = _capture_matrix_immediately()
    quota_after = get_quota_status()

    return {
        "mode": "football-data.org",
        "date_range": f"{date_from}..{date_to}",
        "games_upserted": len(games),
        "matrix_captured": matrix_captured,
        "quota_before": quota_before,
        "quota": quota_after,
        "blocked_by_quota": False,
    }


if __name__ == "__main__":
    print("Sync complete:", sync_all())
