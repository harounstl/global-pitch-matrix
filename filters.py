import re

BLOCKED_COUNTRIES = {
    "japan",
    "australia",
}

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
    "femmes",
    "frauen",
    "dames",
    "kadinlar",
    "kadınlar",
)

WOMEN_LEAGUE_IDS: set[int] = set()

_WOMEN_TAG_RE = re.compile(r"(\s|\(|\[|/|-)(w|w\.)(\s|\)|\]|/|-|$)")


def is_blocked_country(country: str | None = "") -> bool:
    return (country or "").strip().lower() in BLOCKED_COUNTRIES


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

    if _WOMEN_TAG_RE.search(league_norm):
        return True
    if _WOMEN_TAG_RE.search(home_norm):
        return True
    if _WOMEN_TAG_RE.search(away_norm):
        return True

    return False


def is_restricted_fixture(
    country: str | None = "",
    league_name: str | None = "",
    home_team: str | None = "",
    away_team: str | None = "",
    league_id: int | None = None,
) -> bool:
    return is_blocked_country(country) or is_women_fixture(
        league_name, home_team, away_team, league_id
    )
