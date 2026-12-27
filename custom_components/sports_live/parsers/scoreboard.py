"""Generic ESPN scoreboard / event parser.

Works across soccer, NFL, and rugby because ESPN uses the same
events[]/competitions[]/competitors[] structure for all sports.
Sport-specific enrichment is handled in sensor.py via the sport profile.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil import parser as dateutil_parser

from ..const import _LOGGER


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def process_scoreboard(data: dict, hass, *, team_name: str | None = None,
                       next_match_only: bool = False,
                       start_date: str | None = None,
                       end_date: str | None = None,
                       recent_match_hours: int = 24,
                       sport: str | None = None) -> dict:
    """Parse ESPN scoreboard payload into normalised match dicts.

    ``sport="nfl"`` adds the NFL's own fields (see ``_nfl_fields``), ``sport="rugby"`` adds
    ``key_events`` for the timeline (ESPN has no summary for rugby).

    Returns:
        {
            "league_info": [...],
            "team_name": str,
            "team_logo": str | None,
            "matches": [...],
            "next_match": dict | None,   # only when next_match_only=True
        }
    """
    try:
        matches_data = data.get("events") or []
        league_info = _parse_league_info(data, hass)
        leagues = data.get("leagues") or []
        only_league = leagues[0].get("name") if len(leagues) == 1 else None
        team_logo: str | None = None

        start_dt = _to_utc_dt(start_date) if start_date else None
        end_dt = _to_utc_dt(end_date) if end_date else None

        matches: list[dict] = []
        for raw in matches_data:
            if team_name and team_name.lower() not in raw.get("name", "").lower():
                continue

            match_dt = _parse_iso_utc(raw.get("date", ""))
            if start_dt and match_dt and match_dt < start_dt:
                continue
            if end_dt and match_dt and match_dt > end_dt:
                continue

            raw = _scoreboard_shape(raw)
            parsed = _parse_event(raw, hass)
            if parsed is None:
                continue
            if parsed["league_name"] == "N/A" and only_league:
                parsed["league_name"] = only_league
            open_day = _open_kick_off_day(raw)
            if open_day:
                parsed["date"] = open_day
            if sport == "nfl":
                parsed.update(_nfl_fields(raw))
            elif sport == "rugby":
                parsed["key_events"] = _rugby_key_events(raw)

            # ESPN leaves ghost duplicates ("scheduled" long after kick-off, usually next to
            # the real finished fixture under a variant team name). Never show them.
            if (parsed.get("state") == "pre" and match_dt
                    and match_dt < _now_utc() - timedelta(hours=12)):
                continue

            if team_name:
                ht, at = parsed.get("home_team", ""), parsed.get("away_team", "")
                if team_name.lower() in ht.lower():
                    team_logo = parsed.get("home_logo")
                elif team_name.lower() in at.lower():
                    team_logo = parsed.get("away_logo")

            matches.append(parsed)

        if next_match_only:
            selected = _select_next_match(matches, recent_match_hours)
            return {
                "league_info": league_info,
                "team_name": team_name or "All",
                "team_logo": team_logo,
                "matches": [selected] if selected else [],
                "next_match": selected,
            }

        return {
            "league_info": league_info,
            "team_name": team_name or "All",
            "team_logo": team_logo,
            "matches": matches,
            "next_match": None,
        }

    except Exception:
        _LOGGER.exception("Error in process_scoreboard")
        return {"league_info": [], "team_name": team_name or "All",
                "team_logo": None, "matches": [], "next_match": None}


def process_news(data: dict) -> list[dict]:
    """Parse ESPN news endpoint payload."""
    articles: list[dict] = []
    try:
        for a in data.get("articles", []):
            images = a.get("images", []) or []
            img = images[0].get("url", "") if images else ""
            categories = a.get("categories", []) or []
            cat_name = ""
            for c in categories:
                if c.get("type") == "league":
                    cat_name = (c.get("description", "")
                                or (c.get("league", {}) or {}).get("description", ""))
                    break
            articles.append({
                "headline": a.get("headline", ""),
                "description": a.get("description", ""),
                "published": a.get("published", ""),
                "image": img,
                "link": (a.get("links", {}) or {}).get("web", {}).get("href", "")
                         or a.get("link", ""),
                "category": cat_name,
                "type": a.get("type", ""),
            })
    except Exception:
        _LOGGER.exception("Error in process_news")
    return articles


def is_within_recent_window(date_str: str | None, hours: int = 24) -> bool:
    """True if match kickoff was within the last `hours`.

    Accepts either raw ISO 8601 UTC (date_iso field) or dd/mm/yyyy HH:MM (date field).
    """
    try:
        if not date_str:
            return False
        try:
            dt = dateutil_parser.isoparse(date_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) - dt <= timedelta(hours=hours)
        except (ValueError, TypeError):
            # Fallback: local-formatted string — compare naive datetimes
            dt = datetime.strptime(date_str, "%d/%m/%Y %H:%M")
            return datetime.now() - dt <= timedelta(hours=hours)
    except Exception:
        return False


def is_within_last_48_hours(date_str: str | None) -> bool:
    return is_within_recent_window(date_str, 48)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _parse_event(raw: dict, hass) -> dict | None:
    """Convert a single ESPN event object into a normalised match dict."""
    try:
        comps = raw.get("competitions") or []
        if not comps:
            return None
        comp = comps[0]

        competitors = comp.get("competitors") or []
        if len(competitors) < 2:
            return None

        # ESPN does not guarantee competitors[0] is home — resolve by the
        # explicit homeAway field, falling back to index order if absent.
        home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
        away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

        home_team_data = home.get("team") or {}
        away_team_data = away.get("team") or {}

        def _logo(c: dict) -> str:
            t = c.get("team") or {}
            logo = t.get("logo")
            if not logo:
                logos = t.get("logos") or []
                logo = logos[0].get("href", "") if logos else ""
            return logo or ""

        # ESPN gives some French rugby clubs a flag by their short name (Perpignan "USA",
        # Vannes "VAN"). A flag against a club badge is wrong: leave it out, the card draws a shield.
        logos = {"home": _logo(home), "away": _logo(away)}
        flags = [side for side, url in logos.items() if "/teamlogos/countries/" in url]
        if len(flags) == 1 and logos["away" if flags[0] == "home" else "home"]:
            logos[flags[0]] = ""

        status = raw.get("status") or {}
        status_type = status.get("type") or {}
        venue_obj = comp.get("venue", {}) or {}
        venue_address = venue_obj.get("address", {}) or {}

        season_data = raw.get("season") or {}
        season_info = season_data.get("slug") or season_data.get("displayName") or ""

        league_name = (comp.get("league", {}) or {}).get("displayName", "N/A")
        if league_name == "N/A":
            leagues = raw.get("leagues", []) or []
            if leagues:
                league_name = leagues[0].get("name", "N/A")

        details_raw = comp.get("details") or []
        match_details = _get_details(details_raw)

        # ESPN's displayClock for rugby is always stuck at "1'" regardless of
        # actual match time. Derive a better value from the latest event clock
        # in the details array, which does contain accurate per-event times.
        espn_clock = status.get("displayClock", "N/A")
        derived = _derive_clock_from_details(details_raw)
        if derived and (espn_clock in ("1'", "0:00", "N/A") or
                        _clock_minutes(derived) > _clock_minutes(espn_clock)):
            clock = derived
        else:
            clock = espn_clock

        situation = comp.get("situation") or {}
        predictor = comp.get("predictor") or {}
        odds_list = comp.get("odds") or []
        # ESPN returns odds as [null] for TBD/placeholder fixtures (e.g. World
        # Cup group slots), so guard against a None first element.
        odds = (odds_list[0] if odds_list else None) or {}

        # Penalty shootout detection
        notes = comp.get("notes") or []
        note_text_pen = ""
        if notes:
            note_text_pen = notes[0].get("headline", "") or notes[0].get("text", "") or ""

        decided_on_penalties = False
        in_penalty_shootout = False
        penalty_home_score = None
        penalty_away_score = None

        cur_state = status_type.get("state", "")
        detail_text = status_type.get("detail", "") or ""

        if cur_state == "post" and re.search(r'on\s+penalt', note_text_pen, re.IGNORECASE):
            decided_on_penalties = True
            m_pen = re.search(
                r'^(.+?)\s+(?:win(?:s)?|advance[sd]?)\s+(\d+)[-–]\s*(\d+)\s+on\s+penalt',
                note_text_pen, re.IGNORECASE,
            )
            if m_pen:
                winner_name = m_pen.group(1).strip()
                w_score, l_score = int(m_pen.group(2)), int(m_pen.group(3))
                home_name = home_team_data.get("displayName", "")
                if winner_name.lower() == home_name.lower():
                    penalty_home_score, penalty_away_score = w_score, l_score
                else:
                    penalty_home_score, penalty_away_score = l_score, w_score
        elif cur_state == "in" and re.search(r'penalt|shootout', detail_text, re.IGNORECASE):
            in_penalty_shootout = True

        shootout_details = _get_shootout_details(details_raw)

        return {
            "event_id": raw.get("id"),
            "date": _fmt_date(hass, raw.get("date")),
            "date_iso": raw.get("date", ""),   # raw UTC ISO for time calculations
            "season_info": season_info,
            "league_name": league_name,
            "event_url": _get_event_url(raw),
            "home_team": home_team_data.get("displayName", "N/A"),
            "home_abbrev": home_team_data.get("abbreviation", ""),
            "home_color": home_team_data.get("color", ""),
            "home_alt_color": home_team_data.get("alternateColor", ""),
            "home_logo": logos["home"],
            "home_form": home.get("form", ""),
            "home_score": home.get("score", "N/A"),
            "home_statistics": _get_statistics(home),
            "home_record": _get_record(home),
            "home_top_scorer": _get_top_scorer(home),
            "home_win_probability": _safe_float_key(predictor.get("homeTeam"), "gameProjection"),
            "home_timeouts": situation.get("homeTimeouts"),
            "away_team": away_team_data.get("displayName", "N/A"),
            "away_abbrev": away_team_data.get("abbreviation", ""),
            "away_color": away_team_data.get("color", ""),
            "away_alt_color": away_team_data.get("alternateColor", ""),
            "away_logo": logos["away"],
            "away_form": away.get("form", ""),
            "away_score": away.get("score", "N/A"),
            "away_statistics": _get_statistics(away),
            "away_record": _get_record(away),
            "away_top_scorer": _get_top_scorer(away),
            "away_win_probability": _safe_float_key(predictor.get("awayTeam"), "gameProjection"),
            "away_timeouts": situation.get("awayTimeouts"),
            "state": status_type.get("state", "N/A"),
            "status": status_type.get("description", "N/A"),
            "status_detail": status_type.get("detail", "N/A"),
            "clock": clock,
            "period": status.get("period", "N/A"),
            "venue": venue_obj.get("fullName", "N/A"),
            "venue_city": venue_address.get("city", "N/A"),
            "venue_country": venue_address.get("country", "N/A"),
            "broadcast": _get_broadcast(comp),
            "attendance": comp.get("attendance", 0),
            "match_details": match_details,
            # live situation fields
            "last_play": (situation.get("lastPlay") or {}).get("text", ""),
            "down_distance_text": situation.get("downDistanceText", ""),
            "balls": situation.get("balls"),
            "strikes": situation.get("strikes"),
            "outs": situation.get("outs"),
            "on_first": situation.get("onFirst", False),
            "on_second": situation.get("onSecond", False),
            "on_third": situation.get("onThird", False),
            # odds
            "odds_details": odds.get("details", ""),
            "over_under": odds.get("overUnder"),
            # penalty shootout
            "decided_on_penalties": decided_on_penalties,
            "in_penalty_shootout": in_penalty_shootout,
            "penalty_home_score": penalty_home_score,
            "penalty_away_score": penalty_away_score,
            "shootout_details": shootout_details,
        }
    except Exception:
        _LOGGER.exception("Error parsing event %s", raw.get("id"))
        return None


def _open_kick_off_day(raw: dict) -> str | None:
    """The day of a game without a start time yet: ESPN then fills in midnight in New York."""
    comp = (raw.get("competitions") or [{}])[0]
    start = _parse_iso_utc(raw.get("date", ""))
    if start and comp.get("timeValid", raw.get("timeValid")) is False:
        return start.astimezone(ZoneInfo("America/New_York")).strftime("%d/%m/%Y")
    return None


_RUGBY_SCORES = ("try", "conversion", "penalty goal", "drop goal")


def _rugby_key_events(raw: dict) -> list[dict]:
    """Tries, kicks and cards in the shape of the summary's ``key_events`` (without substitutions)."""
    comp = (raw.get("competitions") or [{}])[0]
    names = {str((c.get("team") or {}).get("id")): (c.get("team") or {}).get("displayName", "")
             for c in comp.get("competitors") or []}
    out = []
    for d in comp.get("details") or []:
        text = (d.get("type") or {}).get("text") or ""
        if not text or _is_substitution(text):
            continue
        out.append({
            "type": text.lower(),
            "type_text": text,
            "short_text": "",
            "clock": (d.get("clock") or {}).get("displayValue", ""),
            "team": names.get(str((d.get("team") or {}).get("id")), ""),
            "athletes": [a.get("displayName", "") for a in d.get("athletesInvolved") or []],
            "scoring_play": any(word in text.lower() for word in _RUGBY_SCORES)
                            and "miss" not in text.lower(),
        })
    return out


def _is_substitution(text: str) -> bool:
    return "substitut" in text.lower()


def _scoreboard_shape(raw: dict) -> dict:
    """An event in the scoreboard's shape.

    ESPN's team schedule puts the status inside the competition and the score in an object;
    read as it is, every game had state "N/A" and was dropped from the Full Schedule sensor.
    """
    comps = raw.get("competitions") or []
    if not comps:
        return raw
    comp = dict(comps[0])
    comp["competitors"] = [
        {**c, "score": c["score"].get("displayValue", "N/A")} if isinstance(c.get("score"), dict) else c
        for c in comp.get("competitors") or []
    ]
    return {**raw, "status": raw.get("status") or comp.get("status") or {},
            "competitions": [comp, *comps[1:]]}


def _nfl_fields(raw: dict) -> dict:
    """Week number, part of the season (1 pre, 2 regular, 3 playoffs) and playoff round."""
    comp = (raw.get("competitions") or [{}])[0]
    out = {
        "week": (raw.get("week") or {}).get("number"),
        "season_type": ((raw.get("season") or {}).get("type")
                        or (raw.get("seasonType") or {}).get("type")),
    }
    notes = comp.get("notes") or []
    if out["season_type"] == 3 and notes:
        out["round"] = notes[0].get("headline") or notes[0].get("text") or ""
    return {k: v for k, v in out.items() if v}


def _select_next_match(matches: list[dict], recent_match_hours: int) -> dict | None:
    live = [m for m in matches if m.get("state") == "in"]
    if live:
        return live[0]
    # Use date_iso for accurate recency check; fall back to formatted date string
    recent = [m for m in matches
              if m.get("state") == "post"
              and is_within_recent_window(
                  m.get("date_iso") or m.get("date"), recent_match_hours)]
    if recent:
        return recent[-1]   # most recent finished match
    upcoming = [m for m in matches if m.get("state") == "pre"]
    if upcoming:
        return upcoming[0]
    return None


def _parse_league_info(data: dict, hass) -> list[dict]:
    out = []
    for league in data.get("leagues") or []:
        logos = league.get("logos") or []
        season = league.get("season") or {}
        out.append({
            "abbreviation": league.get("abbreviation", ""),
            "startDate": _fmt_date(hass, season.get("startDate"), time=False),
            "endDate": _fmt_date(hass, season.get("endDate"), time=False),
            "logo_href": logos[0].get("href", "") if logos else "",
        })
    return out


def _to_utc_dt(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso_utc(s: str) -> datetime | None:
    try:
        return dateutil_parser.isoparse(s).astimezone(timezone.utc) if s else None
    except (ValueError, TypeError):
        return None


def _fmt_date(hass, date_str: str | None, *, time: bool = True) -> str:
    try:
        parsed = dateutil_parser.isoparse(date_str).replace(tzinfo=timezone.utc)
        tz = ZoneInfo(hass.config.time_zone)
        local = parsed.astimezone(tz)
        return local.strftime("%d/%m/%Y %H:%M") if time else local.strftime("%d/%m/%Y")
    except Exception:
        return "N/A"


def _get_statistics(competitor: dict) -> dict:
    return {s.get("name", "Unknown"): s.get("displayValue", "N/A")
            for s in competitor.get("statistics") or []}


def _get_record(competitor: dict) -> str:
    records = competitor.get("records", []) or []
    summary = (records[0].get("summary") or "") if records else ""
    # Rugby has the last results here ("WLWLL"). That is the form, not a record.
    return "" if re.fullmatch(r"[WLDT]+", summary) else summary


def _get_top_scorer(competitor: dict) -> dict | None:
    for ldr in competitor.get("leaders", []) or []:
        if ldr.get("name") == "goals":
            tops = ldr.get("leaders", []) or []
            if tops:
                t = tops[0]
                a = t.get("athlete", {}) or {}
                return {
                    "name": a.get("displayName", ""),
                    "short_name": a.get("shortName", ""),
                    "value": t.get("displayValue", ""),
                }
    return None


def _get_broadcast(competition: dict) -> str:
    gbs = competition.get("geoBroadcasts", []) or []
    if gbs:
        return (gbs[0].get("media", {}) or {}).get("shortName", "")
    return ""


def _get_event_url(event: dict) -> str:
    for link in event.get("links", []) or []:
        rel = link.get("rel", []) or []
        if "desktop" in rel:
            return link.get("href", "")
    return ""


def _safe_float_key(obj: dict | None, key: str) -> float | None:
    if not obj:
        return None
    try:
        return float(obj[key])
    except (KeyError, TypeError, ValueError):
        return None


def _get_details(details: list) -> list[str]:
    events = []
    for d in details:
        evt = (d.get("type") or {}).get("text", "Unknown")
        if _is_substitution(evt or ""):
            continue  # rugby: 30 to 40 of them in one game
        clock = (d.get("clock") or {}).get("displayValue", "N/A")
        athletes = [a.get("displayName", "") for a in d.get("athletesInvolved") or []]
        events.append(f"{evt} - {clock}: {', '.join(athletes) or 'N/A'}")
    return events


def _get_shootout_details(details: list) -> list[dict]:
    """Extract penalty shootout kicks from match details.

    ESPN marks shootout events with period >= 5 (soccer) or a clock
    value matching the ESPN 'P<n>' format used for shootout rounds.
    """
    events = []
    for d in (details or []):
        evt_type = ((d.get("type") or {}).get("text") or "").lower()
        if "penalty" not in evt_type:
            continue
        period = d.get("period")
        period_num = 0
        if isinstance(period, dict):
            period_num = int(period.get("number", 0) or 0)
        elif isinstance(period, (int, float)):
            period_num = int(period)
        clock_val = ((d.get("clock") or {}).get("displayValue") or "")
        is_shootout = period_num >= 5 or bool(re.match(r'^P\d', clock_val, re.IGNORECASE))
        if not is_shootout:
            continue
        athletes = [a.get("displayName", "") for a in (d.get("athletesInvolved") or [])]
        team = ((d.get("team") or {}).get("displayName") or "")
        scored = "missed" not in evt_type
        events.append({
            "team": team,
            "player": athletes[0] if athletes else "",
            "scored": scored,
            "clock": clock_val,
        })
    return events


def _clock_minutes(clock_str: str) -> int:
    """Convert a clock string to total minutes for comparison purposes."""
    import re
    if not clock_str or clock_str == "N/A":
        return -1
    # N' rugby format, and added time: 90'+4'
    m = re.match(r"^(\d+)'?(?:\+\d+'?)?$", str(clock_str).strip())
    if m:
        return int(m.group(1))
    # MM:SS soccer format
    m = re.match(r"^(\d+):(\d+)$", str(clock_str).strip())
    if m:
        return int(m.group(1))
    return -1


def _derive_clock_from_details(details: list) -> str | None:
    """Return the latest clock seen in match details.

    ESPN's displayClock for rugby is stuck at "1'" regardless of actual
    match time. The per-event clock inside details[] IS accurate, so we
    extract the highest minute value seen across all events.
    """
    import re
    max_min: int | None = None
    for d in details:
        val = str((d.get("clock") or {}).get("displayValue", "")).strip()
        m = re.match(r"^(\d+)'?$", val)
        if m:
            mins = int(m.group(1))
            if max_min is None or mins > max_min:
                max_min = mins
    return f"{max_min}'" if max_min is not None else None
