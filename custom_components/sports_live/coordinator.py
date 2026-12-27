"""DataUpdateCoordinator for Sports Live.

One coordinator per config entry. All sensors in an entry share one
coordinator instance so ESPN is hit once per update cycle, not once per sensor.
"""
from __future__ import annotations
import asyncio
import json
import re
from datetime import datetime, timedelta

import aiohttp
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    _LOGGER, DOMAIN,
    CONF_MODE, CONF_SPORT, CONF_COMPETITION_CODE, CONF_TEAM_ID,
    CONF_TEAM_IDS, CONF_TEAM_NAMES, CONF_ENABLED_SENSORS,
    MODE_HUB, MODE_COMPETITION, MODE_TEAM, MODE_MULTI_TEAM, MODE_ALL_TODAY, MODE_NEWS, MODE_MANUAL_TEAM,
    SENSOR_STANDINGS, SENSOR_MATCHES, SENSOR_NEXT_MATCH, SENSOR_SCHEDULE,
    SENSOR_SCHEDULE_ALL, SENSOR_NEWS, SENSOR_BRACKET, SENSOR_ALL_TODAY, DATA_PLAYERS,
)
from .parsers.standings import ref_id, table_from_core, teams_by_id
from .parsers.summary import mvp_favourites, process_mvp_race, process_player_leaders, read_athlete
from .sports import get_profile

_ESPN_HEADERS = {"Accept-Language": "en"}
_TIMEOUT = aiohttp.ClientTimeout(total=15)

# Module-level season-dates cache: (espn_sport, competition) → (start, end, resolved_at)
# Shared across all coordinators so N entries in the same competition only fetch dates once.
_SEASON_DATES_CACHE: dict[tuple, tuple] = {}
_WARNED_URLS: set[str] = set()

# NFL player leaders and MVP race: asked for four times a day, shared by all coordinators.
_PLAYERS_EVERY = timedelta(hours=6)
_PLAYERS_RETRY = timedelta(minutes=10)   # after a failed try, at most three times in a row
_MVP_KEEP = timedelta(hours=24)   # how long the last known race stays when ESPN does not answer
_PLAYERS: dict = {"tried_at": None, "failed": 0, "mvp_at": None, "data": {}, "athletes": {}}
_LEADERS_URL = "https://site.api.espn.com/apis/site/v3/sports/football/nfl/leaders?limit=5"
_NFL_SEASON_URL = "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl/seasons"


def standings_is_stale(data: dict, now_year: int) -> bool:
    """True when ESPN's *default* standings belong to an old season (e.g. Top 14 → 2022-23).

    The NFL answer (conferences with divisions inside) carries no label here and is never stale:
    its season "2026" runs into 2027, and asking for 2027 in January would give an empty table.
    """
    try:
        st = ((data.get("children") or [{}])[0]).get("standings") or {}
        label = str(st.get("seasonDisplayName") or st.get("season") or "")
        years = [int(y) if len(y) == 4 else 2000 + int(y) for y in re.findall(r"\d{4}|\d{2}", label)]
        return bool(years) and max(years) < now_year
    except (ValueError, TypeError, AttributeError):
        return False


_CORE_TEAMS: dict = {}  # clubs by "league/season/id"; they do not change during a season


async def fetch_core_table(fetch, url: str, old: dict, now_year: int) -> dict:
    """This season's table from ESPN's core service, or {} when it has none either.

    Used only when the usual answer is years old and asking for the season gives nothing.
    """
    league = re.search(r"/sports/([a-z]+)/([^/?]+)/standings", url)
    if not league:
        return {}
    base = f"https://sports.core.api.espn.com/v2/sports/{league[1]}/leagues/{league[2]}/seasons"
    for year in (now_year + 1, now_year):
        groups = (await fetch(f"{base}/{year}/types/1/groups?limit=20")).get("items") or []
        tables = [await fetch(f"{base}/{year}/types/1/groups/{ref_id(g)}/standings/0") for g in groups]
        ids = {ref_id(row.get("team")) for t in tables for row in t.get("standings") or []}
        for team in ids:
            key = f"{league[2]}/{year}/{team}"
            if key not in _CORE_TEAMS:
                found = await fetch(f"{base}/{year}/teams/{team}")
                if found:
                    _CORE_TEAMS[key] = found
        teams = {t: _CORE_TEAMS[f"{league[2]}/{year}/{t}"] for t in ids if f"{league[2]}/{year}/{t}" in _CORE_TEAMS}
        table = table_from_core(old, tables, teams, year)
        if table:
            return table
    return {}


class SportsLiveCoordinator(DataUpdateCoordinator):
    """Fetch and cache all ESPN data needed by this config entry's sensors."""

    def __init__(self, hass, entry, update_interval: timedelta):
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=update_interval,
        )
        self._entry = entry
        self._mode = entry.data.get(CONF_MODE)
        self._sport_id = entry.data.get(CONF_SPORT)
        self._competition = entry.data.get(CONF_COMPETITION_CODE)
        self._team_id = entry.data.get(CONF_TEAM_ID)
        # Options-override: allow editing teams/sensors after setup via options flow
        opts = entry.options
        self._team_ids: list = opts.get(CONF_TEAM_IDS, entry.data.get(CONF_TEAM_IDS, []))
        self._team_names: list = opts.get(CONF_TEAM_NAMES, entry.data.get(CONF_TEAM_NAMES, []))
        self._enabled_sensors: list = opts.get(
            CONF_ENABLED_SENSORS, entry.data.get(CONF_ENABLED_SENSORS, [SENSOR_MATCHES])
        )
        self._profile = get_profile(self._sport_id)

        # Dynamically resolved season dates (per-coordinator; refreshed at most daily)
        self._season_start: datetime | None = None
        self._season_end: datetime | None = None
        self._season_resolved_at: datetime | None = None

    # ------------------------------------------------------------------
    # Core update
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict:
        """Fetch all data relevant to this config entry."""
        mode = self._mode
        result: dict = {}

        try:
            if mode == MODE_HUB:
                await self._resolve_season_dates()
                start, end = self._date_range_strs()
                enabled = set(self._enabled_sensors)

                scoreboard_url = self._profile.scoreboard_url(self._competition, start, end)
                result[SENSOR_MATCHES] = await self._fetch_scoreboard(scoreboard_url)

                # The NFL bracket shows the playoff picture until January; that comes from the standings.
                picture = SENSOR_BRACKET in enabled and self._profile.sport_id == "nfl"
                if ((SENSOR_STANDINGS in enabled or picture)
                        and self._profile.capabilities.supports_standings):
                    result[SENSOR_STANDINGS] = await self._fetch_standings()
                if picture:
                    result[DATA_PLAYERS] = self._players(result.get(SENSOR_STANDINGS))

                if SENSOR_NEWS in enabled and self._profile._news_url_tmpl:
                    result[SENSOR_NEWS] = await self._fetch(
                        self._profile.news_url(self._competition)
                    )

                # Per-team schedule fetch (one request per team; no batch API)
                for team_id in self._team_ids:
                    if team_id and self._profile._team_schedule_url_tmpl:
                        result[f"schedule_all_{team_id}"] = await self._fetch(
                            self._profile.team_schedule_url(
                                str(team_id), competition=self._competition or ""
                            )
                        )

            elif mode == MODE_NEWS:
                url = self._profile.news_url(self._competition)
                result[SENSOR_NEWS] = await self._fetch(url)

            elif mode == MODE_ALL_TODAY:
                url = self._profile.all_today_url()
                result[SENSOR_ALL_TODAY] = await self._fetch(url)

            elif mode in (MODE_COMPETITION,):
                # Resolve season dates first
                await self._resolve_season_dates()
                start, end = self._date_range_strs()

                scoreboard_url = self._profile.scoreboard_url(self._competition, start, end)
                result[SENSOR_MATCHES] = await self._fetch_scoreboard(scoreboard_url)

                if self._profile.capabilities.supports_standings:
                    result[SENSOR_STANDINGS] = await self._fetch_standings()
                result[DATA_PLAYERS] = self._players(result.get(SENSOR_STANDINGS))

                if (self._profile.capabilities.supports_news
                        and self._profile._news_url_tmpl):
                    news_url = self._profile.news_url(self._competition)
                    result[SENSOR_NEWS] = await self._fetch(news_url)

            elif mode in (MODE_TEAM, MODE_MANUAL_TEAM):
                await self._resolve_season_dates()
                start, end = self._date_range_strs()

                # Competition scoreboard filtered to team in Python — one call covers all
                scoreboard_url = self._profile.scoreboard_url(self._competition, start, end)
                result[SENSOR_MATCHES] = await self._fetch_scoreboard(scoreboard_url)

                # Cross-competition team schedule (per-team, ESPN has no batch endpoint)
                if (self._team_id and self._profile._team_schedule_url_tmpl):
                    schedule_url = self._profile.team_schedule_url(
                        str(self._team_id), competition=self._competition or ""
                    )
                    result[SENSOR_SCHEDULE_ALL] = await self._fetch(schedule_url)

            elif mode == MODE_MULTI_TEAM:
                # One scoreboard covers all teams; team_schedule still per-team (no batch API).
                await self._resolve_season_dates()
                start, end = self._date_range_strs()

                scoreboard_url = self._profile.scoreboard_url(self._competition, start, end)
                result[SENSOR_MATCHES] = await self._fetch_scoreboard(scoreboard_url)

                for team_id in self._team_ids:
                    if team_id and self._profile._team_schedule_url_tmpl:
                        schedule_url = self._profile.team_schedule_url(
                            str(team_id), competition=self._competition or ""
                        )
                        result[f"schedule_all_{team_id}"] = await self._fetch(schedule_url)

        except Exception as exc:
            raise UpdateFailed(f"ESPN fetch failed: {exc}") from exc

        return result

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _fetch(self, url: str) -> dict:
        if not url:
            return {}
        # Reuse Home Assistant's shared aiohttp session instead of building one
        # per request (HA best practice; avoids session churn each cycle).
        session = async_get_clientsession(self.hass)
        retries = 0
        while retries < 3:
            try:
                async with session.get(url, headers=_ESPN_HEADERS, timeout=_TIMEOUT) as resp:
                    if resp.status == 200:
                        raw = await resp.read()
                        return await self.hass.async_add_executor_job(json.loads, raw)
                    if resp.status in (400, 404, 500):
                        # 400 is a permanent "bad query"; retrying only stalls the update
                        # 15s and yields the same answer. Warn once per URL, then go quiet.
                        log = _LOGGER.debug if url in _WARNED_URLS else _LOGGER.warning
                        _WARNED_URLS.add(url)
                        log("ESPN %s returned %s", url, resp.status)
                        return {}
                    await asyncio.sleep(5)
                    retries += 1
            except (aiohttp.ClientError, asyncio.TimeoutError):
                await asyncio.sleep(5)
                retries += 1
        return {}

    async def _fetch_standings(self) -> dict:
        """Standings for the *current* season.

        ESPN's default standings can be years out of date for some leagues. If the default
        looks stale, probe the current/next season IDs and use the first with real entries;
        without any, take the table from ESPN's core service (Top 14).
        """
        url = self._profile.standings_url(self._competition)
        data = await self._fetch(url)
        now_year = datetime.now().year
        if data and standings_is_stale(data, now_year):
            sep = "&" if "?" in url else "?"
            for season in (now_year + 1, now_year):
                cand = await self._fetch(f"{url}{sep}season={season}")
                entries = (((cand.get("children") or [{}])[0]).get("standings") or {}).get("entries")
                if entries:
                    return cand
            return await fetch_core_table(self._fetch, url, data, now_year) or data
        return data

    async def _fetch_scoreboard(self, _range_url: str = "") -> dict:
        """Fetch the season scoreboard as merged per-year queries (ESPN rejects date ranges)."""
        now = datetime.now()
        start = self._season_start or now
        end = self._season_end or now
        # Derived from today + ESPN's season calendar — never hard-coded, so it rolls over
        # at New Year with no reconfiguration. Seasons straddle the new year (Aug→May), so
        # always cover the neighbouring year too; ESPN's calendar can be missing/inverted.
        years = {start.year, end.year, now.year}
        years.add(now.year + 1 if now.month >= 7 else now.year - 1)

        merged: dict = {}
        seen: set = set()
        events: list = []
        for year in sorted(years):
            data = await self._fetch(self._profile.scoreboard_year_url(self._competition, year))
            if not data:
                continue
            if not merged:
                merged = data
            for ev in data.get("events") or []:
                eid = ev.get("id")
                if eid in seen:
                    continue
                seen.add(eid)
                events.append(ev)
        if merged:
            merged["events"] = events
        return merged

    async def _resolve_season_dates(self):
        """Fetch ESPN scoreboard once to extract calendarStartDate/EndDate.

        Two-level cache:
        1. Per-coordinator (24h TTL) — fast path, avoids even the dict lookup.
        2. Module-level keyed by (sport, competition) — shared across all coordinators
           for the same competition so N entries only hit ESPN once per day.
        """
        if self._competition in ("", None):
            return
        now = datetime.now()

        # Fast path: this coordinator already has fresh dates
        if (self._season_start and self._season_end and self._season_resolved_at
                and (now - self._season_resolved_at) < timedelta(hours=24)):
            return

        # Cross-coordinator cache: another entry for same sport+competition resolved already
        cache_key = (self._profile.espn_sport, self._competition)
        cached = _SEASON_DATES_CACHE.get(cache_key)
        if cached:
            start, end, resolved_at = cached
            if (now - resolved_at) < timedelta(hours=24):
                self._season_start = start
                self._season_end = end
                self._season_resolved_at = resolved_at
                return

        url = self._profile.scoreboard_url_plain(self._competition)
        try:
            data = await self._fetch(url)
            leagues = data.get("leagues") or []
            l0 = leagues[0] if leagues else {}
            start = data.get("calendarStartDate") or l0.get("calendarStartDate")
            end = data.get("calendarEndDate") or l0.get("calendarEndDate")
            if start and end:
                s_dt = datetime.strptime(start[:10], "%Y-%m-%d")
                e_dt = datetime.strptime(end[:10], "%Y-%m-%d")
                # ESPN sometimes reports an inverted calendar (Top 14: start after end);
                # ignore it and use the rolling fallback window below.
                if e_dt > s_dt:
                    # ... or a start that is too late (Top 14: 2 January, with seven games on
                    # 27 December). Its own games prove it wrong: then take a year before the end.
                    days = [str(ev.get("date") or "")[:10] for ev in data.get("events") or []]
                    if any(day and day < start[:10] for day in days):
                        s_dt = min(s_dt, e_dt - timedelta(days=365))
                    self._season_start, self._season_end = s_dt, e_dt
        except Exception as e:
            _LOGGER.debug("Could not resolve season dates: %s", e)

        if not self._season_start or not self._season_end:
            self._season_start = now - timedelta(days=240)
            self._season_end = now + timedelta(days=240)

        self._season_resolved_at = now
        _SEASON_DATES_CACHE[cache_key] = (self._season_start, self._season_end, self._season_resolved_at)

    def _date_range_strs(self) -> tuple[str, str]:
        s = (self._season_start or datetime.now() - timedelta(days=240)).strftime("%Y%m%d")
        e = (self._season_end or datetime.now() + timedelta(days=240)).strftime("%Y%m%d")
        return s, e

    def _players(self, standings: dict | None) -> dict:
        """What is known now of the NFL leaders and MVP race.

        Asking ESPN happens beside the normal update, so a slow or failing answer cannot hold up
        or break the tables and matches; the news is shown from the next update on.
        """
        if self._profile.sport_id != "nfl" or self._competition != "nfl":
            return {}
        now = datetime.now()
        tried_at = _PLAYERS["tried_at"]
        if tried_at is None or now - tried_at >= _PLAYERS_EVERY:
            _PLAYERS["tried_at"] = now
            self._entry.async_create_background_task(
                self.hass, self._update_players(standings or {}), "sports_live_nfl_players"
            )
        return dict(_PLAYERS["data"])

    async def _update_players(self, standings: dict) -> None:
        shown = _PLAYERS["data"]
        complete = False
        try:
            raw = await self._fetch(_LEADERS_URL)
            if raw:
                leaders = process_player_leaders(raw)
                if leaders:
                    shown["player_leaders"] = leaders
                else:
                    shown.pop("player_leaders", None)

            race = await self._fetch_mvp_race(standings)
            if race:
                shown["mvp_race"] = race
                _PLAYERS["mvp_at"] = datetime.now()
            elif race is not None or datetime.now() - (_PLAYERS["mvp_at"] or datetime.min) > _MVP_KEEP:
                shown.pop("mvp_race", None)
            complete = bool(raw) and race is not None
        except asyncio.CancelledError:
            _PLAYERS["tried_at"] = None  # stopped by a reload: ask again after it
            raise
        except Exception as exc:  # extra information only: never more than a line in the log
            _LOGGER.warning("Could not update the NFL leaders and MVP race: %s", exc)
        _PLAYERS["failed"] = 0 if complete else _PLAYERS["failed"] + 1
        if 1 <= _PLAYERS["failed"] <= 3:
            _PLAYERS["tried_at"] = datetime.now() - _PLAYERS_EVERY + _PLAYERS_RETRY

    async def _fetch_mvp_race(self, standings: dict) -> list | None:
        """The race; [] when ESPN has no such list; None when it could not be asked in full."""
        # The season ESPN is in, not the calendar year: season 2026 runs until February 2027.
        year = (standings.get("season") or {}).get("year")
        if not year:
            return None
        futures = await self._fetch(f"{_NFL_SEASON_URL}/{year}/futures?limit=100")
        if not futures:
            return None
        favourites = mvp_favourites(futures)
        known = _PLAYERS["athletes"].setdefault(year, {})
        for favourite in favourites:
            pid = favourite["id"]
            if pid not in known:
                person = read_athlete(await self._fetch(f"{_NFL_SEASON_URL}/{year}/athletes/{pid}"))
                if person:
                    known[pid] = person
        race = process_mvp_race(favourites, known, teams_by_id(standings))
        return None if favourites and not race else race

    async def fetch_summary(self, event_id: str) -> dict:
        """One-off summary fetch for a specific event (used by next_match enrichment)."""
        url = self._profile.summary_url(self._competition, event_id)
        return await self._fetch(url)
