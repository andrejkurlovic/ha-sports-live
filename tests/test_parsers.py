"""Tests for sport-agnostic parsers using saved ESPN fixtures."""
import json
import sys
import os
from pathlib import Path
from unittest.mock import MagicMock
import pytest

# Allow importing the integration without a full HA install
sys.path.insert(0, str(Path(__file__).parent.parent))

# Stub out HA modules before importing integration code
for mod in ["homeassistant", "homeassistant.helpers",
            "homeassistant.helpers.update_coordinator",
            "homeassistant.helpers.entity",
            "homeassistant.helpers.storage",
            "homeassistant.helpers.aiohttp_client",
            "homeassistant.components",
            "homeassistant.components.sensor",
            "homeassistant.config_entries",
            "homeassistant.core"]:
    sys.modules.setdefault(mod, MagicMock())

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _frozen_past_now(monkeypatch, request):
    """Saved fixtures are old snapshots; pin 'now' before them so ghost-filtering is inert."""
    if request.node.get_closest_marker("real_now"):
        return
    from datetime import datetime, timezone
    from custom_components.sports_live.parsers import scoreboard
    monkeypatch.setattr(scoreboard, "_now_utc", lambda: datetime(2000, 1, 1, tzinfo=timezone.utc))


def _load(sport: str, name: str) -> dict:
    return json.loads((FIXTURES / sport / f"{name}.json").read_text())


def _mock_hass():
    hass = MagicMock()
    hass.config.time_zone = "UTC"
    return hass


# ---------------------------------------------------------------------------
# Scoreboard parser
# ---------------------------------------------------------------------------

class TestSoccerScoreboard:
    def setup_method(self):
        from custom_components.sports_live.parsers.scoreboard import process_scoreboard
        self.parse = process_scoreboard
        self.data = _load("soccer", "scoreboard")
        self.hass = _mock_hass()

    def test_returns_two_matches(self):
        result = self.parse(self.data, self.hass)
        assert len(result["matches"]) == 2

    def test_pre_match_state(self):
        result = self.parse(self.data, self.hass)
        pre = [m for m in result["matches"] if m["state"] == "pre"]
        assert pre, "Expected at least one pre-match"
        match = pre[0]
        assert "Internazionale" in match["home_team"]
        assert "AC Milan" in match["away_team"]

    def test_post_match_state(self):
        result = self.parse(self.data, self.hass)
        post = [m for m in result["matches"] if m["state"] == "post"]
        assert post
        match = post[0]
        assert match["home_score"] == "1"
        assert match["away_score"] == "1"

    def test_team_filter(self):
        result = self.parse(self.data, self.hass, team_name="Internazionale")
        assert all("Internazionale" in (m["home_team"] + m["away_team"]) for m in result["matches"])

    def test_next_match_only_returns_one(self):
        result = self.parse(self.data, self.hass, next_match_only=True)
        # Should prioritise live > recent_post > pre
        assert result["next_match"] is not None

    def test_match_details_parsed(self):
        result = self.parse(self.data, self.hass)
        post = [m for m in result["matches"] if m["state"] == "post"]
        assert post
        # The Juventus-Napoli match has 2 goals in details
        assert len(post[0]["match_details"]) == 2

    def test_league_info_extracted(self):
        result = self.parse(self.data, self.hass)
        assert result["league_info"]
        assert result["league_info"][0]["abbreviation"] == "ITA.1"

    def test_date_range_filter_excludes_out_of_range(self):
        # All events are in April 2025; filtering to 2024 should exclude them
        result = self.parse(
            self.data, self.hass,
            start_date="2024-01-01",
            end_date="2024-12-31",
        )
        assert result["matches"] == []


class TestNFLScoreboard:
    def setup_method(self):
        from custom_components.sports_live.parsers.scoreboard import process_scoreboard
        self.parse = process_scoreboard
        self.data = _load("nfl", "scoreboard")
        self.hass = _mock_hass()

    def test_returns_one_match(self):
        result = self.parse(self.data, self.hass)
        assert len(result["matches"]) == 1

    def test_chiefs_won(self):
        result = self.parse(self.data, self.hass)
        m = result["matches"][0]
        assert m["home_score"] == "22"
        assert m["away_score"] == "19"
        assert m["state"] == "post"

    def test_venue_and_city(self):
        result = self.parse(self.data, self.hass)
        m = result["matches"][0]
        assert "Superdome" in m["venue"]
        assert m["venue_city"] == "New Orleans"

    def test_broadcasting(self):
        result = self.parse(self.data, self.hass)
        m = result["matches"][0]
        assert m["broadcast"] == "CBS"


class TestRugbyScoreboard:
    def setup_method(self):
        from custom_components.sports_live.parsers.scoreboard import process_scoreboard
        self.parse = process_scoreboard
        self.data = _load("rugby", "scoreboard")
        self.hass = _mock_hass()

    def test_returns_one_match(self):
        result = self.parse(self.data, self.hass)
        assert len(result["matches"]) == 1

    def test_pre_state(self):
        result = self.parse(self.data, self.hass)
        m = result["matches"][0]
        assert m["state"] == "pre"
        assert "Bath Rugby" in m["home_team"]
        assert "Harlequins" in m["away_team"]

    def test_records_parsed(self):
        result = self.parse(self.data, self.hass)
        m = result["matches"][0]
        assert m["home_record"] == "16-2-2"


# ---------------------------------------------------------------------------
# Standings parser
# ---------------------------------------------------------------------------

class TestSoccerStandings:
    def setup_method(self):
        from custom_components.sports_live.parsers.standings import process_standings
        self.parse = process_standings
        self.data = _load("soccer", "standings")

    def test_returns_standings_groups(self):
        result = self.parse(self.data)
        assert "standings_groups" in result
        assert result["standings_groups"]

    def test_inter_is_first(self):
        result = self.parse(self.data)
        group = result["standings_groups"][0]
        standings = group["standings"]
        assert standings[0]["team_name"] == "Internazionale"
        assert standings[0]["rank"] == 1
        assert standings[0]["points"] == "74"

    def test_goals_for_against(self):
        result = self.parse(self.data)
        group = result["standings_groups"][0]
        inter = group["standings"][0]
        assert inter["goals_for"] == "72"
        assert inter["goals_against"] == "24"
        assert inter["goal_difference"] == "+48"

    def test_season_dynamic(self):
        result = self.parse(self.data)
        # Should not hardcode 2024 — picks current year or nearby
        assert result["season"] != "N/A"


class TestRugbyStandings:
    def setup_method(self):
        from custom_components.sports_live.parsers.standings import process_standings
        self.parse = process_standings
        self.data = _load("rugby", "standings")

    def test_returns_standings_group(self):
        result = self.parse(self.data)
        assert "standings_groups" in result
        assert result["standings_groups"]

    def test_northampton_is_first(self):
        result = self.parse(self.data)
        standings = result["standings_groups"][0]["standings"]
        assert standings[0]["team_name"] == "Northampton Saints"
        assert standings[0]["rank"] == 1
        assert standings[0]["points"] == "74"

    def test_rugby_specific_stats_present(self):
        result = self.parse(self.data)
        entry = result["standings_groups"][0]["standings"][0]
        # Rugby exposes bonus points and tries
        assert entry["bonus_points"] != "N/A"
        assert entry["tries_for"] != "N/A"
        assert entry["tries_against"] != "N/A"

    def test_wins_draws_losses_resolved(self):
        result = self.parse(self.data)
        entry = result["standings_groups"][0]["standings"][0]
        # gamesWon / gamesDrawn / gamesLost aliases should resolve
        assert entry["wins"] != "N/A"
        assert entry["draws"] != "N/A"
        assert entry["losses"] != "N/A"


class TestMergedPoolStandings:
    """ESPN puts both Nations Championship pools under 'Northern Hemisphere'."""

    def setup_method(self):
        from custom_components.sports_live.parsers.standings import process_standings
        self.result = process_standings(_load("rugby", "standings_nations_championship"))

    def test_split_into_two_pools(self):
        groups = {g["name"]: [r["team_abbrev"] for r in g["standings"]] for g in self.result["standings_groups"]}
        assert set(groups) == {"Northern Hemisphere", "Southern Hemisphere"}
        assert groups["Northern Hemisphere"] == ["FRA", "ENG", "IRE", "SCO", "WAL", "ITA"]
        assert groups["Southern Hemisphere"] == ["NZL", "SOU", "ARG", "AUS", "JPN", "FIJ"]

    def test_ranks_unique_per_pool(self):
        for g in self.result["standings_groups"]:
            assert [r["rank"] for r in g["standings"]] == [1, 2, 3, 4, 5, 6]


# ---------------------------------------------------------------------------
# Bracket parser
# ---------------------------------------------------------------------------

class TestBracketParser:
    def setup_method(self):
        from custom_components.sports_live.parsers.bracket import process_bracket
        self.parse = process_bracket

    def test_empty_data_returns_structure(self):
        result = self.parse({})
        assert result["rounds"] == []
        assert result["ties_count"] == 0

    def test_no_valid_events_empty_rounds(self):
        data = {
            "events": [
                {
                    "id": "x",
                    "date": "2025-03-05T20:00Z",
                    "status": {"type": {"state": "post"}},
                    "competitions": [
                        {
                            "notes": [],   # no note → not a KO game
                            "competitors": []
                        }
                    ]
                }
            ]
        }
        result = self.parse(data)
        assert result["rounds"] == []


# ---------------------------------------------------------------------------
# News parser
# ---------------------------------------------------------------------------

class TestNewsParser:
    def setup_method(self):
        from custom_components.sports_live.parsers.scoreboard import process_news
        self.parse = process_news

    def test_empty_returns_empty_list(self):
        assert self.parse({}) == []

    def test_parses_articles(self):
        data = {
            "articles": [
                {
                    "headline": "Napoli win title",
                    "description": "SSC Napoli won the Serie A title.",
                    "published": "2025-04-21T20:00Z",
                    "images": [{"url": "https://example.com/img.jpg"}],
                    "links": {"web": {"href": "https://espn.com/story/1"}},
                    "categories": [{"type": "league", "description": "Serie A"}],
                    "type": "Story",
                }
            ]
        }
        result = self.parse(data)
        assert len(result) == 1
        assert result[0]["headline"] == "Napoli win title"
        assert result[0]["category"] == "Serie A"
        assert result[0]["link"] == "https://espn.com/story/1"


# ---------------------------------------------------------------------------
# Sport registry
# ---------------------------------------------------------------------------

class TestSportRegistry:
    def test_all_sports_present(self):
        from custom_components.sports_live.sports.registry import SPORT_REGISTRY
        assert "soccer" in SPORT_REGISTRY
        assert "nfl" in SPORT_REGISTRY
        assert "rugby" in SPORT_REGISTRY

    def test_soccer_has_standings(self):
        from custom_components.sports_live.sports import get_profile
        p = get_profile("soccer")
        assert p.capabilities.supports_standings

    def test_nfl_has_standings(self):
        from custom_components.sports_live.sports import get_profile
        p = get_profile("nfl")
        assert p.capabilities.supports_standings

    def test_rugby_has_standings(self):
        from custom_components.sports_live.sports import get_profile
        p = get_profile("rugby")
        assert p.capabilities.supports_standings

    def test_soccer_has_lineup(self):
        from custom_components.sports_live.sports import get_profile
        p = get_profile("soccer")
        assert p.capabilities.supports_lineup

    def test_nfl_no_lineup(self):
        from custom_components.sports_live.sports import get_profile
        p = get_profile("nfl")
        assert not p.capabilities.supports_lineup

    def test_url_templates_build_correctly(self):
        from custom_components.sports_live.sports import get_profile
        p = get_profile("soccer")
        url = p.scoreboard_url("ita.1", "20240817", "20250601")
        assert "ita.1" in url
        assert "20240817" in url
        assert "20250601" in url

    def test_rugby_numeric_competition_ids(self):
        from custom_components.sports_live.sports import get_profile
        p = get_profile("rugby")
        assert p.numeric_competition_ids

    def test_nfl_knockout_competitions_include_nfl(self):
        from custom_components.sports_live.sports import get_profile
        p = get_profile("nfl")
        assert "nfl" in p.knockout_competitions


# ---------------------------------------------------------------------------
# UK Broadcast Rights
# ---------------------------------------------------------------------------

class TestUKBroadcastRights:
    def test_known_competition_returns_channels(self):
        from custom_components.sports_live.broadcast_rights import get_uk_channels
        channels = get_uk_channels("eng.1")
        assert "Sky Sports" in channels

    def test_rugby_premiership_is_tnt(self):
        from custom_components.sports_live.broadcast_rights import get_uk_channels
        channels = get_uk_channels("267979")
        assert "TNT Sports" in channels

    def test_six_nations_is_bbc_itv(self):
        from custom_components.sports_live.broadcast_rights import get_uk_channels
        channels = get_uk_channels("180659")
        assert "BBC" in channels
        assert "ITV" in channels

    def test_nfl_includes_sky(self):
        from custom_components.sports_live.broadcast_rights import get_uk_channels
        channels = get_uk_channels("nfl")
        assert "Sky Sports" in channels

    def test_unknown_competition_returns_empty(self):
        from custom_components.sports_live.broadcast_rights import get_uk_channels
        assert get_uk_channels("unknown.competition") == []

    def test_enrich_adds_broadcast_uk_field(self):
        from custom_components.sports_live.broadcast_rights import enrich_matches_with_uk_broadcast
        matches = [{"home_team": "Arsenal", "broadcast": "NBC"}]
        enrich_matches_with_uk_broadcast(matches, "eng.1")
        assert "broadcast_uk" in matches[0]
        assert "Sky Sports" in matches[0]["broadcast_uk"]

    def test_enrich_preserves_existing_broadcast(self):
        from custom_components.sports_live.broadcast_rights import enrich_matches_with_uk_broadcast
        matches = [{"broadcast": "NBC"}]
        enrich_matches_with_uk_broadcast(matches, "eng.1")
        assert matches[0]["broadcast"] == "NBC"

    def test_enrich_unknown_competition_gives_empty_string(self):
        from custom_components.sports_live.broadcast_rights import enrich_matches_with_uk_broadcast
        matches = [{"broadcast": ""}]
        enrich_matches_with_uk_broadcast(matches, "unknown.xyz")
        assert matches[0]["broadcast_uk"] == ""


# ---------------------------------------------------------------------------
# Home/away resolution by homeAway field (not array index)
# ---------------------------------------------------------------------------

class TestHomeAwayResolution:
    def _event(self, competitors):
        return {
            "events": [{
                "id": "1",
                "date": "2026-06-14T18:00Z",
                "status": {"type": {"state": "post", "description": "Final"}},
                "competitions": [{"competitors": competitors}],
            }]
        }

    def test_away_listed_first_still_maps_correctly(self):
        from custom_components.sports_live.parsers.scoreboard import process_scoreboard
        # ESPN sometimes lists the away competitor at index 0.
        competitors = [
            {"homeAway": "away", "score": "1",
             "team": {"displayName": "Away FC"}},
            {"homeAway": "home", "score": "3",
             "team": {"displayName": "Home FC"}},
        ]
        result = process_scoreboard(self._event(competitors), _mock_hass())
        m = result["matches"][0]
        assert m["home_team"] == "Home FC"
        assert m["away_team"] == "Away FC"
        assert m["home_score"] == "3"
        assert m["away_score"] == "1"

    def test_index_fallback_when_homeaway_absent(self):
        from custom_components.sports_live.parsers.scoreboard import process_scoreboard
        competitors = [
            {"score": "2", "team": {"displayName": "First"}},
            {"score": "0", "team": {"displayName": "Second"}},
        ]
        result = process_scoreboard(self._event(competitors), _mock_hass())
        m = result["matches"][0]
        assert m["home_team"] == "First"
        assert m["away_team"] == "Second"


# ---------------------------------------------------------------------------
# Summary parser — scoring plays, win probability, stat leaders (all sports)
# ---------------------------------------------------------------------------

class TestSummaryParser:
    def test_parses_scoring_plays(self):
        from custom_components.sports_live.parsers.summary import process_summary
        data = {"plays": [
            {"scoringPlay": False, "text": "Jump ball"},
            {"scoringPlay": True, "text": "Brunson makes 3pt",
             "homeScore": 55, "awayScore": 48,
             "period": {"displayValue": "3rd Quarter"},
             "clock": {"displayValue": "7:12"}, "team": {"id": "18"},
             "scoreValue": 3},
        ]}
        out = process_summary(data)
        assert len(out["scoring_plays"]) == 1
        sp = out["scoring_plays"][0]
        assert sp["home_score"] == 55
        assert sp["period"] == "3rd Quarter"
        assert sp["team_id"] == "18"

    def test_win_probability_from_summary(self):
        from custom_components.sports_live.parsers.summary import process_summary
        data = {"winprobability": [
            {"homeWinPercentage": 0.4, "tiePercentage": 0.0},
            {"homeWinPercentage": 0.93, "tiePercentage": 0.0},
        ]}
        out = process_summary(data)
        assert out["summary_home_win_probability"] == 93.0
        assert out["summary_away_win_probability"] == 7.0

    def test_stat_leaders_parsed(self):
        from custom_components.sports_live.parsers.summary import process_summary
        data = {"leaders": [{
            "team": {"id": "5", "displayName": "Lakers"},
            "leaders": [
                {"name": "points", "displayName": "Points",
                 "leaders": [{"displayValue": "30",
                              "athlete": {"displayName": "Player A",
                                          "shortName": "A. Player"}}]},
            ],
        }]}
        out = process_summary(data)
        assert len(out["stat_leaders"]) == 1
        tl = out["stat_leaders"][0]
        assert tl["team_name"] == "Lakers"
        assert tl["categories"][0]["athlete"] == "Player A"
        assert tl["categories"][0]["value"] == "30"

    def test_empty_summary_safe(self):
        from custom_components.sports_live.parsers.summary import process_summary
        out = process_summary({})
        assert out["scoring_plays"] == []
        assert out["stat_leaders"] == []
        assert "summary_home_win_probability" not in out


class TestOddsPlaceholderEvent:
    """Regression: ESPN returns odds:[null] for TBD fixtures (World Cup slots)."""
    def test_none_odds_element_does_not_crash(self):
        from custom_components.sports_live.parsers.scoreboard import process_scoreboard
        data = {"events": [{
            "id": "1", "date": "2026-06-14T18:00Z",
            "status": {"type": {"state": "pre", "description": "Scheduled"}},
            "competitions": [{
                "competitors": [
                    {"homeAway": "home", "team": {"displayName": "Home FC"}},
                    {"homeAway": "away", "team": {"displayName": "Away FC"}},
                ],
                "odds": [None],
            }],
        }]}
        result = process_scoreboard(data, _mock_hass())
        assert len(result["matches"]) == 1
        assert result["matches"][0]["odds_details"] == ""


class TestUSStandings:
    """NBA/NHL/MLB/NFL standings: conference groups + US-specific fields."""
    def _payload(self):
        # Mirrors ESPN web/v2 shape: top node -> conference children -> entries
        def entry(name, wins, losses, pct, gb, streak, seed, otl=""):
            stats = [
                {"name": "wins", "displayValue": wins},
                {"name": "losses", "displayValue": losses},
                {"name": "winPercent", "displayValue": pct},
                {"name": "gamesBehind", "displayValue": gb},
                {"name": "streak", "displayValue": streak},
                {"name": "playoffSeed", "displayValue": seed},
            ]
            if otl:
                stats.append({"name": "otLosses", "displayValue": otl})
            return {"team": {"id": "1", "displayName": name}, "stats": stats}
        return {
            "seasons": [],
            "children": [
                {"name": "Eastern Conference", "standings": {"entries": [
                    entry("Detroit Pistons", "60", "22", ".732", "-", "W3", "1"),
                ]}},
                {"name": "Western Conference", "standings": {"entries": [
                    entry("OKC Thunder", "68", "14", ".829", "-", "W5", "1"),
                ]}},
            ],
        }

    def test_two_conference_groups(self):
        from custom_components.sports_live.parsers.standings import process_standings
        r = process_standings(self._payload())
        assert len(r["standings_groups"]) == 2
        assert r["standings_groups"][0]["name"] == "Eastern Conference"

    def test_us_fields_present(self):
        from custom_components.sports_live.parsers.standings import process_standings
        t = process_standings(self._payload())["standings_groups"][0]["standings"][0]
        assert t["wins"] == "60"
        assert t["losses"] == "22"
        assert t["win_pct"] == ".732"
        assert t["streak"] == "W3"
        assert t["playoff_seed"] == "1"

    def test_nested_divisions_flattened(self):
        from custom_components.sports_live.parsers.standings import process_standings
        # Conference has no direct entries but nests divisions with entries
        data = {"children": [{
            "name": "American League",
            "children": [
                {"name": "AL East", "standings": {"entries": [
                    {"team": {"id": "9", "displayName": "Yankees"},
                     "stats": [{"name": "wins", "displayValue": "42"},
                               {"name": "losses", "displayValue": "27"}]},
                ]}},
            ],
        }]}
        r = process_standings(data)
        # The division group (which actually has entries) is surfaced
        names = [g["name"] for g in r["standings_groups"]]
        assert "AL East" in names
        assert r["standings_groups"][0]["standings"][0]["team_name"] == "Yankees"

    def test_soccer_fields_still_work(self):
        from custom_components.sports_live.parsers.standings import process_standings
        data = {"children": [{"name": "EPL", "standings": {"entries": [
            {"team": {"id": "1", "displayName": "Arsenal"}, "stats": [
                {"name": "gamesPlayed", "displayValue": "38"},
                {"name": "wins", "displayValue": "26"},
                {"name": "ties", "displayValue": "7"},
                {"name": "losses", "displayValue": "5"},
                {"name": "pointsFor", "displayValue": "71"},
                {"name": "pointsAgainst", "displayValue": "27"},
                {"name": "pointDifferential", "displayValue": "+44"},
                {"name": "points", "displayValue": "85"},
            ]},
        ]}}]}
        t = process_standings(data)["standings_groups"][0]["standings"][0]
        assert t["wins"] == "26"
        assert t["draws"] == "7"
        assert t["goal_difference"] == "+44"
        assert t["points"] == "85"


class TestNFLStandings:
    """Real ESPN answers of 26 Dec 2026. ESPN's list is ordered by clinched / out / undecided."""

    def setup_method(self):
        from custom_components.sports_live.parsers.standings import process_standings
        self.parse = process_standings
        self.level3 = _load("nfl", "standings_level3")

    @staticmethod
    def _places(result):
        return [[(r["rank"], r["team_abbrev"]) for r in g["standings"]] for g in result["standings_groups"]]

    def _set_seeds(self, data, value):
        """Give every team this seed; None removes the stat, as before ESPN has any."""
        for conf in data["children"]:
            for div in conf["children"]:
                for e in div["standings"]["entries"]:
                    e["stats"] = [s for s in e["stats"] if s["name"] != "playoffSeed"]
                    if value is not None:
                        e["stats"].append({"name": "playoffSeed", "displayValue": value})
        return data

    def test_right_places_from_espns_default_list(self):
        afc, nfc = self._places(self.parse(_load("nfl", "standings_default")))
        assert afc[:8] == [(1, "BUF"), (2, "DEN"), (3, "JAX"), (4, "CIN"), (5, "KC"), (6, "PIT"), (7, "NE"), (8, "CLE")]
        assert nfc[:8] == [(1, "SF"), (2, "CHI"), (3, "NYG"), (4, "CAR"), (5, "DET"), (6, "MIN"), (7, "SEA"), (8, "LAR")]
        assert [r for r, _ in afc] == [r for r, _ in nfc] == list(range(1, 17))

    def test_full_output(self):
        # The card's preview page shows this same file.
        assert self.parse(self.level3) == _load("nfl", "standings_expected")["standings"]

    def test_divisions_change_nothing_in_the_conference_tables(self):
        # Also proves our "games behind" per conference is ESPN's own number for all 32 teams.
        a = self.parse(self.level3)["standings_groups"]
        b = self.parse(_load("nfl", "standings_default"))["standings_groups"]
        extra = ("division", "division_games_behind")
        for x, y in zip(a, b):
            assert x["name"] == y["name"]
            assert [{k: v for k, v in r.items() if k not in extra} for r in x["standings"]] == y["standings"]

    def test_eight_divisions_of_four(self):
        from collections import Counter
        rows = [r for g in self.parse(self.level3)["standings_groups"] for r in g["standings"]]
        count = Counter(r["division"] for r in rows)
        assert len(count) == 8 and set(count.values()) == {4}
        east = [(r["team_abbrev"], r["division_games_behind"]) for r in rows if r["division"] == "AFC East"]
        assert east == [("BUF", "-"), ("NE", "4.5"), ("NYJ", "7.5"), ("MIA", "11.5")]

    @pytest.mark.parametrize("seed", [None, "0"])
    def test_without_seeds_win_percentage_then_point_difference(self, seed):
        afc, nfc = self._places(self.parse(self._set_seeds(self.level3, seed)))
        # CIN and KC are both 9-5 (+61, +99); NE and CLE both 8-6 (+8, -12)
        assert [t for _, t in afc[:8]] == ["BUF", "DEN", "JAX", "KC", "CIN", "PIT", "NE", "CLE"]
        assert [t for _, t in nfc[:5]] == ["SF", "CHI", "DET", "MIN", "SEA"]
        assert [r for r, _ in afc] == list(range(1, 17))

    def test_seed_zero_is_not_shown(self):
        groups = self.parse(self._set_seeds(self.level3, "0"))["standings_groups"]
        assert all("playoff_seed" not in r for g in groups for r in g["standings"])

    def test_attributes_fit_the_recorder(self, tmp_path):
        # Home Assistant does not store more than 16384 bytes; leave room for name and icon.
        attrs = {**self.parse(self.level3), "competition_code": "nfl", "sport": "nfl"}
        size = len(json.dumps(attrs, separators=(",", ":"), ensure_ascii=False).encode())
        assert size < 15000


class TestListInTheWrongOrder:
    """The class of fault: ESPN's list order must never become the place."""

    def _data(self, uid, rows):
        return {"uid": uid, "children": [{"name": "Conf", "standings": {"entries": [
            {"team": {"id": n, "displayName": n, "abbreviation": n},
             "stats": [{"name": k, "displayValue": v} for k, v in stats.items()]}
            for n, stats in rows]}}]}

    def _order(self, uid, rows):
        from custom_components.sports_live.parsers.standings import process_standings
        table = process_standings(self._data(uid, rows))["standings_groups"][0]["standings"]
        return [(r["rank"], r["team_abbrev"]) for r in table]

    @pytest.mark.parametrize("uid", ["s:20~l:28", "s:40~l:46", "s:70~l:90", "s:1~l:10"])
    def test_us_leagues_follow_the_seed(self, uid):
        rows = [("C", {"playoffSeed": "3"}), ("A", {"playoffSeed": "1"}), ("B", {"playoffSeed": "2"})]
        assert self._order(uid, rows) == [(1, "A"), (2, "B"), (3, "C")]

    def test_hockey_without_seeds_uses_points(self):
        rows = [("A", {"playoffSeed": "0", "wins": "10", "losses": "2", "points": "20"}),
                ("B", {"playoffSeed": "0", "wins": "9", "losses": "9", "points": "22"})]
        assert self._order("s:70~l:90", rows) == [(1, "B"), (2, "A")]

    def test_first_day_of_the_season_is_by_name(self):
        rows = [(n, {"winPercent": ".000", "wins": "0", "losses": "0"}) for n in ("C", "A", "B")]
        assert self._order("s:20~l:28", rows) == [(1, "A"), (2, "B"), (3, "C")]

    @pytest.mark.parametrize("uid", ["s:600~l:770", "s:300~l:1"])
    def test_soccer_and_rugby_stay_as_espn_sends_them(self, uid):
        rows = [("C", {"playoffSeed": "3", "winPercent": ".1"}), ("A", {"playoffSeed": "1", "winPercent": ".9"})]
        assert self._order(uid, rows) == [(1, "C"), (2, "A")]


class TestNFLPlayoffPicture:
    def setup_method(self):
        from datetime import datetime, timezone
        from custom_components.sports_live.parsers.standings import process_playoff_picture
        self.now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
        self.data = _load("nfl", "standings_level3")
        self.picture = lambda rounds=None, now=None: process_playoff_picture(self.data, rounds, now or self.now)

    def test_full_output(self):
        assert self.picture() == _load("nfl", "standings_expected")["playoff_picture"]

    def test_games_and_hunt(self):
        nfc = self.picture()["conferences"][1]
        assert nfc["bye"]["abbrev"] == "SF"
        assert [(g["away"]["seed"], g["home"]["seed"]) for g in nfc["games"]] == [(7, 2), (6, 3), (5, 4)]
        assert [t["abbrev"] for t in nfc["hunt"]] == ["LAR", "GB", "WSH"]  # six others are out

    def test_letter_without_espns_words_is_left_out(self):
        entry = self.data["children"][0]["children"][0]["standings"]["entries"][0]  # Buffalo
        clinch = next(s for s in entry["stats"] if s["name"] == "clincher")
        clinch["displayValue"], clinch["description"] = "?", ""
        assert "clinch" not in self.picture()["conferences"][0]["bye"]

    def test_real_game_takes_over_but_a_placeholder_does_not(self):
        tie = lambda a, b: [{"name": "x", "ties": [{"team_a": {"name": a}, "team_b": {"name": b}}]}]
        assert self.picture(tie("AFC Champion", "NFC Champion"))
        assert self.picture(tie("Denver Broncos", "New England Patriots")) == {}

    def test_nothing_without_seeds_or_after_the_season(self):
        from datetime import datetime, timezone
        assert self.picture(now=datetime(2027, 3, 1, tzinfo=timezone.utc)) == {}
        for conf in self.data["children"]:
            for div in conf["children"]:
                for e in div["standings"]["entries"]:
                    e["stats"] = [s for s in e["stats"] if s["name"] != "playoffSeed"]
        assert self.picture() == {}


class TestScoreboardYearUrls:
    """ESPN rejects dates=START-END with HTTP 400 for every sport; query per year."""

    def test_year_url_all_sports(self):
        from custom_components.sports_live.sports import get_profile
        for sport, path in (("rugby", "rugby/270557"), ("soccer", "soccer/eng.1"), ("nfl", "football/nfl")):
            url = get_profile(sport).scoreboard_year_url(path.split("/", 1)[1], 2027)
            assert url.endswith(f"/{path}/scoreboard?limit=1000&dates=2027")


class TestSeasonStatus:
    from datetime import datetime, timedelta, timezone
    NOW = datetime(2026, 10, 10, 12, 0, tzinfo=timezone.utc)

    def _m(self, state, days):
        return {"state": state, "date_iso": (self.NOW + self.timedelta(days=days)).isoformat()}

    def _st(self, matches, **kw):
        from custom_components.sports_live.season import compute_season_status
        return compute_season_status(matches, now=self.NOW, **kw)

    def test_live_wins(self):
        r = self._st([self._m("in", 0), self._m("pre", 300)])
        assert r["season_status"] == "live" and r["show_card"]

    def test_active_when_next_within_window(self):
        r = self._st([self._m("post", -30), self._m("pre", 5), self._m("pre", 12)])
        assert r["season_status"] == "active" and r["days_until_next_match"] == 5.0

    def test_recent_final_still_shown_then_idle(self):
        # tournament over, next one 4 years away: show the final for 24h, then hide
        assert self._st([self._m("post", -0.5), self._m("pre", 1400)])["season_status"] == "recent"
        r = self._st([self._m("post", -3), self._m("pre", 1400)])
        assert r["season_status"] == "idle" and not r["show_card"]

    def test_idle_threshold_configurable(self):
        ms = [self._m("post", -40), self._m("pre", 200)]
        assert self._st(ms)["season_status"] == "idle"
        assert self._st(ms, idle_days=365)["season_status"] == "active"

    def test_unknown_state_inferred_from_date(self):
        # NFL/rugby team-schedule payloads parse with state "N/A"
        r = self._st([self._m("N/A", -20), self._m("N/A", 7)])
        assert r["season_status"] == "active" and r["days_until_next_match"] == 7.0

    def test_no_fixtures_is_idle(self):
        assert self._st([])["season_status"] == "idle"


class TestInvertedSeasonCalendar:
    def test_inverted_calendar_falls_back_to_rolling_window(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        import importlib.util
        from custom_components.sports_live.sports import get_profile
        # Fresh copy of the module with a real base class (the file-level HA stub is a Mock).
        uc = sys.modules["homeassistant.helpers.update_coordinator"]
        saved = uc.DataUpdateCoordinator
        uc.DataUpdateCoordinator = type("DataUpdateCoordinator", (), {"__init__": lambda *a, **k: None})
        try:
            path = Path(__file__).parent.parent / "custom_components/sports_live/coordinator.py"
            spec = importlib.util.spec_from_file_location(
                "custom_components.sports_live.coordinator_under_test", path)
            C = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(C)
        finally:
            uc.DataUpdateCoordinator = saved
        c = SimpleNamespace(
            _competition="270559", _profile=get_profile("rugby"),
            _season_start=None, _season_end=None, _season_resolved_at=None,
            _fetch=AsyncMock(return_value={"leagues": [{
                "calendarStartDate": "2026-10-11T19:00Z", "calendarEndDate": "2026-07-02T03:59Z"}]}),
        )
        asyncio.run(C.SportsLiveCoordinator._resolve_season_dates(c))
        assert c._season_end > c._season_start
        assert (c._season_end - c._season_start).days >= 400


class TestGhostFixtures:
    @pytest.mark.real_now
    def test_stale_scheduled_event_is_dropped(self):
        from unittest.mock import MagicMock
        from custom_components.sports_live.parsers.scoreboard import process_scoreboard
        raw = _load("rugby", "scoreboard") if (FIXTURES / "rugby" / "scoreboard.json").exists() else None
        if raw is None:
            pytest.skip("no rugby scoreboard fixture")
        for ev in raw.get("events", []):
            ev["date"] = "2020-01-01T19:00Z"
            ev["status"]["type"]["state"] = "pre"
        hass = MagicMock(); hass.config.time_zone = "UTC"
        assert process_scoreboard(raw, hass)["matches"] == []


class TestStaleStandings:
    def _load_coordinator(self):
        import importlib.util
        uc = sys.modules["homeassistant.helpers.update_coordinator"]
        saved = uc.DataUpdateCoordinator
        uc.DataUpdateCoordinator = type("DataUpdateCoordinator", (), {"__init__": lambda *a, **k: None})
        try:
            path = Path(__file__).parent.parent / "custom_components/sports_live/coordinator.py"
            spec = importlib.util.spec_from_file_location("custom_components.sports_live.coordinator_stale_test", path)
            m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
            return m
        finally:
            uc.DataUpdateCoordinator = saved

    def test_detects_old_season(self):
        c = self._load_coordinator()
        mk = lambda label: {"children": [{"standings": {"seasonDisplayName": label}}]}
        assert c.standings_is_stale(mk("2022-23"), 2026)
        assert not c.standings_is_stale(mk("2026-27"), 2026)
        assert not c.standings_is_stale(mk("2026"), 2026)
        assert not c.standings_is_stale({}, 2026)

    def test_falls_back_to_current_season_id(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from custom_components.sports_live.sports import get_profile
        c = self._load_coordinator()
        stale = {"children": [{"standings": {"seasonDisplayName": "2022-23", "entries": [1]}}]}
        fresh = {"children": [{"standings": {"seasonDisplayName": "2027", "entries": [1, 2]}}]}
        calls = []
        async def fetch(url):
            calls.append(url)
            return fresh if "season=" in url else stale
        fake = SimpleNamespace(_competition="270559", _profile=get_profile("rugby"), _fetch=fetch)
        out = asyncio.run(c.SportsLiveCoordinator._fetch_standings(fake))
        assert out is fresh and any("season=" in u for u in calls)


    def _top14(self, answers):
        import asyncio
        old = {"uid": "s:300~l:270559", "name": "Top 14", "season": {"year": 2027}, "children": [
            {"name": "2022/23", "standings": {"season": 2023, "seasonDisplayName": "2022-23", "entries": [1]}}]}
        calls = []
        async def fetch(url):
            calls.append(url)
            return next((v for k, v in answers.items() if url.endswith(k)), {})
        c = self._load_coordinator()
        url = "https://site.web.api.espn.com/apis/v2/sports/rugby/270559/standings"
        return asyncio.run(c.fetch_core_table(fetch, url, old, 2026)), calls

    def test_top14_table_comes_from_the_core_service(self):
        # Real answer of 27 Dec 2026: the usual address still gives 2022-23.
        from custom_components.sports_live.parsers.standings import process_standings
        core = _load("rugby", "core_top14_2027")
        table, _calls = self._top14(core)
        out = process_standings(table)
        rows = out["standings_groups"][0]["standings"]
        assert out["season"] == "2026-27" and "stale_season" not in out
        assert len(rows) == 14 and [r["rank"] for r in rows] == list(range(1, 15))
        assert (rows[0]["points"], rows[0]["wins"], rows[0]["bonus_points"], rows[0]["form"]) == ("37", "8", "5", "WLWLW")
        assert sum(int(r["wins"]) for r in rows) == sum(int(r["losses"]) for r in rows)
        assert not any("/countries/" in r.get("team_logo", "") for r in rows)
        assert next(r for r in rows if r["team_name"] == "Vannes").get("team_logo", "") == ""

    def test_top14_half_a_table_is_not_shown(self):
        core = dict(_load("rugby", "core_top14_2027"))
        core.pop(next(k for k in core if "/teams/" in k))
        assert self._top14(core)[0] == {}

    def test_nfl_in_january_keeps_this_seasons_table_with_one_request(self, monkeypatch):
        # NFL season "2026" runs into 2027: that is not an old table, and 2027's is still empty.
        import asyncio
        from datetime import datetime
        from types import SimpleNamespace
        from custom_components.sports_live.sports import get_profile
        c = self._load_coordinator()
        monkeypatch.setattr(c, "datetime", SimpleNamespace(now=lambda: datetime(2027, 1, 3)))
        data, calls = _load("nfl", "standings_level3"), []
        async def fetch(url):
            calls.append(url)
            return data
        fake = SimpleNamespace(_competition="nfl", _profile=get_profile("nfl"), _fetch=fetch)
        assert asyncio.run(c.SportsLiveCoordinator._fetch_standings(fake)) is data
        assert len(calls) == 1 and calls[0].endswith("/nfl/standings?level=3")


class TestNFLMistakes:
    """Each of these was wrong on the cards. Real answers of 26 Dec 2026 unless the test says otherwise."""

    def _games(self, data, zone="Europe/Amsterdam", **kw):
        from custom_components.sports_live.parsers.scoreboard import process_scoreboard
        hass = _mock_hass()
        hass.config.time_zone = zone
        return {m["event_id"]: m for m in process_scoreboard(data, hass, sport="nfl", **kw)["matches"]}

    def test_streak_after_a_tie(self):
        from custom_components.sports_live.parsers.standings import process_standings
        groups = process_standings(_load("nfl", "standings_level3"))["standings_groups"]
        rows = {r["team_abbrev"]: r for g in groups for r in g["standings"]}
        assert (rows["PIT"]["overall_record"], rows["PIT"]["streak"]) == ("8-5-1", "T")
        assert (rows["BAL"]["overall_record"], rows["BAL"]["streak"]) == ("4-9-1", "T")
        assert (rows["NYG"]["overall_record"], rows["NYG"]["streak"]) == ("8-5-1", "W1")
        assert (rows["WSH"]["overall_record"], rows["WSH"]["streak"]) == ("6-7-1", "L1")

    def test_season_name_does_not_jump_at_new_year(self, monkeypatch):
        from datetime import datetime
        from types import SimpleNamespace
        from custom_components.sports_live.parsers import standings
        monkeypatch.setattr(standings, "datetime", SimpleNamespace(now=lambda *a: datetime(2027, 1, 3)))
        data = _load("nfl", "standings_level3")
        data["seasons"].insert(0, {"year": 2027, "displayName": "2027", "startDate": "2027-08-05T07:00Z"})
        assert standings.process_standings(data)["season"] == "2026"

    def test_week_number(self):
        games = self._games(_load("nfl", "scoreboard_week16"))
        assert len(games) == 5
        assert {(m["week"], m["season_type"]) for m in games.values()} == {(16, 2)}
        assert all("round" not in m for m in games.values())

    def test_playoff_round(self):
        # Built from a real week 16 game: there is no answer of a coming playoff game yet.
        data = _load("nfl", "scoreboard_week16")
        event = data["events"][0]
        event["season"]["type"], event["week"] = 3, {"number": 1}
        event["competitions"][0]["notes"] = [{"headline": "AFC Wild Card Playoffs"}]
        assert self._games(data)[event["id"]]["round"] == "AFC Wild Card Playoffs"

    def test_new_fields_reach_the_cards(self):
        # sensor.py drops every match field that is not on its list.
        import re
        source = (Path(__file__).parent.parent / "custom_components/sports_live/sensor.py").read_text()
        fields = re.search(r"_MATCH_STORAGE_FIELDS[^\n]*\{(.*?)\}", source, re.S).group(1)
        assert all(f'"{name}"' in fields for name in ("week", "season_type", "round"))

    def test_other_sports_get_no_nfl_fields(self):
        from custom_components.sports_live.parsers.scoreboard import process_scoreboard
        for m in process_scoreboard(_load("soccer", "scoreboard"), _mock_hass())["matches"]:
            assert not {"week", "season_type", "round"} & set(m)

    def test_kick_off_in_home_assistants_zone(self):
        data = _load("nfl", "scoreboard_week16")
        assert self._games(data)["401873147"]["date"] == "27/12/2026 02:00"
        assert self._games(data, "America/New_York")["401873147"]["date"] == "26/12/2026 20:00"

    @pytest.mark.parametrize("zone", ["Europe/Amsterdam", "America/Los_Angeles"])
    def test_no_false_time_while_the_kick_off_is_open(self, zone):
        # Shape only: ESPN fills in midnight in New York and says timeValid false.
        data = _load("nfl", "scoreboard_week16")
        event = data["events"][0]
        event["date"] = "2027-01-10T05:00Z"
        event["competitions"][0]["timeValid"] = False
        assert self._games(data, zone)[event["id"]]["date"] == "10/01/2027"

    def test_team_schedule_shape_keeps_its_games(self):
        # Shape as TestSeasonStatus notes it (no status on the event); not a saved real answer.
        data = _load("nfl", "scoreboard_week16")
        for event in data["events"]:
            comp = event["competitions"][0]
            comp["status"] = event.pop("status")
            for c in comp["competitors"]:
                c["score"] = {"value": float(c["score"]), "displayValue": c["score"]}
        games = self._games(data)
        assert sorted(m["state"] for m in games.values()) == ["in", "post", "pre", "pre", "pre"]
        assert all(isinstance(m["home_score"], str) for m in games.values())

    def test_bracket_text(self):
        from custom_components.sports_live.season import bracket_state
        rounds = [{"name": "Super Bowl LXI", "size": 1}]
        assert bracket_state(rounds, "nfl") == "Super Bowl LXI"
        assert bracket_state([{"name": "Semifinals", "size": 2}], "soccer") == "Semifinals (2 teams)"
        assert bracket_state([], "nfl") == bracket_state([], "soccer") == "Bracket unavailable"


class TestNFLPlayers:
    TEAMS = {"25": {"team": "San Francisco 49ers", "abbrev": "SF"}, "2": {"team": "Buffalo Bills", "abbrev": "BUF"}}

    def test_leaders_top_three_of_six(self):
        from custom_components.sports_live.parsers.summary import process_player_leaders
        out = process_player_leaders(_load("nfl", "leaders"))
        assert (out["season"], out["season_type"]) == ("2026", 2)
        assert [c["name"] for c in out["categories"]] == [
            "passingYards", "passingTouchdowns", "rushingYards", "receivingYards", "sacks", "interceptions"]
        assert all(len(c["players"]) == 3 for c in out["categories"])
        top = out["categories"][0]["players"][0]
        assert (top["name"], top["team"], top["abbrev"], top["value"]) == ("Jordan Love", "Packers", "GB", 4147)

    def test_half_sacks_are_not_rounded(self):
        # ESPN's own text says "14" and "12" here.
        from custom_components.sports_live.parsers.summary import process_player_leaders
        sacks = process_player_leaders(_load("nfl", "leaders"))["categories"][4]
        assert [(p["name"], p["value"]) for p in sacks["players"]] == [
            ("Boye Mafe", 13.5), ("David Bailey", 13), ("Will Anderson Jr.", 12.5)]

    def test_no_leaders_in_preseason_or_from_nothing(self):
        from custom_components.sports_live.parsers.summary import process_player_leaders
        data = _load("nfl", "leaders")
        data["requestedSeason"]["type"]["type"] = 1
        assert process_player_leaders(data) == process_player_leaders({}) == {}

    def test_favourites_in_order_and_equal_ones_share_a_place(self):
        from custom_components.sports_live.parsers.summary import mvp_favourites
        data = _load("nfl", "futures")
        expected = [("4361741", 1), ("3918298", 2), ("4429795", 3), ("3915511", 3), ("4430878", 3)]
        assert [(f["id"], f["place"]) for f in mvp_favourites(data)] == expected
        mvp = next(i for i in data["items"] if i["name"] == "Regular Season MVP")
        mvp["futures"][0]["books"].reverse()  # the order of the list must not matter
        assert [f["place"] for f in mvp_favourites(data)] == [1, 2, 3, 3, 3]
        data["items"].remove(mvp)
        assert mvp_favourites(data) == mvp_favourites({}) == []

    def test_race_waits_for_every_name(self):
        from custom_components.sports_live.parsers.summary import process_mvp_race, read_athlete
        people = {pid: read_athlete(a) for pid, a in _load("nfl", "mvp_athletes").items()}
        favourites = [{"id": "4361741", "place": 1}, {"id": "3918298", "place": 2}]
        assert process_mvp_race(favourites, people, self.TEAMS)[0] == {
            "place": 1, "id": "4361741", "name": "Brock Purdy", "position": "QB",
            "team": "San Francisco 49ers", "abbrev": "SF"}
        del people["3918298"]
        assert process_mvp_race(favourites, people, self.TEAMS) == []


class TestNFLPlayersAreFetchedGently:
    @pytest.fixture(autouse=True)
    def _coordinator(self, monkeypatch):
        from datetime import datetime
        from types import SimpleNamespace
        from custom_components.sports_live.sports import get_profile
        self.module = TestStaleStandings()._load_coordinator()  # a fresh copy, so an empty memory
        self.now = datetime(2027, 1, 3, 12, 0)
        monkeypatch.setattr(self.module, "datetime", SimpleNamespace(now=lambda: self.now, min=datetime.min))
        self.answers = {"leaders": _load("nfl", "leaders"), "futures": _load("nfl", "futures"),
                        "athletes": _load("nfl", "mvp_athletes")}
        self.calls, self.jobs = [], []
        self.standings = _load("nfl", "standings_level3")

        async def fetch(url):
            self.calls.append(url)
            for word, answer in self.answers.items():
                if f"/{word}" in url:
                    if isinstance(answer, Exception):
                        raise answer
                    return answer.get(url.rsplit("/", 1)[1], {}) if word == "athletes" else answer
            raise AssertionError(url)

        self.c = self.module.SportsLiveCoordinator.__new__(self.module.SportsLiveCoordinator)
        self.c.hass, self.c._competition, self.c._profile = None, "nfl", get_profile("nfl")
        self.c._fetch = fetch
        self.c._entry = SimpleNamespace(
            async_create_background_task=lambda hass, job, name: self.jobs.append(job))

    def _update(self, hours=0):
        """One update ``hours`` later, with the job beside it finished; returns what is known then."""
        import asyncio
        from datetime import timedelta
        self.now += timedelta(hours=hours)
        self.c._players(self.standings)
        while self.jobs:
            asyncio.run(self.jobs.pop())
        return self.c._players(self.standings)

    def test_update_does_not_wait_and_the_next_one_has_the_news(self):
        assert self.c._players(self.standings) == {} and self.calls == []
        self.jobs.pop().close()
        self.module._PLAYERS["tried_at"] = None
        known = self._update()
        # The card's preview page shows this same file.
        assert known == _load("nfl", "players_expected")

    def test_four_times_a_day_and_each_name_once(self):
        self._update()
        assert len(self.calls) == 7  # leaders, favourites, five names
        for _ in range(5):
            self._update(1)
        assert len(self.calls) == 7
        self._update(1)
        assert len(self.calls) == 9  # no name again

    def test_season_2026_is_asked_for_in_january_2027(self):
        self._update()
        assert all("/seasons/2026/" in url for url in self.calls if "/seasons/" in url)

    def test_failure_keeps_what_was_known_and_raises_nothing(self):
        before = self._update()
        self.answers = {"leaders": {}, "futures": {}}
        assert self._update(6) == before
        self.answers = {"leaders": RuntimeError("no")}
        assert self._update(6) == before

    def test_after_a_failure_again_in_ten_minutes_but_only_three_times(self):
        good = self.answers
        self.answers = {"leaders": RuntimeError("no")}
        counts = []
        for _ in range(6):
            self._update(0.2)
            counts.append(len(self.calls))
        assert counts == [1, 2, 3, 4, 4, 4]
        self.answers = good
        assert "mvp_race" in self._update(6)
        asked = len(self.calls)
        self._update(0.2)
        assert len(self.calls) == asked  # it worked: six hours of rest again

    def test_race_goes_when_the_list_is_gone_and_after_a_day_of_silence(self):
        self._update()
        self.answers["futures"] = {}
        assert "mvp_race" in self._update(6)
        assert "mvp_race" not in self._update(24)
        self.answers["futures"] = _load("nfl", "futures")
        assert "mvp_race" in self._update(6)
        self.answers["futures"] = {"items": [{"name": "Offensive Player of the Year"}]}
        known = self._update(6)
        assert "mvp_race" not in known and "player_leaders" in known

    def test_nothing_for_another_sport(self):
        from custom_components.sports_live.sports import get_profile
        self.c._profile, self.c._competition = get_profile("soccer"), "eng.1"
        assert self.c._players(self.standings) == {} and self.jobs == []

    def test_no_odds_and_no_bookmaker(self):
        text = json.dumps(self._update()).lower()
        for word in ("draft", "odds", "-550", "+400", "3000", "provider", "http"):
            assert word not in text

    def _size(self, **attrs):
        attrs = {**attrs, "competition_code": "nfl", "sport": "nfl", "ties_count": 13, **self._update()}
        return len(json.dumps(attrs, separators=(",", ":"), ensure_ascii=False).encode())

    def test_fits_the_recorder_with_the_playoff_picture(self):
        assert self._size(rounds=[], playoff_picture=_load("nfl", "standings_expected")["playoff_picture"]) < 15000

    def test_fits_the_recorder_after_the_super_bowl(self):
        # All 13 playoff games, made from a real one: there is no answer of a full January yet.
        import copy
        from custom_components.sports_live.parsers.bracket import process_bracket
        names = (["AFC Wild Card Playoffs", "NFC Wild Card Playoffs"] * 3
                 + ["AFC Divisional Playoffs", "NFC Divisional Playoffs"] * 2
                 + ["AFC Championship Game", "NFC Championship Game", "Super Bowl LXI"])
        game = next(e for e in _load("nfl", "scoreboard_week16")["events"] if e["id"] == "401873140")
        events = []
        for i, name in enumerate(names):
            event = copy.deepcopy(game)
            event["id"], event["date"] = f"4018740{i:02}", f"2027-01-{10 + i}T18:00Z"
            comp = event["competitions"][0]
            comp["notes"] = [{"headline": name}]
            for c in comp["competitors"]:
                c["team"]["id"] = f"{c['team']['id']}-{i}"
            events.append(event)
        bracket = process_bracket({"events": events})
        assert bracket["ties_count"] == 13
        assert self._size(rounds=bracket["rounds"]) < 15500


class TestOtherSportsTables:
    """Each of these was wrong on the cards. Real answers of 26/27 Dec 2026, cut down."""

    def _table(self, sport, name):
        from custom_components.sports_live.parsers.standings import process_standings
        return process_standings(_load(sport, name))

    @staticmethod
    def _zone_by_place(result, group=0):
        texts = [z["text"] for z in result["zones"]]
        return {r["rank"]: texts[r["zone"]] if "zone" in r else None
                for r in result["standings_groups"][group]["standings"]}

    def test_premier_league_zones_are_espns(self):
        result = self._table("soccer", "standings_epl_2026")
        assert result["zones"] == [
            {"color": "#81D6AC", "text": "Champions League"},
            {"color": "#B5E7CE", "text": "Europa League"},  # ESPN writes "##B5E7CE"
            {"color": "#FF7F84", "text": "Relegation"}]
        places = self._zone_by_place(result)
        assert [places[n] for n in range(1, 21)] == (
            ["Champions League"] * 4 + ["Europa League"] + [None] * 12 + ["Relegation"] * 3)

    def test_champions_league_in_four_parts(self):
        places = self._zone_by_place(self._table("soccer", "standings_ucl_2026"))
        assert [places[n] for n in range(1, 37)] == (
            ["Qualifies for round of 16"] * 8 + ["Knockout phase playoffs - seeded"] * 8
            + ["Knockout phase playoffs - unseeded"] * 8 + ["Eliminated"] * 12)

    def test_world_cup_groups(self):
        result = self._table("soccer", "standings_worldcup_2026")
        assert len(result["standings_groups"]) == 12
        for group in range(12):
            places = self._zone_by_place(result, group)
            assert places[1] == places[2] == "Advance to Round of 32"
            assert places[4] == "Eliminated"
        assert result["season"] == "2026"

    def test_a_note_without_words_or_colour_is_no_zone(self):
        from custom_components.sports_live.parsers.standings import process_standings
        data = _load("soccer", "standings_epl_2026")
        for entry in data["children"][0]["standings"]["entries"]:
            entry["note"] = {"color": "red", "description": "x", "rank": 1} if entry.get("note") else None
        assert "zones" not in process_standings(data)

    @pytest.mark.parametrize("sport, name", [
        ("rugby", "standings_premiership_2026"), ("nba", "standings_2026"), ("nhl", "standings_2026"),
        ("soccer", "standings_epl_2026"), ("soccer", "standings_ucl_2026")])
    def test_season_name_comes_from_the_table(self, sport, name):
        # ESPN calls this season 2027 in rugby, NBA and NHL: the cards said "2025-26".
        assert self._table(sport, name)["season"] == "2026-27"

    def test_rugby_form_is_not_a_record_and_there_are_no_zones(self):
        result = self._table("rugby", "standings_premiership_2026")
        first = result["standings_groups"][0]["standings"][0]
        assert (first["team_name"], first["form"], first["bonus_points"]) == ("Bristol Rugby", "WLWLL", "6")
        assert "overall_record" not in first and "zones" not in result

    @pytest.mark.parametrize("sport, name", [
        ("rugby", "standings_premiership_2026"), ("nba", "standings_2026"), ("soccer", "standings_ucl_2026")])
    def test_rows_leave_out_what_the_sport_does_not_have(self, sport, name):
        assert "N/A" not in json.dumps(self._table(sport, name)["standings_groups"])

    def test_top_14_of_2022_is_not_this_season(self):
        result = self._table("rugby", "standings_top14_2026")
        assert result["standings_groups"] == [] and result["season"] == "N/A"
        assert result["stale_season"] == "2022-23"

    def test_nations_championship_answer_without_a_table(self):
        from custom_components.sports_live.parsers.standings import process_standings
        result = process_standings({"children": [], "seasons": {}})  # the whole real answer
        assert result["standings_groups"] == [] and result["season"] == "N/A"


class TestOtherSportsGames:
    """Each of these was wrong on the cards. Real answers of 26/27 Dec 2026, cut down."""

    def _games(self, data, sport, zone="Europe/Amsterdam"):
        from custom_components.sports_live.parsers.scoreboard import process_scoreboard
        hass = _mock_hass()
        hass.config.time_zone = zone
        return process_scoreboard(data, hass, sport=sport)["matches"]

    def test_added_time_is_kept(self):
        game = self._games(_load("soccer", "scoreboard_epl_2026"), "soccer")[0]
        assert game["clock"] == "90'+4'"  # was replaced by the minute of the last card, 78'
        assert game["league_name"] == "English Premier League"

    def test_rugby_events_without_the_substitutions(self):
        game = self._games(_load("rugby", "scoreboard_premiership_2026"), "rugby")[0]
        assert game["match_details"][:3] == [
            "try - 5': Steven Luatua", "conversion - 5': James Williams", "yellow card - 6': Pouri Rakete-Stones"]
        assert not any("substitut" in d for d in game["match_details"])
        events = game["key_events"]
        assert len(events) == len(game["match_details"])
        assert (events[0]["team"], events[0]["athletes"], events[0]["scoring_play"]) == ("Bristol Rugby", ["Steven Luatua"], True)
        assert (events[2]["team"], events[2]["scoring_play"]) == ("Newcastle Falcons", False)

    def test_rugby_names_and_form(self):
        game = self._games(_load("rugby", "scoreboard_premiership_2026"), "rugby")[0]
        assert game["league_name"] == "Gallagher Prem"
        assert game["home_record"] == game["away_record"] == ""

    def test_no_false_time_while_the_kick_off_is_open(self):
        first, second = self._games(_load("mlb", "scoreboard_2027"), "mlb")
        assert first["date"] == "19/02/2027"  # was "06:00": midnight in New York
        assert second["date"] == "19/02/2027 19:05"

    def test_kick_off_in_home_assistants_zone(self):
        data = _load("rugby", "scoreboard_top14_2026")
        assert self._games(data, "rugby")[0]["date"] == "27/12/2026 14:00"
        assert self._games(data, "rugby", "Europe/London")[0]["date"] == "27/12/2026 13:00"

    def test_team_schedule_shape_keeps_its_games(self):
        data = _load("soccer", "scoreboard_epl_2026")
        for event in data["events"]:
            comp = event["competitions"][0]
            comp["status"] = event.pop("status")
            for c in comp["competitors"]:
                c["score"] = {"value": float(c["score"]), "displayValue": c["score"]}
        game = self._games(data, "soccer")[0]
        assert (game["state"], game["home_score"], game["away_score"]) == ("post", "2", "0")

    def test_a_club_never_gets_a_countrys_flag(self):
        # ESPN sends the flag of the USA for Perpignan and Vanuatu's for Vannes.
        club = "https://a.espncdn.com/i/teamlogos/rugby/teams/500/25900.png"
        flag = "https://a.espncdn.com/i/teamlogos/countries/500/%s.png"

        def logos(home, away):
            data = _load("rugby", "scoreboard_top14_2026")
            for c, url in zip(data["events"][0]["competitions"][0]["competitors"], (home, away)):
                c["team"]["logo"] = url
            game = self._games(data, "rugby")[0]
            return {game["home_logo"], game["away_logo"]}

        assert logos(flag % "usa", club) == {"", club}
        assert logos(club, flag % "van") == {"", club}
        assert logos(flag % "esp", flag % "arg") == {flag % "esp", flag % "arg"}
        assert logos(flag % "esp", "") == {flag % "esp", ""}

    def test_empty_parts_lose_no_game(self):
        data = _load("rugby", "scoreboard_premiership_2026")
        data["events"][0]["competitions"][0].update(details=None, notes=None, odds=None, situation=None)
        assert len(self._games(data, "rugby")) == 1

    def test_top_14_games_before_espns_first_day(self):
        # ESPN says the season starts on 2 January, and sends seven games for 27 December.
        import asyncio
        from datetime import datetime
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from custom_components.sports_live.season import filter_events_to_season
        from custom_components.sports_live.sports import get_profile
        data = _load("rugby", "scoreboard_top14_2026")
        module = TestStaleStandings()._load_coordinator()
        c = SimpleNamespace(_competition="270559", _profile=get_profile("rugby"), _season_start=None,
                            _season_end=None, _season_resolved_at=None, _fetch=AsyncMock(return_value=data))
        asyncio.run(module.SportsLiveCoordinator._resolve_season_dates(c))
        assert c._season_end == datetime(2027, 7, 2) and c._season_start == datetime(2026, 7, 2)
        assert len(filter_events_to_season(data, c._season_start, c._season_end)["events"]) == 7


class TestSensorOfEverySport:
    """sensor.py needs a real Home Assistant, so single functions are taken out of its source."""
    SOURCE = (Path(__file__).parent.parent / "custom_components/sports_live/sensor.py").read_text()

    def _function(self, name, **names):
        import ast
        node = next(n for n in ast.walk(ast.parse(self.SOURCE)) if isinstance(n, ast.FunctionDef) and n.name == name)
        node.decorator_list = []
        exec(compile(ast.Module(body=[node], type_ignores=[]), "sensor.py", "exec"), names)
        return names[name]

    def _names(self, constant):
        import re
        body = re.search(constant + r"[^\n]*\{(.*?)\}\)", self.SOURCE, re.S).group(1)
        return set(re.findall(r'"(\w+)"', body))

    def test_big_attributes_stay_out_of_the_recorder(self):
        assert {"matches", "next_match", "standings_groups", "rounds", "playoff_picture", "player_leaders",
                "mvp_race", "articles"} <= self._names("_unrecorded_attributes = ")

    def test_what_a_rugby_season_leaves_for_the_recorder(self):
        # 200 games: the live attribute may be big, the stored rest must be far below 16384 bytes.
        from types import SimpleNamespace
        from custom_components.sports_live.parsers.scoreboard import process_scoreboard
        parsed = process_scoreboard(_load("rugby", "scoreboard_premiership_2026"), _mock_hass(), sport="rugby")
        game = parsed["matches"][0]
        season = [{**game, "state": "pre" if i > 90 else "post", "date_iso": f"2026-01-01T{i:05}"} for i in range(200)]
        cls = SimpleNamespace(_MATCH_STORAGE_FIELDS=self._names("_MATCH_STORAGE_FIELDS = "), _MATCH_ENRICHMENT_FIELDS=set())
        trim = self._function("_trim_matches_for_storage")
        kept = trim(cls, list(reversed(season)), max_upcoming=60)
        assert [m["date_iso"][-5:] for m in kept[:2]] == ["00091", "00092"] and len(kept) == 80
        assert len(trim(cls, season)) == 109 + 20  # one team's schedule stays whole
        assert all("key_events" not in m for m in kept)
        attrs = {**parsed, "matches": kept}
        stored = {k: v for k, v in attrs.items() if k not in self._names("_unrecorded_attributes = ")}
        assert len(json.dumps(attrs)) > 16384 > 2000 > len(json.dumps(stored))

    def test_who_scored_in_rugby_and_soccer(self):
        scorers = self._function("_extract_scorers")
        assert scorers(None, [], ["try - 5': Steven Luatua"], 7) == [{"player": "Steven Luatua", "minute": "5"}]
        assert scorers(None, [], ["Penalty - Scored - 44': A", "Yellow Card - 45': B"], 1) == [{"player": "A", "minute": "44"}]

    @pytest.mark.parametrize("detail, kind", [
        ("yellow card - 6': Pouri Rakete-Stones", "YELLOW"), ("Red Card - 60': X", "RED"), ("try - 5': Y", None)])
    def test_rugby_cards_send_an_event_too(self, detail, kind):
        from types import SimpleNamespace
        sent = []
        sensor = SimpleNamespace(
            _sport_profile=SimpleNamespace(sport_id="rugby"), _competition_code="267979", _attr_name="x",
            hass=SimpleNamespace(bus=SimpleNamespace(fire=lambda name, data: sent.append(data["discipline_type"]))))
        self._function("_fire_discipline_event", EVENT_DISCIPLINE="d")(sensor, detail, {})
        assert sent == ([kind] if kind else [])


class TestSeasonEventFilter:
    def test_drops_previous_season_events(self):
        from datetime import datetime
        from custom_components.sports_live.season import filter_events_to_season
        raw = {"leagues": [1], "events": [
            {"id": "old", "date": "2026-05-30T19:00Z"},   # last season's final
            {"id": "new", "date": "2026-09-16T19:00Z"},
            {"id": "end", "date": "2027-05-30T19:00Z"},
            {"id": "bad", "date": ""}]}
        out = filter_events_to_season(raw, datetime(2026, 7, 1), datetime(2027, 7, 1))
        assert [e["id"] for e in out["events"]] == ["new", "end"] and out["leagues"] == [1]

    def test_no_window_is_noop(self):
        from custom_components.sports_live.season import filter_events_to_season
        raw = {"events": [{"id": "x", "date": "2020-01-01T00:00Z"}]}
        assert filter_events_to_season(raw, None, None) is raw


class TestBracketAndSeasonLabels:
    def test_placeholder_rounds_dropped(self):
        from custom_components.sports_live.season import drop_placeholder_rounds
        tbd = {"team_a": {"name": "TBD"}, "team_b": {"name": "TBD"}}
        real = {"team_a": {"name": "Rams"}, "team_b": {"name": "Bills"}}
        out = drop_placeholder_rounds([{"name": "Super Bowl", "ties": [tbd]}, {"name": "Semi", "ties": [tbd, real]}])
        assert [r["name"] for r in out] == ["Semi"] and out[0]["ties"] == [real]

    def test_season_label_loses_league_name(self):
        from custom_components.sports_live.parsers.standings import clean_season_label
        assert clean_season_label("2026-27 English Premier League") == "2026-27"
        assert clean_season_label("2026") == "2026" and clean_season_label("N/A") == "N/A"
