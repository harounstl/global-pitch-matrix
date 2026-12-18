import re

WOMEN_KEYWORDS = (
    "women",
    "woman",
    "female",
    "ladies",
    "wnba",
    "wbla",
    "femenina",
    "femenino",
    "femminile",
    "féminin",
    "feminino",
    "kadinlar",
    "kadınlar",
)

WOMEN_LEAGUE_IDS: set[int] = set()


def is_women_fixture(
    league_name: str | None = "",
    home_team: str | None = "",
    away_team: str | None = "",
    league_id: int | None = None,
) -> bool:
    if league_id is not None and int(league_id) in WOMEN_LEAGUE_IDS:
        return True

    league_norm = f" {(league_name or '').strip().lower()} "
    home_norm = f" {(home_team or '').strip().lower()} "
    away_norm = f" {(away_team or '').strip().lower()} "
    combined = f"{league_norm} {home_norm} {away_norm}"

    if any(kw in combined for kw in WOMEN_KEYWORDS):
        return True

    if re.search(r"(\s|\(|\[|/|-)(w|w\.)(\s|\)|\]|/|-|$)", league_norm):
        return True
    if re.search(r"(\s|\(|\[|/|-)(w|w\.)(\s|\)|\]|/|-|$)", home_norm):
        return True
    if re.search(r"(\s|\(|\[|/|-)(w|w\.)(\s|\)|\]|/|-|$)", away_norm):
        return True

    return False
