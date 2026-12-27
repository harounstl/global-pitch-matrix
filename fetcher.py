"""
Fixtures-only data fetcher for API-Sports (api-football.com) v3.
Pulls scheduled (NS) fixtures only, enforces strict quota/cooldown guards,
and normalizes game_date timestamps to UTC ISO-8601 (+00:00).
"""
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import requests
from dotenv import load_dotenv

from db import init_db, upsert_game
from filters import BLOCKED_COUNTRIES, is_blocked_country, is_restricted_fixture
from mock_data import generate_mock_games

load_dotenv()

EAT_TZ = ZoneInfo("Africa/Dar_es_Salaam")
DEFAULT_API_BASE = "https://v3.football.api-sports.io"
API_BASE = (
    os.getenv("API_FOOTBALL_BASE_URL", DEFAULT_API_BASE)
    .strip()
    .rstrip("/")
)
if "api-sports.io" not in API_BASE:
    API_BASE = DEFAULT_API_BASE

API_KEY = (
    os.getenv("API_FOOTBALL_KEY")
    or os.getenv("API_SPORTS_KEY")
    or os.getenv("FOOTBALL_DATA_KEY")
    or ""
).strip()
USE_MOCK = os.getenv("USE_MOCK_DATA", "false").lower() in ("1", "true", "yes")
REQUEST_TIMEOUT_SEC = float(os.getenv("API_SYNC_TIMEOUT_SEC", "12"))
MAX_CALLS_PER_SYNC = int(os.getenv("MAX_CALLS_PER_SYNC", "1"))
MIN_SYNC_COOLDOWN_SEC = int(os.getenv("MIN_SYNC_COOLDOWN_SEC", "3600"))  # 1 hour default

EXCLUDED_LEAGUE_KEYWORDS = (
    "u17", "u18", "u19", "u20", "u21", "u23",
    "youth", "reserve", "reserves", "friendly", "friendlies",
    "women", "feminine", "femenina", "frauen",
)

STATUS_MAP = {
    "FT": ("FT", "Match Finished"),
    "AET": ("FT", "Match Finished (AET)"),
    "PEN": ("FT", "Match Finished (PEN)"),
    "1H": ("LIVE", "First Half"),
    "2H": ("LIVE", "Second Half"),
    "LIVE": ("LIVE", "In Play"),
    "HT": ("HT", "Halftime"),
    "NS": ("NS", "Not Started"),
    "TBD": ("NS", "Time To Be Defined"),
    "PST": ("PST", "Postponed"),
    "SUSP": ("SUSP", "Suspended"),
    "CANC": ("CANC", "Cancelled"),
    "ABD": ("CANC", "Abandoned"),
}

_quota_lock = threading.Lock()
_last_api_call_ts: float = 0.0
_quota_blocked: bool = False
_quota_block_reason: str = ""
_calls_this_day: int = 0
_calls_day_utc: str = ""
_last_remaining: int | None = None
_last_limit: int | None = None


class QuotaGuardError(RuntimeError):
    """Raised when sync is blocked by cooldown, call cap, or API suspension/quota errors."""


def _reset_day_counter_if_needed() -> str:
    global _calls_this_day, _calls_day_utc, _quota_blocked, _quota_block_reason
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _calls_day_utc != today:
        _calls_day_utc = today
        _calls_this_day = 0
        # Keep auth/suspension blocks until restart/key rotation
        if "suspended" not in _quota_block_reason.lower() and "401" not in _quota_block_reason and "403" not in _quota_block_reason:
            _quota_blocked = False
            _quota_block_reason = ""
    return today


def get_quota_status() -> dict:
    """Returns live quota & guard metadata tracked in memory."""
    with _quota_lock:
        today = _reset_day_counter_if_needed()
        pct_used = None
        if _last_limit and _last_remaining is not None and _last_limit > 0:
            pct_used = round(100.0 * (_last_limit - _last_remaining) / _last_limit, 1)
        return {
            "provider": "api-football.com",
            "base_url": API_BASE,
            "key_configured": bool(API_KEY),
            "day_utc": today,
            "calls_today": _calls_this_day,
            "max_calls_per_sync": MAX_CALLS_PER_SYNC,
            "cooldown_sec": MIN_SYNC_COOLDOWN_SEC,
            "remaining": _last_remaining,
            "limit": _last_limit,
            "pct_used": pct_used,
            "blocked": _quota_blocked,
            "block_reason": _quota_block_reason or None,
            "guard_enabled": True,
        }


def is_excluded_league(league_name: str, country: str = "") -> bool:
    c_norm = (country or "").strip().lower()
    if c_norm in BLOCKED_COUNTRIES or is_blocked_country(c_norm):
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


def _parse_api_football_fixture(item: dict) -> dict | None:
    fixture = item.get("fixture") or {}
    league = item.get("league") or {}
    teams = item.get("teams") or {}
    goals = item.get("goals") or {}
    score = item.get("score") or {}

    home_team = teams.get("home") or {}
    away_team = teams.get("away") or {}
    if not fixture.get("id") or not home_team.get("id") or not away_team.get("id"):
        return None

    status = fixture.get("status") or {}
    raw_short = status.get("short") or "NS"
    norm_short, norm_long = STATUS_MAP.get(
        raw_short,
        (raw_short, status.get("long") or raw_short),
    )

    ht = score.get("halftime") or {}
    ft = score.get("fulltime") or {}
    et = score.get("extratime") or {}

    home_ft = ft.get("home") if ft.get("home") is not None else goals.get("home")
    away_ft = ft.get("away") if ft.get("away") is not None else goals.get("away")
    home_ht = ht.get("home")
    away_ht = ht.get("away")

    home_2h = (home_ft - home_ht) if (home_ft is not None and home_ht is not None) else None
    away_2h = (away_ft - away_ht) if (away_ft is not None and away_ht is not None) else None

    return {
        "game_id": int(fixture["id"]),
        "league_id": int(league.get("id") or 0),
        "league_name": league.get("name") or "Unknown",
        "country": league.get("country") or "",
        "season": str(league.get("season") or ""),
        "game_date": _to_utc_iso(fixture.get("date") or ""),
        "status_short": norm_short,
        "status_long": norm_long,
        "home_team_id": int(home_team["id"]),
        "home_team_name": home_team.get("name") or "Home",
        "away_team_id": int(away_team["id"]),
        "away_team_name": away_team.get("name") or "Away",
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


def _iter_dates(date_from: str, date_to: str) -> list[str]:
    start = datetime.strptime(date_from, "%Y-%m-%d").date()
    end = datetime.strptime(date_to, "%Y-%m-%d").date()
    if end < start:
        return []
    days = []
    cur = start
    while cur <= end:
        days.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return days


def _record_rate_headers(resp: requests.Response) -> None:
    global _last_remaining, _last_limit
    rem = resp.headers.get("x-ratelimit-requests-remaining") or resp.headers.get("X-RateLimit-Remaining")
    lim = resp.headers.get("x-ratelimit-requests-limit") or resp.headers.get("X-RateLimit-Limit")
    try:
        if rem is not None:
            _last_remaining = int(rem)
        if lim is not None:
            _last_limit = int(lim)
    except ValueError:
        pass


def fetch_matches_range(date_from: str, date_to: str, status_filter: str = "NS") -> list[dict]:
    """
    Fetches scheduled (NS) fixtures only for target dates with strict call caps,
    cooldown enforcement, and immediate abort on 401/403/429 or account suspension.
    """
    global _last_api_call_ts, _quota_blocked, _quota_block_reason, _calls_this_day
    if not API_KEY:
        raise RuntimeError("API_FOOTBALL_KEY is not set")

    with _quota_lock:
        _reset_day_counter_if_needed()
        if _quota_blocked:
            raise QuotaGuardError(f"Blocked: {_quota_block_reason}")
        now_ts = time.time()
        elapsed = now_ts - _last_api_call_ts
        if _last_api_call_ts > 0 and elapsed < MIN_SYNC_COOLDOWN_SEC:
            wait_sec = int(MIN_SYNC_COOLDOWN_SEC - elapsed)
            raise QuotaGuardError(f"Cooldown active; wait {wait_sec}s before next API sync.")

    headers = {"x-apisports-key": API_KEY}
    parsed: list[dict] = []
    seen_ids: set[int] = set()
    calls_made = 0

    for day_str in _iter_dates(date_from, date_to):
        if calls_made >= MAX_CALLS_PER_SYNC:
            break

        params = {"date": day_str, "timezone": "UTC"}
        if status_filter:
            params["status"] = status_filter

        with _quota_lock:
            _last_api_call_ts = time.time()
            _calls_this_day += 1
        calls_made += 1

        resp = requests.get(
            f"{API_BASE}/fixtures",
            headers=headers,
            params=params,
            timeout=REQUEST_TIMEOUT_SEC,
        )
        _record_rate_headers(resp)

        if resp.status_code in (401, 403, 429):
            reason = f"API-Sports HTTP {resp.status_code}: {resp.text[:200]}"
            with _quota_lock:
                _quota_blocked = True
                _quota_block_reason = reason
            raise QuotaGuardError(reason)

        if not resp.ok:
            raise RuntimeError(f"API-Sports HTTP {resp.status_code}: {resp.text[:300]}")

        data = resp.json()
        errors = data.get("errors")
        if errors:
            err_str = str(errors)
            if any(k in err_str.lower() for k in ("suspend", "limit", "quota", "access", "key")):
                with _quota_lock:
                    _quota_blocked = True
                    _quota_block_reason = err_str[:200]
                raise QuotaGuardError(f"API-Sports error: {err_str}")
            raise RuntimeError(f"API-Sports error: {errors}")

        for item in data.get("response", []):
            game = _parse_api_football_fixture(item)
            if not game or game["game_id"] in seen_ids:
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
            seen_ids.add(game["game_id"])
            parsed.append(game)

    return parsed


def _capture_matrix_immediately() -> int:
    from engine import compute_predictions
    preds = compute_predictions()
    return len(preds)


def sync_all(date_str: str | None = None, days_span: int = 0, history_days: int = 0) -> dict:
    """
    Fixtures-only sync: defaults to today's NS slate only (0 history days, 1 API call max).
    """
    init_db()
    base_dt = (
        datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=EAT_TZ)
        if date_str
        else datetime.now(EAT_TZ)
    )
    safe_history = min(max(0, history_days), 0)
    safe_future = min(max(0, days_span), 1)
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
        raise RuntimeError("USE_MOCK_DATA is false, but API_FOOTBALL_KEY is missing")

    games = fetch_matches_range(date_from, date_to, status_filter="NS")
    for g in games:
        upsert_game(g)

    matrix_captured = _capture_matrix_immediately()

    return {
        "mode": "api-football.com",
        "date_range": f"{date_from}..{date_to}",
        "games_upserted": len(games),
        "matrix_captured": matrix_captured,
        "quota": get_quota_status(),
    }


if __name__ == "__main__":
    print("Sync complete:", sync_all())
