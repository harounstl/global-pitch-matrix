import csv
import io
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

FOOTBALL_DATA_BASE_URL = "https://api.football-data.org/v4"

CSV_HEADERS = [
    "game_id", "game_date", "country", "league_name", "fixture",
    "home_team", "away_team", "status_short", "matrix_index",
    "prob_1", "prob_x", "prob_2", "ft_line", "ft_pick", "ft_conf",
]


def _map_status(fd_status: str) -> str:
    s = (fd_status or "").upper()
    return {"SCHEDULED": "NS", "TIMED": "NS", "FINISHED": "FT", "IN_PLAY": "LIVE", "PAUSED": "LIVE"}.get(s, s or "NS")


def _fetch_matches(token: str, date_from: str | None = None, date_to: str | None = None, status: str | None = None, competitions: str | None = None) -> dict[str, Any]:
    params: dict[str, str] = {}
    if date_from: params["dateFrom"] = date_from
    if date_to: params["dateTo"] = date_to
    if status: params["status"] = status
    if competitions: params["competitions"] = competitions
    url = f"{FOOTBALL_DATA_BASE_URL}/matches"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"X-Auth-Token": token, "Accept": "application/json", "User-Agent": "global-pitch-matrix-lab/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"football-data.org HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')}") from exc


def fetch_football_data_csv(token: str | None = None, days_ahead: int = 2, status: str = "SCHEDULED,TIMED", competitions: str | None = None) -> tuple[bytes, int]:
    api_token = (token or os.getenv("FOOTBALL_DATA_TOKEN", "")).strip()
    if not api_token:
        raise ValueError("Missing FOOTBALL_DATA_TOKEN environment variable.")
    now_utc = datetime.now(timezone.utc).date()
    data = _fetch_matches(api_token, now_utc.isoformat(), (now_utc + timedelta(days=max(1, days_ahead) + 1)).isoformat(), status, competitions)
    matches = data.get("matches") or []
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_HEADERS)
    writer.writeheader()
    for m in matches:
        home = (m.get("homeTeam") or {}).get("shortName") or (m.get("homeTeam") or {}).get("name") or "Home"
        away = (m.get("awayTeam") or {}).get("shortName") or (m.get("awayTeam") or {}).get("name") or "Away"
        writer.writerow({
            "game_id": m.get("id", ""),
            "game_date": (m.get("utcDate") or "")[:10],
            "country": (m.get("area") or {}).get("name") or "Unknown",
            "league_name": (m.get("competition") or {}).get("name") or "Unknown",
            "fixture": f"{home} vs {away}",
            "home_team": home,
            "away_team": away,
            "status_short": _map_status(m.get("status", "")),
            "matrix_index": "0.00",
            "prob_1": "34",
            "prob_x": "33",
            "prob_2": "33",
            "ft_line": "O1.5-O2.5",
            "ft_pick": "Pending Odds",
            "ft_conf": "0",
        })
    return buf.getvalue().encode("utf-8"), len(matches)
