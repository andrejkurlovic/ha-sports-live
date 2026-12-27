"""Generic ESPN standings parser.

All sports use the ``site.web.api.espn.com/apis/v2/sports/{sport}/{league}/standings``
endpoint. ESPN names the same concepts differently per sport, so each output
field is resolved from a list of candidate ESPN stat names:

  Wins/Losses/Draws : wins / gamesWon, losses / gamesLost, ties / gamesDrawn
  Difference        : pointDifferential (soccer/US) / pointsDifference (rugby)
  US-league extras  : winPercent, gamesBehind, streak, playoffSeed,
                      divisionRecord, OT losses, overall record
  Rugby extras      : bonusPoints, triesFor, triesAgainst

The output dict carries every field; the card decides which columns to show
based on the entry's sport. League tables (soccer/rugby) return one group;
US leagues return one group per conference (Eastern/Western, AL/NL, AFC/NFC),
sometimes with divisions nested a level deeper — handled by walking children
recursively.

``process_playoff_picture`` reads the same payload for the NFL bracket sensor.
"""
from __future__ import annotations
import re
from datetime import datetime, timezone

from dateutil import parser as dateutil_parser

from ..const import _LOGGER


def clean_season_label(label: str) -> str:
    """'2026-27 English Premier League' -> '2026-27' (the card already prints the league name)."""
    m = re.match(r"\s*(\d{4}(?:[-/]\d{2,4})?)\b", str(label or ""))
    return m.group(1) if m else label


def _stat(stats: dict, *names: str, default: str = "N/A"):
    """Return the first present, non-empty ESPN stat among ``names``."""
    for n in names:
        v = stats.get(n)
        if v not in (None, ""):
            return v
    return default


# Fixed pool membership (ESPN team ids) for competitions whose pools ESPN sometimes merges.
# Nations Championship (17567): ESPN files all 12 teams under "Northern Hemisphere" and leaves
# "Southern Hemisphere" empty; each rank then appears twice (one per pool).
_KNOWN_POOLS = {
    "Northern Hemisphere": {"1", "2", "3", "4", "9", "20"},   # ENG SCO IRE WAL FRA ITA
    "Southern Hemisphere": {"5", "6", "8", "10", "14", "23"},  # RSA AUS NZL ARG FIJ JPN
}


def _empty_group_names(node: dict) -> list[str]:
    """Names of leaf groups that hold no entries (an empty pool ESPN forgot to fill)."""
    children = node.get("children") or []
    if children:
        return [n for c in children for n in _empty_group_names(c)]
    return [] if (node.get("standings") or {}).get("entries") else [node.get("name", "")]


def _split_merged_pools(groups: list[dict], empty_names: list[str]) -> list[dict]:
    """Split a group that holds two pools' teams (duplicate ranks) using _KNOWN_POOLS."""
    out = []
    for g in groups:
        rows = g["standings"]
        ranks = [r["rank"] for r in rows]
        pools = [n for n in [g["name"], *empty_names] if n in _KNOWN_POOLS]
        if len(pools) < 2 or len(set(ranks)) == len(ranks):
            out.append(g)
            continue
        split = {n: [r for r in rows if str(r["team_id"]) in _KNOWN_POOLS[n]] for n in pools}
        if sum(len(v) for v in split.values()) != len(rows):
            out.append(g)  # unknown team: leave ESPN's table as it is
            continue
        out.extend({**g, "name": n, "standings": v} for n, v in split.items() if v)
    return out


def _iter_groups(node: dict, root_links: list | None = None):
    """Yield (node, entries, links) for every standings group in the tree.

    A conference node may hold team entries directly, or nest division
    sub-nodes that hold the entries; recurse so both shapes are flattened
    into one group per table the user would expect to see.

    A node ESPN marks ``isConference`` whose divisions hold the entries (NFL, ``?level=3``)
    comes out as one conference; each entry then remembers its division in ``_division``.
    """
    children = node.get("children") or []
    standings = node.get("standings") or {}
    entries = standings.get("entries") or []
    root_links = root_links if root_links is not None else (node.get("links") or [])

    if entries:
        yield (node, entries, standings.get("links") or [])
        return

    if (node.get("isConference") and children
            and not _SOCCER_RUGBY_UID.match(str(node.get("uid") or ""))):
        merged = [
            {**entry, "_division": child.get("name", "")}
            for child in children
            for entry in (child.get("standings") or {}).get("entries") or []
        ]
        if merged:
            yield (node, merged, root_links)
            return

    for child in children:
        yield from _iter_groups(child, root_links)


# ---------------------------------------------------------------------------
# US leagues: ESPN sends no "rank", and the order of its list is NOT the table
# (NFL: teams are grouped by clinched / eliminated / undecided).
# ---------------------------------------------------------------------------

_SOCCER_RUGBY_UID = re.compile(r"s:(600|300)\b")
_HOCKEY_UID = re.compile(r"s:70\b")
_FOOTBALL_UID = re.compile(r"s:20\b")


def _entry_stats(entry: dict) -> dict:
    return {s["name"]: s.get("displayValue", "") for s in entry.get("stats", [])}


def _num(stats: dict, *names: str) -> float:
    """First of ``names`` as a number; missing or unreadable counts as 0."""
    try:
        return float(_stat(stats, *names, default="0"))
    except (TypeError, ValueError):
        return 0.0


def _seed(stats: dict) -> int:
    return int(_num(stats, "playoffSeed"))


def _is_us_table(uid: str, rows: list[dict]) -> bool:
    """True for a table without ESPN ranks that carries US-league stats. Never soccer or rugby."""
    if _SOCCER_RUGBY_UID.match(uid) or any("rank" in s for s in rows):
        return False
    return any("playoffSeed" in s or "winPercent" in s for s in rows)


def _seeds_usable(rows: list[dict]) -> bool:
    """Every team has its own place. Early in the season ESPN sends none, or 0 for everybody."""
    seeds = [_seed(s) for s in rows]
    return bool(seeds) and min(seeds) >= 1 and len(set(seeds)) == len(seeds)


def _win_pct(stats: dict) -> float:
    wins, losses, ties = _num(stats, "wins"), _num(stats, "losses"), _num(stats, "ties")
    played = wins + losses + ties
    return (wins + ties / 2) / played if played else 0.0


def _in_table_order(entries: list[dict], uid: str) -> list[dict]:
    """US-league entries, best first.

    ESPN's ``playoffSeed`` is the official place, with the league's own tie-breakers. Without
    usable seeds: win percentage (hockey: points), then point difference, then points scored,
    then the team's name. That is a stand-in, not the league's head-to-head rules.
    """
    rows = [_entry_stats(e) for e in entries]
    if _seeds_usable(rows):
        return [e for _, e in sorted(zip(map(_seed, rows), entries), key=lambda x: x[0])]

    hockey = bool(_HOCKEY_UID.match(uid))

    def key(pair):
        entry, stats = pair
        return (
            -(_num(stats, "points") if hockey else _win_pct(stats)),
            -_num(stats, "pointDifferential", "pointsDifference", "pointsDiff"),
            -_num(stats, "pointsFor"),
            (entry.get("team") or {}).get("displayName") or "",
        )

    return [e for e, _ in sorted(zip(entries, rows), key=key)]


def _games_behind(leader: dict, stats: dict) -> str:
    """Games behind ``leader``, written the way ESPN does ("-", "2", "3.5")."""
    gap = ((_num(leader, "wins") - _num(stats, "wins"))
           + (_num(stats, "losses") - _num(leader, "losses"))) / 2
    return f"{gap:g}" if gap > 0 else "-"


def _zone_index(entry: dict, zones: list[dict]) -> int | None:
    """Place of this team's ``note`` ("Relegation", "Champions League") in ``zones``.

    A new note is added to ``zones``. No description or no usable colour: no zone. ESPN sends
    the colour as "#81D6AC", sometimes as "##B5E7CE".
    """
    note = entry.get("note") or {}
    text = str(note.get("description") or "").strip()
    color = re.fullmatch(r"#*([0-9a-fA-F]{6})", str(note.get("color") or "").strip())
    if not text or not color:
        return None
    zone = {"color": f"#{color.group(1).upper()}", "text": text}
    if zone not in zones:
        zones.append(zone)
    return zones.index(zone)


def table_from_core(old: dict, tables: list[dict], teams: dict[str, dict], year: int) -> dict:
    """ESPN's core tables of season ``year`` in the shape of its usual standings answer.

    For leagues whose usual answer is years old (Top 14: 2022-23) while the core service has the
    table of today. ``old`` gives the sport's uid and says how the league writes a season
    ("2022-23" or "2023"); ``teams`` holds the clubs by id. Empty when nobody has played yet.
    """
    children = []
    for table in tables:
        entries = []
        for row in table.get("standings") or []:
            team = teams.get(ref_id(row.get("team")))
            record = next((r for r in row.get("records") or [] if r.get("stats")), None)
            if not team or not record:
                return {}  # half a table is worse than none
            # A flag against a club badge is wrong (Vannes "VAN"): the card draws a shield instead.
            logos = [l for l in team.get("logos") or []
                     if l and "/teamlogos/countries/" not in str(l.get("href"))]
            stats = [*record["stats"], {"name": "overall", "displayValue": record.get("summary", "")}]
            entries.append({"team": {**team, "logos": logos}, "stats": stats})
        if entries:
            children.append({"name": old.get("name", ""), "standings": {"season": year, "entries": entries}})
    if not any(_num(_entry_stats(e), "gamesPlayed") for c in children for e in c["standings"]["entries"]):
        return {}
    first = ((old.get("children") or [{}])[0]).get("standings") or {}
    over_new_year = "-" in str(first.get("seasonDisplayName") or "")
    label = f"{year - 1}-{year % 100:02d}" if over_new_year else str(year)
    for child in children:
        child["standings"]["seasonDisplayName"] = label
    return {"uid": old.get("uid", ""), "name": old.get("name", ""), "children": children,
            "season": {"year": year}, "seasons": [{"year": year, "displayName": label}]}


def ref_id(node: dict | None) -> str:
    """The id at the end of a core ``$ref`` ("…/teams/25922?lang=en" gives "25922")."""
    found = re.search(r"/(\d+)(?:\?|$)", str((node or {}).get("$ref") or ""))
    return found.group(1) if found else ""


def _table_season(data: dict, seasons: list[dict]) -> tuple[int | None, dict | None]:
    """(year, season) these tables belong to, as the tables say themselves.

    The calendar year is no guide: ESPN calls the rugby, NBA and NHL season 2026-27 "2027".
    """
    for node, _entries, _links in _iter_groups(data):
        table = node.get("standings") or {}
        try:
            year = int(table.get("season"))
        except (TypeError, ValueError):
            continue
        season = next((s for s in seasons if s.get("year") == year), None)
        return year, season or {"year": year, "displayName": table.get("seasonDisplayName") or str(year)}
    return None, None


def process_standings(data: dict) -> dict:
    """Parse ESPN standings payload.

    Returns:
        {
            "season": str,
            "season_start": str | None,
            "season_end": str | None,
            "standings_groups": [
                {"name": str, "standings": [...], "full_table_link": str}
            ],
            "zones": [{"color": "#81D6AC", "text": "Champions League"}],  # only when ESPN has them;
                                                 # a row's "zone" is its index in this list
            "stale_season": str,                 # only when ESPN's newest table is years old;
                                                 # there are no groups then
        }
    """
    try:
        standings_list = []
        zones: list[dict] = []

        uid = str(data.get("uid") or "")
        nfl = bool(_FOOTBALL_UID.match(uid))

        for node, entries, links in _iter_groups(data):
            name = node.get("name", "Standings")
            standings = []
            us_table = _is_us_table(uid, [_entry_stats(e) for e in entries])
            if us_table:
                entries = _in_table_order(entries, uid)
                leader = _entry_stats(entries[0])
            for index, entry in enumerate(entries, start=1):
                team = entry.get("team", {})
                logos = [l for l in (team.get("logos", []) or []) if l]
                stats = _entry_stats(entry)

                if us_table:
                    rank = index
                else:
                    rank = int(float(stats.get("rank", index))) if "rank" in stats else (
                        (entry.get("note") or {}).get("rank", index)
                    )

                row = {
                    "rank": rank,
                    "team_id": team.get("id"),
                    "team_name": team.get("displayName"),
                    "team_abbrev": team.get("abbreviation", ""),
                    "team_logo": logos[0].get("href", "") if logos else "",
                    "points": _stat(stats, "points"),
                    "games_played": _stat(stats, "gamesPlayed"),
                    "wins": _stat(stats, "wins", "gamesWon"),
                    "draws": _stat(stats, "ties", "gamesDrawn"),
                    "losses": _stat(stats, "losses", "gamesLost"),
                    "goals_for": _stat(stats, "pointsFor"),
                    "goals_against": _stat(stats, "pointsAgainst"),
                    "goal_difference": _stat(stats, "pointDifferential", "pointsDifference"),
                    # Rugby-specific
                    "bonus_points": _stat(stats, "bonusPoints"),
                    "tries_for": _stat(stats, "triesFor"),
                    "tries_against": _stat(stats, "triesAgainst"),
                    # US-league standings (NBA/NHL/MLB/NFL)
                    "win_pct": _stat(stats, "winPercent"),
                    "games_behind": _stat(stats, "gamesBehind"),
                    "streak": _stat(stats, "streak"),
                    "playoff_seed": _stat(stats, "playoffSeed"),
                    "division_record": _stat(stats, "divisionRecord"),
                    "ot_losses": _stat(stats, "otLosses", "OTLosses", "overtimeLosses"),
                    "overall_record": _stat(stats, "overall", default=""),
                }
                # Leave out what this sport does not have: 48 World Cup rows are big enough.
                row = {k: v for k, v in row.items() if v not in ("N/A", "")}
                zone = _zone_index(entry, zones)
                if zone is not None:
                    row["zone"] = zone
                if re.fullmatch(r"[WLDT]+", row.get("overall_record", "")):
                    row["form"] = row.pop("overall_record")  # rugby: the last five results, "WLWLL"
                if us_table:
                    if not _seed(stats):
                        row.pop("playoff_seed", None)  # "0" = ESPN has not placed the teams yet
                    if nfl and row.get("streak") == "-" and _num(stats, "ties"):
                        row["streak"] = "T"  # ESPN's streak of 0 after a game: the last one was a tie
                    if entry.get("_division"):
                        # ESPN counts games behind inside the division here; keep that number
                        # for the division table and count again for the conference table.
                        row["division"] = entry["_division"]
                        row["division_games_behind"] = row.get("games_behind", "-")
                        row["games_behind"] = _games_behind(leader, stats)
                standings.append(row)

            standings_list.append({
                "name": name,
                "standings": standings,
                "full_table_link": links[0].get("href", "") if links else "",
            })

        standings_list = _split_merged_pools(standings_list, _empty_group_names(data))

        # Determine current season dynamically — no hardcoded year
        seasons_data = data.get("seasons")
        if not isinstance(seasons_data, list):
            seasons_data = []  # ESPN sends {} for a season without any table
        current_year = datetime.now().year
        if nfl:
            # The 2026 season is played until February 2027: use the year ESPN says these tables are.
            current_year = (data.get("season") or {}).get("year") or current_year
        current_season = (
            next((s for s in seasons_data if s.get("year") == current_year), None)
            or next((s for s in seasons_data if s.get("year") == current_year - 1), None)
            or (seasons_data[0] if seasons_data else None)
        )

        stale = False
        if not nfl:
            table_year, table_season = _table_season(data, seasons_data)
            current_season = table_season or current_season
            espn_year = (data.get("season") or {}).get("year")
            # One year behind is normal between two seasons; Top 14 is four years behind.
            stale = bool(table_year and espn_year and int(espn_year) - table_year >= 2)

        season = clean_season_label(current_season.get("displayName", "N/A")) if current_season else "N/A"
        if stale:
            return {"season": "N/A", "season_start": None, "season_end": None,
                    "standings_groups": [], "stale_season": season}
        out = {
            "season": season,
            "season_start": _parse_date(current_season.get("startDate")) if current_season else None,
            "season_end": _parse_date(current_season.get("endDate")) if current_season else None,
            "standings_groups": standings_list,
        }
        if zones:
            out["zones"] = zones
        return out

    except Exception:
        _LOGGER.exception("Error in process_standings")
        return {"season": "N/A", "season_start": None, "season_end": None, "standings_groups": []}


def process_playoff_picture(data: dict, rounds: list | None = None,
                            now: datetime | None = None) -> dict:
    """NFL playoffs "if the season ended today", from the same standings payload.

    Returns {} when there is nothing honest to show: ESPN has not placed the teams yet, nobody
    has played, the season is over, or ``rounds`` (the real bracket) has a game with a real team.

        {"conferences": [{"name", "abbrev",
                          "bye": team,                       # place 1, week off
                          "games": [{"home": team, "away": team}, ...],   # 2v7, 3v6, 4v5
                          "hunt": [team, ...]}]}             # below 7, not eliminated
        team = {"seed", "name", "abbrev", "logo", "record", "clinch", "clinch_text"}

    ``clinch_text`` is ESPN's own explanation of the letter; an unexplained letter stays out.
    """
    try:
        if _season_over(data, now or datetime.now(timezone.utc)):
            return {}

        conferences, clubs = [], set()
        for node, entries, _links in _iter_groups(data):
            rows = [_entry_stats(e) for e in entries]
            if len(rows) < 7 or not _seeds_usable(rows) or not any(_num(s, "wins") for s in rows):
                return {}
            clubs.update((e.get("team") or {}).get("displayName") for e in entries)
            teams = [_picture_team(e) for e in _in_table_order(entries, "")]
            seven, rest = teams[:7], teams[7:]
            conferences.append({
                "name": node.get("name", ""),
                "abbrev": node.get("abbreviation", ""),
                "bye": seven[0],
                "games": [{"home": seven[h], "away": seven[a]} for h, a in ((1, 6), (2, 5), (3, 4))],
                "hunt": [t for t in rest if "eliminated" not in t.get("clinch_text", "").lower()],
            })

        for r in rounds or []:
            for tie in r.get("ties", []):
                if {(tie.get(side) or {}).get("name") for side in ("team_a", "team_b")} & clubs:
                    return {}
        return {"conferences": conferences} if conferences else {}

    except Exception:
        _LOGGER.exception("Error in process_playoff_picture")
        return {}


def _picture_team(entry: dict) -> dict:
    team = entry.get("team") or {}
    stats = _entry_stats(entry)
    logos = [l for l in (team.get("logos") or []) if l]
    out = {
        "seed": _seed(stats),
        "name": team.get("shortDisplayName") or team.get("displayName", ""),
        "abbrev": team.get("abbreviation", ""),
        "logo": logos[0].get("href", "") if logos else "",
        "record": _stat(stats, "overall", default=""),
    }
    clinch = next((s for s in entry.get("stats", []) if s.get("name") == "clincher"), None) or {}
    if clinch.get("displayValue") and clinch.get("description"):
        out["clinch"] = clinch["displayValue"]
        out["clinch_text"] = clinch["description"]
    return out


def teams_by_id(data: dict) -> dict:
    """{team id: {"team": full name, "abbrev": letters}} for every team in a standings payload."""
    return {
        str(team.get("id")): {"team": team.get("displayName", ""), "abbrev": team.get("abbreviation", "")}
        for _node, entries, _links in _iter_groups(data or {})
        for team in (entry.get("team") or {} for entry in entries)
    }


def _season_over(data: dict, now: datetime) -> bool:
    """True after the last day (Super Bowl week) of the season these standings belong to."""
    year = (data.get("season") or {}).get("year")
    season = next((s for s in data.get("seasons") or [] if s.get("year") == year), None) or {}
    try:
        return now > dateutil_parser.isoparse(season["endDate"])
    except (KeyError, ValueError, TypeError):
        return False


def _parse_date(date_str: str | None) -> str | None:
    try:
        return dateutil_parser.isoparse(date_str).strftime("%d-%m-%Y") if date_str else None
    except (ValueError, TypeError):
        return None
