"""
Team name normalization for cross-matching SofaScore ↔ API-Football.
Removes FC/AFC/CF/SC/etc., strips accents, lowercases, collapses spaces.
"""
import re
import unicodedata
from functools import lru_cache

_SUFFIXES = re.compile(
    r"\b(fc|cf|afc|sc|bfc|fk|sk|ac|as|ss|us|ud|sd|cd|rc|rcd|ca|cp|sv|if|bf|bk|ik|gk|ok|il|ff|nk|vfb|vfl|tsg|rb|fsv)\b",
    re.IGNORECASE,
)
_SPACES   = re.compile(r"\s+")


@lru_cache(maxsize=512)
def normalize(name: str) -> str:
    # Strip accents
    nfkd = unicodedata.normalize("NFKD", name)
    ascii_ = nfkd.encode("ascii", "ignore").decode("ascii")
    # Lowercase
    lower = ascii_.lower()
    # Remove suffixes
    clean = _SUFFIXES.sub("", lower)
    # Collapse spaces
    return _SPACES.sub(" ", clean).strip()


def names_match(a: str, b: str) -> bool:
    return normalize(a) == normalize(b)


# Words that mark a reserve / youth / women's side: a team whose
# name ends in one of these is never the senior team, and a bare
# base name ("Barcelona") must never match it — the base name
# means the senior team. (18 Nov 2026: "Barcelona" matched
# "Barcelona II" and posted its panel in #general.)
_RESERVE_WORDS = ("ii", "b", "u19", "u21", "u23", "u17", "u15",
                  "atletic", "youth", "juvenil", "reserves", "reserve",
                  "women", "femeni", "femenino")

# Words that mark a side as never the senior men's team and never
# to be offered or matched by a bare base name. 1xBet tags
# simulated football "(cyber)" and women's sides "(W)" in
# parentheses, so the reserve words above never see them — and
# cyber football is listed under sport "Football", so a sport
# filter cannot tell it apart either. (1 Dec 2026: "Barcelona"
# matched "Barcelona (cyber)" and the auto-watch posted its
# goal alerts in #general.)
_NEVER_WORDS = ("cyber", "esports", "e-sports", "esport",
                "efootball", "efotball", "simulated", "virtual",
                "women", "w", "femeni", "femenino", "ladies",
                "female", "girls")

# Every qualifier word: reserve/youth/women (offered as a separate
# choice when the user names the suffix) plus never-words (never
# offered, never matched by a bare base name).
_QUALIFIER_WORDS = _RESERVE_WORDS + _NEVER_WORDS


def canonical_team_name(name: str) -> str:
    """normalize() plus the Barça alias: the word "barca" means
    FC Barcelona, so it canonicalises to "barcelona" ("Barça" is
    already "barca" once normalize() strips the accent)."""
    return re.sub(r"\bbarca\b", "barcelona", normalize(name or ""))


def qualifier_words(name: str) -> list[str]:
    """Words of a team/league name with surrounding punctuation
    stripped, so "(cyber)" reads as "cyber", "(W)" as "w" and
    "eSports." as "esports"."""
    return [w.strip("().[],:;") for w in canonical_team_name(name).split()]


def reserve_suffix(name: str) -> str | None:
    """The reserve word in a team name or query ("ii", "b",
    "atletic", ...), or None when it names the senior team.
    Scans from the end, so "watch Barcelona II" still counts."""
    for word in reversed(canonical_team_name(name).split()):
        if word in _RESERVE_WORDS:
            return word
    return None


def is_reserve_team(name: str) -> bool:
    return reserve_suffix(name) is not None


def is_excluded_team(name: str) -> bool:
    """True for a side that is never the senior men's team and
    must never be offered as a choice: simulated/e-sports
    ("Barcelona (cyber)") or women's ("Barcelona (W)",
    "Barcelona Women")."""
    return any(w in _NEVER_WORDS for w in qualifier_words(name))


def is_simulated_game(match: dict) -> bool:
    """True when a game is simulated/e-sports or a women's/youth
    fixture — never the men's senior team. Checks the team names
    and the league: 1xBet lists cyber football under sport
    "Football" and tags the teams "(cyber)", so the sport field
    alone cannot tell them apart."""
    text = " ".join(str((match or {}).get(k) or "")
                    for k in ("home", "away", "league"))
    return any(w in _NEVER_WORDS for w in qualifier_words(text))


def base_team_name(name: str) -> str:
    """A team name with its trailing reserve word removed
    ("Barcelona II" -> "barcelona")."""
    words = canonical_team_name(name).split()
    if words and words[-1] in _RESERVE_WORDS:
        words = words[:-1]
    return " ".join(words)


def team_name_matches(query: str, team_name: str) -> bool:
    """Does the user's query name this team? An exact name always
    matches. A partial (substring) hit only counts for a senior
    team — a bare base name never matches a qualified side, which
    only matches when the query names its suffix ("Barcelona II"
    matches "Barcelona II", never plain "Barcelona"). A qualifier
    is any reserve/youth/women word or a simulated/e-sports tag:
    "Barcelona (cyber)" and "Barcelona (W)" are qualified sides
    too, even though the tag sits in parentheses. (1 Dec 2026:
    "Barcelona" matched "Barcelona (cyber)" because "(cyber)"
    is not a reserve word.)"""
    q = canonical_team_name(query)
    t = canonical_team_name(team_name)
    if not q or not t:
        return False
    if q == t:
        return True
    if q not in t:
        return False
    tq = qualifier_words(team_name)
    qq = qualifier_words(query)
    for word in tq:
        if word in _QUALIFIER_WORDS and word not in qq:
            return False
    if not is_reserve_team(t):
        return True
    return (reserve_suffix(q) == reserve_suffix(t)
            and base_team_name(q) == base_team_name(t))


def search_hit_blocked_by_reserve_rule(query: str, home: str,
                                       away: str) -> bool:
    """True when the query names a base team but the only hit is
    a qualified side of it — e.g. "Barcelona" hitting a game
    with "Barcelona II", "Barcelona (cyber)" or "Barcelona (W)".
    The search must skip that game, not return it as the match.
    The qualifier is only honoured when the query names it
    ("Barcelona II" hitting "Barcelona II" is a real hit)."""
    q = canonical_team_name(query)
    qq = qualifier_words(query)
    for side in (home, away):
        sq = qualifier_words(side)
        bad = [w for w in sq if w in _QUALIFIER_WORDS]
        if not bad:
            continue
        base = " ".join(w for w in sq if w not in _QUALIFIER_WORDS)
        if base and base in q and not any(w in qq for w in bad):
            return True
    return False


def best_match(target: str, candidates: list[str]) -> str | None:
    norm_target = normalize(target)
    for c in candidates:
        if normalize(c) == norm_target:
            return c
    # partial match fallback
    for c in candidates:
        if norm_target in normalize(c) or normalize(c) in norm_target:
            return c
    return None
