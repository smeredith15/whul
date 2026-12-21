"""ESPN adapter tests.

The fixture below mirrors a real payload returned by the live API on 2026-01-15:
the label order is ESPN's actual order, and position sits at
``entry["athlete"]["position"]`` while ``entry["position"]`` is an empty dict --
reading the latter is what once made positions look absent.

These prove the parsing and the stat mapping. Only `python -m whul.cli probe nba`
proves the endpoint itself.
"""

from datetime import date, timedelta

import pandas as pd
import pytest

from whul.sources import espn

LABELS = ["MIN", "PTS", "FG", "3PT", "FT", "REB", "AST", "TO", "STL", "BLK",
          "OREB", "DREB", "PF", "+/-"]

# Jaren Jackson Jr., MEM, 2026-01-15: 30 pts, 3 reb, 1 ast, 4 to, 2 stl, 2 blk,
# 3 threes, -21. Position comes back empty, exactly as the live API returns it.
JJJ = ["38", "30", "10-20", "3-9", "7-8", "3", "1", "4", "2", "2", "0", "3", "3", "-21"]

BOX = {
    "boxscore": {
        "players": [
            {
                "team": {"abbreviation": "MEM"},
                "statistics": [
                    {
                        "labels": LABELS,
                        "athletes": [
                            {
                                # ESPN populates the athlete-level position and
                                # leaves the entry-level one empty.
                                "athlete": {
                                    "id": "4277961",
                                    "displayName": "Jaren Jackson Jr.",
                                    "position": {"abbreviation": "F"},
                                },
                                "position": {},
                                "stats": JJJ,
                            },
                            {
                                "athlete": {"id": "9999", "displayName": "Did Not Play"},
                                "stats": [],
                            },
                        ],
                    }
                ],
            }
        ]
    }
}


def parse(positions=None, season_type=espn.SEASON_TYPE_REGULAR):
    return espn._parse_box(BOX, "401810433", date(2026, 1, 15), 2026, season_type, positions)


# --- stat mapping ----------------------------------------------------------

def test_stats_are_looked_up_by_label_not_position():
    """ESPN's label order is not the order the scorer needs, so lookup is by name."""
    row = parse()[0]
    assert row["athlete_display_name"] == "Jaren Jackson Jr."
    assert row["points"] == "30"
    assert row["rebounds"] == "3"
    assert row["assists"] == "1"
    assert row["turnovers"] == "4"
    assert row["steals"] == "2"
    assert row["blocks"] == "2"
    assert row["plus_minus"] == "-21"


def test_three_pointers_come_from_the_made_side_of_the_split():
    """ESPN reports '3-9' made-attempted; only the made count scores."""
    assert parse()[0]["three_point_field_goals_made"] == "3"


def test_players_who_did_not_play_are_skipped():
    assert len(parse()) == 1


def test_season_context_is_carried():
    row = parse(season_type=espn.SEASON_TYPE_POST)[0]
    assert row["season"] == 2026
    assert row["season_type"] == espn.SEASON_TYPE_POST
    assert row["game_date"] == "2026-01-15"
    assert row["game_id"] == "401810433"
    assert row["team"] == "MEM"


def test_parse_box_tolerates_an_empty_payload():
    assert espn._parse_box({}, "1", date(2026, 1, 1), 2026, 2) == []


# --- position resolution ---------------------------------------------------

def test_position_is_read_from_the_athlete_not_the_entry():
    """entry["position"] is an empty dict; the real value is one level in."""
    assert parse()[0]["athlete_position_abbreviation"] == "F"


def test_roster_map_only_fills_what_the_boxscore_omits():
    entry = {"athlete": {"id": "4277961"}}
    assert espn._position(entry, {"4277961": "PF"}) == "PF"


def test_inline_position_wins_when_present():
    entry = {"athlete": {"id": "1"}, "position": {"abbreviation": "SG"}}
    assert espn._position(entry, {"1": "PF"}) == "SG"


def test_position_found_under_the_athlete_too():
    entry = {"athlete": {"id": "1", "position": {"abbreviation": "C"}}}
    assert espn._position(entry) == "C"


def test_position_is_empty_when_nothing_supplies_it():
    assert espn._position({"athlete": {"id": "1"}}) == ""
    assert espn._position({"athlete": {"id": "1"}}, {"2": "PG"}) == ""


def test_espn_position_vocabulary_maps_to_the_normalization_groups():
    """ESPN returns generic G/F/C and hyphenated forms, not PG/SG/SF/PF."""
    from whul.normalize import assign_norm_key

    df = pd.DataFrame({"league": ["NBA"] * 5, "role": ["G", "F", "C", "G-F", "F-C"]})
    assert list(assign_norm_key(df, "Player")) == [
        "NBA_Backcourt", "NBA_Frontcourt", "NBA_Frontcourt",
        "NBA_Backcourt", "NBA_Frontcourt",
    ]


def test_an_unresolved_position_collapses_the_group():
    """The failure mode to guard against: no position means no Backcourt /
    Frontcourt split, silently, with no error anywhere."""
    from whul.normalize import assign_norm_key

    df = pd.DataFrame({"league": ["NBA"], "role": [""]})
    assert assign_norm_key(df, "Player").iloc[0] == "NBA", "the split is lost"


# --- integration with the scorer -------------------------------------------

def test_parsed_rows_feed_the_nba_scorer():
    from whul.scoring.nba import score_players

    box = pd.DataFrame(parse() * 20)  # clear the 15-game minimum
    scored = score_players(box)
    assert len(scored) == 1
    # 30 + 3*1.2 + 1*1.5 + 2*3 + 2*3 + 4*-1 + 3*0.5 = 44.6, no double-double,
    # plus 0.1 * -21 = -2.1 -> 42.5 per game
    assert scored.iloc[0]["regular_points"] == pytest.approx(42.5 * 20)
    assert scored.iloc[0]["role"] == "F"


# --- season windows --------------------------------------------------------

def test_season_dates_spans_october_to_june():
    days = espn.season_dates(2024)
    assert days[0] == date(2023, 10, 1)
    assert days[-1] == date(2024, 6, 30)
    assert len(days) > 250


def test_season_dates_never_runs_past_today():
    for season in (2024, 2025, 2026, 2027, 2028):
        assert all(d <= date.today() for d in espn.season_dates(season)), season


def test_default_probe_date_lands_in_season():
    """Yesterday is a poor default -- for much of the year it is the offseason."""
    assert espn.default_probe_date(date(2026, 9, 2)) == date(2026, 1, 15)
    assert espn.default_probe_date(date(2026, 1, 3)) == date(2025, 1, 15)
    assert espn.default_probe_date(date(2026, 1, 15)) == date(2026, 1, 15)


# --- caching and rate limiting ---------------------------------------------

def test_cache_hit_skips_both_the_request_and_the_pause(monkeypatch, tmp_path):
    """A warm replay must be near-free.

    Pausing on cache hits made re-running a backfill cost almost as much as the
    original fetch: a warm NBA season still took 689s of pure sleeping.
    """
    calls = {"requests": 0, "sleeps": 0}

    class FakeResponse:
        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"ok": True}

    def fake_get(*args, **kwargs):
        calls["requests"] += 1
        return FakeResponse()

    monkeypatch.setattr(espn.requests, "get", fake_get)
    monkeypatch.setattr(espn.time, "sleep", lambda _: calls.__setitem__("sleeps", calls["sleeps"] + 1))
    monkeypatch.setattr(espn, "CACHE", tmp_path)

    first = espn._get("http://x", {}, cache_key="nba/thing")
    assert first == {"ok": True}
    assert calls == {"requests": 1, "sleeps": 1}, "a real fetch pauses"

    second = espn._get("http://x", {}, cache_key="nba/thing")
    assert second == {"ok": True}
    assert calls == {"requests": 1, "sleeps": 1}, "a cache hit does neither"


def test_uncached_requests_still_pause(monkeypatch, tmp_path):
    """The daily-cost probe deliberately bypasses the cache; it must still be polite."""
    sleeps = []

    class FakeResponse:
        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {}

    monkeypatch.setattr(espn.requests, "get", lambda *a, **k: FakeResponse())
    monkeypatch.setattr(espn.time, "sleep", sleeps.append)
    monkeypatch.setattr(espn, "CACHE", tmp_path)

    espn._get("http://x", {})
    espn._get("http://x", {})
    assert len(sleeps) == 2


# --- request-shape fallback -------------------------------------------------

def test_scoreboard_variants_try_the_filtered_shape_first():
    """A league with a division filter should prefer it, then degrade."""
    shapes = [
        ",".join(k for k in p if k != "dates") or "dates only"
        for p in espn.scoreboard_variants("ncaam", date(2026, 1, 15))
    ]
    assert shapes == ["limit,groups", "groups", "limit", "dates only"]


def test_leagues_without_a_division_filter_have_fewer_variants():
    shapes = espn.scoreboard_variants("nba", date(2026, 1, 15))
    assert all("groups" not in p for p in shapes)


def test_scoreboard_falls_back_when_a_shape_is_rejected(monkeypatch, tmp_path):
    """College softball answers 400 to both groups and limit, which a single
    fixed request shape would turn into a total loss of that league."""
    import requests

    seen = []

    class Response:
        def __init__(self, status):
            self.status_code = status

        def raise_for_status(self):
            if self.status_code >= 400:
                raise requests.HTTPError(response=self)

        @staticmethod
        def json():
            return {"events": [{"id": "1"}]}

    def fake_get(url, params=None, **kwargs):
        seen.append(sorted(k for k in (params or {}) if k != "dates"))
        # Reject anything carrying groups or limit, as softball does.
        bad = {"groups", "limit"} & set(params or {})
        return Response(400 if bad else 200)

    monkeypatch.setattr(espn.requests, "get", fake_get)
    monkeypatch.setattr(espn.time, "sleep", lambda _: None)
    monkeypatch.setattr(espn, "CACHE", tmp_path)

    board = espn.scoreboard("ncaam", date(2026, 1, 15))
    assert board["events"][0]["id"] == "1"
    assert seen[-1] == [], "the bare request is what finally succeeds"
    assert len(seen) == 4


def test_scoreboard_reraises_a_non_parameter_error(monkeypatch, tmp_path):
    """A 500 is a real outage, not a bad request shape -- do not mask it."""
    import requests

    class Response:
        status_code = 500

        def raise_for_status(self):
            raise requests.HTTPError(response=self)

    monkeypatch.setattr(espn.requests, "get", lambda *a, **k: Response())
    monkeypatch.setattr(espn.time, "sleep", lambda _: None)
    monkeypatch.setattr(espn, "CACHE", tmp_path)

    with pytest.raises(requests.HTTPError):
        espn.scoreboard("ncaam", date(2026, 1, 15))


# --- conference reporting ---------------------------------------------------

def test_conference_is_only_required_where_scoring_uses_it():
    """Baseball and softball score wins, run differential and series milestones
    only, so a blank conference costs them nothing and must not read as a fault."""
    assert espn.CONFERENCE_REQUIRED == {"ncaaf", "ncaam", "ncaaw"}
    assert "ncaabaseball" not in espn.CONFERENCE_REQUIRED
    assert "ncaasoftball" not in espn.CONFERENCE_REQUIRED


def test_diamond_scoring_does_not_need_a_conference():
    """Pins the assumption behind the exemption above: a blank conference
    scores exactly what a filled one does, conference tournament included."""
    import pandas as pd

    from whul.scoring import ncaa

    def played(notes, conference):
        return {"season": 2027, "season_type": 3, "notes": notes,
                "home_team": "LSU", "away_team": "Ole Miss",
                "home_conference": conference, "away_conference": conference,
                "home_score": 6, "away_score": 2, "completed": True,
                "game_date": "2027-05-22"}

    def score(conference):
        games = pd.DataFrame([
            played("SEC Tournament - Second Round", conference),
            played("NCAA Baseball Championship - Baton Rouge Regional", conference)])
        return ncaa.score_diamond(games, "NCAA Baseball").set_index("team")[
            ["reg_wins", "conf_tourney_byes", "regional_wins", "total_points"]]

    pd.testing.assert_frame_equal(score(""), score("SEC"))


def test_discovery_offers_alternatives_for_the_failing_league():
    """Softball's configured path is rejected outright, so candidates are needed."""
    assert len(espn.PATH_CANDIDATES["ncaasoftball"]) > 1
    assert espn.LEAGUE_PATHS["ncaasoftball"] in espn.PATH_CANDIDATES["ncaasoftball"]


def test_group_candidates_include_dropping_the_filter():
    """None must be among the options -- a league may not accept the filter."""
    for league, candidates in espn.GROUP_CANDIDATES.items():
        assert None in candidates, league
        configured = espn.DIVISION_I_GROUPS.get(league)
        if configured is not None:
            assert configured in candidates, league


def test_softball_has_no_division_filter():
    """groups=29 returns zero events on dates a bare request shows 52 games on,
    so it excludes everything rather than narrowing to a division."""
    assert "ncaasoftball" not in espn.DIVISION_I_GROUPS
    shapes = espn.scoreboard_variants("ncaasoftball", date(2026, 5, 1))
    assert all("groups" not in p for p in shapes)


def test_softball_lives_under_the_baseball_sport_path():
    """Every softball/... variant answers 404; baseball/college-softball works."""
    assert espn.LEAGUE_PATHS["ncaasoftball"] == ("baseball", "college-softball")


def test_a_shape_that_returns_no_games_is_treated_as_suspect(monkeypatch, tmp_path):
    """College softball accepts `limit` and then returns zero events for a date a
    bare request shows 52 games on. Taking the first 200 would silently produce
    an empty season with nothing logged."""
    class Response:
        status_code = 200

        def __init__(self, params):
            self.params = params

        def raise_for_status(self):
            return None

        def json(self):
            # Only the bare request returns games, as softball behaves.
            if set(self.params) - {"dates"}:
                return {"events": []}
            return {"events": [{"id": "real"}]}

    monkeypatch.setattr(espn.requests, "get", lambda url, params=None, **k: Response(params or {}))
    monkeypatch.setattr(espn.time, "sleep", lambda _: None)
    monkeypatch.setattr(espn, "CACHE", tmp_path)

    board = espn.scoreboard("ncaam", date(2026, 1, 15))
    assert board["events"][0]["id"] == "real"


def test_an_empty_date_is_still_returned(monkeypatch, tmp_path):
    """An offseason date legitimately has no games and must not raise."""
    class Response:
        status_code = 200

        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"events": []}

    monkeypatch.setattr(espn.requests, "get", lambda *a, **k: Response())
    monkeypatch.setattr(espn.time, "sleep", lambda _: None)
    monkeypatch.setattr(espn, "CACHE", tmp_path)

    assert espn.scoreboard("ncaam", date(2026, 7, 4))["events"] == []


def test_variant_search_is_not_short_circuited_by_the_cache(monkeypatch, tmp_path):
    """Variants share a cache key, so caching a shape under test would poison the
    search on the next run."""
    calls = []

    class Response:
        status_code = 200

        def __init__(self, params):
            self.params = params

        def raise_for_status(self):
            return None

        def json(self):
            calls.append(sorted(k for k in self.params if k != "dates"))
            return {"events": [] if set(self.params) - {"dates"} else [{"id": "x"}]}

    monkeypatch.setattr(espn.requests, "get", lambda url, params=None, **k: Response(params or {}))
    monkeypatch.setattr(espn.time, "sleep", lambda _: None)
    monkeypatch.setattr(espn, "CACHE", tmp_path)

    espn.scoreboard("ncaam", date(2026, 1, 15))
    assert len(calls) == 4, "every shape should have been tried"
    calls.clear()
    espn.scoreboard("ncaam", date(2026, 1, 15))
    assert calls == [], "the chosen payload is cached"


# --- soccer -----------------------------------------------------------------

SOCCER_EVENT = {
    "league": {"name": "UEFA Champions League"},
    "competitions": [
        {
            "status": {"type": {"completed": True}},
            "notes": [{"headline": "League Phase - Matchday 3"}],
            "competitors": [
                {"homeAway": "home", "score": "3",
                 "team": {"displayName": "Arsenal", "conferenceId": ""}},
                {"homeAway": "away", "score": "1",
                 "team": {"displayName": "Bayern Munich", "conferenceId": ""}},
            ],
        }
    ],
}


def test_a_soccer_match_becomes_two_team_rows():
    rows = espn._soccer_rows(SOCCER_EVENT, "ucl", date(2026, 10, 22))
    assert len(rows) == 2
    home = next(r for r in rows if r["team"] == "Arsenal")
    assert home["goals_for"] == 3.0 and home["goals_against"] == 1.0
    assert home["opponent"] == "Bayern Munich"


def test_the_competition_label_carries_the_round():
    """The round distinguishes a qualifying tie from the competition proper, and
    the knockout play-off from either."""
    rows = espn._soccer_rows(SOCCER_EVENT, "ucl", date(2026, 10, 22))
    assert "Champions League" in rows[0]["competition"]
    assert "League Phase" in rows[0]["competition"]


def test_soccer_rows_feed_the_scorer_at_the_right_tier():
    import pandas as pd

    from whul.scoring.soccer import score_team_matches

    rows = espn._soccer_rows(SOCCER_EVENT, "ucl", date(2026, 10, 22))
    frame = pd.DataFrame(rows).assign(league="Premier League")
    scored = score_team_matches(frame).set_index("team")
    # Champions League win, two-goal margin, no clean sheet: 5 + 1 = 6
    assert scored.loc["Arsenal", "match_points"] == 6
    assert scored.loc["Bayern Munich", "match_points"] == 0


def test_unfinished_matches_are_skipped():
    event = {**SOCCER_EVENT, "competitions": [
        {**SOCCER_EVENT["competitions"][0], "status": {"type": {"completed": False}}}
    ]}
    assert espn._soccer_rows(event, "ucl", date(2026, 10, 22)) == []


def test_every_scored_league_has_a_path_and_a_season_window():
    for key in espn.SOCCER_LEAGUES:
        assert key in espn.LEAGUE_PATHS, key
        assert key in espn.SEASON_WINDOWS, key


def test_european_competitions_and_cups_are_reachable():
    """Restricted to league fixtures, every win would be worth three points and
    the Champions League premium would never appear."""
    for key in espn.EUROPEAN_COMPETITIONS:
        assert key in espn.LEAGUE_PATHS, key
    for cups in espn.DOMESTIC_CUPS.values():
        for cup in cups:
            assert cup in espn.LEAGUE_PATHS, cup


def test_mls_and_nwsl_run_within_a_calendar_year():
    for key in ("mls", "nwsl"):
        assert espn.SEASON_WINDOWS[key][2] == "within", key
    for key in ("epl", "laliga", "ucl"):
        assert espn.SEASON_WINDOWS[key][2] == "ends", key


# --- how a season is numbered ----------------------------------------------

def test_college_football_is_numbered_by_the_year_it_starts():
    """ESPN indexes college football under its opening year, and so does
    everyone who talks about it: the 2026 season, not the 2027 season. Asking
    for the year it *finishes* in asks for a season nobody has played yet, which
    returns nothing at all -- and, looking backwards, groups the COVID-shortened
    2020 season under 2021 where a five-season reach picks it up."""
    assert espn.season_label("ncaaf", date(2026, 9, 4)) == 2026
    assert espn.season_label("ncaaf", date(2026, 12, 6)) == 2026
    assert espn.season_label("ncaaf", date(2026, 7, 1)) == 2025


def test_a_january_bowl_belongs_to_the_season_that_opened_in_august():
    """The national championship is played in January and is the last game of
    the previous autumn's season, not the first of the coming one."""
    assert espn.season_label("ncaaf", date(2027, 1, 9)) == 2026


def test_a_football_seasons_dates_open_in_its_own_august():
    days = espn.season_dates(2024, "ncaaf")
    assert days[0] == date(2024, 8, 1)
    assert days[-1] == date(2025, 1, 31)


def test_basketball_and_european_football_are_numbered_by_the_year_they_end():
    assert espn.season_label("ncaam", date(2026, 12, 1)) == 2027
    assert espn.season_label("ncaam", date(2027, 3, 1)) == 2027
    assert espn.season_label("epl", date(2026, 8, 22)) == 2027
    assert espn.season_label("nba", date(2026, 10, 25)) == 2027


def test_a_season_played_inside_one_year_is_numbered_by_it():
    assert espn.season_label("mls", date(2026, 8, 22)) == 2026
    assert espn.season_label("mls", date(2026, 2, 1)) == 2026


def test_every_season_window_declares_a_numbering_we_understand():
    for key, (_, _, numbering) in espn.SEASON_WINDOWS.items():
        assert numbering in ("within", "ends", "starts"), key


def test_a_label_round_trips_through_the_dates_it_names():
    """The two halves have to agree: every day ``season_dates`` produces for a
    season must be a day ``season_label`` calls that season. They were derived
    separately, and disagreed for football for as long as both existed."""
    for league in ("ncaaf", "ncaam", "epl", "mls", "nba"):
        for day in espn.season_dates(2024, league):
            assert espn.season_label(league, day) == 2024, (league, day)


# --- caching a date that is still being played -----------------------------

def test_a_day_still_in_play_is_not_cached_forever(tmp_path, monkeypatch):
    """A day cached mid-match would freeze a half-finished result, and every
    nightly run after would read that copy rather than the final score."""
    from datetime import date

    from whul.sources import espn

    monkeypatch.setattr(espn, "CACHE", tmp_path)
    calls = []

    def fetch(url, params, cache_key=None):
        calls.append(params)
        return {"events": [{"id": "1"}]}

    monkeypatch.setattr(espn, "_get", fetch)
    today = date.today()

    espn.scoreboard("epl", today)
    espn.scoreboard("epl", today)
    assert len(calls) >= 2, "today must be refetched, not served from disk"
    assert not (tmp_path / f"epl/scoreboard/{today.isoformat()}.json").exists()


def test_a_settled_day_is_cached(tmp_path, monkeypatch):
    from datetime import date, timedelta

    from whul.sources import espn

    monkeypatch.setattr(espn, "CACHE", tmp_path)
    calls = []
    monkeypatch.setattr(espn, "_get", lambda url, params, cache_key=None: (
        calls.append(params) or {"events": [{"id": "1"}]}
    ))
    old = date.today() - timedelta(days=30)

    espn.scoreboard("epl", old)
    before = len(calls)
    espn.scoreboard("epl", old)
    assert len(calls) == before, "a finished day should come from disk"


# --- asking ESPN the right question about college football -----------------

def test_the_college_football_week_is_counted_from_the_opening_saturday():
    """Counted from the data walk's August 1 start it was three weeks early,
    which would have made the week query look broken when it was the arithmetic."""
    from datetime import date

    from whul.sources.espn import _espn_week, _opening_saturday

    assert _opening_saturday(2026) == date(2026, 8, 29)
    assert _opening_saturday(2024) == date(2024, 8, 31)
    assert _espn_week(date(2026, 8, 29)) == 1
    assert _espn_week(date(2026, 9, 5)) == 2
    assert _espn_week(date(2024, 11, 9)) == 11


def test_january_belongs_to_the_season_that_opened_in_august():
    from datetime import date

    from whul.sources.espn import _espn_week

    # Bowl season, not week one of a season that has not started.
    assert _espn_week(date(2027, 1, 9)) > 15


def test_discovery_asks_for_a_week_and_a_range_as_well_as_a_date(monkeypatch):
    from datetime import date

    from whul.sources import espn

    asked = []

    def fake(url, params, cache_key=None):
        asked.append(params)
        return {"events": []}

    monkeypatch.setattr(espn, "_get", fake)
    espn.discover("ncaaf", date(2026, 8, 29))

    assert any("week" in p for p in asked), "a date query is not how CFB is organised"
    assert any("-" in str(p.get("dates", "")) for p in asked), "nor is one day"


# --- a team's own schedule -------------------------------------------------

def test_a_score_is_read_however_the_endpoint_spells_it():
    """The scoreboard puts a bare string here and the team schedule an object.
    Reading only one turns every game from the other into a fixture."""
    from whul.sources.espn import _score_of

    assert _score_of({"score": "24"}) == 24.0
    assert _score_of({"score": {"value": 31, "displayValue": "31"}}) == 31.0
    assert _score_of({"score": {"displayValue": "17"}}) == 17.0
    assert _score_of({}) is None
    assert _score_of({"score": None}) is None


def test_a_team_schedule_becomes_the_rows_the_scorers_read(monkeypatch):
    from whul.sources import espn

    payload = {"team": {"displayName": "Ohio State Buckeyes"}, "events": [{
        "id": "401", "date": "2026-08-30T23:00Z", "name": "Texas at Ohio State",
        "seasonType": {"id": 2},
        "competitions": [{
            "status": {"type": {"completed": True}},
            "competitors": [
                {"homeAway": "home", "score": {"value": 31},
                 "team": {"displayName": "Ohio State Buckeyes"}},
                {"homeAway": "away", "score": {"value": 17},
                 "team": {"displayName": "Texas Longhorns"}},
            ],
        }],
    }]}
    monkeypatch.setattr(espn, "_get", lambda url, params, cache_key=None: payload)

    rows = espn.load_team_schedule("ncaaf", "194", 2026)
    assert len(rows) == 1
    row = rows.iloc[0]
    assert row["home_team"] == "Ohio State Buckeyes" and row["home_score"] == 31.0
    assert row["away_team"] == "Texas Longhorns" and row["away_score"] == 17.0
    assert bool(row["completed"]) and row["game_date"] == "2026-08-30"


def test_two_rostered_teams_playing_each_other_is_one_game(monkeypatch):
    from whul.sources import espn

    game = {"season": 2026, "game_id": "401", "game_date": "2026-08-30",
            "season_type": 2, "completed": True,
            "home_team": "Ohio State Buckeyes", "away_team": "Texas Longhorns",
            "home_conference": "", "away_conference": "",
            "home_score": 31.0, "away_score": 17.0, "notes": ""}
    monkeypatch.setattr(espn, "team_index", lambda league: {
        "Ohio State Buckeyes": "194", "Texas Longhorns": "251"})
    monkeypatch.setattr(
        espn, "load_team_schedule",
        lambda league, team_id, season: pd.DataFrame([game]),
    )
    # The conference join is exercised on its own below; here it would only
    # reach the network for two teams whose games are already deduplicated.
    monkeypatch.setattr(espn, "team_conference", lambda league, team_id, season: "8")

    rows = espn.load_rostered_schedules(
        "ncaaf", [2026], ["Ohio State Buckeyes", "Texas Longhorns"], verbose=False
    )
    assert len(rows) == 1


def test_a_team_the_feed_does_not_know_is_named(monkeypatch, capsys):
    """One unknown name among several is reported and costs only that team.
    A roster where *nothing* resolves is a different case and raises -- see
    below, because an empty frame there reads as a season nobody has played."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "team_index", lambda league: {"Texas Longhorns": "251"})
    monkeypatch.setattr(
        espn, "load_team_schedule",
        lambda league, team_id, season: pd.DataFrame(),
    )
    espn.load_rostered_schedules(
        "ncaaf", [2026], ["Texas Longhorns", "Nowhere State"], verbose=True
    )
    assert "Nowhere State" in capsys.readouterr().out


def test_a_roster_that_matches_no_espn_team_raises(monkeypatch):
    """An empty frame here is indistinguishable from a season nobody has
    played, and it would cost the whole year without anything raising. Eight
    NCAAF teams on zero in September is not an empty week."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "team_index", lambda league: {"Ohio State": "194"})
    with pytest.raises(LookupError, match="none of the 2 rostered"):
        espn.load_rostered_schedules(
            "ncaaf", [2026], ["Bogus Team", "Another Bogus"], verbose=False
        )


def test_one_unknown_team_among_several_does_not_raise(monkeypatch):
    """A single misspelling costs that team and is reported; it must not take
    the other seven down with it."""
    import pandas as pd

    from whul.sources import espn

    monkeypatch.setattr(espn, "team_index", lambda league: {"Ohio State": "194"})
    monkeypatch.setattr(
        espn, "load_team_schedule",
        lambda league, team_id, season: pd.DataFrame([
            {"game_id": "1", "season": season, "game_date": "2026-08-30"}
        ]),
    )
    out = espn.load_rostered_schedules(
        "ncaaf", [2026], ["Ohio State", "Bogus Team"], verbose=False
    )
    assert len(out) == 1


SHOOTOUT_EVENT = {
    "league": {"name": "Copa del Rey"},
    "competitions": [
        {
            "status": {"type": {"completed": True}},
            "notes": [{"headline": "Final"}],
            "competitors": [
                # The shapes the feed really uses, confirmed against the 2024
                # Copa del Rey final: the score is a string and the shootout a
                # number, and they sit beside each other rather than folded.
                {"homeAway": "home", "score": "1", "shootoutScore": 4,
                 "winner": True, "team": {"displayName": "Athletic Club"}},
                {"homeAway": "away", "score": "1", "shootoutScore": 2,
                 "winner": False, "team": {"displayName": "Mallorca"}},
            ],
        }
    ],
}


def test_a_shootout_reaches_the_scorer_as_a_shootout():
    """ESPN carries the penalties beside the score rather than inside it, which
    is the only reason a shootout is recoverable: both sides finish level, so
    the scoreline alone cannot say a tie was settled."""
    rows = espn._soccer_rows(SHOOTOUT_EVENT, "copadelrey", date(2024, 4, 6))
    athletic = next(r for r in rows if r["team"] == "Athletic Club")
    mallorca = next(r for r in rows if r["team"] == "Mallorca")
    assert athletic["goals_for"] == 1.0 and athletic["goals_against"] == 1.0
    assert athletic["shootout_for"] == 4.0 and athletic["shootout_against"] == 2.0
    assert mallorca["shootout_for"] == 2.0 and mallorca["shootout_against"] == 4.0

    import pandas as pd

    from whul.scoring.soccer import score_team_matches

    # The league label is attached downstream, when the rows are filtered back
    # to the clubs that belong to one.
    scored = score_team_matches(pd.DataFrame(rows).assign(league="Premier League"))
    by_team = dict(zip(scored["team"], scored["outcome"]))
    assert by_team["Athletic Club"] == "shootout_win"
    assert by_team["Mallorca"] == "shootout_loss"


def test_a_match_with_no_shootout_reports_zero_rather_than_nothing():
    """Absent is not the same as unknown here: no shootout means no penalties
    scored, and zero on both sides reads as the draw or win it actually was."""
    rows = espn._soccer_rows(SOCCER_EVENT, "ucl", date(2026, 10, 22))
    assert all(r["shootout_for"] == 0.0 and r["shootout_against"] == 0.0
               for r in rows)


#: The 2022 FA Cup final exactly as ESPN returned it: Chelsea hosted, both
#: sides finished goalless, and Liverpool won the shootout 6-5 from away.
GOALLESS_SHOOTOUT_EVENT = {
    "name": "Liverpool at Chelsea",
    "league": {"name": "Emirates FA Cup"},
    "competitions": [
        {
            "status": {"type": {"completed": True}},
            "notes": [{"headline": "Final"}],
            "competitors": [
                {"homeAway": "home", "score": "0", "shootoutScore": 5,
                 "winner": False, "team": {"displayName": "Chelsea"}},
                {"homeAway": "away", "score": "0", "shootoutScore": 6,
                 "winner": True, "team": {"displayName": "Liverpool"}},
            ],
        }
    ],
}


def test_both_sides_of_a_goalless_shootout_score_the_right_way_round():
    """The away side won this one, which is the case worth pinning: the two
    rows must mirror each other, not both take the home side's figures.

    It is also where the clean sheet and the shootout rules meet -- nobody
    scored, so both sides keep the point, and the two points and a third
    between them is the shootout, not the defending.
    """
    import pandas as pd

    from whul.scoring.soccer import score_team_matches

    rows = espn._soccer_rows(GOALLESS_SHOOTOUT_EVENT, "facup", date(2022, 5, 14))
    scored = score_team_matches(
        pd.DataFrame(rows).assign(league="Premier League")
    ).set_index("team")

    liverpool, chelsea = scored.loc["Liverpool"], scored.loc["Chelsea"]
    assert (liverpool["shootout_for"], liverpool["shootout_against"]) == (6.0, 5.0)
    assert (chelsea["shootout_for"], chelsea["shootout_against"]) == (5.0, 6.0)
    assert liverpool["outcome"] == "shootout_win"
    assert chelsea["outcome"] == "shootout_loss"

    # A domestic cup pays 4 a win, so the shares are 2 and 1 scaled by 4/3.
    assert liverpool["clean_sheet"] and chelsea["clean_sheet"]
    assert liverpool["match_points"] == pytest.approx(2 * 4 / 3 + 1)
    assert chelsea["match_points"] == pytest.approx(1 * 4 / 3 + 1)
    assert liverpool["match_points"] > chelsea["match_points"]


# --- where a college team's conference lives -------------------------------
#
# The endpoint the nightly run reads carries none, which is why ten rostered
# NCAAF teams scored nothing all season while the ingest raised
# MissingConference every night. These shapes are the ones ESPN really returned
# for those teams, copied out of the probe run that found them.

TEAM_RECORDS = {
    # id: (name, groups)
    "8":   ("Arkansas Razorbacks", {"id": "8", "isConference": True,
                                    "parent": {"id": "80"}}),
    "84":  ("Indiana Hoosiers", {"id": "5", "isConference": True,
                                 "parent": {"id": "80"}}),
    "2390": ("Miami Hurricanes", {"id": "1", "isConference": True,
                                  "parent": {"id": "80"}}),
    "87":  ("Notre Dame Fighting Irish", {"id": "18", "isConference": True,
                                          "parent": {"id": "80"}}),
    # A division, not a conference: 167 is the Sun Belt East and 37 the Sun Belt.
    "256": ("James Madison Dukes", {"id": "167", "isConference": False,
                                    "parent": {"id": "37"}}),
}


def test_a_division_is_not_a_conference():
    """`groups.id` when it is a conference, `groups.parent.id` when it is a
    division. James Madison is the case that decides it: its own group 167 is
    the Sun Belt East, and grouping teams by that would split a conference into
    two and hand out two titles."""
    from whul.sources.espn import _conference_of_team

    assert _conference_of_team({"groups": TEAM_RECORDS["8"][1]}) == "8"
    assert _conference_of_team({"groups": TEAM_RECORDS["2390"][1]}) == "1"
    assert _conference_of_team({"groups": TEAM_RECORDS["256"][1]}) == "37"
    # Notre Dame is FBS Independents -- a real answer, not a missing one. The
    # league's ACC rule is a scoring override, not a patched-up feed value.
    assert _conference_of_team({"groups": TEAM_RECORDS["87"][1]}) == "18"


def test_no_groups_at_all_is_blank_rather_than_a_guess():
    from whul.sources.espn import _conference_of_team

    assert _conference_of_team({}) == ""
    assert _conference_of_team({"groups": None}) == ""
    assert _conference_of_team({"groups": []}) == ""
    # Neither a conference nor a parent: its own id beats nothing, since a blank
    # drops the team out of scoring entirely.
    assert _conference_of_team({"groups": {"id": "167", "isConference": False}}) == "167"


def _team_endpoint(monkeypatch):
    """Answer /teams/{id} from TEAM_RECORDS; refuse anything else."""
    from whul.sources import espn

    asked: list[str] = []

    def fake(url, params, cache_key=None):
        team_id = url.rsplit("/", 1)[-1]
        asked.append(team_id)
        name, groups = TEAM_RECORDS[team_id]
        return {"team": {"id": team_id, "displayName": name, "groups": groups}}

    monkeypatch.setattr(espn, "_get", fake)
    monkeypatch.setattr(espn, "team_index", lambda league: {
        name: team_id for team_id, (name, _) in TEAM_RECORDS.items()})
    return asked


def test_a_schedule_with_no_conference_gets_one_from_the_team_record(monkeypatch):
    """The whole fix in one assertion: /teams/{id}/schedule carries no
    conference, so it is joined on from each team's own record."""
    from whul.sources import espn

    _team_endpoint(monkeypatch)
    games = pd.DataFrame([{
        "game_id": "401", "season": 2026, "game_date": "2026-09-05",
        "home_team": "Miami Hurricanes", "away_team": "Notre Dame Fighting Irish",
        "home_conference": "", "away_conference": "",
    }])
    out = espn.fill_conferences("ncaaf", games, 2026, verbose=False)
    assert out.iloc[0]["home_conference"] == "1"
    assert out.iloc[0]["away_conference"] == "18"


def test_opponents_are_looked_up_too(monkeypatch):
    """A map covering only the rostered teams would report every one of their
    conference games as non-conference and score that term at zero -- which
    looks exactly like a working feed."""
    from whul.sources import espn

    asked = _team_endpoint(monkeypatch)
    games = pd.DataFrame([{
        "game_id": "401", "season": 2026, "game_date": "2026-09-05",
        "home_team": "Arkansas Razorbacks", "away_team": "James Madison Dukes",
        "home_conference": "", "away_conference": "",
    }])
    out = espn.fill_conferences("ncaaf", games, 2026, verbose=False)
    assert "256" in asked, "the opponent was never asked about"
    assert out.iloc[0]["away_conference"] == "37"


def test_a_conference_already_on_the_row_is_left_alone(monkeypatch):
    """The scoreboard carries conferences and the historical backfill walks it.
    Nothing here should be re-fetched, still less overwritten."""
    from whul.sources import espn

    asked = _team_endpoint(monkeypatch)
    games = pd.DataFrame([{
        "game_id": "401", "season": 2026, "game_date": "2026-09-05",
        "home_team": "Miami Hurricanes", "away_team": "Notre Dame Fighting Irish",
        "home_conference": "1", "away_conference": "18",
    }])
    out = espn.fill_conferences("ncaaf", games, 2026, verbose=False)
    assert asked == [], "a row that already had a conference was re-fetched"
    assert out.iloc[0]["home_conference"] == "1"


def test_a_team_whose_conference_cannot_be_resolved_is_named(monkeypatch, capsys):
    """A partial map understates silently: fewer conference wins, a title split
    among the wrong teams, and nothing downstream can tell it from a team that
    lost those games. So it is said out loud."""
    from whul.sources import espn

    _team_endpoint(monkeypatch)
    games = pd.DataFrame([{
        "game_id": "401", "season": 2026, "game_date": "2026-09-05",
        "home_team": "Miami Hurricanes", "away_team": "Nowhere State",
        "home_conference": "", "away_conference": "",
    }])
    out = espn.fill_conferences("ncaaf", games, 2026, verbose=True)
    assert "Nowhere State" in capsys.readouterr().out
    assert out.iloc[0]["away_conference"] == ""
    assert out.iloc[0]["home_conference"] == "1", "one failure cost the other side"


def test_the_conference_join_runs_on_the_live_path(monkeypatch):
    """`load_rostered_schedules` is what the nightly ingest calls. If the join
    is not wired into it, every test above passes and NCAAF still scores zero."""
    from whul.sources import espn

    _team_endpoint(monkeypatch)
    monkeypatch.setattr(espn, "load_team_schedule", lambda league, team_id, season:
        pd.DataFrame([{
            "game_id": f"g{team_id}", "season": season, "game_date": "2026-09-05",
            "home_team": "Miami Hurricanes",
            "away_team": "Notre Dame Fighting Irish",
            "home_conference": "", "away_conference": "", "completed": True,
        }]))
    out = espn.load_rostered_schedules(
        "ncaaf", [2026], ["Miami Hurricanes"], verbose=False)
    assert list(out["home_conference"]) == ["1"]


def test_a_date_that_cannot_be_read_is_counted_not_skipped(monkeypatch, capsys):
    """Two runs over the same five MLS seasons produced 121.35 and then 117.18,
    the second of which had *more* scoring in it. The difference was dates the
    feed refused, dropped by a bare `except: continue` -- and a benchmark drawn
    from fewer matches than were played is not an error anywhere. It is a lower
    number, and a lower benchmark makes every score above it larger."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    monkeypatch.setattr(espn, "season_dates",
                        lambda season, league="nba": [date(2025, 3, 1)])

    calls = []

    def refuses(competition, day):
        calls.append(day)
        raise RuntimeError("403")

    monkeypatch.setattr(espn, "scoreboard", refuses)
    out = espn.load_soccer_matches("mls", [2025], include_cups=False)

    assert out.empty
    assert len(calls) == 2, "one retry, because a second attempt saves a day"
    printed = capsys.readouterr().out
    assert "could not be read" in printed


def test_a_lost_date_is_judged_by_what_its_competition_returned(
    monkeypatch, capsys
):
    """Three dates missing from a feed that answered every other date with
    nothing are three more nothings; three missing from the league are a week
    of results. Reporting only the total makes those read alike, and the
    cautious reading of the harmless one is a re-run that changes nothing."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    monkeypatch.setattr(espn, "season_dates",
                        lambda season, league="nba": [date(2025, 3, d)
                                                      for d in (1, 2, 3)])

    def one_day_refused(competition, day):
        if day.day == 3:
            raise RuntimeError("403")
        if competition == "mls":
            return {"events": [_finished_match()]}
        return {"events": []}

    monkeypatch.setattr(espn, "scoreboard", one_day_refused)

    # The league itself lost a date, and it had been returning matches.
    espn.load_soccer_matches("mls", [2025], include_cups=False)
    printed = capsys.readouterr().out
    assert "Re-run before freezing" in printed
    assert "row(s) on the dates that did answer" in printed


def _finished_match() -> dict:
    return {
        "competitions": [{
            "status": {"type": {"completed": True}},
            "competitors": [
                {"homeAway": "home", "score": "2",
                 "team": {"displayName": "Inter Miami CF"}},
                {"homeAway": "away", "score": "1",
                 "team": {"displayName": "LA Galaxy"}},
            ],
        }],
    }


def test_a_date_that_reads_on_the_second_try_is_not_reported(monkeypatch, capsys):
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    monkeypatch.setattr(espn, "season_dates",
                        lambda season, league="nba": [date(2025, 3, 1)])
    seen = []

    def flaky(competition, day):
        seen.append(day)
        if len(seen) == 1:
            raise RuntimeError("timeout")
        return {"events": []}

    monkeypatch.setattr(espn, "scoreboard", flaky)
    espn.load_soccer_matches("mls", [2025], include_cups=False)
    assert "could not be read" not in capsys.readouterr().out


def _dated_match(event_id: str, day: str, home: str = "Inter Miami CF") -> dict:
    match = _finished_match()
    match["id"] = event_id
    match["date"] = f"{day}T23:30Z"
    match["competitions"][0]["competitors"][0]["team"]["displayName"] = home
    return match


def _calendar(first: date, count: int, every: int = 3) -> list[tuple[date, str]]:
    """A fixed run of matches to answer range requests out of."""
    return [(first + timedelta(days=n * every), f"m{n}") for n in range(count)]


def _feed(calendar, cap: int | None = None):
    """A range feed over a fixed calendar, optionally capping what it returns.

    A real scoreboard answers a span with the matches inside it. A stub that
    answers with something else would make the halves check fire on every test
    and prove nothing about the code under it.
    """
    def ranged(competition, start, end):
        inside = [_dated_match(match, day.isoformat())
                  for day, match in calendar if start <= day <= end]
        return {"events": inside[:cap] if cap else inside}
    return ranged


def test_a_season_is_read_in_spans_rather_than_one_date_at_a_time(monkeypatch):
    """The six-league, five-season walk asks 42,160 dates -- 4.7 hours of
    politeness pause before a single byte moves, which is why the recompute
    timed out twice at six hours. The probe established the range returns
    exactly what the walk does, so the walk is no longer the way in."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2025, 3, 1) + timedelta(days=n) for n in range(90)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)

    spans, walked = [], []
    monkeypatch.setattr(espn, "scoreboard",
                        lambda competition, day: walked.append(day) or {"events": []})

    calendar = _calendar(date(2025, 3, 2), 20)
    feed = _feed(calendar)
    monkeypatch.setattr(espn, "scoreboard_range",
                        lambda competition, start, end:
                        spans.append((start, end)) or feed(competition, start, end))
    out = espn.load_soccer_matches("mls", [2025], include_cups=False, verbose=False)

    assert walked == [], "no date was asked for on its own"
    # Three thirty-date spans, plus the two halves that check the fullest one.
    assert len(spans) == 5
    assert len(out) == 2 * len(calendar), "every match, two rows each"


def test_a_range_row_carries_the_matchs_own_date_not_the_span_it_came_in(monkeypatch):
    """A single-date request can stamp every row with the date it asked for. A
    range cannot: one response spans weeks, and a row carrying the wrong day
    would be filtered by the wrong season start."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2025, 3, 1) + timedelta(days=n) for n in range(30)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)
    monkeypatch.setattr(
        espn, "scoreboard_range",
        lambda competition, start, end: {
            "events": [_dated_match("1", "2025-03-19")]})

    out = espn.load_soccer_matches("mls", [2025], include_cups=False, verbose=False)
    assert set(out["date"]) == {"2025-03-19"}, "not the span's first date"


def test_a_feed_that_caps_what_it_returns_is_caught_by_its_own_halves(
    monkeypatch, capsys
):
    """A cap is not an error anywhere. It is a valid response holding fewer
    matches than were played -- a smaller pool, a lower benchmark, and every
    score measured against it larger. A short answer and a quiet month look
    alike in one response; they do not look alike in two."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2025, 3, 1) + timedelta(days=n) for n in range(30)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)

    walked = []
    monkeypatch.setattr(espn, "scoreboard",
                        lambda competition, day: walked.append(day) or {"events": []})

    # Ten matches were played; the feed will name two of them whatever is asked.
    monkeypatch.setattr(espn, "scoreboard_range",
                        _feed(_calendar(date(2025, 3, 2), 10), cap=2))
    espn.load_soccer_matches("mls", [2025], include_cups=False, verbose=False)

    assert walked == days, "the season fell back to the walk"
    assert "capping what it returns" in capsys.readouterr().out


def test_a_span_that_cannot_be_read_sends_the_season_back_to_the_walk(monkeypatch):
    """One unread span is a month of matches. Reporting a pool short by a month
    with nothing to show for it is the failure this file is written against."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2025, 3, 1) + timedelta(days=n) for n in range(60)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)

    walked = []
    monkeypatch.setattr(espn, "scoreboard",
                        lambda competition, day: walked.append(day) or {"events": []})

    feed = _feed(_calendar(date(2025, 3, 2), 15))

    def refuses_the_second_span(competition, start, end):
        if start == date(2025, 3, 31):
            raise RuntimeError("403")
        return feed(competition, start, end)

    monkeypatch.setattr(espn, "scoreboard_range", refuses_the_second_span)
    out = espn.load_soccer_matches("mls", [2025], include_cups=False, verbose=False)

    assert walked == days
    assert out.empty, "the rows come from the walk, not the half-read ranges"


def test_every_span_empty_is_checked_by_walking_rather_than_believed(monkeypatch):
    """A refused or capped feed and a season that has not started both answer
    with nothing. The walk tells them apart, and it only costs anything in the
    case that was going to cost anyway."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2025, 3, 1) + timedelta(days=n) for n in range(45)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)

    walked = []
    monkeypatch.setattr(espn, "scoreboard",
                        lambda competition, day: walked.append(day) or {"events": []})
    monkeypatch.setattr(espn, "scoreboard_range",
                        lambda competition, start, end: {"events": []})

    espn.load_soccer_matches("mls", [2025], include_cups=False, verbose=False)
    assert walked == days


def test_a_handful_of_dates_is_walked_rather_than_ranged(monkeypatch):
    """A range buys little on a few dates, and the walk accounts for what it
    loses one date at a time -- the finer report when there is little to
    report on."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2025, 3, 1) + timedelta(days=n) for n in range(3)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)

    ranged = []
    monkeypatch.setattr(espn, "scoreboard_range",
                        lambda competition, start, end: ranged.append(1) or {"events": []})
    monkeypatch.setattr(espn, "scoreboard", lambda competition, day: {"events": []})

    espn.load_soccer_matches("mls", [2025], include_cups=False, verbose=False)
    assert ranged == [], "three dates are three requests either way"


def test_a_settled_span_is_cached_and_a_live_one_is_not(tmp_path, monkeypatch):
    """The same rule a single date lives under: a span whose last day is still
    in play would freeze a half-finished result, and every run after would read
    that copy."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "CACHE", tmp_path)
    monkeypatch.setattr(espn, "REQUEST_PAUSE", 0)
    monkeypatch.setattr(espn, "_get",
                        lambda url, params, cache_key=None: {"events": [{"id": "1"}]})

    old = date.today() - timedelta(days=40)
    espn.scoreboard_range("mls", old, old + timedelta(days=29))
    assert list(tmp_path.glob("mls/range/*.json")), "a settled span is kept"

    espn.scoreboard_range("mls", date.today() - timedelta(days=1), date.today())
    assert len(list(tmp_path.glob("mls/range/*.json"))) == 1, "a live span is not"


def test_the_range_can_be_turned_off_without_a_release(monkeypatch):
    """The walk is what the range was measured against. If a season ever looks
    wrong mid-recompute, the way back should not need a merge."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    monkeypatch.setattr(espn, "RANGE_DAYS", 0)
    days = [date(2025, 3, 1) + timedelta(days=n) for n in range(45)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)

    walked = []
    monkeypatch.setattr(espn, "scoreboard",
                        lambda competition, day: walked.append(day) or {"events": []})
    monkeypatch.setattr(espn, "scoreboard_range",
                        _feed(_calendar(date(2025, 3, 2), 10)))

    espn.load_soccer_matches("mls", [2025], include_cups=False, verbose=False)
    assert walked == days


def _match_in(season_year, day: str, event_id: str = "1") -> dict:
    match = _dated_match(event_id, day)
    match["season"] = {"year": season_year, "slug": "regular-season"}
    return match


def test_a_european_season_window_runs_to_the_end_of_june():
    """La Liga, Serie A and Ligue 1 all finished 2022-23 in the first days of
    June. A window closing on 31 May cut the last matchday off every one of
    them -- 365, 370 and 370 matches where a 20-club league plays 380 -- and
    took Serie A's 2 June replay of Atalanta-Fiorentina out of 2023-24. None of
    that was missing from anywhere: it was a smaller pool, a lower benchmark,
    and every score measured against it larger."""
    from whul.sources import espn

    for key in ("epl", "laliga", "seriea", "bundesliga", "ligue1"):
        days = espn.season_dates(2023, key)
        assert date(2023, 6, 4) in days, f"{key} misses its own final matchday"
    assert date(2024, 6, 2) in espn.season_dates(2024, "seriea")


def test_a_match_the_feed_labels_another_season_stays_out_of_this_one(
    monkeypatch, capsys
):
    """Serie A's 2019-20 ended on 1 August 2020, which is the day the window for
    2020-21 opens. The pool for that season carried ten matches none of its
    clubs played in it: 390 where a 20-club league plays 380."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2020, 8, 1) + timedelta(days=n) for n in range(30)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)
    monkeypatch.setattr(
        espn, "scoreboard_range",
        lambda competition, start, end: {"events": [
            _match_in(2019, "2020-08-01", "old"),
            _match_in(2020, "2020-08-20", "a"),
            _match_in(2020, "2020-08-21", "b"),
        ]})

    out = espn.load_soccer_matches("seriea", [2021], include_cups=False)
    assert set(out["date"]) == {"2020-08-20", "2020-08-21"}
    assert "labels another season" in capsys.readouterr().out
    assert "season_year" not in out.columns, "the label chose the rows, no more"


def test_the_season_label_is_read_from_the_feed_not_assumed(monkeypatch):
    """Which year ESPN numbers a European season by is not something to guess
    at. Taking the label the bulk of the window carries needs no convention --
    and gets the same answer whichever one the feed uses."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2020, 8, 1) + timedelta(days=n) for n in range(30)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)
    # The same shape, numbered by the year the season ends rather than starts.
    monkeypatch.setattr(
        espn, "scoreboard_range",
        lambda competition, start, end: {"events": [
            _match_in(2020, "2020-08-01", "old"),
            _match_in(2021, "2020-08-20", "a"),
            _match_in(2021, "2020-08-21", "b"),
        ]})

    out = espn.load_soccer_matches("seriea", [2021], include_cups=False,
                                   verbose=False)
    assert set(out["date"]) == {"2020-08-20", "2020-08-21"}


def test_a_feed_that_states_no_season_keeps_every_row(monkeypatch):
    """Dropping rows on the strength of a missing field is the direction that
    quietly shrinks a pool."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2020, 8, 1) + timedelta(days=n) for n in range(30)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)
    monkeypatch.setattr(
        espn, "scoreboard_range",
        lambda competition, start, end: {"events": [
            _dated_match("a", "2020-08-01"), _dated_match("b", "2020-08-20")]})

    out = espn.load_soccer_matches("seriea", [2021], include_cups=False,
                                   verbose=False)
    assert len(out) == 4, "two matches, two rows each"


def test_a_league_season_that_did_not_come_back_whole_names_its_clubs(
    monkeypatch, capsys
):
    """Every other check here can say only that a number looks wrong. A club
    and a season is something a person can go and look up in a minute, which is
    the difference between "five matches missing from La Liga 2022-23" and five
    fixtures with names on them."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2022, 8, 1) + timedelta(days=n) for n in range(60)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)

    # Four clubs playing each other home and away is twelve matches and six
    # apiece. This feed loses one of them.
    clubs = ["Alpha", "Beta", "Gamma", "Delta"]
    fixtures = [(h, a) for h in clubs for a in clubs if h != a][:-1]

    # _dated_match only names the home side, so pair each up by hand.
    def feed(competition, start, end):
        if start != days[0]:
            return {"events": []}
        events = []
        for i, (home, away) in enumerate(fixtures):
            event = _dated_match(f"m{i}", "2022-08-02", home)
            event["competitions"][0]["competitors"][1]["team"]["displayName"] = away
            events.append(event)
        return {"events": events}

    monkeypatch.setattr(espn, "scoreboard_range", feed)
    espn.load_soccer_matches("laliga", [2023], include_cups=False)

    printed = capsys.readouterr().out
    assert "11 match(es), where 4 clubs" in printed
    assert "is 12" in printed
    # The fixture left out was Delta at home to Gamma, so that pairing met once
    # where it should have met twice -- and the report says so by name. Both
    # halves matter: one that named every club would name none of them.
    assert "Delta v Gamma: 1 of 2" in printed
    assert "Alpha" not in printed and "Beta" not in printed


def test_a_whole_league_season_says_nothing(monkeypatch, capsys):
    """The report is for the season that did not arrive whole. Twenty-three of
    twenty-five league seasons are exact, and a line apiece saying so would
    bury the two that are not."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2022, 8, 1) + timedelta(days=n) for n in range(60)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)

    clubs = ["Alpha", "Beta", "Gamma", "Delta"]
    fixtures = [(h, a) for h in clubs for a in clubs if h != a]

    def feed(competition, start, end):
        if start != days[0]:
            return {"events": []}
        events = []
        for i, (home, away) in enumerate(fixtures):
            event = _dated_match(f"m{i}", "2022-08-02", home)
            event["competitions"][0]["competitors"][1]["team"]["displayName"] = away
            events.append(event)
        return {"events": events}

    monkeypatch.setattr(espn, "scoreboard_range", feed)
    espn.load_soccer_matches("laliga", [2023], include_cups=False)
    assert "match(es), where" not in capsys.readouterr().out


def test_a_cup_is_never_measured_against_a_round_robin(monkeypatch, capsys):
    """A cup is a knockout. Every club in it has played a different number of
    matches by design, which would make this report fire on every season of
    every cup and mean nothing on any of them."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2022, 8, 1) + timedelta(days=n) for n in range(60)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)
    monkeypatch.setattr(
        espn, "scoreboard_range",
        lambda competition, start, end: {"events": [
            _dated_match("a", "2022-08-02", "Alpha")]} if start == days[0]
        else {"events": []})

    espn.load_soccer_matches("copadelrey", [2023], include_cups=False)
    assert "match(es), where" not in capsys.readouterr().out


def test_a_pairing_played_too_often_is_named_too(monkeypatch, capsys):
    """Serie A 2022-23 came back with a 381st match because Hellas Verona and
    Spezia finished level on points and played off to stay up. That is a real
    match, and a check that only looked for gaps would have hidden it."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    days = [date(2022, 8, 1) + timedelta(days=n) for n in range(60)]
    monkeypatch.setattr(espn, "season_dates", lambda season, league="nba": days)

    clubs = ["Alpha", "Beta", "Gamma", "Delta"]
    fixtures = [(h, a) for h in clubs for a in clubs if h != a]
    fixtures.append(("Alpha", "Beta"))  # played off to stay up

    def feed(competition, start, end):
        if start != days[0]:
            return {"events": []}
        events = []
        for i, (home, away) in enumerate(fixtures):
            event = _dated_match(f"m{i}", "2022-08-02", home)
            event["competitions"][0]["competitors"][1]["team"]["displayName"] = away
            events.append(event)
        return {"events": events}

    monkeypatch.setattr(espn, "scoreboard_range", feed)
    espn.load_soccer_matches("seriea", [2023], include_cups=False)

    printed = capsys.readouterr().out
    assert "13 match(es)" in printed
    assert "Alpha v Beta: 3 of 2" in printed


def test_a_team_schedule_carries_the_rounds_headline_not_the_matchup(monkeypatch):
    """The scorers read the round off the note; the event's name is only who
    played whom, and every conference tournament game read as March Madness."""
    from whul.sources import espn

    def event(notes):
        return {"id": "9", "date": "2027-03-12T23:00Z", "name": "Duke at Clemson",
                "seasonType": {"id": 3}, "competitions": [{
                    "status": {"type": {"completed": True}}, "notes": notes,
                    "competitors": [
                        {"homeAway": "home", "score": {"value": 70},
                         "team": {"displayName": "Clemson Tigers"}},
                        {"homeAway": "away", "score": {"value": 80},
                         "team": {"displayName": "Duke Blue Devils"}}]}]}

    for notes, expected in (
            ([{"type": "event", "headline": "ACC Tournament - Quarterfinal"}],
             "ACC Tournament - Quarterfinal"),
            ([], "Duke at Clemson")):
        payload = {"events": [event(notes)]}
        monkeypatch.setattr(espn, "_get", lambda url, params, cache_key=None: payload)
        assert espn.load_team_schedule("ncaam", "150", 2027).iloc[0]["notes"] == expected


def test_a_team_schedule_asks_for_the_postseason_by_name(monkeypatch):
    """Unasked, the endpoint gave football's regular season alone: no playoff
    game for any of ten rostered teams, the two finalists among them."""
    from whul.sources import espn

    def event(event_id, season_type):
        return {"id": event_id, "date": "2026-01-19T23:00Z", "name": "x",
                "seasonType": {"id": season_type}, "competitions": [{
                    "status": {"type": {"completed": True}},
                    "competitors": [
                        {"homeAway": "home", "score": {"value": 27},
                         "team": {"displayName": "Indiana Hoosiers"}},
                        {"homeAway": "away", "score": {"value": 21},
                         "team": {"displayName": "Miami Hurricanes"}}]}]}

    def fake(url, params, cache_key=None):
        if params.get("seasontype") == 3:
            return {"events": [event("2", 3), event("1", 2)]}
        return {"events": [event("1", 2)]}

    monkeypatch.setattr(espn, "_get", fake)
    rows = espn.load_team_schedule("ncaaf", "84", 2025)
    assert sorted(rows["game_id"]) == ["1", "2"]
    assert sorted(rows["season_type"]) == [2, 3]


def test_a_schedule_still_in_its_preseason_asks_for_the_regular_season(monkeypatch):
    """October 2026: unasked, the men's basketball schedules held no game."""
    from whul.sources import espn

    def event(event_id, season_type):
        return {"id": event_id, "date": "2026-11-10T00:00Z", "name": "x",
                "seasonType": {"id": season_type}, "competitions": [{
                    "status": {"type": {"completed": False}},
                    "competitors": [
                        {"homeAway": "home", "team": {"displayName": "Duke Blue Devils"}},
                        {"homeAway": "away", "team": {"displayName": "Texas Longhorns"}}]}]}

    asked = []

    def fake(url, params, cache_key=None):
        asked.append(params.get("seasontype"))
        if params.get("seasontype") == 2:
            return {"events": [event("2", 2), event("3", 2)]}
        if params.get("seasontype") == 3:
            return {"events": []}
        return {"events": [event("1", 1)]}

    monkeypatch.setattr(espn, "_get", fake)
    rows = espn.load_team_schedule("ncaam", "150", 2027)
    assert sorted(rows["game_id"]) == ["1", "2", "3"]
    assert asked == [None, 2, 3]

    # A regular season already in the answer is not asked for twice.
    asked.clear()
    monkeypatch.setattr(espn, "_get", lambda url, params, cache_key=None: (
        asked.append(params.get("seasontype")) or {"events": [event("2", 2)]}))
    assert list(espn.load_team_schedule("ncaam", "150", 2027)["game_id"]) == ["2"]
    assert asked == [None, 3]


def test_a_school_named_alone_finds_its_team(monkeypatch):
    """The 2026 softball roster says "Texas"; ESPN says "Texas Longhorns"."""
    from whul.sources import espn

    def team(tid, display, location):
        return {"team": {"id": tid, "displayName": display, "location": location}}

    payload = {"sports": [{"leagues": [{"teams": [
        team("251", "Texas Longhorns", "Texas"),
        team("245", "Texas A&M Aggies", "Texas A&M"),
        team("1", "Miami Hurricanes", "Miami"),
        team("2", "Miami RedHawks", "Miami"),
    ]}]}]}
    monkeypatch.setattr(espn, "_get", lambda url, params, cache_key=None: payload)
    index = espn.team_index("ncaasoftball")
    assert index["Texas"] == "251" and index["Texas Longhorns"] == "251"
    assert index["Texas A&M"] == "245"
    assert "Miami" not in index, "two teams share it, so it names neither"


# --- the division, for a benchmark ------------------------------------------

def _division_feed(sizes_ok=True):
    def event(event_id, home, away, day, season_type=2, notes=""):
        return {"id": event_id, "date": f"{day}T23:00Z", "name": f"{away} at {home}",
                "seasonType": {"id": season_type}, "competitions": [{
                    "status": {"type": {"completed": True}},
                    "notes": [{"headline": notes}] if notes else [],
                    "competitors": [
                        {"homeAway": "home", "score": {"value": 70},
                         "team": {"displayName": home}},
                        {"homeAway": "away", "score": {"value": 60},
                         "team": {"displayName": away}}]}]}

    schedules = {
        "1": [event("g1", "A Aces", "B Bees", "2025-01-10"),
              event("g2", "A Aces", "C Cats", "2024-11-10")],
        "2": [event("g1", "A Aces", "B Bees", "2025-01-10")],
    }
    post = {"1": [event("g3", "A Aces", "B Bees", "2025-03-20", 3,
                        "NCAA Men's Basketball Championship - East Region - 1st Round")],
            "2": [event("g3", "A Aces", "B Bees", "2025-03-20", 3,
                        "NCAA Men's Basketball Championship - East Region - 1st Round")]}

    def fake(url, params, cache_key=None):
        if url.endswith("/standings"):
            entries = [{"team": {"id": "1", "displayName": "A Aces"}},
                       {"team": {"id": "2", "displayName": "B Bees"}}]
            return {"children": [{"standings": {"entries": entries if sizes_ok else []}}]}
        if url.endswith("/teams"):
            teams = [("1", "A Aces"), ("2", "B Bees"), ("3", "C Cats")]
            return {"sports": [{"leagues": [{"teams": [
                {"team": {"id": i, "displayName": n}} for i, n in teams]}]}]}
        if url.endswith("/schedule"):
            team = url.split("/teams/")[1].split("/")[0]
            chosen = post if params.get("seasontype") == 3 else schedules
            return {"events": chosen.get(team, [])}
        team = url.rsplit("/", 1)[1]
        return {"team": {"groups": {"id": "C" + team if team == "3" else "ACC",
                                    "isConference": True}}}
    return fake


def test_a_division_is_every_team_in_it_postseason_included(monkeypatch):
    from whul.sources import espn

    monkeypatch.setattr(espn, "_get", _division_feed())
    monkeypatch.setitem(espn.DIVISION_SIZE, "ncaam", (2, 3))
    rows = espn.load_division_schedules("ncaam", [2025], verbose=False)
    assert sorted(rows["game_id"]) == ["g1", "g2", "g3"], "once each, postseason in"
    assert rows.attrs["eligible"] == {"A Aces", "B Bees"}
    ab = rows[rows["game_id"] == "g1"].iloc[0]
    assert ab["home_conference"] == ab["away_conference"] == "ACC"
    assert int(rows.loc[rows["game_id"] == "g3", "season_type"].iloc[0]) == 3


def test_a_division_that_is_not_one_is_not_walked(monkeypatch):
    """The team list is every program ESPN knows when the filter is ignored;
    walking it would take hours and score the wrong pool."""
    from whul.sources import espn

    monkeypatch.setattr(espn, "_get", _division_feed(sizes_ok=False))
    monkeypatch.setitem(espn.DIVISION_SIZE, "ncaam", (5, 9))
    with pytest.raises(espn.DivisionUnknown):
        espn.load_division_schedules("ncaam", [2025], verbose=False)


def test_the_ncaa_benchmark_scores_the_division_and_not_its_opponents(monkeypatch):
    from whul import benchmark_sources
    from whul.sources import espn

    monkeypatch.setattr(espn, "_get", _division_feed())
    monkeypatch.setitem(espn.DIVISION_SIZE, "ncaam", (2, 3))
    load, score = benchmark_sources._ncaa("ncaam", "NCAAM")()
    scored = score(load([2025])).set_index("team")
    assert set(scored.index) == {"A Aces", "B Bees"}
    assert scored.loc["A Aces", "mm_wins"] == 1 and scored.loc["A Aces", "mm_appearance"] == 1


def test_a_seasons_conferences_are_its_standings_top_level_groups():
    """A football conference lists its teams under East and West; the division
    is not the conference."""
    from whul.sources import espn

    payload = {"children": [{"id": "80", "children": [
        {"id": "8", "name": "SEC", "children": [
            {"name": "East", "standings": {"entries": [{"team": {"id": "61", "displayName": "Georgia"}}]}},
            {"name": "West", "standings": {"entries": [{"team": {"id": "333", "displayName": "Alabama"}}]}}]},
        {"id": "4", "name": "Big 12", "standings": {"entries": [
            {"team": {"id": "251", "displayName": "Texas"}}]}}]}]}
    assert espn.standings_conferences(payload) == {"61": "8", "333": "8", "251": "4"}


def test_a_division_uses_its_seasons_own_conferences(monkeypatch):
    """Texas's 2021 games were Big 12 games; its team record says SEC today."""
    from whul.sources import espn

    feed = _division_feed()

    def fake(url, params, cache_key=None):
        if url.endswith("/standings"):
            groups = [{"id": "ACC", "standings": {"entries": [
                {"team": {"id": "1", "displayName": "A Aces"}},
                {"team": {"id": "2", "displayName": "B Bees"}}]}}]
            groups += [{"id": f"X{n}", "standings": {"entries": [
                {"team": {"id": f"9{n}", "displayName": f"Other {n}"}}]}}
                for n in range(5)]
            return {"children": groups}
        if url.rsplit("/", 1)[1] in ("1", "2"):
            raise AssertionError("a team record was asked for; the standings had it")
        return feed(url, params, cache_key)

    monkeypatch.setattr(espn, "_get", fake)
    monkeypatch.setitem(espn.DIVISION_SIZE, "ncaam", (2, 9))
    # The fake schedules carry no ids; give them the ones ESPN sends.
    original = espn.load_team_schedule

    def with_ids(league, team_id, season, cache=False, strict=False):
        rows = original(league, team_id, season, cache=cache, strict=strict)
        if rows.empty:
            return rows
        ids = {"A Aces": "1", "B Bees": "2", "C Cats": "3"}
        rows["home_team_id"] = rows["home_team"].map(ids)
        rows["away_team_id"] = rows["away_team"].map(ids)
        return rows

    monkeypatch.setattr(espn, "load_team_schedule", with_ids)
    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    rows = espn.load_division_schedules("ncaam", [2025], verbose=False)
    ab = rows[rows["game_id"] == "g1"].iloc[0]
    assert ab["home_conference"] == ab["away_conference"] == "ACC"
    ac = rows[rows["game_id"] == "g2"].iloc[0]
    assert ac["away_conference"] == "", "outside the division, no conference"


def test_a_schedule_that_fails_once_is_asked_again(monkeypatch):
    from whul.sources import espn

    feed = _division_feed()
    calls = {"n": 0}

    def flaky(url, params, cache_key=None):
        if url.endswith("/teams/1/schedule") and calls["n"] == 0:
            calls["n"] += 1
            raise ConnectionError("reset")
        return feed(url, params, cache_key)

    monkeypatch.setattr(espn, "_get", flaky)
    monkeypatch.setattr(espn, "RETRY_PAUSE", 0)
    monkeypatch.setitem(espn.DIVISION_SIZE, "ncaam", (2, 3))
    rows = espn.load_division_schedules("ncaam", [2025], verbose=False)
    assert "g2" in set(rows["game_id"]), "A Aces' own schedule, read on the retry"


def test_a_benchmark_does_not_take_a_season_without_its_postseason(monkeypatch):
    from whul.sources import espn

    feed = _division_feed()

    def no_post(url, params, cache_key=None):
        if params.get("seasontype") == 3:
            raise ConnectionError("ssl")
        return feed(url, params, cache_key)

    monkeypatch.setattr(espn, "_get", no_post)
    with pytest.raises(ConnectionError):
        espn.load_team_schedule("ncaam", "1", 2025, strict=True)
    assert len(espn.load_team_schedule("ncaam", "1", 2025)) == 2, "live keeps going"


def test_a_team_list_of_every_division_is_kept_to_the_one_most_are_in(monkeypatch):
    """Baseball's standings held 37 teams and its team list 437, every division
    ESPN covers; each team's own record says which is Division I."""
    from whul.sources import espn

    listed = {"1": "A", "2": "B", "3": "C", "4": "D", "5": "E", "6": "F"}
    records = {
        "1": {"id": "SEC", "isConference": True, "parent": {"id": "26"}},
        "2": {"id": "SEC", "isConference": True, "parent": {"id": "26"}},
        "3": {"id": "ACC", "isConference": True, "parent": {"id": "26"}},
        # A conference split into halves: the record names the conference.
        "4": {"id": "ACC-East", "isConference": False, "parent": {"id": "ACC"}},
        "5": {"id": "GLIAC", "isConference": True, "parent": {"id": "99"}},
        # Filed straight under the division, as most of baseball's are.
        "6": {"id": "Big 12", "isConference": False, "parent": {"id": "26"}},
    }

    def fake(url, params, cache_key=None):
        if url.endswith("/standings"):
            return {"children": [{"standings": {"entries": [
                {"team": {"id": "1", "displayName": "A"}}]}}]}
        if url.endswith("/teams"):
            return {"sports": [{"leagues": [{"teams": [
                {"team": {"id": i, "displayName": n}} for i, n in listed.items()]}]}]}
        return {"team": {"groups": records[url.rsplit("/", 1)[1]]}}

    monkeypatch.setattr(espn, "_get", fake)
    monkeypatch.setitem(espn.DIVISION_SIZE, "ncaabaseball", (3, 5))
    teams, source = espn.division_teams("ncaabaseball", 2025)
    assert set(teams) == {"1", "2", "3", "4", "6"} and "26" in source


def test_the_division_is_the_group_the_anchor_programs_are_in(monkeypatch):
    """The largest group is not always Division I; LSU's group is."""
    from whul.sources import espn

    listed = {"1": "LSU Tigers", "2": "Wake Forest Demon Deacons", "3": "Small U",
              "4": "D2 A", "5": "D2 B", "6": "D2 C", "7": "D2 D", "8": "D2 E"}
    records = {t: {"id": "x", "isConference": False,
                   "parent": {"id": "26" if int(t) <= 3 else "25"}} for t in listed}

    def fake(url, params, cache_key=None):
        if url.endswith("/standings"):
            return {"children": []}
        if url.endswith("/teams"):
            return {"sports": [{"leagues": [{"teams": [
                {"team": {"id": i, "displayName": n}} for i, n in listed.items()]}]}]}
        return {"team": {"groups": records[url.rsplit("/", 1)[1]]}}

    monkeypatch.setattr(espn, "_get", fake)
    monkeypatch.setitem(espn.DIVISION_SIZE, "ncaabaseball", (2, 6))
    teams, source = espn.division_teams("ncaabaseball", 2025)
    assert set(teams) == {"1", "2", "3"} and "26" in source


def test_a_listed_school_that_did_not_play_a_season_is_not_in_the_pool(monkeypatch):
    """Baseball's list holds lower-division schools ESPN carries few or no
    games for; only a team with a season's worth of games is kept. Run on the
    basketball fixture, whose dates are a basketball season's."""
    from whul.sources import espn

    feed = _division_feed()
    monkeypatch.setattr(espn, "_get", feed)
    monkeypatch.setitem(espn.DIVISION_SIZE, "ncaam", (2, 3))
    monkeypatch.setitem(espn.DIVISION_MIN_GAMES, "ncaam", 2)
    rows = espn.load_division_schedules("ncaam", [2025], verbose=False)
    # A Aces played three games, B Bees two: both kept at a minimum of two.
    assert rows.attrs["eligible"] == {"A Aces", "B Bees"}
    monkeypatch.setitem(espn.DIVISION_MIN_GAMES, "ncaam", 3)
    rows = espn.load_division_schedules("ncaam", [2025], verbose=False)
    assert rows.attrs["eligible"] == {"A Aces"}


def test_a_division_season_keeps_only_games_inside_its_dates(monkeypatch):
    """A schedule asked for by season can carry games from outside it."""
    from whul.sources import espn

    feed = _division_feed()

    def with_stray(url, params, cache_key=None):
        payload = feed(url, params, cache_key)
        if url.endswith("/teams/1/schedule") and params.get("seasontype") != 3:
            stray = json.loads(json.dumps(payload["events"][0]))
            stray["id"], stray["date"] = "g0", "2023-11-20T23:00Z"
            payload = {"events": payload["events"] + [stray]}
        return payload

    import json
    monkeypatch.setattr(espn, "_get", with_stray)
    monkeypatch.setitem(espn.DIVISION_SIZE, "ncaam", (2, 3))
    rows = espn.load_division_schedules("ncaam", [2025], verbose=False)
    assert "g0" not in set(rows["game_id"]), "November 2023 is not in the 2025 season"
    assert {"g1", "g2", "g3"} <= set(rows["game_id"])


def test_a_team_schedule_dates_a_late_game_on_its_eastern_day(monkeypatch):
    from whul.sources import espn

    payload = {"events": [{
        "id": "9", "date": "2026-11-12T03:30Z", "name": "x",
        "seasonType": {"id": 2}, "competitions": [{
            "status": {"type": {"completed": True}},
            "competitors": [
                {"homeAway": "home", "score": {"value": 70},
                 "team": {"displayName": "Gonzaga Bulldogs"}},
                {"homeAway": "away", "score": {"value": 60},
                 "team": {"displayName": "UCLA Bruins"}}]}]}]}
    monkeypatch.setattr(espn, "_get", lambda url, params, cache_key=None: payload)
    row = espn.load_team_schedule("ncaam", "2250", 2027).iloc[0]
    assert row["game_date"] == "2026-11-11"
    assert row["start"] == "2026-11-12T03:30Z"


def _cfb_event(event_id, day, home, away, home_score=None, away_score=None, notes=""):
    """A team-schedule event, with ids as ESPN gives them."""
    done = home_score is not None

    def side(where, team, score):
        return {"homeAway": where, "team": {"id": team[0], "displayName": team[1]},
                **({"score": {"value": score}} if done else {})}

    return {"id": event_id, "date": f"{day}T17:00Z", "seasonType": {"id": 2},
            "competitions": [{
                "status": {"type": {"completed": done}},
                "competitors": [side("home", home, home_score), side("away", away, away_score)],
                "notes": [{"headline": notes}] if notes else []}]}


def test_a_rostered_teams_whole_conference_is_read_once_its_season_is_over(
        monkeypatch, tmp_path):
    """The live feed is the rostered teams' schedules; the regular-season title
    is a table the whole conference is in. So once the rostered team's
    conference games are played, every member's regular season is read, and
    kept once that member's own are all played."""
    import pandas as pd

    miami, duke, uva, nd = ("1", "Miami Hurricanes"), ("2", "Duke Blue Devils"), \
        ("3", "Virginia Cavaliers"), ("9", "Notre Dame Fighting Irish")
    season = {
        "1": [_cfb_event("a", "2026-11-28", miami, duke, 21, 20),
              _cfb_event("b", "2026-11-21", uva, miami, 17, 14),
              _cfb_event("n", "2026-10-10", miami, nd, 10, 30),
              _cfb_event("t", "2026-12-05", miami, uva, notes="ACC Championship")],
        "2": [_cfb_event("a", "2026-11-28", miami, duke, 21, 20),
              _cfb_event("c", "2026-11-14", uva, duke, 31, 3)],
        "3": [_cfb_event("b", "2026-11-21", uva, miami, 17, 14),
              _cfb_event("c", "2026-11-14", uva, duke, 31, 3),
              _cfb_event("t", "2026-12-05", miami, uva, notes="ACC Championship")],
    }
    asked = []

    def fake_get(url, params, cache_key=None):
        asked.append(url)
        team = url.rstrip("/").split("/")[-2]
        return {"events": season[team]}

    monkeypatch.setattr(espn, "CACHE", tmp_path)
    monkeypatch.setattr(espn, "_get", fake_get)
    monkeypatch.setattr(espn, "division_teams", lambda league, s: (
        espn.DIVISION_CONFERENCES.__setitem__(
            (league, s), {"1": "acc", "2": "acc", "3": "acc", "9": "ind"}) or ({}, "standings")))

    rostered = pd.DataFrame(espn._schedule_rows(season["1"], 2026))
    for side in ("home", "away"):
        rostered[f"{side}_conference"] = rostered[f"{side}_team_id"].map(
            {"1": "1", "2": "1", "3": "1", "9": "18"})
    got = espn.conference_seasons("ncaaf", rostered, ["Miami Hurricanes"], verbose=False)
    # The three members, their regular seasons, Notre Dame's game not the ACC's.
    assert set(got["game_id"]) == {"a", "b", "c", "n", "t"}
    acc = got[(got["home_conference"] != "") & (got["away_conference"] != "")]
    assert set(acc["game_id"]) == {"a", "b", "c", "t"}

    from whul.scoring.ncaa import regular_season_titles, regular_season_records

    titles = regular_season_titles(
        regular_season_records(got, today=date(2026, 12, 1)), 6.0)
    assert titles == {(2026, "Virginia Cavaliers"): 6.0}

    # Each member's season was finished, so it is kept and not asked again.
    asked.clear()
    espn.conference_seasons("ncaaf", rostered, ["Miami Hurricanes"], verbose=False)
    assert asked == []


def test_no_conference_is_read_while_the_rostered_teams_season_goes_on(monkeypatch, tmp_path):
    import pandas as pd

    miami, duke = ("1", "Miami Hurricanes"), ("2", "Duke Blue Devils")
    monkeypatch.setattr(espn, "CACHE", tmp_path)
    monkeypatch.setattr(espn, "_get", lambda *a, **k: pytest.fail("asked ESPN"))
    rostered = pd.DataFrame(espn._schedule_rows(
        [_cfb_event("a", "2026-11-28", miami, duke)], 2026))
    rostered["home_conference"] = rostered["away_conference"] = "1"
    rostered["game_date"] = "2099-11-28"
    assert espn.conference_seasons("ncaaf", rostered, ["Miami Hurricanes"],
                                   verbose=False).empty
