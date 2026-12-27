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

# Exact columns expected by matrix_lab.py
CSV_HEADERS = [
    "game_id",
    "game_date",
    "country",
    "league_name",
    "fixture",
    "home_team",
    "away_team",
    "status_short",
    "matrix_index",
    "prob_1",
    "prob_x",
    "prob_2",
    "ft_line",
    "ft_pick",
    "ft_conf",
]


def _map_status(fd_status: str) -> str:
    s = (fd_status or "").upper()
    if s in ("SCHEDULED", "TIMED"):
        return "NS"
    if s == "FINISHED":
        return "FT"
    if s in ("IN_PLAY", "PAUSED"):
        return "LIVE"
    if s == "POSTPONED":
        return "PST"
    if s == "CANCELLED":
        return "CANC"
    return s or "NS"


def _fetch_matches(
    token: str,
    date_from: str | None = None,
    date_to: str | None = None,
    status: str | None = None,
    competitions: str | None = None,
) -> dict[str, Any]:
    """
    Calls GET https://api.football-data.org/v4/matches using X-Auth-Token.
    Free tier allows ~10 requests/minute across the 12 free competitions.
    """
    params: dict[str, str] = {}
    if date_from:
        params["dateFrom"] = date_from
    if date_to:
        params["dateTo"] = date_to
    if status:
        params["status"] = status
    if competitions:
        params["competitions"] = competitions

    url = f"{FOOTBALL_DATA_BASE_URL}/matches"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"

    req = urllib.request.Request(
        url,
        headers={
            "X-Auth-Token": token,
            "Accept": "application/json",
            "User-Agent": "global-pitch-matrix-lab/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"football-data.org HTTP {exc.code}: {body}") from exc


def fetch_football_data_csv(
    token: str | None = None,
    days_ahead: int = 2,
    status: str = "SCHEDULED,TIMED",
    competitions: str | None = None,
) -> tuple[bytes, int]:
    """
    Fetches matches from football-data.org v4 and returns (csv_bytes, match_count).

    Note: football-data.org free tier does not include pre-match odds or
    prediction probabilities, so matrix_index / prob_1 / prob_x / prob_2 /
    ft_conf use neutral placeholders until enriched by your own history/notes.
    """
    api_token = (token or os.getenv("FOOTBALL_DATA_TOKEN", "")).strip()
    if not api_token:
        raise ValueError("Missing FOOTBALL_DATA_TOKEN environment variable.")

    now_utc = datetime.now(timezone.utc).date()
    date_from = now_utc.isoformat()
    # football-data.org v4 dateTo is exclusive, so add +1 day to include the end date
    date_to = (now_utc + timedelta(days=max(1, days_ahead) + 1)).isoformat()

    data = _fetch_matches(
        token=api_token,
        date_from=date_from,
        date_to=date_to,
        status=status,
        competitions=competitions,
    )
    matches = data.get("matches") or []

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_HEADERS)
    writer.writeheader()

    for m in matches:
        home = (m.get("homeTeam") or {}).get("name") or (m.get("homeTeam") or {}).get("shortName") or "Home"
        away = (m.get("awayTeam") or {}).get("name") or (m.get("awayTeam") or {}).get("shortName") or "Away"
        area = (m.get("area") or {}).get("name") or "Unknown"
        comp = (m.get("competition") or {}).get("name") or "Unknown"
        utc_date = (m.get("utcDate") or "")[:10]

        writer.writerow(
            {
                "game_id": m.get("id", ""),
                "game_date": utc_date,
                "country": area,
                "league_name": comp,
                "fixture": f"{home} vs {away}",
                "home_team": home,
                "away_team": away,
                "status_short": _map_status(m.get("status", "")),
                # Neutral placeholders since free tier has no pre-match odds
                "matrix_index": "0.00",
                "prob_1": "34",
                "prob_x": "33",
                "prob_2": "33",
                "ft_line": "Over 2.5 FT",
                "ft_pick": "Manual Check",
                "ft_conf": "0",
            }
        )

    return buf.getvalue().encode("utf-8"), len(matches)


if __name__ == "__main__":
    csv_bytes, count = fetch_football_data_csv()
    out_path = "football_data_snapshot.csv"
    with open(out_path, "wb") as f:
        f.write(csv_bytes)
    print(f"Wrote {count} matches to {out_path}")
