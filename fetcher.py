"""
Real-time & scheduled data fetcher for API-SPORTS Football v3.
Filters out youth, reserve, club friendly, women's, and restricted country (Japan, Australia) clutter.
Normalizes stored game_date timestamps to UTC ISO-8601 (+00:00) for consistent
chronological ordering across SQLite and Supabase Postgres.
Triggers immediate matrix evaluation and ledger capture right after sync.
Enforces a daily 80% quota guard persisted in the database (SQLite or Postgres).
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
    os.getenv("API_SPORTS_BASE_URL", "https://v3.football.api-sports.io")
    .strip()
    .rstrip("/")
)
API_KEY = os.getenv("API_SPORTS_KEY", "").strip()
USE_MOCK = os.getenv("USE_MOCK_DATA", "false").lower() in ("1", "true", "yes")

SYNC_DAILY_QUOTA_LIMIT = int(os.getenv("SYNC_DAILY_QUOTA_LIMIT", "100"))
SYNC_QUOTA_STOP_PCT = float(os.getenv("SYNC_QUOTA_STOP_PCT", "80"))
QUOTA_STOP_RATIO = max(0.0, min(1.0, SYNC_QUOTA_STOP_PCT / 100.0))

EXCLUDED_COUNTRIES = {"japan", "australia"}
EXCLUDED_LEAGUE_IDS = set()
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
    "women",
    "feminine",
    "femenina",
    "frauen",
)


class QuotaGuardError(RuntimeError):
    """Raised when daily API quota reaches the configured stop threshold (default 80%)."""


def _ensure_quota_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS api_quota_daily (
            day_utc TEXT PRIMARY KEY,
            calls_used INTEGER NOT NULL DEFAULT 0,
            daily_limit INTEGER NOT NULL DEFAULT 100,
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
    limit = int(row["daily_limit"] if row else SYNC_DAILY_QUOTA_LIMIT)
    updated_at = row["updated_at"] if row else None
    ratio = (used / limit) if limit > 0 else 1.0
    pct_used = round(ratio * 100.0, 1)
    blocked = ratio >= QUOTA_STOP_RATIO
    remaining_before_guard = max(0, int(limit * QUOTA_STOP_RATIO) - used)

    return {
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
            f"Daily API quota guard triggered ({status['calls_used']}/{status['daily_limit']} = "
            f"{status['pct_used']}% >= {status['stop_pct']}%). Sync blocked until UTC reset."
        )
    return status


def _record_api_call(headers=None) -> dict:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    now = datetime.now(timezone.utc).isoformat()
    remaining = None
    if headers:
        raw_rem = (
            headers.get("x-ratelimit-requests-remaining")
            or headers.get("X-RateLimit-Remaining")
            or headers.get("x-ratelimit-remaining")
        )
        if raw_rem is not None and str(raw_rem).strip().isdigit():
            remaining = int(str(raw_rem).strip())

    conn = get_conn()
    try:
        _ensure_quota_table(conn)
        row = conn.execute(
            "SELECT calls_used, daily_limit FROM api_quota_daily WHERE day_utc = ?",
            (day,),
        ).fetchone()
        used = int(row["calls_used"] if row else 0) + 1
        limit = int(row["daily_limit"] if row else SYNC_DAILY_QUOTA_LIMIT)
        if remaining is not None:
            limit = max(limit, used + remaining)
        conn.execute(
            """
            INSERT INTO api_quota_daily (day_utc, calls_used, daily_limit, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(day_utc) DO UPDATE SET
                calls_used = excluded.calls_used,
                daily_limit = excluded.daily_limit,
                updated_at = excluded.updated_at
            """,
            (day, used, limit, now),
        )
        conn.commit()
    finally:
        conn.close()

    return get_quota_status()


def is_excluded_league(league_id: int, league_name: str, country: str = "") -> bool:
    if league_id in EXCLUDED_LEAGUE_IDS:
        return True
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


def _parse_api_game(item: dict) -> dict:
    fixture = item.get("fixture", {})
    league = item.get("league", {})
    teams = item.get("teams", {})
    goals = item.get("goals", {})
    score = item.get("score", {})
    ht = score.get("halftime", {})
    ft = score.get("fulltime", {})
    et = score.get("extratime", {})
    status = fixture.get("status", {})

    home_ft = ft.get("home") if ft.get("home") is not None else goals.get("home")
    away_ft = ft.get("away") if ft.get("away") is not None else goals.get("away")

    home_ht = ht.get("home")
    away_ht = ht.get("away")
    home_2h = (home_ft - home_ht) if (home_ft is not None and home_ht is not None) else None
    away_2h = (away_ft - away_ht) if (away_ft is not None and away_ht is not None) else None

    home_et = et.get("home") or 0
    away_et = et.get("away") or 0

    raw_short = status.get("short", "NS")
    norm_short = "FT" if raw_short in ("FT", "AET", "PEN") else raw_short

    return {
        "game_id": fixture["id"],
        "league_id": league.get("id"),
        "league_name": league.get("name", "Unknown"),
        "country": league.get("country", ""),
        "season": str(league.get("season", "")),
        "game_date": _to_utc_iso(fixture.get("date", "")),
        "status_short": norm_short,
        "status_long": status.get("long", "Not Started"),
        "home_team_id": teams["home"]["id"],
        "home_team_name": teams["home"]["name"],
        "away_team_id": teams["away"]["id"],
        "away_team_name": teams["away"]["name"],
        "home_q1": home_ht,
        "home_q2": 0 if home_ht is not None else None,
        "home_q3": home_2h,
        "home_q4": 0 if home_2h is not None else None,
        "home_ot": home_et,
        "home_total": home_ft,
        "away_q1": away_ht,
        "away_q2": 0 if away_ht is not None else None,
        "away_q3": away_2h,
        "away_q4": 0 if away_2h is not None else None,
        "away_ot": away_et,
        "away_total": away_ft,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _raise_for_api_errors(data: dict) -> None:
    errors = data.get("errors")
    if not errors:
        return
    if isinstance(errors, dict):
        detail = "; ".join(f"{k}: {v}" for k, v in errors.items())
    else:
        detail = str(errors)
    raise RuntimeError(f"API-Sports error: {detail}")


def fetch_api_games_by_date(date_str: str) -> list:
    if not API_KEY:
        raise RuntimeError("API_SPORTS_KEY is not set")
    _assert_quota_available()
    headers = {"x-apisports-key": API_KEY}
    resp = requests.get(
        f"{API_BASE}/fixtures",
        headers=headers,
        params={"date": date_str, "timezone": "Africa/Dar_es_Salaam"},
        timeout=15,
    )
    resp.raise_for_status()
    _record_api_call(resp.headers)
    data = resp.json()
    _raise_for_api_errors(data)
    raw = data.get("response", [])
    parsed = []
    for item in raw:
        lg = item.get("league", {})
        c_name = lg.get("country", "")
        if is_excluded_league(lg.get("id"), lg.get("name", ""), c_name):
            continue
        game = _parse_api_game(item)
        if is_restricted_fixture(
            game.get("country"),
            game.get("league_name"),
            game.get("home_team_name"),
            game.get("away_team_name"),
            game.get("league_id"),
        ):
            continue
        parsed.append(game)
    return parsed


def fetch_api_h2h(home_id: int, away_id: int) -> list:
    if not API_KEY:
        raise RuntimeError("API_SPORTS_KEY is not set")
    _assert_quota_available()
    headers = {"x-apisports-key": API_KEY}
    resp = requests.get(
        f"{API_BASE}/fixtures/headtohead",
        headers=headers,
        params={"h2h": f"{home_id}-{away_id}", "last": 10},
        timeout=15,
    )
    resp.raise_for_status()
    _record_api_call(resp.headers)
    data = resp.json()
    _raise_for_api_errors(data)
    parsed = []
    for item in data.get("response", []):
        game = _parse_api_game(item)
        if is_restricted_fixture(
            game.get("country"),
            game.get("league_name"),
            game.get("home_team_name"),
            game.get("away_team_name"),
            game.get("league_id"),
        ):
            continue
        parsed.append(game)
    return parsed


def _target_dates(start_date: str | None = None, days_span: int = 2) -> list[str]:
    if start_date:
        base_dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=EAT_TZ)
    else:
        base_dt = datetime.now(EAT_TZ)
    return [(base_dt + timedelta(days=offset)).strftime("%Y-%m-%d") for offset in range(days_span)]


def _capture_matrix_immediately() -> int:
    from engine import compute_predictions
    preds = compute_predictions()
    return len(preds)


def sync_all(date_str: str | None = None, days_span: int = 2, fetch_h2h_limit: int = 0) -> dict:
    init_db()
    target_dates = _target_dates(date_str, days_span=days_span)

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
            "dates": target_dates,
            "games_upserted": len(games),
            "matrix_captured": matrix_captured,
            "quota": get_quota_status(),
        }

    if not API_KEY:
        raise RuntimeError("USE_MOCK_DATA is false, but API_SPORTS_KEY is missing")

    quota_before = _assert_quota_available()

    all_games = []
    seen_ids = set()
    stopped_by_quota = False
    quota_reason = ""

    for d_str in target_dates:
        try:
            for g in fetch_api_games_by_date(d_str):
                upsert_game(g)
                if g["game_id"] not in seen_ids:
                    seen_ids.add(g["game_id"])
                    all_games.append(g)
        except QuotaGuardError as exc:
            stopped_by_quota = True
            quota_reason = str(exc)
            break

    h2h_count = 0
    if not stopped_by_quota and fetch_h2h_limit > 0:
        for g in all_games[:fetch_h2h_limit]:
            try:
                h2h_games = fetch_api_h2h(g["home_team_id"], g["away_team_id"])
                for hg in h2h_games:
                    upsert_game(hg)
                    h2h_count += 1
            except QuotaGuardError as exc:
                stopped_by_quota = True
                quota_reason = str(exc)
                break
            except Exception:
                continue

    matrix_captured = _capture_matrix_immediately()
    quota_after = get_quota_status()
    result = {
        "mode": "live_api",
        "dates": target_dates,
        "games_upserted": len(all_games),
        "h2h_upserted": h2h_count,
        "matrix_captured": matrix_captured,
        "quota_before": quota_before,
        "quota": quota_after,
        "blocked_by_quota": stopped_by_quota,
    }
    if quota_reason:
        result["quota_reason"] = quota_reason
    return result


if __name__ == "__main__":
    result = sync_all()
    print("Sync complete:", result)
