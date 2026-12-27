"""ESPN summary endpoint parser (lineup, formations, key events, head-to-head).

Gated behind sport profile's supports_summary capability flag.

Per-sport shape (verified against the live ESPN API 2026-06-14):
  * Soccer exposes ``keyEvents`` / ``rosters`` (lineups) / ``headToHeadGames``.
  * NBA/NHL/MLB/NFL expose ``plays`` (with ``scoringPlay`` flags),
    ``winprobability`` (per-play home win %), and ``leaders`` (stat leaders).
This parser reads whichever keys are present, so the same function enriches
every sport without sport-specific branching at the call site.
"""
from __future__ import annotations
import re

from ..const import _LOGGER

H2H_MAX = 10
SCORING_PLAYS_MAX = 15   # keep recorder attribute payload bounded


def process_summary(data: dict) -> dict:
    """Extract lineup, key events, scoring plays, win probability and leaders."""
    out = {
        "lineup_home": [],
        "lineup_away": [],
        "formation_home": "",
        "formation_away": "",
        "key_events": [],
        "head_to_head": [],
        "scoring_plays": [],
        "stat_leaders": [],
        "shootout_details": [],
    }
    try:
        for r in data.get("rosters", []) or []:
            home_away = r.get("homeAway", "")
            formation = r.get("formation", "")
            players = []
            for p in r.get("roster", []) or []:
                a = p.get("athlete", {}) or {}
                players.append({
                    "name": a.get("displayName", ""),
                    "short_name": a.get("shortName", ""),
                    "jersey": p.get("jersey", ""),
                    "position": (p.get("position", {}) or {}).get("abbreviation", ""),
                    "starter": p.get("starter", False),
                    "headshot": (a.get("headshot", {}) or {}).get("href", ""),
                })
            if home_away == "home":
                out["lineup_home"] = players
                out["formation_home"] = formation
            elif home_away == "away":
                out["lineup_away"] = players
                out["formation_away"] = formation

        for ev in data.get("keyEvents", []) or []:
            t = ev.get("type", {}) or {}
            clock = (ev.get("clock", {}) or {}).get("displayValue", "")
            team = (ev.get("team", {}) or {}).get("displayName", "")
            athletes = [
                (p.get("athlete", {}) or {}).get("displayName", "")
                for p in ev.get("participants", []) or []
            ]
            out["key_events"].append({
                "type": t.get("type", ""),
                "type_text": t.get("text", ""),
                "short_text": ev.get("shortText", ""),
                "clock": clock,
                "team": team,
                "athletes": athletes,
                "scoring_play": ev.get("scoringPlay", False),
            })

        for game in (data.get("headToHeadGames", []) or []):
            if len(out["head_to_head"]) >= H2H_MAX:
                break
            for e in game.get("events", []) or []:
                if len(out["head_to_head"]) >= H2H_MAX:
                    break
                comp = (e.get("competitions", []) or [{}])[0]
                competitors = comp.get("competitors", []) or []
                if len(competitors) < 2:
                    continue
                home_c = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
                away_c = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
                out["head_to_head"].append({
                    "date": e.get("date", ""),
                    "home_team": (home_c.get("team", {}) or {}).get("displayName", ""),
                    "home_score": home_c.get("score", ""),
                    "away_team": (away_c.get("team", {}) or {}).get("displayName", ""),
                    "away_score": away_c.get("score", ""),
                })

        # Scoring plays — present for NBA/NHL/MLB/NFL (soccer uses keyEvents).
        # Keep only the most recent SCORING_PLAYS_MAX to bound the payload.
        scoring = [p for p in (data.get("plays") or []) if p.get("scoringPlay")]
        for p in scoring[-SCORING_PLAYS_MAX:]:
            period = p.get("period", {}) or {}
            out["scoring_plays"].append({
                "text": p.get("text", "") or p.get("shortDescription", ""),
                "short_text": p.get("shortDescription", ""),
                "home_score": p.get("homeScore"),
                "away_score": p.get("awayScore"),
                "period": period.get("displayValue", "") or period.get("number", ""),
                "clock": (p.get("clock", {}) or {}).get("displayValue", ""),
                "team_id": (p.get("team", {}) or {}).get("id", ""),
                "score_value": p.get("scoreValue"),
            })

        # Live win probability — last data point is the current state.
        # Only surfaced here; the sensor merges it without clobbering a value
        # the scoreboard predictor already provided.
        wp = data.get("winprobability") or []
        if wp:
            last = wp[-1] or {}
            home_pct = last.get("homeWinPercentage")
            tie_pct = last.get("tiePercentage") or 0
            if isinstance(home_pct, (int, float)):
                out["summary_home_win_probability"] = round(home_pct * 100, 1)
                out["summary_away_win_probability"] = round(
                    max(0.0, (1 - home_pct - tie_pct)) * 100, 1
                )

        # Stat leaders — generic per-sport (points/assists/rebounds, HR/RBI, …).
        for tl in data.get("leaders", []) or []:
            team = tl.get("team", {}) or {}
            cats = []
            for cat in tl.get("leaders", []) or []:
                tops = cat.get("leaders", []) or []
                if not tops:
                    continue
                top = tops[0]
                ath = top.get("athlete", {}) or {}
                cats.append({
                    "category": cat.get("name", ""),
                    "display_name": cat.get("displayName", "") or cat.get("name", ""),
                    "athlete": ath.get("displayName", ""),
                    "short_name": ath.get("shortName", ""),
                    "value": top.get("displayValue", ""),
                })
            if cats:
                out["stat_leaders"].append({
                    "team_id": team.get("id"),
                    "team_name": team.get("displayName", ""),
                    "categories": cats,
                })
        # Penalty shootout — present for soccer (data["shootout"] is a list of
        # team objects each with a "shots" array).  Flatten into kick order.
        shootout_raw = data.get("shootout") or []
        if shootout_raw:
            all_kicks: list[dict] = []
            for team_entry in shootout_raw:
                team_name = team_entry.get("team", "")
                for shot in team_entry.get("shots", []) or []:
                    all_kicks.append({
                        "team": team_name,
                        "player": shot.get("player", ""),
                        "scored": bool(shot.get("didScore")),
                        "shot_number": shot.get("shotNumber", 0),
                    })
            # Sort by shot_number so they appear in real-time order.
            all_kicks.sort(key=lambda k: k["shot_number"])
            out["shootout_details"] = [{k: v for k, v in kick.items() if k != "shot_number"}
                                       for kick in all_kicks]

    except Exception:
        _LOGGER.exception("Error in process_summary")
    return out


# ---------------------------------------------------------------------------
# NFL player leaders and MVP race (shown by the bracket card).
# Photo and logo addresses are not stored: the card makes them from id and abbrev.
# ---------------------------------------------------------------------------

LEADER_CATEGORIES = (
    "passingYards", "passingTouchdowns", "rushingYards", "receivingYards", "sacks", "interceptions",
)
LEADERS_MAX = 3
MVP_MAX = 5


def process_player_leaders(data: dict) -> dict:
    """Cut ESPN's leaders answer (over 1 MB) down to the top three of six categories.

    Returns {"season", "season_type", "categories": [{"name", "players": [
             {"id", "name", "team", "abbrev", "value"}]}]} or {} (nothing usable, or preseason).
    """
    try:
        season = data.get("requestedSeason") or data.get("currentSeason") or {}
        season_type = (season.get("type") or {}).get("type")
        if season_type == 1:
            return {}
        found = {c.get("name"): c.get("leaders") or []
                 for c in (data.get("leaders") or {}).get("categories") or []}
        categories = []
        for name in LEADER_CATEGORIES:
            rows = [r for r in found.get(name, []) if isinstance(r.get("value"), (int, float))]
            rows.sort(key=lambda r: -r["value"])
            players = [_leader(r) for r in rows[:LEADERS_MAX]]
            if players:
                categories.append({"name": name, "players": players})
        if not categories:
            return {}
        return {"season": season.get("displayName", ""), "season_type": season_type,
                "categories": categories}
    except Exception:
        _LOGGER.exception("Error in process_player_leaders")
        return {}


def _leader(row: dict) -> dict:
    athlete, team = row.get("athlete") or {}, row.get("team") or {}
    # Not displayValue: ESPN rounds there, and 13.5 sacks would read "14".
    value = row["value"]
    return {
        "id": str(athlete.get("id", "")),
        "name": athlete.get("displayName", ""),
        "team": team.get("shortDisplayName") or team.get("displayName", ""),
        "abbrev": team.get("abbreviation", ""),
        "value": int(value) if value == int(value) else value,
    }


def mvp_favourites(data: dict) -> list[dict]:
    """[{"id", "place"}] of the five favourites, best first; equal favourites share a place.

    The betting odds are only used here to put them in order; they are never passed on.
    """
    try:
        item = next((i for i in data.get("items") or [] if i.get("name") == "Regular Season MVP"), None)
        books = ((item or {}).get("futures") or [{}])[0].get("books") or []
        rows = []
        for book in books:
            found = re.search(r"/athletes/(\d+)", (book.get("athlete") or {}).get("$ref", ""))
            if found:
                rows.append((found.group(1), _chance(book.get("value"))))
        rows.sort(key=lambda r: -r[1])
        return [{"id": pid, "place": 1 + sum(c > chance for _, c in rows)}
                for pid, chance in rows[:MVP_MAX]]
    except Exception:
        _LOGGER.exception("Error in mvp_favourites")
        return []


def _chance(odds) -> float:
    """American odds ("-550", "+400") as a chance between 0 and 1; unreadable counts as 0."""
    try:
        n = float(odds)
    except (TypeError, ValueError):
        return 0.5 if str(odds).upper() == "EVEN" else 0.0
    return -n / (100 - n) if n < 0 else 100 / (100 + n)


def read_athlete(data: dict) -> dict:
    """The part of ESPN's athlete answer worth remembering, or {}."""
    if not data.get("displayName"):
        return {}
    team = re.search(r"/teams/(\d+)", (data.get("team") or {}).get("$ref", ""))
    return {
        "name": data["displayName"],
        "position": (data.get("position") or {}).get("abbreviation", ""),
        "team_id": team.group(1) if team else "",
    }


def process_mvp_race(favourites: list[dict], athletes: dict, teams: dict) -> list[dict]:
    """[{"place", "id", "name", "position", "team", "abbrev"}]; [] while a name is still missing."""
    if any(f["id"] not in athletes for f in favourites):
        return []
    out = []
    for f in favourites:
        person = athletes[f["id"]]
        team = teams.get(person["team_id"]) or {"team": "", "abbrev": ""}
        out.append({**f, "name": person["name"], "position": person["position"], **team})
    return out
