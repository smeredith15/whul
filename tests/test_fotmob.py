"""FotMob match details, read player by player, and scored.

The fixtures are six real matches FotMob served to the probe workflow, cut
down to the sections the reader uses (``tests/data/fotmob``).
"""

import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from whul.scoring import soccer_match as sm
from whul.sources import fotmob

DATA = Path(__file__).parent / "data" / "fotmob"


def lines_of(name: str) -> dict[str, dict]:
    path = next(DATA.glob(f"{name}-*.json"))
    return {line["player"]: line for line in fotmob.match_lines(json.loads(path.read_text()))}


def test_a_league_match_reads_every_player_who_played():
    lines = lines_of("epl-2024-09-21")
    assert len(lines) == 32
    jackson = lines["Nicolas Jackson"]
    assert (jackson["team"], jackson["position"], jackson["minutes"]) == ("Chelsea", "F", 64)
    assert (jackson["goals"], jackson["assists"]) == (2, 1)
    assert jackson["goal_xg"] == [0.2222, 0.4427]
    assert jackson["potm"] and jackson["rating"] == 9.1


def test_goals_conceded_are_counted_only_while_a_player_was_on():
    """West Ham lost 3-0 (4', 18', 47'). Rodriguez went off at 38 and Soucek
    came on for him; the starters who lasted were there for all three."""
    lines = lines_of("epl-2024-09-21")
    assert lines["Guido Rodríguez"]["conceded_on"] == 2
    assert lines["Tomás Souček"]["conceded_on"] == 1
    assert lines["Max Kilman"]["conceded_on"] == 3
    assert lines["Cole Palmer"]["conceded_on"] == 0


def test_a_sending_off_ends_a_players_match_and_counts_once():
    """Dalot's second yellow at 61; Arsenal's goal came after it."""
    dalot = lines_of("facup-2025-01-12")["Diogo Dalot"]
    assert (dalot["yellow"], dalot["red"]) == (1, 1)
    assert dalot["conceded_on"] == 0 and dalot["minutes"] == 61


def test_a_shootout_is_neither_goals_nor_goals_conceded():
    """Arsenal and United drew 1-1 and went to penalties; Guingamp and Sochaux
    drew 2-2. Nobody conceded more than the match's own goals."""
    for name, most in (("facup-2025-01-12", 1), ("coupedefrance-2025-01-14", 2)):
        lines = lines_of(name).values()
        assert max(line["conceded_on"] for line in lines) == most
        assert all(line["penalty_goals"] == 0 for line in lines)


def test_nwsl_has_player_lines_but_no_shot_map():
    lines = lines_of("nwsl-2024-09-21").values()
    assert lines and not any(line["has_shotmap"] for line in lines)
    assert all(line["goal_xg"] == [] for line in lines)
    assert any(line["rating"] for line in lines)


def test_an_own_goal_counts_against_the_scorers_own_side():
    details = {
        "general": {"matchId": "1", "matchTimeUTCDate": "2025-01-01T15:00:00Z",
                    "homeTeam": {"id": 1, "name": "Home"}, "awayTeam": {"id": 2, "name": "Away"}},
        "header": {"status": {"finished": True}},
        "content": {
            "lineup": {"homeTeam": {"id": 1, "name": "Home",
                                    "starters": [{"id": 10}], "subs": []},
                       "awayTeam": {"id": 2, "name": "Away",
                                    "starters": [{"id": 20}], "subs": []}},
            "matchFacts": {"events": {"events": [
                {"type": "Goal", "time": 30, "playerId": 10, "isHome": True, "ownGoal": True}]}},
            "playerStats": {
                "10": {"name": "Unlucky", "teamId": 1, "usualPosition": 1, "stats": [
                    {"stats": {"Minutes played": {"key": "minutes_played", "stat": {"value": 90}}}}]},
                "20": {"name": "Grateful", "teamId": 2, "usualPosition": 1, "stats": [
                    {"stats": {"Minutes played": {"key": "minutes_played", "stat": {"value": 90}}}}]},
            },
        },
    }
    lines = {line["player"]: line for line in fotmob.match_lines(details)}
    assert lines["Unlucky"]["own_goals"] == 1 and lines["Unlucky"]["conceded_on"] == 1
    assert lines["Grateful"]["conceded_on"] == 0


# --- scoring --------------------------------------------------------------------

def test_a_forwards_brace_is_priced_term_by_term():
    jackson = lines_of("epl-2024-09-21")["Nicolas Jackson"]
    parts = sm.components(jackson)
    assert parts["appearance"] == 2.0
    assert parts["goals"] == 8.0
    assert parts["highlight"] == pytest.approx(2 * ((1 - 0.2222) + (1 - 0.4427)), abs=1e-3)
    assert parts["assists"] == 3.0
    assert parts["chances_created"] == 0.5        # two chances, one the assist
    assert parts["clean_sheet"] == 0.0             # forwards get none
    assert parts["rating"] == 1.0 and parts["player_of_match"] == 1.0
    assert sm.match_points(jackson) == pytest.approx(sum(parts.values()))


def test_defenders_pay_for_goals_conceded_after_the_first():
    kilman = lines_of("epl-2024-09-21")["Max Kilman"]
    assert sm.components(kilman)["conceded"] == -1.0     # three conceded: two after the first
    assert sm.components(kilman)["clean_sheet"] == 0.0


def test_a_clean_sheet_needs_sixty_minutes():
    line = {"position": "D", "minutes": 59, "conceded_on": 0}
    assert sm.components(line)["clean_sheet"] == 0.0
    assert sm.components({**line, "minutes": 60})["clean_sheet"] == 2.0
    assert sm.components({**line, "minutes": 60, "position": "M"})["clean_sheet"] == 1.0


def test_goalkeepers_and_unused_substitutes_score_nothing():
    assert sm.components({"position": "G", "minutes": 90}) == {}
    assert sm.components({"position": "D", "minutes": 0}) == {}


def test_a_figure_fotmob_left_off_counts_as_none():
    line = {"position": "M", "minutes": 70, "conceded_on": 1, "tackles": None}
    assert sm.components(line)["tackles"] == 0.0


# --- the season study ----------------------------------------------------------

class FakeClient(fotmob.Client):
    """Serves a season page listing the fixture matches, and their details."""

    def __init__(self, matches: dict[str, dict]):
        super().__init__(pause=0, waits=())
        self.matches = matches

    def get(self, path, **params):
        self.sent += 1
        if path == "/leagues":
            return {"fixtures": {"allMatches": [
                {"id": mid, "status": {"finished": True, "utcTime": "2024-09-21T14:00:00Z"},
                 "home": {"name": "A"}, "away": {"name": "B"}} for mid in self.matches]}}
        if path == "/matchDetails":
            return self.matches.get(str(params["matchId"]))
        return None


def test_a_study_writes_each_competitions_lines_and_leaders(tmp_path, monkeypatch):
    from whul import soccer_study

    monkeypatch.setattr(fotmob, "CACHE", tmp_path / "cache")
    details = {p.stem.rsplit("-", 1)[1]: json.loads(p.read_text())
               for p in DATA.glob("epl-*.json")}
    client = FakeClient(details)
    assert soccer_study.run(["epl"], 2024, tmp_path / "out", client=client) == 0
    import pandas as pd

    frame = pd.read_csv(tmp_path / "out" / "lines-epl-2024.csv.gz")
    assert len(frame) == 32 and "points" in frame and "pts_highlight" in frame
    report = (tmp_path / "out" / "study.txt").read_text()
    assert "1 of 1 finished matches read" in report and "Nicolas Jackson" in report
    # Read once: a second run is answered from the cache.
    sent = client.sent
    soccer_study.run(["epl"], 2024, tmp_path / "again", client=client)
    assert client.sent == sent + 1          # the season's list, and nothing else


def test_a_client_stops_after_failures_in_a_row():
    client = fotmob.Client(pause=0, waits=(), give_up_after=3)

    def refuse(*args, **kwargs):
        import requests
        raise requests.ConnectionError("refused")

    client.session.get = refuse
    for _ in range(5):
        assert client.get("/matches", date="20240921") is None
    assert client.stopped and client.sent == 3


class _Answer:
    def __init__(self, status, text, content_type="text/html"):
        self.status_code, self.text = status, text
        self.ok = 200 <= status < 300
        self.headers = {"content-type": content_type}

    def json(self):
        return json.loads(self.text)


def test_a_stopped_walk_says_what_fotmob_answered():
    """December 2026: the walk stopped in a second and a half and the run said
    only that FotMob had stopped answering. It had answered -- with a refusal."""
    client = fotmob.Client(pause=0, waits=(), give_up_after=2)
    client.session.get = lambda *a, **k: _Answer(403, "Forbidden: signature required")
    assert client.get("/matches", date="20261201") is None
    assert client.last_failure.startswith("HTTP 403 on /matches")
    assert "signature required" in client.last_failure

    client.session.get = lambda *a, **k: _Answer(200, "<html>challenge</html>")
    assert client.get("/matchDetails", matchId="1") is None
    assert client.last_failure.startswith("not JSON from /matchDetails (text/html)")
    assert client.stopped


def test_a_match_still_being_played_is_neither_read_nor_kept(tmp_path):
    """Kept only once it is over: a lineup read at half time would be stored
    as the match and never asked about again."""
    path = next(DATA.glob("epl-*.json"))
    live = json.loads(path.read_text())
    live["header"]["status"]["finished"] = False
    live["general"]["finished"] = False

    class Live(fotmob.Client):
        def get(self, path, **params):
            return live

    assert fotmob.cached_lines("4506312", Live(pause=0, waits=()), cache=tmp_path) is None
    assert not list(tmp_path.rglob("*.json"))


def test_a_walk_reads_each_finished_match_once_and_tags_its_competition(tmp_path):
    details = json.loads(next(DATA.glob("epl-*.json")).read_text())

    class Day(fotmob.Client):
        def get(self, path, **params):
            self.sent += 1
            if path == "/matches":
                return {"leagues": [{"id": 47, "ccode": "ENG", "name": "Premier League",
                                     "matches": [{"id": "4506312",
                                                  "status": {"finished": True}},
                                                 {"id": "999", "status": {"finished": False}}]}]}
            return details

    from datetime import date

    client = Day(pause=0, waits=())
    found = fotmob.walk(client, date(2024, 9, 21), date(2024, 9, 22), ("epl",),
                        today=date(2024, 10, 1), cache=tmp_path)
    assert found.matches == 1 and len(found.lines) == 32
    assert {line["competition_key"] for line in found.lines} == {"epl"}
    sent = client.sent
    again = fotmob.walk(client, date(2024, 9, 21), date(2024, 9, 22), ("epl",),
                        today=date(2024, 10, 1), cache=tmp_path)
    # Both days settled and kept, the match kept: nothing asked twice.
    assert client.sent == sent and again.matches == 1


# --- the soccer-players source ---------------------------------------------------

def _fake_days(monkeypatch, tmp_path, days, fail=False):
    """FotMob as a day list and match details from the fixtures."""
    details = {p.stem.rsplit("-", 1)[1]: json.loads(p.read_text()) for p in DATA.glob("*.json")}

    class Fake(fotmob.Client):
        def get(self, path, **params):
            self.sent += 1
            if fail:
                self.failed_in_a_row = self.give_up_after
                return None
            if path == "/matches":
                leagues = []
                for key, mid in days.get(params["date"], []):
                    wanted, country, name = fotmob.COMPETITIONS[key]
                    leagues.append({"id": wanted, "ccode": country, "name": name,
                                    "matches": [{"id": mid, "status": {"finished": True}}]})
                return {"leagues": leagues}
            return details.get(str(params.get("matchId")))

    monkeypatch.setattr(fotmob, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(fotmob, "Client", lambda: Fake(pause=0, waits=()))


def test_the_benchmark_pull_files_clubs_under_their_league_and_season(monkeypatch, tmp_path):
    from whul import benchmark_sources as bs

    _fake_days(monkeypatch, tmp_path, {"20240921": [("epl", "4506312"), ("mls", "4386994")]})
    load, score = bs._fotmob_players()
    raw = load([2025])
    # The MLS match is 2024's, not the 2024-25 season asked for.
    assert set(raw["league"]) == {"Premier League"} and set(raw["season"]) == {2025}
    scored = score(raw)
    best = scored.sort_values("total_points", ascending=False).iloc[0]
    assert best["player"] == "Nicolas Jackson"
    # Domestic football only: the benchmark is drawn from it.
    assert scored["postseason_bonus"].eq(0).all()


def test_a_match_in_two_leagues_windows_is_read_once(monkeypatch, tmp_path):
    """A European season (mid-July to mid-June) and an MLS one (February to
    mid-December) overlap, and a pull of both read every match in the overlap
    twice: each club soccer benchmark came back close to doubled."""
    from whul import benchmark_sources as bs

    # 1 March 2025 is in Premier League 2024-25's window and MLS 2025's.
    _fake_days(monkeypatch, tmp_path, {"20250301": [("epl", "4506312")]})
    load, score = bs._fotmob_players()
    raw = load([2025])
    assert not raw.duplicated(subset=["match_id", "player_id"]).any()
    scored = score(raw)
    assert scored.set_index("player").loc["Nicolas Jackson", "matches"] == 1


def test_overlapping_windows_are_walked_as_one():
    from datetime import date

    from whul import benchmark_sources as bs

    assert bs._merged([(date(2024, 7, 15), date(2025, 6, 15)),
                       (date(2025, 2, 1), date(2025, 12, 15)),
                       (date(2026, 2, 1), date(2026, 3, 1))]) == [
        (date(2024, 7, 15), date(2025, 12, 15)), (date(2026, 2, 1), date(2026, 3, 1))]


def test_a_walk_fotmob_stops_answering_raises_rather_than_scoring_short(monkeypatch, tmp_path):
    from whul import benchmark_sources as bs

    _fake_days(monkeypatch, tmp_path, {}, fail=True)
    load, _ = bs._fotmob_players()
    with pytest.raises(RuntimeError, match="stopped answering"):
        load([2025])


def test_nwsl_players_are_benchmarked_though_not_pulled_nightly(monkeypatch, tmp_path):
    from whul import benchmark_sources as bs

    _fake_days(monkeypatch, tmp_path, {"20240921": [("nwsl", "4414325"), ("mls", "4386994")]})
    source = bs.resolve(["nwsl-players"])[0]
    load, _ = source.build()
    raw = load([2024])
    assert set(raw["league"]) == {"NWSL"} and set(raw["season"]) == {2024}
    # Not part of the nightly pull until a roster category holds one.
    assert "NWSL" not in bs.PLAYER_LEAGUES


def _season(clubs: int, regular: int, playoffs: list[tuple[str, str]]) -> pd.DataFrame:
    """A calendar-year season: every club meets the next ``regular`` times,
    then the playoff pairs play once each."""
    rows, mid = [], 0
    names = [f"c{i}" for i in range(clubs)]
    day = pd.Timestamp("2024-03-01")
    for round_ in range(regular):
        for i in range(0, clubs, 2):
            a, b = names[(i + round_) % clubs], names[(i + round_ + 1) % clubs]
            mid += 1
            for team in (a, b):
                rows.append({"match_id": mid, "date": str(day.date()), "team_id": team})
        day += pd.Timedelta(days=7)
    for a, b in playoffs:
        mid += 1
        for team in (a, b):
            rows.append({"match_id": mid, "date": str(day.date()), "team_id": team})
        day += pd.Timedelta(days=3)
    frame = pd.DataFrame(rows)
    frame["competition_key"], frame["competition"], frame["season"] = "mls", "MLS", 2024
    return frame


def test_a_calendar_year_leagues_playoffs_are_filed_apart():
    """FotMob files MLS playoff matches under MLS; the benchmark must not see
    them as regular-season football."""
    from whul import benchmark_sources as bs
    from whul.scoring.competition import Tier, classify_key

    frame = _season(6, 10, [("c0", "c1"), ("c2", "c3"), ("c0", "c2")])
    out = bs._apart_from_the_playoffs(frame, {"mls": "MLS"})
    playoff = out[out["competition_key"] == "mls_playoffs"]
    assert playoff["match_id"].nunique() == 3
    assert set(playoff["competition"]) == {"MLS playoffs"}
    assert out[out["competition_key"] == "mls"].groupby("team_id")["match_id"].nunique().eq(10).all()
    assert classify_key("mls_playoffs", "MLS playoffs").tier == Tier.DOMESTIC_POSTSEASON


def test_a_european_league_is_never_split():
    from whul import benchmark_sources as bs

    frame = _season(6, 10, [("c0", "c1")])
    frame["competition_key"] = "epl"
    out = bs._apart_from_the_playoffs(frame, {"epl": "Premier League"})
    assert out["competition_key"].eq("epl").all()


def test_a_rostered_player_is_scored_at_the_position_his_line_holds(monkeypatch, tmp_path):
    """FotMob files Jackson a forward; were the league to hold him a
    defender, his two goals would be worth six each."""
    from whul import benchmark_sources as bs
    from whul.store import open_store

    store = open_store(":memory:")
    store.upsert("assets", [{"asset_id": "nj", "asset_type": "Player",
                             "display_name": "Nicolas Jackson", "league": "Premier League",
                             "role": "", "norm_key": "Premier League", "active": 1,
                             "created_at": "2024-08-01"}], keys=("asset_id",))
    store.upsert("raw_stats", [{"asset_id": "nj", "league": "Premier League",
                                "season": "2024-25", "as_of": "2024-09-20",
                                "source": "soccer-players", "phase": "regular",
                                "stats": json.dumps({"position": "D"}),
                                "fetched_at": "x"}],
                 keys=("asset_id", "season", "as_of", "source", "phase"))
    frame = pd.DataFrame([{"league": "Premier League", "player": "Nicolas Jackson"},
                          {"league": "Premier League", "player": "Cole Palmer"}])
    assert bs._roster_positions(store, frame) == ["D", ""]


@pytest.mark.parametrize("league, key, expected", [
    ({"id": 87, "ccode": "ESP", "name": "LaLiga"}, "laliga", True),
    ({"id": 140, "ccode": "ESP", "name": "LaLiga2"}, "laliga", False),
    ({"id": 146, "ccode": "GER", "name": "2. Bundesliga"}, "bundesliga", False),
    ({"id": 9999, "ccode": "ITA", "name": "Serie A Femminile"}, "seriea", False),
    ({"id": 9998, "ccode": "ENG", "name": "Premier League 2"}, "epl", False),
    ({"id": 9997, "ccode": "ITA", "name": "Coppa Italia Serie C"}, "coppaitalia", False),
    ({"id": 209, "ccode": "GER", "name": "DFB-Pokal"}, "dfbpokal", True),
    ({"id": 133, "ccode": "ENG", "name": "Carabao Cup"}, "efl_cup", True),
    # The women's leagues, listed under the men's bare names.
    ({"id": 9676, "ccode": "GER", "name": "Bundesliga"}, "bundesliga", False),
    ({"id": 10178, "ccode": "ITA", "name": "Serie A"}, "seriea", False),
    ({"id": 9441, "ccode": "USA", "name": "U.S. Open Cup"}, "usopencup", True),
    ({"id": 9994, "ccode": "USA", "name": "U.S. Open Cup"}, "usopencup", False),
    ({"primaryId": 47, "id": 12345, "ccode": "ENG", "name": "Premier League"}, "epl", True),
])
def test_a_competition_is_its_own_name_and_not_a_longer_one(league, key, expected):
    """LaLiga2 was filed as La Liga by a match on "contains", putting every
    Segunda Division club in La Liga's benchmark."""
    assert fotmob._is(league, key) is expected


def test_a_play_off_listed_under_a_league_is_filed_as_its_postseason():
    from datetime import date

    class Fake(fotmob.Client):
        def get(self, path, **params):
            return {"leagues": [
                {"id": 55, "ccode": "ITA", "name": "Serie A",
                 "matches": [{"id": 1, "status": {"finished": True}}]},
                {"id": 55, "ccode": "ITA", "name": "Serie A Relegation Playoff",
                 "matches": [{"id": 2, "status": {"finished": True}}]},
                {"id": 141, "ccode": "ITA", "name": "Coppa Italia",
                 "matches": [{"id": 3, "status": {"finished": True}}]}]}

    found = fotmob.day_matches(Fake(pause=0, waits=()), date(2023, 6, 11),
                               ("seriea", "coppaitalia"))
    assert {m["match_id"]: m["competition"] for m in found} == {
        "1": "seriea", "2": "seriea_playoffs", "3": "coppaitalia"}


def test_two_players_who_share_a_name_are_two_rows():
    """Two "Danilo"s in one Serie A season were one row with both seasons in
    it, at the top of the benchmark."""
    from whul.scoring import soccer

    def line(pid, team, mid):
        return {**dict.fromkeys(("goals", "assists", "yellow", "red", *soccer.MATCH_COUNTS), 0),
                "player_id": pid, "player": "Danilo", "team": team, "position": "D",
                "minutes": 90, "match_id": mid, "date": "2021-01-10", "league": "Serie A",
                "competition_key": "seriea", "competition": "Serie A", "season": 2021,
                "conceded_on": 0, "rating": 7.0}

    lines = pd.DataFrame([line("1", "Juventus", "a"), line("1", "Juventus", "b"),
                          line("2", "Bologna", "c")])
    rows = soccer.score_match_lines(lines, postseason=False)
    assert sorted(rows["player"]) == ["Danilo", "Danilo (Bologna)"]
    assert rows.set_index("player").loc["Danilo", "matches"] == 2


# --- the public match page, once the API wants a sign-in ----------------------

def _page_for(details: dict) -> str:
    """A match page as FotMob serves it: the details object embedded in the
    page's data, some way down, for the browser to draw from."""
    data = {"props": {"pageProps": {"fallback": {}, "matchDetails": details}},
            "page": "/matches/[...slug]"}
    return ("<html><head></head><body><div id='__next'></div>"
            f"<script id=\"__NEXT_DATA__\" type=\"application/json\">{json.dumps(data)}"
            "</script></body></html>")


def test_a_refused_api_is_read_from_the_public_match_page_instead():
    """December 2026: matchDetails answered 401 to everyone not signed in.
    The page carries the same object, so the same lines come off it."""
    details = json.loads(next(DATA.glob("epl-*.json")).read_text())
    asked = []

    def answer(url, params=None, timeout=None, headers=None):
        asked.append(url)
        if "/api/" in url:
            return _Answer(401, "", "application/json")
        return _Answer(200, _page_for(details))

    client = fotmob.Client(pause=0, waits=(), give_up_after=3)
    client.session.get = answer
    got = fotmob.match_details(client, "4506312")
    assert got is not None and client.api_locked
    assert fotmob.match_lines(got) == fotmob.match_lines(details)
    assert not client.stopped and client.failed_in_a_row == 0

    # The API is not asked again once it has said no.
    asked.clear()
    assert fotmob.match_details(client, "4506312") is not None
    assert asked == [fotmob.MATCH_PAGE.format(match_id="4506312")]


def test_a_page_without_the_match_says_so():
    client = fotmob.Client(pause=0, waits=(), give_up_after=2, api_locked=True)
    client.session.get = lambda *a, **k: _Answer(200, "<html>consent wall</html>")
    assert fotmob.match_details(client, "1") is None
    assert "carried no match data" in client.last_failure


def test_an_api_failure_that_is_not_a_refusal_does_not_turn_to_the_page():
    """A 404 is the API saying the match is gone, not that it wants a sign-in."""
    asked = []

    def answer(url, params=None, timeout=None, headers=None):
        asked.append(url)
        return _Answer(404, "", "application/json")

    client = fotmob.Client(pause=0, waits=(), give_up_after=3)
    client.session.get = answer
    assert fotmob.match_details(client, "1") is None
    assert not client.api_locked and len(asked) == 1


def _season_page(matches: list[dict]) -> str:
    data = {"props": {"pageProps": {"details": {"id": 47},
                                    "fixtures": {"allMatches": matches}}}}
    return ("<html><body><script id=\"__NEXT_DATA__\" type=\"application/json\">"
            f"{json.dumps(data)}</script></body></html>")


def test_refused_day_lists_are_read_off_each_competitions_season_page(tmp_path):
    """A week after the match details, /matches went the same way. Every
    competition's season page lists its matches, so the day is read off them:
    one page a competition a run, however many days the walk covers."""
    details = json.loads(next(DATA.glob("epl-*.json")).read_text())
    season = [
        {"id": "4506312", "home": {"name": "Arsenal"}, "away": {"name": "Chelsea"},
         "status": {"utcTime": "2026-12-05T15:00:00Z", "finished": True}},
        {"id": "999", "home": {"name": "Spurs"}, "away": {"name": "Fulham"},
         "status": {"utcTime": "2026-12-06T15:00:00Z", "finished": True}},
        {"id": "1000", "home": {"name": "Leeds"}, "away": {"name": "Everton"},
         "status": {"utcTime": "2026-12-20T15:00:00Z", "finished": False}},
    ]
    asked = []

    def answer(url, params=None, timeout=None, headers=None):
        asked.append(url)
        if "/api/" in url:
            return _Answer(401, "", "application/json")
        if "/leagues/47/" in url:
            return _Answer(200, _season_page(season))
        return _Answer(200, _page_for(details))

    client = fotmob.Client(pause=0, waits=(), give_up_after=3)
    client.session.get = answer
    first = fotmob.day_matches(client, date(2026, 12, 5), ("epl",))
    assert [m["match_id"] for m in first] == ["4506312"] and first[0]["finished"]
    assert client.days_locked and not client.stopped
    second = fotmob.day_matches(client, date(2026, 12, 6), ("epl",))
    assert [m["match_id"] for m in second] == ["999"]
    pages = [u for u in asked if "/leagues/" in u]
    assert pages == [fotmob.LEAGUE_PAGE.format(id=47, slug="premier-league",
                                               season="2026-2027")]

    # And a whole walk, day lists and match details both off the public pages.
    asked.clear()
    found = fotmob.walk(client, date(2026, 12, 5), date(2026, 12, 5), ("epl",),
                        date(2026, 12, 7), cache=tmp_path)
    assert found.matches == 1 and not found.stopped and found.lines
    # The day list is not asked of the API again; the details are, once.
    assert not any("/api/data/matches" in u for u in asked)
    assert client.api_locked


def test_a_season_of_a_calendar_year_league_is_its_own_year():
    assert fotmob._starting_year("mls", date(2027, 3, 1)) == 2027
    assert fotmob._starting_year("epl", date(2027, 3, 1)) == 2026
    assert fotmob._starting_year("epl", date(2026, 8, 20)) == 2026


TURNSTILE = '{"code":"TURNSTILE_SILENT"}'


def test_a_bot_check_on_the_api_is_read_from_the_public_pages_too(tmp_path):
    """Mid-December 2026 the API's refusal changed from 401 to a 403 naming
    Cloudflare's Turnstile. The run took that for the API breaking, never
    turned to the pages, and stopped after eight requests. It is the same
    refusal, and the same pages answer for it."""
    details = json.loads(next(DATA.glob("epl-*.json")).read_text())
    season = [{"id": "4506312", "home": {"name": "Arsenal"}, "away": {"name": "Chelsea"},
               "status": {"utcTime": "2026-12-13T15:00:00Z", "finished": True}}]
    asked = []

    def answer(url, params=None, timeout=None, headers=None):
        asked.append(url)
        if "/api/" in url:
            return _Answer(403, TURNSTILE, "application/json")
        if "/leagues/47/" in url:
            return _Answer(200, _season_page(season))
        return _Answer(200, _page_for(details))

    client = fotmob.Client(pause=0, waits=(), give_up_after=3)
    client.session.get = answer
    found = fotmob.walk(client, date(2026, 12, 13), date(2026, 12, 13), ("epl",),
                        date(2026, 12, 18), cache=tmp_path)
    assert found.matches == 1 and found.lines and not found.stopped
    assert client.days_locked and client.api_locked and client.failed_in_a_row == 0
    # Each API path asked once, then never again.
    assert sum("/api/" in u for u in asked) == 2


def test_a_page_behind_a_bot_check_stops_the_walk_and_says_so():
    """The public pages are read as any browser reads them. One that answers
    with a challenge is not worked around: the run stops and names it."""
    client = fotmob.Client(pause=0, waits=(), give_up_after=2, api_locked=True)
    client.session.get = lambda *a, **k: _Answer(403, "<html>Just a moment...</html>")
    assert fotmob.match_details(client, "1") is None
    assert client.last_failure.startswith(
        "HTTP 403 on " + fotmob.MATCH_PAGE.format(match_id="1"))
    assert "Just a moment" in client.last_failure
    assert fotmob.match_details(client, "2") is None
    assert client.stopped and client.sent == 2
