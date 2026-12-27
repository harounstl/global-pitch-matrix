import os
import time
import httpx
from fastapi import Query
from fastapi.responses import JSONResponse

_ODDS_CACHE: dict[str, tuple[float, list[dict]]] = {}
CACHE_TTL_SECONDS = 900  # 15 min cache to protect 500 credits/month

LEAGUE_TO_SPORT_KEY = {
    "premier league": "soccer_epl",
    "championship": "soccer_efl_champ",
    "primeira liga": "soccer_portugal_primeira_liga",
    "serie a": "soccer_italy_serie_a",
    "la liga": "soccer_spain_la_liga",
    "bundesliga": "soccer_germany_bundesliga",
    "ligue 1": "soccer_france_ligue_one",
}

@router.get("/api/matrix-lab/odds")
async def get_live_odds(league: str = Query(...)):
    api_key = os.getenv("THE_ODDS_API_KEY", "").strip()
    if not api_key:
        return JSONResponse({"error": "THE_ODDS_API_KEY not set in environment."}, status_code=400)

    sport_key = LEAGUE_TO_SPORT_KEY.get(league.strip().lower(), league.strip())
    now = time.time()
    if sport_key in _ODDS_CACHE and (now - _ODDS_CACHE[sport_key][0]) < CACHE_TTL_SECONDS:
        return {"cached": True, "sport_key": sport_key, "events": _ODDS_CACHE[sport_key][1]}

    url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds"
    params = {
        "apiKey": api_key,
        "regions": "eu",
        "markets": "h2h,totals",
        "oddsFormat": "decimal",
    }
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(url, params=params)
        if resp.status_code != 200:
            return JSONResponse({"error": resp.text, "status": resp.status_code}, status_code=resp.status_code)
        raw = resp.json()

    events = []
    for ev in raw:
        home, away = ev.get("home_team", ""), ev.get("away_team", "")
        o1 = ox = o2 = o25 = None
        for bm in ev.get("bookmakers", []):
            for mkt in bm.get("markets", []):
                if mkt.get("key") == "h2h" and o1 is None:
                    for out in mkt.get("outcomes", []):
                        if out["name"] == home:
                            o1 = out["price"]
                        elif out["name"] == away:
                            o2 = out["price"]
                        elif out["name"].lower() == "draw":
                            ox = out["price"]
                elif mkt.get("key") == "totals" and o25 is None:
                    for out in mkt.get("outcomes", []):
                        if out.get("name") == "Over" and out.get("point") == 2.5:
                            o25 = out["price"]
            if o1 and ox and o2 and o25:
                break
        if o1 and ox and o2:
            events.append({"home": home, "away": away, "o1": o1, "ox": ox, "o2": o2, "o25": o25})

    _ODDS_CACHE[sport_key] = (now, events)
    return {"cached": False, "sport_key": sport_key, "events": events}
