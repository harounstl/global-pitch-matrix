import re

BLOCKED_COUNTRIES = {
    # Prior exclusions
    "japan", "australia",
    # All African nations
    "algeria", "angola", "benin", "botswana", "burkina faso", "burundi",
    "cabo verde", "cape verde", "cameroon", "central african republic", "chad",
    "comoros", "congo", "congo-dr", "dr congo", "democratic republic of the congo",
    "ivory coast", "cote d'ivoire", "côte d'ivoire", "djibouti", "egypt",
    "equatorial guinea", "eritrea", "eswatini", "swaziland", "ethiopia",
    "gabon", "gambia", "ghana", "guinea", "guinea-bissau", "kenya", "lesotho",
    "liberia", "libya", "madagascar", "malawi", "mali", "mauritania",
    "mauritius", "morocco", "mozambique", "namibia", "niger", "nigeria",
    "rwanda", "sao tome and principe", "são tomé and príncipe", "senegal",
    "seychelles", "sierra leone", "somalia", "south africa", "south sudan",
    "sudan", "tanzania", "togo", "tunisia", "uganda", "zambia", "zimbabwe",
    # Additional restricted regions
    "wales", "cambodia", "hong kong", "hong-kong", "bangladesh",
    "thailand", "vietnam", "bahrain", "jordan", "israel", "oman",
    "syria", "jamaica", "iraq", "india", "iran", "azerbaijan", "azibeijan",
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
