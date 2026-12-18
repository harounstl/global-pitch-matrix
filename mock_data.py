"""
Mock data for global football leagues for offline testing without burning API-Football quota.
Includes Premier League, LaLiga, Serie A, Bundesliga, Ligue 1, Eredivisie,
Primeira Liga, Super Lig, NBC Premier League (Tanzania), and more.
"""
from datetime import datetime, timedelta, timezone
import math
import random

MATCHUPS = [
    (33, "Manchester United", 40, "Liverpool", 39, "Premier League", "England", 1.75),
    (529, "FC Barcelona", 541, "Real Madrid", 140, "LaLiga", "Spain", 1.85),
    (505, "Inter", 489, "AC Milan", 135, "Serie A", "Italy", 1.60),
    (157, "Bayern Munich", 165, "Borussia Dortmund", 78, "Bundesliga", "Germany", 2.05),
    (85, "Paris Saint Germain", 81, "Marseille", 61, "Ligue 1", "France", 1.80),
    (194, "Ajax", 197, "PSV Eindhoven", 88, "Eredivisie", "Netherlands", 1.95),
    (211, "Benfica", 212, "FC Porto", 94, "Primeira Liga", "Portugal", 1.65),
    (645, "Galatasaray", 611, "Fenerbahce", 203, "Super Lig", "Turkey", 1.75),
    (740, "Club Brugge", 554, "Anderlecht", 144, "Jupiler Pro League", "Belgium", 1.60),
    (247, "Celtic", 257, "Rangers", 179, "Premiership", "Scotland", 1.85),
    (4001, "Young Africans", 4002, "Simba SC", 567, "Ligi Kuu Bara", "Tanzania", 1.70),
    (610, "Red Bull Salzburg", 603, "Sturm Graz", 218, "Bundesliga", "Austria", 1.80),
    (397, "BSC Young Boys", 1011, "FC Basel", 207, "Super League", "Switzerland", 1.75),
    (400, "FC Copenhagen", 396, "FC Midtjylland", 119, "Superliga", "Denmark", 1.65),
    (327, "Bodo/Glimt", 320, "Molde", 103, "Eliteserien", "Norway", 1.90),
]


def _poisson_goals(lam: float, rng: random.Random) -> int:
    """Simple Knuth Poisson sampler for realistic football goal counts."""
    L = math.exp(-max(0.15, lam))
    k = 0
    p = 1.0
    while p > L:
        k += 1
        p *= rng.random()
    return min(6, k - 1)


def _gen_halves(avg_goals: float, rng: random.Random):
    ht = _poisson_goals(avg_goals * 0.45, rng)
    sh = _poisson_goals(avg_goals * 0.55, rng)
    # q1 = 1H goals, q2 = 0, q3 = 2H goals, q4 = 0 (matches fetcher.py schema)
    return ht, 0, sh, 0, 0, ht + sh


def generate_mock_games():
    rng = random.Random(2026)
    now = datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")
    now_iso = now.isoformat().replace("+00:00", "Z")
    games = []
    gid = 800001

    for idx, (hid, hname, aid, aname, lid, lname, country, avg_g) in enumerate(MATCHUPS):
        # 5 H2H meetings
        for h_idx in range(5):
            dt = (now - timedelta(days=45 + h_idx * 55)).strftime("%Y-%m-%dT18:00:00+00:00")
            if h_idx % 2 == 0:
                hq1, hq2, hq3, hq4, hot, htot = _gen_halves(avg_g + 0.25, rng)
                aq1, aq2, aq3, aq4, aot, atot = _gen_halves(avg_g - 0.25, rng)
                t_hid, t_hn, t_aid, t_an = hid, hname, aid, aname
            else:
                hq1, hq2, hq3, hq4, hot, htot = _gen_halves(avg_g + 0.15, rng)
                aq1, aq2, aq3, aq4, aot, atot = _gen_halves(avg_g - 0.15, rng)
                t_hid, t_hn, t_aid, t_an = aid, aname, hid, hname

            games.append({
                "game_id": gid,
                "league_id": lid,
                "league_name": lname,
                "country": country,
                "season": "2026",
                "game_date": dt,
                "status_short": "FT",
                "status_long": "Match Finished",
                "home_team_id": t_hid,
                "home_team_name": t_hn,
                "away_team_id": t_aid,
                "away_team_name": t_an,
                "home_q1": hq1, "home_q2": hq2, "home_q3": hq3, "home_q4": hq4,
                "home_ot": hot, "home_total": htot,
                "away_q1": aq1, "away_q2": aq2, "away_q3": aq3, "away_q4": aq4,
                "away_ot": aot, "away_total": atot,
                "updated_at": now_iso,
            })
            gid += 1

        # 8 recent games for Home team
        for r_idx in range(8):
            dt = (now - timedelta(days=4 + r_idx * 6)).strftime("%Y-%m-%dT16:00:00+00:00")
            hq1, hq2, hq3, hq4, hot, htot = _gen_halves(avg_g + 0.30, rng)
            aq1, aq2, aq3, aq4, aot, atot = _gen_halves(max(0.7, avg_g - 0.45), rng)
            if country in ("Tanzania", "Norway") and r_idx == 4:
                hq1 = hq2 = aq1 = aq2 = None
            games.append({
                "game_id": gid,
                "league_id": lid,
                "league_name": lname,
                "country": country,
                "season": "2026",
                "game_date": dt,
                "status_short": "FT",
                "status_long": "Match Finished",
                "home_team_id": hid,
                "home_team_name": hname,
                "away_team_id": 5000 + idx * 10 + r_idx,
                "away_team_name": f"{country} FC {r_idx + 1}",
                "home_q1": hq1, "home_q2": hq2, "home_q3": hq3, "home_q4": hq4,
                "home_ot": hot, "home_total": htot,
                "away_q1": aq1, "away_q2": aq2, "away_q3": aq3, "away_q4": aq4,
                "away_ot": aot, "away_total": atot,
                "updated_at": now_iso,
            })
            gid += 1

        # 8 recent games for Away team
        for r_idx in range(8):
            dt = (now - timedelta(days=5 + r_idx * 6)).strftime("%Y-%m-%dT17:30:00+00:00")
            hq1, hq2, hq3, hq4, hot, htot = _gen_halves(avg_g + 0.10, rng)
            aq1, aq2, aq3, aq4, aot, atot = _gen_halves(max(0.7, avg_g - 0.25), rng)
            games.append({
                "game_id": gid,
                "league_id": lid,
                "league_name": lname,
                "country": country,
                "season": "2026",
                "game_date": dt,
                "status_short": "FT",
                "status_long": "Match Finished",
                "home_team_id": 6000 + idx * 10 + r_idx,
                "home_team_name": f"{country} United {r_idx + 1}",
                "away_team_id": aid,
                "away_team_name": aname,
                "home_q1": hq1, "home_q2": hq2, "home_q3": hq3, "home_q4": hq4,
                "home_ot": hot, "home_total": htot,
                "away_q1": aq1, "away_q2": aq2, "away_q3": aq3, "away_q4": aq4,
                "away_ot": aot, "away_total": atot,
                "updated_at": now_iso,
            })
            gid += 1

        # Today's scheduled or live fixture
        if idx < 2:
            hq1, hq2 = 1, 0
            aq1, aq2 = 1, 0
            status_short, status_long = "HT", "Halftime"
            hq3 = hq4 = hot = aq3 = aq4 = aot = None
            htot, atot = 1, 1
        else:
            status_short, status_long = "NS", "Not Started"
            hq1 = hq2 = hq3 = hq4 = hot = htot = None
            aq1 = aq2 = aq3 = aq4 = aot = atot = None

        games.append({
            "game_id": gid,
            "league_id": lid,
            "league_name": lname,
            "country": country,
            "season": "2026",
            "game_date": f"{today_str}T{14 + (idx % 8):02d}:00:00+00:00",
            "status_short": status_short,
            "status_long": status_long,
            "home_team_id": hid,
            "home_team_name": hname,
            "away_team_id": aid,
            "away_team_name": aname,
            "home_q1": hq1, "home_q2": hq2, "home_q3": hq3, "home_q4": hq4,
            "home_ot": hot, "home_total": htot,
            "away_q1": aq1, "away_q2": aq2, "away_q3": aq3, "away_q4": aq4,
            "away_ot": aot, "away_total": atot,
            "updated_at": now_iso,
        })
        gid += 1

    return games
