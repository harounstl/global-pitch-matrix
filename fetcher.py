"""
Real-time & scheduled data fetcher for API-SPORTS Football v3.
Filters out youth, reserve, and club friendly clutter to keep daily slates clean.
Falls back cleanly to offline mock data if API_SPORTS_KEY is missing,
USE_MOCK_DATA=true, or quota/network errors occur.
"""
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import requests
from dotenv import load_dotenv

from db import init_db, upsert_game
from mock_data import generate_mock_games

load_dotenv()

EAT_TZ = ZoneInfo("Africa/Dar_es_Salaam")
API_BASE = "https://api-sports.io"
API_KEY = os.getenv("API_SPORTS_KEY", "").strip()
USE_MOCK = os.getenv("USE_MOCK_DATA", "true").lower() in ("1", "true", "yes")

EXCLUDED_COUNTRIES = set()  # Add country names in lowercase if you want to exclude specific regions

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


def is_excluded_league(league_id: int, league_name: str, country: str = "") -> bool:
    if league_id in EXCLUDED_LEAGUE_IDS:
        return True
    c_norm = (country or "").strip().lower()
    if c_norm in EXCLUDED_COUNTRIES:
        return True
    name_l = (league_name or "").strip().lower()
    if any(k in name_l for k in EXCLUDED_LEAGUE_KEYWORDS):
        return True
    return False


def _to_eat_iso(raw_date: str) -> str:
    if not raw_date:
        return ""
    try:
        normalized = raw_date.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(EAT_TZ).isoformat()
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

    # Use 90-minute fulltime score if available; fallback to goals
    home_ft = ft.get("home") if ft.get("home") is not None else goals.get("home")
    away_ft = ft.get("away") if ft.get("away") is not None else goals.get("away")

    # Map Halftime into q1 (and 0 into q2) so existing db.py columns work seamlessly
    home_ht = ht.get("home")
    away_ht = ht.get("away")
    home_2h = (home_ft - home_ht) if (home_ft is not None and home_ht is not None) else None
    away_2h = (away_ft - away_ht) if (away_ft is not None and away_ht is not None) else None

    home_et = (et.get("home") or 0)
    away_et = (et.get("away") or 0)

    # Normalize finished statuses ('FT', 'AET', 'PEN') to 'FT' for engine consistency
    raw_short = status.get("short", "NS")
    norm_short = "FT" if raw_short in ("FT", "AET", "PEN") else raw_short

    return {
        "game_id": fixture["id"],
        "league_id": league.get("id"),
        "league_name": league.get("name", "Unknown"),
        "country": league.get("country", ""),
        "season": str(league.get("season", "")),
        "game_date": _to_eat_iso(fixture.get("date", "")),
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
    }


def fetch_api_games_by_date(date_str: str) -> list:
    headers = {"x-apisports-key": API_KEY}
    resp = requests.get(
        f"{API_BASE}/fixtures",
        headers=headers,
        params={"date": date_str, "timezone": "Africa/Dar_es_Salaam"},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    raw = data.get("response", [])
    parsed = []
    for item in raw:
        lg = item.get("league", {})
        c_name = lg.get("country", "")
        if is_excluded_league(lg.get("id"), lg.get("name", ""), c_name):
            continue
        parsed.append(_parse_api_game(item))
    return parsed


def fetch_api_h2h(home_id: int, away_id: int) -> list:
    headers = {"x-apisports-key": API_KEY}
    resp = requests.get(
        f"{API_BASE}/fixtures/headtohead",
        headers=headers,
        params={"h2h": f"{home_id}-{away_id}", "last": 10},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    return [_parse_api_game(item) for item in data.get("response", [])]


def _target_dates(start_date: str | None = None, days_span: int = 2) -> list[str]:
    if start_date:
        base_dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=EAT_TZ)
    else:
        base_dt = datetime.now(EAT_TZ)
    return [(base_dt + timedelta(days=offset)).strftime("%Y-%m-%d") for offset in range(days_span)]


def sync_all(date_str: str | None = None, days_span: int = 2, fetch_h2h_limit: int = 5) -> dict:
    init_db()
    target_dates = _target_dates(date_str, days_span=days_span)

    if USE_MOCK or not API_KEY:
        games = generate_mock_games()
        for g in games:
            upsert_game(g)
        return {"mode": "mock", "dates": target_dates, "games_upserted": len(games)}

    try:
        all_games = []
        seen_ids = set()
        for d_str in target_dates:
            for g in fetch_api_games_by_date(d_str):
                upsert_game(g)
                if g["game_id"] not in seen_ids:
                    seen_ids.add(g["game_id"])
                    all_games.append(g)

        h2h_count = 0
        for g in all_games[:fetch_h2h_limit]:
            try:
                h2h_games = fetch_api_h2h(g["home_team_id"], g["away_team_id"])
                for hg in h2h_games:
                    upsert_game(hg)
                    h2h_count += 1
            except Exception:
                continue

        return {
            "mode": "live_api",
            "dates": target_dates,
            "games_upserted": len(all_games),
            "h2h_upserted": h2h_count,
        }
    except Exception as exc:
        games = generate_mock_games()
        for g in games:
            upsert_game(g)
        return {
            "mode": "mock_fallback",
            "reason": str(exc),
            "dates": target_dates,
            "games_upserted": len(games),
        }


if __name__ == "__main__":
    result = sync_all()
    print("Sync complete:", result)
